"""传输引擎：把 USB 链路榨到饱和。

为什么别的工具慢，这里快在哪
------------------------------

AFC 是一问一答的协议。朴素实现是：发一块 → 等设备回 ACK → 再发下一块。
一次往返按 1 ms 算，64 KB 的块就只能跑到 64 MB/s —— 而很多实现用的块更小，
于是实际速度被往返延迟锁死在十几 MB/s，跟 USB 链路本身的带宽完全无关。
这就是"iPhone 传文件都很慢"里属于软件的那一半。

本引擎同时做四件事来消除等待：

1. **单文件内深度流水线**。pymobiledevice3 的 AFC 会按 packet_num 把响应路由回
   对应的等待者，所以可以一次把 N 个 ``pwrite`` 请求全部塞进链路，不等 ACK。
   往返延迟被彻底藏到带宽后面。
2. **顺序预读 + 乱序写入**。磁盘侧永远是单线程顺序读（对机械盘和 SSD 都最友好），
   网络侧乱序并发写。两边互不阻塞。
3. **多条 AFC 连接**。每条连接是独立的 usbmux 通道，有独立的收发缓冲。
4. **小文件高并发**。小文件的成本几乎全是 fopen/fclose 的往返，
   所以同时开几十个文件，让往返互相重叠。单看一个文件没变快，总吞吐翻好几倍。

内存有全局上限（默认 192 MiB），不会因为并发调高就吃爆内存。
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import posixpath
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from pymobiledevice3.lockdown_service_provider import LockdownServiceProvider
from pymobiledevice3.services.afc import AfcService

from .backend import Target, ensure_dir, open_afc
from .device_info import LinkProfile

#: 默认的全局在途内存上限
DEFAULT_MEMORY_BUDGET = 192 << 20

#: 小于 chunk_size 的这个倍数就当小文件处理（一次写完，不做流水线）
LARGE_FILE_FACTOR = 4

#: 探测结果按落点缓存。探一次要 4 个往返，USB 上约 10 ms，
#: 每次传输都重探属于白送的固定开销。
_PWRITE_SUPPORT: dict[str, bool] = {}


@dataclass
class Job:
    """一个待传文件。"""

    local_path: Path
    remote_path: str
    size: int


@dataclass
class Failure:
    job: Job
    error: str


@dataclass
class Progress:
    """给界面用的进度快照。"""

    files_total: int = 0
    files_done: int = 0
    bytes_total: int = 0
    bytes_done: int = 0
    speed_mbps: float = 0.0
    current: str = ""
    elapsed: float = 0.0
    failures: list[Failure] = field(default_factory=list)
    #: 因取消或出错而被删掉的半截文件数
    discarded: int = 0

    @property
    def percent(self) -> float:
        if self.bytes_total <= 0:
            return 0.0
        return min(100.0, self.bytes_done * 100.0 / self.bytes_total)

    @property
    def eta_seconds(self) -> float | None:
        remaining = self.bytes_total - self.bytes_done
        if remaining <= 0 or self.speed_mbps <= 0.01:
            return None
        return remaining / (self.speed_mbps * 1024 * 1024)


ProgressCallback = Callable[[Progress], None]


def build_jobs(local_paths: Iterable[str | os.PathLike[str]], remote_dir: str) -> list[Job]:
    """把拖进来的文件/文件夹展开成待传文件列表。

    文件夹会连同自身的名字一起复制过去（拖 ``D:\\照片`` 到 ``/Downloads``
    得到 ``/Downloads/照片/...``），和资源管理器里拖拽的行为一致。
    """
    jobs: list[Job] = []
    for raw in local_paths:
        src = Path(raw)
        if not src.exists():
            continue
        if src.is_file():
            jobs.append(
                Job(src, posixpath.join(remote_dir, src.name), src.stat().st_size)
            )
            continue
        if not src.is_dir():
            continue
        root_remote = posixpath.join(remote_dir, src.name)
        for dirpath, _dirnames, filenames in os.walk(src):
            rel = Path(dirpath).relative_to(src)
            parts = [p for p in rel.parts if p not in (".",)]
            remote_sub = posixpath.join(root_remote, *parts) if parts else root_remote
            for filename in filenames:
                local = Path(dirpath) / filename
                try:
                    size = local.stat().st_size
                except OSError:
                    continue
                jobs.append(Job(local, posixpath.join(remote_sub, filename), size))
    return jobs


class TransferEngine:
    """执行一批 Job。一个实例对应一次传输任务。"""

    def __init__(
        self,
        lockdown: LockdownServiceProvider,
        target: Target,
        profile: LinkProfile,
        memory_budget: int = DEFAULT_MEMORY_BUDGET,
    ) -> None:
        self.lockdown = lockdown
        self.target = target
        self.profile = profile
        self.memory_budget = memory_budget

        self._progress = Progress()
        self._lock = asyncio.Lock()
        self._cancelled = False

        # 速度用滑动窗口算，否则显示会在瞬时值上剧烈跳动
        self._samples: list[tuple[float, int]] = []
        self._started_at = 0.0

        self._use_pwrite = True
        #: 受内存预算限制后，实际允许的在途块数（run() 里算出）
        self.effective_inflight = 0

    # -- 对外接口 ---------------------------------------------------------

    def cancel(self) -> None:
        self._cancelled = True

    @property
    def progress(self) -> Progress:
        return self._progress

    async def run(self, jobs: list[Job], on_progress: ProgressCallback | None = None) -> Progress:
        """跑完整批任务，返回最终进度。"""
        self._progress = Progress(
            files_total=len(jobs),
            bytes_total=sum(j.size for j in jobs),
        )
        if not jobs:
            return self._progress

        self._started_at = time.perf_counter()
        chunk = self.profile.chunk_size
        # 内存预算说了算，不能被 depth 架空：原来写的是 max(depth, budget//chunk)，
        # 于是 depth 一调高预算就形同虚设。至少留 2 个槽保证总能推进。
        slots = max(2, self.memory_budget // chunk)
        self.effective_inflight = slots

        self._chunk_slots = asyncio.Semaphore(slots)
        self._large_slots = asyncio.Semaphore(max(1, self.profile.connections))

        # 读盘线程：顺序读很快，4~12 条足够喂满任何链路，再多只会让磁盘来回寻道
        reader_threads = max(4, min(12, self.profile.connections * 2))
        executor = ThreadPoolExecutor(
            max_workers=reader_threads, thread_name_prefix="ifd-disk"
        )

        connections: list[AfcService] = []
        reporter: asyncio.Task[None] | None = None
        try:
            # 1) 建连接
            for _ in range(max(1, self.profile.connections)):
                connections.append(await open_afc(self.lockdown, self.target))

            # 2) 探一下设备是否支持按偏移写（流水线的前提）
            self._use_pwrite = await self._probe_pwrite(connections[0])

            # 3) 目录先一次性建好，避免每个文件都去 mkdir
            await self._precreate_dirs(connections[0], jobs)

            # 4) 大文件排前面：先跑满带宽，小文件尾巴上并发收掉
            jobs = sorted(jobs, key=lambda j: -j.size)
            queue: asyncio.Queue[Job | None] = asyncio.Queue()
            for job in jobs:
                queue.put_nowait(job)

            worker_count = max(self.profile.small_file_parallel, self.profile.connections)
            for _ in range(worker_count):
                queue.put_nowait(None)

            if on_progress is not None:
                reporter = asyncio.create_task(self._report_loop(on_progress))

            loop = asyncio.get_running_loop()
            workers = [
                asyncio.create_task(
                    self._worker(queue, connections[i % len(connections)], executor, loop),
                    name=f"ifd-worker-{i}",
                )
                for i in range(worker_count)
            ]
            await asyncio.gather(*workers)
        finally:
            if reporter is not None:
                reporter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reporter
            for service in connections:
                with contextlib.suppress(Exception):
                    await service.aclose()
            executor.shutdown(wait=False)

        self._progress.elapsed = time.perf_counter() - self._started_at
        if self._progress.elapsed > 0:
            self._progress.speed_mbps = (
                self._progress.bytes_done / self._progress.elapsed / 1024 / 1024
            )
        if on_progress is not None:
            on_progress(self._progress)
        return self._progress

    # -- 内部实现 ---------------------------------------------------------

    async def _probe_pwrite(self, afc: AfcService) -> bool:
        """试写一个临时文件，确认 FILE_WRITE_OFFSET 可用。

        不可用就退回顺序 fwrite —— 单文件内不再流水线，但跨文件并发仍然生效。
        结果按落点缓存，同一台设备同一个落点只探一次。
        """
        cached = _PWRITE_SUPPORT.get(self.target.key)
        if cached is not None:
            return cached
        result = await self._probe_pwrite_uncached(afc)
        _PWRITE_SUPPORT[self.target.key] = result
        return result

    async def _probe_pwrite_uncached(self, afc: AfcService) -> bool:
        probe = "/.ifastdrop_probe"
        try:
            handle = await afc.fopen(probe, "w")
            try:
                await afc.pwrite(handle, b"\x00" * 8, 0, chunk_size=8)
            finally:
                await afc.fclose(handle)
            return True
        except Exception:
            return False
        finally:
            with contextlib.suppress(Exception):
                await afc.rm(probe)

    async def _precreate_dirs(self, afc: AfcService, jobs: list[Job]) -> None:
        dirs = sorted({posixpath.dirname(j.remote_path) for j in jobs})
        for path in dirs:
            if self._cancelled:
                return
            with contextlib.suppress(Exception):
                await ensure_dir(afc, path)

    async def _worker(
        self,
        queue: asyncio.Queue[Job | None],
        afc: AfcService,
        executor: ThreadPoolExecutor,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        while True:
            job = await queue.get()
            if job is None:
                return
            if self._cancelled:
                continue
            try:
                complete = await self._send_one(job, afc, executor, loop)
                if not complete:
                    # 取消导致的半截文件：大小是对的，内容有空洞，必须删掉
                    await self._discard_partial(afc, job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 单个文件失败不该让整批崩掉
                await self._discard_partial(afc, job)
                async with self._lock:
                    self._progress.failures.append(Failure(job, repr(exc)))
            finally:
                async with self._lock:
                    self._progress.files_done += 1
                    self._progress.current = job.local_path.name

    async def _send_one(
        self,
        job: Job,
        afc: AfcService,
        executor: ThreadPoolExecutor,
        loop: asyncio.AbstractEventLoop,
    ) -> bool:
        """传一个文件。返回是否完整写完。"""
        chunk = self.profile.chunk_size
        is_large = self._use_pwrite and job.size > chunk * LARGE_FILE_FACTOR

        if not is_large:
            return await self._send_small(job, afc, executor, loop)

        async with self._large_slots:
            return await self._send_large(job, afc, executor, loop)

    async def _discard_partial(self, afc: AfcService, job: Job) -> None:
        """删掉没写完的远端文件。

        大文件是先 ftruncate 占好整个大小再并发写入的，所以中途取消或出错时，
        设备上会留下一个**大小完全正确、内容带空洞**的文件 ——
        目录列表里看着和正常文件毫无区别，播放器却解析不了。
        与其留一个假装完整的文件，不如删掉：至少用户知道它没传成。
        """
        with contextlib.suppress(Exception):
            await afc.rm(job.remote_path)
        async with self._lock:
            self._progress.discarded += 1

    async def _send_small(
        self,
        job: Job,
        afc: AfcService,
        executor: ThreadPoolExecutor,
        loop: asyncio.AbstractEventLoop,
    ) -> bool:
        """小文件：整体读进来一次写完。瓶颈是往返，靠 worker 数量并发摊薄。"""
        await self._chunk_slots.acquire()
        try:
            data = await loop.run_in_executor(executor, job.local_path.read_bytes)
            handle = await afc.fopen(job.remote_path, "w")
            try:
                if data:
                    await afc.fwrite(handle, data, chunk_size=max(len(data), 1))
            finally:
                await afc.fclose(handle)
            await self._add_bytes(len(data))
            return True
        finally:
            self._chunk_slots.release()

    async def _send_large(
        self,
        job: Job,
        afc: AfcService,
        executor: ThreadPoolExecutor,
        loop: asyncio.AbstractEventLoop,
    ) -> bool:
        """大文件：``depth`` 条独立的「读一块 → 写一块」流水线并行跑。

        每条流水线有自己的文件句柄，按块号定位读取，所以读盘也是并行的 ——
        最初写成"单线程顺序预读 + 多消费者并发写"，实测平均并发被预读那一级
        死死压在 3.5，调高 depth 完全没用。瓶颈在哪里一定要量，不能猜。

        块号由共享计数器顺序分配，各流水线拿到的是连续块，
        所以磁盘上仍然是一个宽度为 depth 的滑动窗口，预读友好，不是随机读。
        """
        chunk = self.profile.chunk_size
        depth = max(1, self.profile.depth)
        total_chunks = max(1, (job.size + chunk - 1) // chunk)

        handle = await afc.fopen(job.remote_path, "w")
        # 预先定好文件大小，省掉设备侧反复扩展文件的开销；不支持就算了
        with contextlib.suppress(Exception):
            await afc.ftruncate(handle, job.size)

        counter = itertools.count()
        errors: list[BaseException] = []
        written_chunks = 0

        def read_at(fh, offset: int, size: int) -> bytes:
            # 裸 FileIO 允许短读，所以要循环补满
            fh.seek(offset)
            buf = bytearray()
            while len(buf) < size:
                part = fh.read(size - len(buf))
                if not part:
                    break
                buf += part
            return bytes(buf)

        async def pipeline() -> None:
            nonlocal written_chunks
            try:
                fh = open(job.local_path, "rb", buffering=0)  # noqa: SIM115
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
                return
            try:
                while True:
                    index = next(counter)
                    if index >= total_chunks or self._cancelled or errors:
                        return
                    offset = index * chunk
                    size = min(chunk, job.size - offset)
                    if size <= 0:
                        return
                    await self._chunk_slots.acquire()
                    try:
                        data = await loop.run_in_executor(
                            executor, read_at, fh, offset, size
                        )
                        if not data:
                            return
                        await afc.pwrite(handle, data, offset, chunk_size=len(data))
                        await self._add_bytes(len(data))
                        written_chunks += 1
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)
                        return
                    finally:
                        self._chunk_slots.release()
            finally:
                fh.close()

        try:
            await asyncio.gather(*[pipeline() for _ in range(depth)])
        finally:
            with contextlib.suppress(Exception):
                await afc.fclose(handle)

        if errors:
            raise errors[0]

        # 每一块都写到了才算完整。取消会让流水线提前退出，
        # 这时文件大小是对的（ftruncate 占好了），内容却有空洞。
        return written_chunks == total_chunks

    async def _add_bytes(self, count: int) -> None:
        now = time.perf_counter()
        async with self._lock:
            self._progress.bytes_done += count
            self._samples.append((now, count))
            # 只保留最近 3 秒，速度显示才稳
            cutoff = now - 3.0
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.pop(0)

    async def _report_loop(self, on_progress: ProgressCallback) -> None:
        """定时把快照推给界面。不在每个 chunk 上回调，否则界面会被刷爆。"""
        while True:
            await asyncio.sleep(0.15)
            async with self._lock:
                now = time.perf_counter()
                if len(self._samples) >= 2:
                    span = now - self._samples[0][0]
                    moved = sum(c for _, c in self._samples)
                    self._progress.speed_mbps = (
                        moved / span / 1024 / 1024 if span > 0.05 else 0.0
                    )
                else:
                    self._progress.speed_mbps = 0.0
                self._progress.elapsed = now - self._started_at
                snapshot = Progress(
                    files_total=self._progress.files_total,
                    files_done=self._progress.files_done,
                    bytes_total=self._progress.bytes_total,
                    bytes_done=self._progress.bytes_done,
                    speed_mbps=self._progress.speed_mbps,
                    current=self._progress.current,
                    elapsed=self._progress.elapsed,
                    failures=list(self._progress.failures),
                    discarded=self._progress.discarded,
                )
            on_progress(snapshot)


async def benchmark(
    lockdown: LockdownServiceProvider,
    target: Target,
    profile: LinkProfile,
    size: int = 192 << 20,
    on_progress: ProgressCallback | None = None,
) -> float:
    """往设备写一个临时文件测实际写入速度，返回 MB/s。

    用内存里生成的数据，绕开本地磁盘，测出来的就是链路 + 协议的纯速度。
    测完会删掉临时文件。
    """
    remote = "/.ifastdrop_benchmark.bin"
    chunk = profile.chunk_size
    depth = max(1, profile.depth)
    payload = os.urandom(chunk)

    afc = await open_afc(lockdown, target)
    moved = 0
    started = time.perf_counter()
    try:
        handle = await afc.fopen(remote, "w")
        with contextlib.suppress(Exception):
            await afc.ftruncate(handle, size)
        try:
            offset = 0
            while offset < size:
                batch = []
                for _ in range(depth):
                    if offset >= size:
                        break
                    n = min(chunk, size - offset)
                    batch.append(
                        afc.pwrite(handle, payload[:n], offset, chunk_size=n)
                    )
                    offset += n
                await asyncio.gather(*batch)
                moved = offset
                if on_progress is not None:
                    elapsed = time.perf_counter() - started
                    on_progress(
                        Progress(
                            files_total=1,
                            bytes_total=size,
                            bytes_done=moved,
                            speed_mbps=moved / elapsed / 1024 / 1024 if elapsed > 0 else 0,
                            current="测速中",
                            elapsed=elapsed,
                        )
                    )
        finally:
            await afc.fclose(handle)
    finally:
        with contextlib.suppress(Exception):
            await afc.rm(remote)
        with contextlib.suppress(Exception):
            await afc.aclose()

    elapsed = time.perf_counter() - started
    return moved / elapsed / 1024 / 1024 if elapsed > 0 else 0.0
