"""USB 链路能力判断与速度预期。

这里的核心事实（务必先理解，否则会对速度有不切实际的期待）：

* 只有 **Pro 机型** 的 USB-C 口是 USB 3（10 Gb/s）。
  iPhone 15/16/17 的非 Pro 机型（含 17 Air、16e）全部只有 USB 2（480 Mb/s）。
* USB 2 的 480 Mb/s = 理论 60 MB/s，实际协议开销后约 **40~50 MB/s** 封顶。
  这就是"iPhone 传文件都很慢"的根本原因 —— 多数人用的是非 Pro 机型，
  再加上随机附带的那根线本身只支持 USB 2。
* 即使是 Pro 机型，**原装盒内的那根 C-C 线也只有 USB 2**。
  要跑满必须换一根标明 10 Gb/s 的 USB 3.2 Gen2 线（或雷雳线）。

所以本程序能做的是：把协议层的浪费榨干，让实际速度贴近链路上限。
链路上限本身是硬件决定的，软件无法突破。
"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass

#: USB 2 链路在 AFC 协议上的实测可达上限（MB/s），用于判定实测结果是否已接近饱和
USB2_PRACTICAL_CEILING_MBPS = 48.0

#: 超过这个实测速度，基本可以确定走的是 USB 3 链路
USB3_DETECTION_THRESHOLD_MBPS = 60.0


def host_is_arm64() -> bool:
    """这台电脑的 CPU 是不是 ARM64。

    注意区分两件事：本进程的架构，和机器的架构。x64 程序在 ARM64 Windows 上
    会被模拟执行，这时 ``platform.machine()`` 返回 AMD64 —— 问的是机器，
    所以还要看环境变量。几个来源取并集，判断用途足够了。
    """
    if platform.machine().upper() in ("ARM64", "AARCH64"):
        return True
    for key in ("PROCESSOR_ARCHITEW6432", "PROCESSOR_ARCHITECTURE"):
        if "ARM" in os.environ.get(key, "").upper():
            return True
    return "ARM" in os.environ.get("PROCESSOR_IDENTIFIER", "").upper()


def process_arch() -> str:
    """本进程的架构，用来在界面上标明装的是哪个包。"""
    machine = platform.machine().upper()
    if machine in ("ARM64", "AARCH64"):
        return "arm64"
    if machine in ("AMD64", "X86_64"):
        return "amd64"
    return machine.lower() or "unknown"


#: ARM64 Windows 上的已知障碍。这一段必须说清楚，否则用户会以为是本程序的问题。
ARM64_DRIVER_WARNING = (
    "检测到这是一台 ARM64 架构的 Windows 电脑。\n\n"
    "本程序只是连接 Apple 的 usbmux 服务（127.0.0.1:27015），"
    "所以程序自身是 amd64 还是 arm64 并不影响能否读到 iPhone。\n"
    "真正的障碍在 Apple 的 USB 内核驱动：它只有 x64 版本，"
    "而 Windows 的驱动不能被模拟执行 —— 用户态程序可以，驱动不行。\n\n"
    "已有不少 ARM64 Windows 上 iPhone 无法被识别的报告。如果「Apple 设备」"
    "应用本身也看不到你的 iPhone，那就是驱动层的问题，换本程序的任何版本都没用。"
)


@dataclass(frozen=True)
class LinkProfile:
    """一组传输并发参数。"""

    name: str
    chunk_size: int
    depth: int          # 单文件内同时在途的写请求数
    connections: int    # 并行的 AFC 连接数
    small_file_parallel: int  # 小文件同时在途个数

    @property
    def window_bytes(self) -> int:
        return self.chunk_size * self.depth * self.connections


#: USB 2 机型：链路很窄，窗口不必大，重点是消除往返等待
PROFILE_USB2 = LinkProfile(
    name="USB 2 (480 Mb/s)",
    chunk_size=1 << 20,       # 1 MiB
    depth=8,
    connections=3,
    small_file_parallel=16,
)

#: USB 3 机型：链路很宽，需要更大的在途窗口才能喂饱
PROFILE_USB3 = LinkProfile(
    name="USB 3 (10 Gb/s)",
    chunk_size=4 << 20,       # 4 MiB
    depth=12,
    connections=6,
    small_file_parallel=24,
)

#: 不确定时的折中档
PROFILE_AUTO = LinkProfile(
    name="自动",
    chunk_size=2 << 20,       # 2 MiB
    depth=10,
    connections=4,
    small_file_parallel=20,
)

PROFILES = {p.name: p for p in (PROFILE_AUTO, PROFILE_USB2, PROFILE_USB3)}


# ---------------------------------------------------------------------------
# 机型 → USB 代次
# ---------------------------------------------------------------------------
# 只列出能确认的型号标识。拿不准的一律返回 None（未知），由实测速度说话 ——
# 猜错一个型号比承认不知道更糟。
_USB3_PRODUCT_TYPES = {
    "iPhone16,1": "iPhone 15 Pro",
    "iPhone16,2": "iPhone 15 Pro Max",
    "iPhone17,1": "iPhone 16 Pro",
    "iPhone17,2": "iPhone 16 Pro Max",
}

_USB2_PRODUCT_TYPES = {
    "iPhone15,4": "iPhone 15",
    "iPhone15,5": "iPhone 15 Plus",
    "iPhone17,3": "iPhone 16",
    "iPhone17,4": "iPhone 16 Plus",
    "iPhone17,5": "iPhone 16e",
}


@dataclass
class UsbVerdict:
    """对某台设备 USB 链路的判断。"""

    generation: int | None        # 2 / 3 / None=未知
    model_name: str | None        # 已知则给市售名
    source: str                   # "型号表" / "实测" / "未知"
    note: str

    @property
    def suggested_profile(self) -> LinkProfile:
        if self.generation == 3:
            return PROFILE_USB3
        if self.generation == 2:
            return PROFILE_USB2
        return PROFILE_AUTO


def verdict_from_product_type(product_type: str | None) -> UsbVerdict:
    """根据 ProductType 猜 USB 代次。未知就老实说未知。"""
    if not product_type:
        return UsbVerdict(None, None, "未知", "读不到机型标识，按自动档传输。")

    if product_type in _USB3_PRODUCT_TYPES:
        name = _USB3_PRODUCT_TYPES[product_type]
        return UsbVerdict(
            3, name, "型号表",
            f"{name} 支持 USB 3（10 Gb/s）。注意：原装盒内线只有 USB 2，"
            "必须换一根标明 10 Gb/s 的线才跑得起来。",
        )

    if product_type in _USB2_PRODUCT_TYPES:
        name = _USB2_PRODUCT_TYPES[product_type]
        return UsbVerdict(
            2, name, "型号表",
            f"{name} 的 USB-C 口只有 USB 2（480 Mb/s），"
            f"硬件上限约 {USB2_PRACTICAL_CEILING_MBPS:.0f} MB/s，换线换驱动都没用。",
        )

    if product_type.startswith("iPhone1") or product_type.startswith("iPhone "):
        return UsbVerdict(
            None, None, "未知",
            f"机型 {product_type} 不在已知表里。Pro 机型才有 USB 3，"
            "其余都是 USB 2 —— 跑一次测速就知道了。",
        )

    return UsbVerdict(None, None, "未知", f"机型 {product_type} 未收录，按自动档传输。")


def verdict_from_measurement(mbps: float) -> UsbVerdict:
    """用实测速度反推链路。这个比型号表可靠。"""
    if mbps >= USB3_DETECTION_THRESHOLD_MBPS:
        return UsbVerdict(
            3, None, "实测",
            f"实测 {mbps:.1f} MB/s，已超过 USB 2 的物理上限，确认走的是 USB 3 链路。",
        )
    if mbps >= USB2_PRACTICAL_CEILING_MBPS * 0.8:
        return UsbVerdict(
            2, None, "实测",
            f"实测 {mbps:.1f} MB/s，已接近 USB 2 的物理上限"
            f"（约 {USB2_PRACTICAL_CEILING_MBPS:.0f} MB/s），"
            "软件层面没有更多空间了。",
        )
    return UsbVerdict(
        None, None, "实测",
        f"实测 {mbps:.1f} MB/s，低于 USB 2 上限，说明瓶颈不在链路。"
        "常见原因：机械硬盘读取慢、接了 USB hub、线材接触不良、"
        "或并发参数偏低（试试调大「块大小」和「在途请求」）。",
    )
