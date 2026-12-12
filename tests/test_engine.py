"""用模拟 AFC 验证引擎行为。

没有真机也能验证最关键的那件事：**流水线是否真的把往返延迟藏起来了**。
模拟 AFC 给每个请求固定注入往返延迟，于是墙上时间直接反映了并发度。
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ifastdrop import backend, engine  # noqa: E402
from ifastdrop.backend import Target, TargetKind  # noqa: E402
from ifastdrop.console import enable_utf8_console  # noqa: E402
from ifastdrop.device_info import LinkProfile  # noqa: E402

# 测试会打印中文结果。Windows 控制台默认不是 UTF-8，不切的话
# print 会抛 UnicodeEncodeError，让通过了的测试报成 ERROR。
enable_utf8_console()

#: 每个 AFC 请求的模拟往返。测吞吐时要把它调大，否则量到的是模拟层自己的
#: CPU 开销而不是引擎的并发能力 —— 真机上一次往返远比模拟层的几十微秒昂贵。
RTT = 0.002


class FakeAfc:
    """只实现引擎用到的那几个 AFC 操作，每个操作睡 RTT。"""

    def __init__(
        self,
        store: dict[str, bytearray],
        stats: dict[str, int],
        rtt: float | None = None,
        events: list[tuple[float, float]] | None = None,
    ) -> None:
        self.store = store
        self.stats = stats
        self.rtt = RTT if rtt is None else rtt
        self.events = events if events is not None else []
        self._handles: dict[int, str] = {}
        self._next = 1
        self.dirs: set[str] = {"/"}

    async def _rt(self) -> None:
        self.stats["ops"] = self.stats.get("ops", 0) + 1
        peak = self.stats
        peak["inflight"] = peak.get("inflight", 0) + 1
        peak["peak_inflight"] = max(peak.get("peak_inflight", 0), peak["inflight"])
        try:
            await asyncio.sleep(self.rtt)
        finally:
            peak["inflight"] -= 1

    async def fopen(self, path: str, mode: str = "r") -> int:
        await self._rt()
        handle = self._next
        self._next += 1
        self._handles[handle] = path
        if "w" in mode:
            self.store[path] = bytearray()
        return handle

    async def fclose(self, handle: int) -> None:
        await self._rt()
        self._handles.pop(handle, None)

    async def ftruncate(self, handle: int, size: int) -> None:
        await self._rt()
        buf = self.store[self._handles[handle]]
        if len(buf) < size:
            buf.extend(b"\x00" * (size - len(buf)))

    async def pwrite(self, handle: int, data: bytes, offset: int, chunk_size: int) -> None:
        # 和真实实现一样按 chunk_size 切分，每片一次往返
        for start in range(0, len(data), chunk_size):
            began = time.perf_counter()
            await self._rt()
            self.events.append((began, time.perf_counter()))
            piece = data[start : start + chunk_size]
            buf = self.store[self._handles[handle]]
            end = offset + start + len(piece)
            if len(buf) < end:
                buf.extend(b"\x00" * (end - len(buf)))
            buf[offset + start : end] = piece

    async def fwrite(self, handle: int, data: bytes, chunk_size: int) -> None:
        for start in range(0, len(data), chunk_size):
            await self._rt()
            self.store[self._handles[handle]].extend(data[start : start + chunk_size])

    async def rm(self, path: str) -> None:
        await self._rt()
        self.store.pop(path, None)

    async def isdir(self, path: str) -> bool:
        await self._rt()
        return path in self.dirs

    async def makedirs(self, path: str) -> None:
        await self._rt()
        self.dirs.add(path)

    async def aclose(self) -> None:
        return None


class NoPwriteAfc(FakeAfc):
    """模拟不支持 FILE_WRITE_OFFSET 的设备，用来验证降级路径。"""

    async def pwrite(self, handle: int, data: bytes, offset: int, chunk_size: int) -> None:
        raise RuntimeError("FILE_WRITE_OFFSET unsupported")


def measure_concurrency(events: list[tuple[float, float]]) -> tuple[float, float]:
    """从 (开始, 结束) 时间戳算平均并发度与跨度。

    时间戳必须来自 ``time.perf_counter()``：Windows 上 ``time.monotonic()``
    走 GetTickCount64，粒度 15.6 ms。并发一旦真的生效，整个写入阶段就会落进
    一个时钟滴答里，所有事件的时长都量成 0，并发度恒等于 1 ——
    引擎越快，测出来的数字反而越难看。CI 上就是这么挂的。
    """
    if not events:
        return 0.0, 0.0
    busy = sum(end - start for start, end in events)
    span = max(e for _, e in events) - min(s for s, _ in events)
    return (busy / span if span > 0 else 0.0), span


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store: dict[str, bytearray] = {}
        self.stats: dict[str, int] = {}
        self._orig_open_afc = backend.open_afc
        self._fake_cls = FakeAfc
        self.rtt: float | None = None
        # 探测结果是按落点全局缓存的，测试之间必须清掉，
        # 否则降级测试会拿到上一个测试缓存下来的「支持 pwrite」
        engine._PWRITE_SUPPORT.clear()

        self.events: list[tuple[float, float]] = []

        async def fake_open_afc(lockdown, target):  # noqa: ARG001
            return self._fake_cls(self.store, self.stats, self.rtt, self.events)

        backend.open_afc = fake_open_afc
        engine.open_afc = fake_open_afc

    def tearDown(self) -> None:
        backend.open_afc = self._orig_open_afc
        engine.open_afc = self._orig_open_afc
        self.tmp.cleanup()

    # -- 工具 -------------------------------------------------------------

    def _make_file(self, name: str, size: int) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.urandom(size))
        return path

    def _run(self, paths: list[str], profile: LinkProfile, remote="/Downloads"):
        jobs = engine.build_jobs(paths, remote)
        eng = engine.TransferEngine(
            lockdown=None,
            target=Target(TargetKind.MEDIA, "fake"),
            profile=profile,
            memory_budget=256 << 20,
        )
        started = time.perf_counter()
        result = asyncio.run(eng.run(jobs))
        return result, time.perf_counter() - started, jobs

    # -- 测试 -------------------------------------------------------------

    def test_content_is_written_correctly(self):
        """内容必须逐字节一致 —— 乱序并发写最容易在这里出错。"""
        src = self._make_file("movie.bin", 9 * 1024 * 1024 + 12345)
        profile = LinkProfile("t", 1 << 20, 6, 2, 4)
        result, _, _ = self._run([str(src)], profile)

        self.assertEqual(result.failures, [])
        written = bytes(self.store["/Downloads/movie.bin"])
        self.assertEqual(written, src.read_bytes())

    def test_pipelining_actually_hides_latency(self):
        """单文件内把往返延迟藏起来：depth 调高，并发度和吞吐都要跟着上去。

        往返设成 10 ms（接近真机上一次 AFC 往返的量级），
        这样量到的是引擎的并发能力，而不是模拟层自己的 CPU 开销。
        """
        self.rtt = 0.010
        size = 24 * 1024 * 1024
        src = self._make_file("big.bin", size)
        results = {}

        for depth in (1, 4, 16):
            self.store.clear()
            self.events.clear()
            _, elapsed, _ = self._run(
                [str(src)], LinkProfile(f"d{depth}", 1 << 20, depth, 1, 1)
            )
            concurrency, span = measure_concurrency(self.events)
            results[depth] = (elapsed, concurrency, span)

        print()
        for depth, (elapsed, concurrency, span) in results.items():
            rate = size / span / 1024 / 1024 if span > 0 else float("inf")
            print(
                f"  depth={depth:<3d} 写入阶段 {span*1000:6.0f} ms  "
                f"（含启动 {elapsed*1000:6.0f} ms）  "
                f"平均并发 {concurrency:4.1f}  "
                f"吞吐 {rate:6.1f} MB/s"
            )

        # 跨度小到接近时钟分辨率，说明量到的是噪声而不是引擎行为，
        # 这时候与其报一个假的倍数，不如直接说测不了
        self.assertGreater(
            results[16][2], 1e-4, "写入阶段跨度太小，计时不可信（时钟分辨率问题？）"
        )

        # 比的是写入阶段，不是总耗时：探测 + 建目录 + fopen 这些固定往返
        # 在只传 24 MB 时占了大头，会把倍数压扁，掩盖要测的东西。
        speedup = results[1][2] / results[16][2]
        print(f"  depth 1 → 16 写入阶段提速 {speedup:.1f}×")

        # 断言只卡结构性关系，不卡绝对数值：并发度的绝对值跟机器速度和当时
        # 的负载有关（在 2 核机器上加压时实测从 9 掉到 6.4），
        # 拿绝对阈值当断言等于给 CI 埋一个随机失败。真实数值已经打印出来了。
        self.assertGreater(speedup, 3.0)
        self.assertLess(results[1][1], 1.5, "depth=1 本来就该是串行")
        self.assertGreater(results[16][1], 3.0, "depth=16 必须明显并发")
        self.assertGreater(
            results[16][1], results[4][1] * 1.3, "并发度要随 depth 单调上升"
        )

    def test_many_small_files_use_cross_file_concurrency(self):
        """小文件的成本全在 fopen/fclose 往返，并发度要体现在耗时上。"""
        # 往返调大，让信噪比压过模拟层自身的开销
        self.rtt = 0.010
        for i in range(60):
            self._make_file(f"small/{i:03d}.txt", 4096)
        folder = str(self.root / "small")

        _, slow_elapsed, _ = self._run(
            [folder], LinkProfile("seq", 1 << 20, 1, 1, 1)
        )
        self.store.clear()
        _, fast_elapsed, _ = self._run(
            [folder], LinkProfile("par", 1 << 20, 1, 2, 24)
        )

        speedup = slow_elapsed / fast_elapsed
        print(
            f"  60 个小文件：并发 1 {slow_elapsed*1000:.0f}ms → "
            f"并发 24 {fast_elapsed*1000:.0f}ms，提速 {speedup:.1f}×"
        )
        self.assertGreater(speedup, 4.0)

    def test_falls_back_when_pwrite_unsupported(self):
        """设备不支持按偏移写时，必须降级而不是整批失败。"""
        self._fake_cls = NoPwriteAfc
        src = self._make_file("fallback.bin", 6 * 1024 * 1024)
        profile = LinkProfile("t", 1 << 20, 8, 2, 4)
        result, _, _ = self._run([str(src)], profile)

        self.assertEqual(result.failures, [])
        self.assertEqual(
            bytes(self.store["/Downloads/fallback.bin"]), src.read_bytes()
        )
        print("  降级路径：pwrite 不可用时改走顺序 fwrite，内容仍然正确")

    def test_directory_structure_is_preserved(self):
        """拖文件夹要连目录结构一起过去。"""
        self._make_file("album/a.jpg", 1024)
        self._make_file("album/sub/b.jpg", 2048)
        self._make_file("album/sub/deep/c.jpg", 512)

        result, _, jobs = self._run([str(self.root / "album")], LinkProfile("t", 1 << 20, 4, 1, 4))
        self.assertEqual(result.failures, [])
        self.assertEqual(len(jobs), 3)
        self.assertIn("/Downloads/album/a.jpg", self.store)
        self.assertIn("/Downloads/album/sub/b.jpg", self.store)
        self.assertIn("/Downloads/album/sub/deep/c.jpg", self.store)

    def test_memory_budget_caps_inflight(self):
        """内存预算必须真的限制在途块数，否则调高并发会吃爆内存。"""
        src = self._make_file("huge.bin", 64 * 1024 * 1024)
        jobs = engine.build_jobs([str(src)], "/Downloads")
        chunk = 1 << 20
        budget = 8 * chunk  # 只允许 8 块在途

        eng = engine.TransferEngine(
            lockdown=None,
            target=Target(TargetKind.MEDIA, "fake"),
            profile=LinkProfile("t", chunk, 32, 1, 1),
            memory_budget=budget,
        )
        self.stats.clear()
        asyncio.run(eng.run(jobs))
        peak = self.stats["peak_inflight"]
        print(f"  内存预算 8 块：实测峰值在途 {peak} 个请求")
        # 预算 8 块 + probe/fopen 之类的零星操作，给一点余量
        self.assertLessEqual(peak, 12)

    def test_single_file_failure_does_not_abort_batch(self):
        """一个文件失败不能拖垮整批。"""
        good = self._make_file("good.bin", 1024)
        missing = self.root / "gone.bin"
        missing.write_bytes(b"x" * 1024)
        jobs = engine.build_jobs([str(good), str(missing)], "/Downloads")
        missing.unlink()  # 建好 job 之后删掉，模拟传输中文件消失

        eng = engine.TransferEngine(
            lockdown=None,
            target=Target(TargetKind.MEDIA, "fake"),
            profile=LinkProfile("t", 1 << 20, 4, 1, 4),
        )
        result = asyncio.run(eng.run(jobs))
        self.assertEqual(len(result.failures), 1)
        self.assertIn("/Downloads/good.bin", self.store)
        print("  单文件失败已被隔离，其余文件照常完成")

    def test_cancel_stops_early(self):
        """取消要尽快停下，而不是把剩下的全传完。"""
        src = self._make_file("cancelme.bin", 48 * 1024 * 1024)
        jobs = engine.build_jobs([str(src)], "/Downloads")
        eng = engine.TransferEngine(
            lockdown=None,
            target=Target(TargetKind.MEDIA, "fake"),
            profile=LinkProfile("t", 1 << 20, 4, 1, 2),
        )

        async def drive():
            task = asyncio.create_task(eng.run(jobs))
            # 等到真的开始写入了再取消。原来是固定睡 30ms，
            # 但 Windows 上 asyncio.sleep 的粒度是 15.6ms，这 30ms 可能
            # 整段落在启动阶段（探测 + 建目录），取消时文件还没开始传，
            # 于是没有半截文件可删，测的就不是要测的东西了。
            deadline = time.perf_counter() + 5.0
            while eng.progress.bytes_done == 0 and time.perf_counter() < deadline:
                await asyncio.sleep(0.001)
            eng.cancel()
            return await task

        result = asyncio.run(drive())
        self.assertGreater(result.bytes_done, 0, "应该已经开始写入")
        self.assertLess(result.bytes_done, 48 * 1024 * 1024)
        # 取消留下的是一个大小正确、内容有空洞的文件（ftruncate 预占了大小），
        # 目录里看着和正常文件一模一样，播放器却解析不了 —— 必须删掉
        self.assertNotIn("/Downloads/cancelme.bin", self.store)
        self.assertEqual(result.discarded, 1)
        print(
            f"  取消生效：只写了 {result.bytes_done / 1024 / 1024:.1f} MB 就停了，"
            "半截文件已删除"
        )

    def test_failed_file_leaves_no_half_written_remnant(self):
        """出错的文件也不能把半截内容留在设备上。"""
        src = self._make_file("broken.bin", 16 * 1024 * 1024)
        jobs = engine.build_jobs([str(src)], "/Downloads")

        calls = {"n": 0}
        original = FakeAfc.pwrite

        async def flaky(self_, handle, data, offset, chunk_size):
            calls["n"] += 1
            if calls["n"] > 4:
                raise RuntimeError("设备写入失败")
            await original(self_, handle, data, offset, chunk_size)

        FakeAfc.pwrite = flaky
        try:
            eng = engine.TransferEngine(
                lockdown=None,
                target=Target(TargetKind.MEDIA, "fake"),
                profile=LinkProfile("t", 1 << 20, 4, 1, 1),
            )
            result = asyncio.run(eng.run(jobs))
        finally:
            FakeAfc.pwrite = original

        self.assertEqual(len(result.failures), 1)
        self.assertNotIn("/Downloads/broken.bin", self.store)
        self.assertEqual(result.discarded, 1)
        print("  写入出错：半截文件未留在设备上")



class VisibilityTests(unittest.TestCase):
    """媒体目录传得进去但手机上看不到，是最容易浪费用户时间的「成功」。"""

    APP = Target(TargetKind.APP, "VLC", bundle_id="org.videolan.vlc-ios")
    MEDIA = Target(TargetKind.MEDIA, "媒体目录")

    def test_app_target_is_always_visible(self):
        for path in ("/", "/Documents", "/Documents/影片"):
            self.assertEqual(backend.visibility_warning(self.APP, path, True), "")

    def test_media_non_dcim_is_warned(self):
        for path in ("/Music/Downloads", "/Downloads", "/", "/Books"):
            warning = backend.visibility_warning(self.MEDIA, path, True)
            self.assertTrue(warning.startswith("⚠"), path)

    def test_dcim_gets_a_milder_note(self):
        for path in ("/DCIM", "/DCIM/100APPLE"):
            warning = backend.visibility_warning(self.MEDIA, path, True)
            self.assertFalse(warning.startswith("⚠"), path)
            self.assertIn("照片", warning)

    def test_dcim_prefix_is_not_matched_loosely(self):
        # /DCIMX 不是 DCIM，别把它当成可见目录放过去
        warning = backend.visibility_warning(self.MEDIA, "/DCIMX", True)
        self.assertTrue(warning.startswith("⚠"))

    def test_message_tells_user_to_install_an_app_when_none_exist(self):
        warning = backend.visibility_warning(self.MEDIA, "/Music", False)
        self.assertIn("装一个", warning)
        with_apps = backend.visibility_warning(self.MEDIA, "/Music", True)
        self.assertIn("落点", with_apps)

class TargetRootTests(unittest.TestCase):
    """App 落点必须从 /Documents 起步。

    VendDocuments 模式下 afcd 只开放 Documents 子树，容器根目录 / 是
    PERM_DENIED —— 真机上就是这么炸的：切到 VLC 直接弹
    READ_DIR failed with status: 10 (AFC status PERM_DENIED)。
    """

    def test_media_starts_at_root(self):
        self.assertEqual(Target(TargetKind.MEDIA, "媒体").root_path, "/")

    def test_app_documents_only_starts_at_documents(self):
        t = Target(TargetKind.APP, "VLC", bundle_id="org.videolan.vlc-ios")
        self.assertTrue(t.documents_only)
        self.assertEqual(t.root_path, "/Documents")

    def test_app_whole_container_starts_at_root(self):
        t = Target(
            TargetKind.APP, "VLC", bundle_id="org.videolan.vlc-ios",
            documents_only=False,
        )
        self.assertEqual(t.root_path, "/")

    def test_container_mode_warns_outside_documents(self):
        t = Target(
            TargetKind.APP, "VLC", bundle_id="org.videolan.vlc-ios",
            documents_only=False,
        )
        self.assertEqual(backend.visibility_warning(t, "/Documents", True), "")
        self.assertEqual(backend.visibility_warning(t, "/Documents/片子", True), "")
        for path in ("/", "/Library", "/tmp"):
            self.assertTrue(
                backend.visibility_warning(t, path, True).startswith("⚠"), path
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
