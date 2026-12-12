"""命令行接口。用于批量脚本化推送，或在没有图形界面时排查问题。

    python -m ifastdrop.cli devices
    python -m ifastdrop.cli targets
    python -m ifastdrop.cli ls /Downloads
    python -m ifastdrop.cli bench --profile "USB 3 (10 Gb/s)"
    python -m ifastdrop.cli push D:\片子 E:\a.mp4 --to /Downloads --app com.videolan.vlc-ios
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from . import backend
from .console import enable_utf8_console
from .device_info import PROFILES, PROFILE_AUTO, verdict_from_measurement
from .engine import Progress, TransferEngine, benchmark, build_jobs


def _fmt(value: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024
        idx += 1
    return f"{value:.2f} {units[idx]}"


async def _pick_device(udid: str | None) -> backend.DeviceSummary:
    try:
        devices = await backend.list_devices(usb_only=True)
    except backend.UsbmuxUnavailable as exc:
        raise SystemExit(str(exc)) from exc
    if not devices:
        raise SystemExit(
            "没找到通过 USB 连接的设备。检查：数据线、手机上是否点过「信任此电脑」、"
            "Windows 上是否装了 Apple Devices / iTunes。"
        )
    if udid:
        for device in devices:
            if device.udid == udid:
                return device
        raise SystemExit(f"没有 udid 为 {udid} 的设备")
    return devices[0]


async def _pick_target(lockdown, bundle_id: str | None) -> backend.Target:
    targets = await backend.list_targets(lockdown)
    if bundle_id is None:
        return targets[0]
    for target in targets:
        if target.bundle_id == bundle_id:
            return target
    raise SystemExit(
        f"没有找到 bundle id 为 {bundle_id} 的落点。"
        "用 `targets` 子命令看看有哪些可选。"
    )


async def cmd_devices(_args: argparse.Namespace) -> int:
    try:
        devices = await backend.list_devices(usb_only=True)
    except backend.UsbmuxUnavailable as exc:
        print(exc)
        return 2
    if not devices:
        print("没有通过 USB 连接的设备。")
        return 1
    for device in devices:
        print(f"{device.udid}  {device.name}  iOS {device.ios_version}  {device.product_type}")
        print(f"    {device.verdict.note}")
    return 0


async def cmd_targets(args: argparse.Namespace) -> int:
    device = await _pick_device(args.udid)
    lockdown = await backend.open_lockdown(device.udid)
    try:
        for target in await backend.list_targets(lockdown):
            tag = "媒体" if target.kind is backend.TargetKind.MEDIA else target.bundle_id
            print(f"[{tag}] {target.label}")
    finally:
        await lockdown.close()
    return 0


async def cmd_ls(args: argparse.Namespace) -> int:
    device = await _pick_device(args.udid)
    lockdown = await backend.open_lockdown(device.udid)
    try:
        target = await _pick_target(lockdown, args.app)
        afc = await backend.open_afc(lockdown, target)
        try:
            for entry in await backend.list_dir(afc, args.path):
                kind = "d" if entry.is_dir else "-"
                size = "" if entry.is_dir else _fmt(entry.size)
                print(f"{kind}  {entry.name:<48} {size}")
        finally:
            await afc.aclose()
    finally:
        await lockdown.close()
    return 0


async def cmd_bench(args: argparse.Namespace) -> int:
    device = await _pick_device(args.udid)
    lockdown = await backend.open_lockdown(device.udid)
    try:
        target = await _pick_target(lockdown, args.app)
        profile = PROFILES.get(args.profile, PROFILE_AUTO)
        print(f"档位 {profile.name}：块 {profile.chunk_size >> 20} MiB，在途 {profile.depth}")
        mbps = await benchmark(lockdown, target, profile, size=args.size << 20)
        print(f"\n实测写入 {mbps:.1f} MB/s")
        print(verdict_from_measurement(mbps).note)
    finally:
        await lockdown.close()
    return 0


async def cmd_push(args: argparse.Namespace) -> int:
    device = await _pick_device(args.udid)
    lockdown = await backend.open_lockdown(device.udid)
    try:
        target = await _pick_target(lockdown, args.app)
        profile = PROFILES.get(args.profile, PROFILE_AUTO)
        jobs = build_jobs(args.sources, args.to)
        if not jobs:
            print("没有可传的文件。")
            return 1
        total = sum(j.size for j in jobs)
        print(f"{len(jobs)} 个文件 / {_fmt(total)} → {target.label}:{args.to}")

        def show(progress: Progress) -> None:
            sys.stdout.write(
                f"\r{progress.percent:5.1f}%  {_fmt(progress.bytes_done)}"
                f"  {progress.speed_mbps:6.1f} MB/s"
                f"  {progress.files_done}/{progress.files_total}   "
            )
            sys.stdout.flush()

        engine = TransferEngine(lockdown, target, profile)
        result = await engine.run(jobs, on_progress=show)
        print()
        avg = result.bytes_done / result.elapsed / 1024 / 1024 if result.elapsed else 0
        print(f"完成 {_fmt(result.bytes_done)}，耗时 {result.elapsed:.1f}s，平均 {avg:.1f} MB/s")
        for failure in result.failures[:20]:
            print(f"  失败 {failure.job.remote_path}: {failure.error}")
        return 1 if result.failures else 0
    finally:
        await lockdown.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ifastdrop", description="通过 USB 把文件推到 iPhone"
    )
    parser.add_argument("--udid", help="指定设备 udid（默认第一台 USB 设备）")
    parser.add_argument("--app", help="落点 App 的 bundle id（默认媒体目录）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("devices", help="列出 USB 设备").set_defaults(func=cmd_devices)
    sub.add_parser("targets", help="列出可写入的落点").set_defaults(func=cmd_targets)

    p_ls = sub.add_parser("ls", help="列目录")
    p_ls.add_argument("path", nargs="?", default="/")
    p_ls.set_defaults(func=cmd_ls)

    p_bench = sub.add_parser("bench", help="测实际写入速度")
    p_bench.add_argument("--profile", default=PROFILE_AUTO.name, choices=list(PROFILES))
    p_bench.add_argument("--size", type=int, default=192, help="测试数据量（MiB）")
    p_bench.set_defaults(func=cmd_bench)

    p_push = sub.add_parser("push", help="推送文件或文件夹")
    p_push.add_argument("sources", nargs="+", help="本地文件或文件夹")
    p_push.add_argument("--to", default="/Downloads", help="设备上的目标目录")
    p_push.add_argument("--profile", default=PROFILE_AUTO.name, choices=list(PROFILES))
    p_push.set_defaults(func=cmd_push)

    return parser


def main(argv: list[str] | None = None) -> int:
    # 必须在任何中文输出之前做，否则 cmd.exe 里第一条提示就会抛 UnicodeEncodeError
    enable_utf8_console()
    args = build_parser().parse_args(argv)
    return asyncio.run(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
