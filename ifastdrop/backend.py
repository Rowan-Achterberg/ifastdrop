"""设备发现、目标目录枚举、AFC 连接池。

iOS 上"把文件传到任意文件夹"这件事有硬性限制，必须先说清楚，
否则写出来的东西只会让人困惑：

1. **媒体目录**（com.apple.afc 服务，根是 /var/mobile/Media）
   可读写 DCIM / Downloads / Books / Recordings 等。
   放进 DCIM 的照片视频，"照片"App 在部分 iOS 版本会识别，但不保证。

2. **应用文档目录**（com.apple.mobile.house_arrest 服务）
   只有在 Info.plist 里声明了 UIFileSharingEnabled 的 App 才能被打开。
   写进去的文件会出现在「文件」App → 我的 iPhone → <App 名> 里面。
   这才是"传任意文件到 iPhone"的正路。

**不存在**第三种方式：没越狱的 iPhone 无法通过 USB 写入
「我的 iPhone」根目录、或任意系统路径。任何声称能做到的工具都在用上面两条之一。
所以如果手机上还没有支持文件共享的 App，先装一个
（VLC、Documents by Readdle、文件管理器之类）。
"""

from __future__ import annotations

import asyncio
import contextlib
import posixpath
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from pymobiledevice3 import usbmux
from pymobiledevice3.exceptions import ConnectionFailedToUsbmuxdError
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.lockdown_service_provider import LockdownServiceProvider
from pymobiledevice3.services.afc import AfcService
from pymobiledevice3.services.house_arrest import HouseArrestService
from pymobiledevice3.services.installation_proxy import InstallationProxyService

from .device_info import (
    ARM64_DRIVER_WARNING,
    UsbVerdict,
    host_is_arm64,
    verdict_from_product_type,
)

#: 媒体目录里值得直接列出来的常用子目录
MEDIA_SHORTCUTS = ["/DCIM", "/Downloads", "/Books", "/Recordings", "/PublicStaging"]

#: VendDocuments 模式下唯一可访问的子树
DOCUMENTS_ROOT = "/Documents"

#: Windows 上最常见的失败：没装 Apple Devices，usbmux 服务根本不存在。
#: pymobiledevice3 只会抛一个英文异常，对用户毫无指导意义，所以翻译一下。
USBMUXD_MISSING_HINT = (
    "连不上 usbmux 服务，所以看不到任何 iPhone。\n\n"
    "Windows 上 iPhone 的 USB 驱动和 usbmux 服务由 Apple 提供，第三方工具绕不开：\n"
    "1. 到 Microsoft Store 搜「Apple Devices」装上（或装 iTunes）；\n"
    "2. 装完后确认服务「Apple Mobile Device Service」正在运行；\n"
    "3. 用数据线连上 iPhone，在手机上点「信任此电脑」。"
)


class UsbmuxUnavailable(RuntimeError):
    """usbmux 服务不可用。带上可操作的中文说明。"""

    def __init__(self) -> None:
        message = USBMUXD_MISSING_HINT
        # ARM64 上多半不是没装，而是驱动装不上。不提这一句的话，
        # 用户会反复重装 Apple Devices 而毫无进展。
        if host_is_arm64():
            message = f"{message}\n\n{ARM64_DRIVER_WARNING}"
        super().__init__(message)


class TargetKind(Enum):
    MEDIA = "media"
    APP = "app"


@dataclass
class Target:
    """一个可写入的落点。"""

    kind: TargetKind
    label: str
    bundle_id: str | None = None
    #: house_arrest 下只暴露 Documents 子树，路径从 / 开始就是 Documents 根
    documents_only: bool = True

    @property
    def key(self) -> str:
        return f"{self.kind.value}:{self.bundle_id or ''}"

    @property
    def root_path(self) -> str:
        """这个落点应该从哪个目录开始浏览。

        house_arrest 用 VendDocuments 时，afcd 只开放容器里的 Documents 子树，
        容器根目录 ``/`` 会直接返回 PERM_DENIED —— 所以 App 落点必须从
        ``/Documents`` 起步，不能跟媒体目录一样从 ``/`` 开始。
        （pymobiledevice3 自己的 AfcShell 也是这么处理的。）
        """
        if self.kind is TargetKind.APP and self.documents_only:
            return DOCUMENTS_ROOT
        return "/"

    @property
    def hint(self) -> str:
        if self.kind is TargetKind.MEDIA:
            return "媒体目录。DCIM 放照片视频，其余目录「文件」App 看不到。"
        return "出现在「文件」App → 我的 iPhone → " + self.label.split("（")[0].strip()


@dataclass
class DeviceSummary:
    udid: str
    name: str
    product_type: str | None
    ios_version: str | None
    connection_type: str
    verdict: UsbVerdict = field(repr=False, default=None)  # type: ignore[assignment]

    @property
    def display(self) -> str:
        bits = [self.name or "iPhone"]
        if self.ios_version:
            bits.append(f"iOS {self.ios_version}")
        if self.connection_type != "USB":
            bits.append(f"[{self.connection_type}]")
        return " · ".join(bits)


async def list_devices(usb_only: bool = True) -> list[DeviceSummary]:
    """列出已连接设备。

    :param usb_only: 只要 USB 连接的设备（本程序的目标就是走 USB 跑满速度，
        Wi-Fi 连接的设备会被过滤掉，免得误选之后速度奇慢还不知道为什么）。
    """
    out: list[DeviceSummary] = []
    try:
        mux_devices = await usbmux.list_devices()
    except ConnectionFailedToUsbmuxdError as exc:
        raise UsbmuxUnavailable() from exc

    for mux_device in mux_devices:
        if usb_only and not mux_device.is_usb:
            continue
        try:
            lockdown = await create_using_usbmux(
                serial=mux_device.serial,
                connection_type="USB" if usb_only else None,
            )
        except Exception:
            # 未配对 / 未信任此电脑的设备会落到这里，跳过而不是让整个列表失败
            continue
        try:
            info = lockdown.short_info
            out.append(
                DeviceSummary(
                    udid=info.get("UniqueDeviceID") or mux_device.serial,
                    name=info.get("DeviceName") or "iPhone",
                    product_type=info.get("ProductType"),
                    ios_version=info.get("ProductVersion"),
                    connection_type=mux_device.connection_type,
                    verdict=verdict_from_product_type(info.get("ProductType")),
                )
            )
        finally:
            await lockdown.close()
    return out


async def open_lockdown(udid: str) -> LockdownServiceProvider:
    """给指定 udid 开一条 lockdown 连接（强制走 USB）。"""
    return await create_using_usbmux(serial=udid, connection_type="USB")


async def list_targets(lockdown: LockdownServiceProvider) -> list[Target]:
    """枚举可写入的落点：媒体目录 + 所有开启了文件共享的 App。"""
    targets = [Target(TargetKind.MEDIA, "媒体目录（DCIM / Downloads …）")]

    try:
        async with InstallationProxyService(lockdown) as proxy:
            apps: dict[str, dict[str, Any]] = await proxy.get_apps(application_type="User")
    except Exception:
        return targets

    sharing: list[Target] = []
    for bundle_id, meta in apps.items():
        if not meta.get("UIFileSharingEnabled"):
            continue
        name = meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or bundle_id
        sharing.append(
            Target(TargetKind.APP, f"{name}（{bundle_id}）", bundle_id=bundle_id)
        )

    sharing.sort(key=lambda t: t.label.lower())
    return targets + sharing


async def _ensure_demux_reader(service: AfcService) -> None:
    """确保后台 demux reader 在跑。

    整个引擎的并发全靠它：它按 packet_num 把响应路由回对应的等待者，
    没有它就只能一问一答。pymobiledevice3 是在 ``__aenter__`` 里起这个任务的，
    而我们需要让连接活过 ``async with`` 的作用域（界面要一直拿着它浏览目录），
    所以这里手动保证一次。
    """
    await service.connect()
    task = service._afc_reader_task  # noqa: SLF001
    if task is None or task.done():
        service._afc_reader_task = asyncio.create_task(  # noqa: SLF001
            service._afc_reader_loop(),  # noqa: SLF001
            name="afc-reader",
        )


async def open_afc(lockdown: LockdownServiceProvider, target: Target) -> AfcService:
    """按落点类型开一条 AFC 会话。调用方负责 aclose()。"""
    if target.kind is TargetKind.MEDIA:
        service: AfcService = AfcService(lockdown)
    else:
        assert target.bundle_id
        service = await HouseArrestService.create(
            lockdown, target.bundle_id, documents_only=target.documents_only
        )
    await _ensure_demux_reader(service)
    return service


def visibility_warning(target: Target, path: str, has_app_targets: bool) -> str:
    """这个落点+路径传进去之后，iPhone 上到底看不看得到。

    媒体目录能写，但除了 DCIM 之外，写进去的东西在手机上**任何 App 都打不开** ——
    传输会显示成功，文件确实在设备上，用户却永远找不到它。
    这是本工具最容易浪费人时间的失败方式，所以要在拖之前就说。

    返回空字符串表示没问题。
    """
    normalized = "/" + path.strip("/")

    if target.kind is TargetKind.APP:
        if target.documents_only:
            return ""
        # 退到了 VendContainer：整个容器都能写，但「文件」App 只显示 Documents，
        # 放到 Library/ 或 tmp/ 里一样是找不到的
        if normalized == DOCUMENTS_ROOT or normalized.startswith(DOCUMENTS_ROOT + "/"):
            return ""
        return (
            "⚠ 「文件」App 只显示这个 App 的 Documents 目录，"
            "放在容器的其他位置看不到。请进入 Documents 再传。"
        )
    if normalized == "/DCIM" or normalized.startswith("/DCIM/"):
        return "只有照片和视频可能被「照片」App 识别（取决于 iOS 版本），其他类型的文件放这里看不到。"

    if has_app_targets:
        return "⚠ 放这里 iPhone 上看不到。媒体目录除 DCIM 外，任何 App 都访问不到。请在上方「落点」里改选一个 App。"

    return (
        "⚠ 放这里 iPhone 上看不到，媒体目录除 DCIM 外任何 App 都访问不到。"
        "手机上先装一个支持文件共享的 App（如 VLC、Documents），它就会出现在「落点」里。"
    )


@dataclass
class Entry:
    name: str
    is_dir: bool
    size: int = 0

    @property
    def sort_key(self) -> tuple[int, str]:
        return (0 if self.is_dir else 1, self.name.lower())


async def list_dir(afc: AfcService, path: str) -> list[Entry]:
    """列目录。单个条目 stat 失败不影响整体（设备上有些路径会拒绝 stat）。"""
    names = await afc.listdir(path)
    entries: list[Entry] = []
    for name in names:
        if name in (".", ".."):
            continue
        full = posixpath.join(path, name)
        try:
            info = await afc.stat(full)
            is_dir = info.get("st_ifmt") == "S_IFDIR"
            size = int(info.get("st_size") or 0)
        except Exception:
            is_dir, size = False, 0
        entries.append(Entry(name, is_dir, size))
    entries.sort(key=lambda e: e.sort_key)
    return entries


async def open_and_list(
    lockdown: LockdownServiceProvider, target: Target
) -> tuple[AfcService, Target, str, list[Entry]]:
    """打开落点并列出它的起始目录。

    App 落点有两种开法，这里按顺序退让：

    1. VendDocuments + ``/Documents`` —— 正常情况。只开放 Documents 子树，
       也正是「文件」App 里能看到的那部分。
    2. VendContainer + ``/`` —— 万一某个 App 的 Documents 不可访问，
       退一步整个容器打开，至少让人能看、能传。

    返回实际生效的 target（可能已经从 1 退到 2），以及起始路径和内容。
    """
    attempts: list[Target] = [target]
    if target.kind is TargetKind.APP and target.documents_only:
        fallback = Target(
            target.kind, target.label, target.bundle_id, documents_only=False
        )
        attempts.append(fallback)

    last_error: BaseException | None = None
    for candidate in attempts:
        afc = await open_afc(lockdown, candidate)
        try:
            path = candidate.root_path
            return afc, candidate, path, await list_dir(afc, path)
        except Exception as exc:
            last_error = exc
            with contextlib.suppress(Exception):
                await afc.aclose()

    assert last_error is not None
    raise last_error


async def ensure_dir(afc: AfcService, path: str) -> None:
    """确保设备上存在该目录。已存在不算错误。"""
    if path in ("", "/", "."):
        return
    try:
        if await afc.isdir(path):
            return
    except Exception:
        pass
    try:
        await afc.makedirs(path)
    except Exception:
        # makedirs 在某些 iOS 版本上对已存在的中间目录会报错，逐级补一遍
        parts = [p for p in path.strip("/").split("/") if p]
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}"
            try:
                await afc.makedirs(cur)
            except Exception:
                continue
