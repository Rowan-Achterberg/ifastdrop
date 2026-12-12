"""iFastDrop 主界面：拖进来就传。"""

from __future__ import annotations

import os
import posixpath
import sys
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import backend
from . import __version__
from .aiobridge import AsyncRunner
from .console import enable_utf8_console
from .device_info import (
    PROFILES,
    LinkProfile,
    UsbVerdict,
    process_arch,
    verdict_from_measurement,
)
from .engine import (
    DEFAULT_MEMORY_BUDGET,
    Progress,
    TransferEngine,
    benchmark,
    build_jobs,
)

ROLE_IS_DIR = int(Qt.ItemDataRole.UserRole) + 1
ROLE_NAME = int(Qt.ItemDataRole.UserRole) + 2


def resource_path(name: str) -> Path:
    """定位随程序分发的资源文件。

    PyInstaller 的 onefile 会把内容解包到临时目录，并把路径放在 ``sys._MEIPASS``；
    直接用 ``__file__`` 在 exe 里会指错地方。两种情形都要照顾到。
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        bundled = Path(base) / "ifastdrop" / name
        if bundled.exists():
            return bundled
    return Path(__file__).with_name(name)


def app_icon() -> QIcon:
    path = resource_path("app.ico")
    return QIcon(str(path)) if path.exists() else QIcon()


def human_bytes(value: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024
        idx += 1
    return f"{value:.0f} {units[idx]}" if idx == 0 else f"{value:.2f} {units[idx]}"


def human_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分 {seconds % 60} 秒"
    return f"{seconds // 3600} 小时 {(seconds % 3600) // 60} 分"


class Signals(QObject):
    """后台线程 → 界面线程的唯一通道。"""

    devices = Signal(object)
    targets = Signal(object)
    listing = Signal(object, str)
    progress = Signal(object)
    finished = Signal(object)
    bench_done = Signal(float)
    error = Signal(str)
    browse_failed = Signal(str)
    status = Signal(str)


class DropZone(QFrame):
    """大块投放区。拖文件或文件夹进来直接开传。"""

    dropped = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setMinimumHeight(150)
        self._active = False
        self._enabled_for_drop = False
        self._warning = ""

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.icon = QLabel("⬇")
        font = QFont()
        font.setPointSize(34)
        self.icon.setFont(font)
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.title = QLabel("把文件或文件夹拖到这里")
        title_font = QFont()
        title_font.setPointSize(13)
        title_font.setBold(True)
        self.title.setFont(title_font)
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.subtitle = QLabel("先在左边选好 iPhone 上的目标文件夹")
        self.subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle.setWordWrap(True)

        self.warning_label = QLabel("")
        self.warning_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.warning_label.setWordWrap(True)
        self.warning_label.setVisible(False)

        layout.addWidget(self.icon)
        layout.addWidget(self.title)
        layout.addWidget(self.subtitle)
        layout.addWidget(self.warning_label)
        self._restyle()

    def set_ready(self, ready: bool, destination: str = "", warning: str = "") -> None:
        self._enabled_for_drop = ready
        self._warning = warning
        if ready:
            self.subtitle.setText(f"将落到：{destination}")
        else:
            self.subtitle.setText("先连接 iPhone 并选好目标文件夹")
        self.warning_label.setText(warning)
        self.warning_label.setVisible(bool(warning))
        self._restyle()

    def _restyle(self) -> None:
        if self._active:
            border, bg, fg = "#2f80ed", "rgba(47,128,237,0.10)", "#2f80ed"
        elif self._warning:
            # 传得进去、但手机上任何 App 都看不到 —— 这是本工具最容易浪费
            # 用户时间的一种「成功」。必须在拖之前就看见，
            # 写在旁边的小字里没有用（真实反馈：用户传完才发现找不到）。
            border, bg, fg = "#d9822b", "rgba(217,130,43,0.09)", "#8a5a1b"
        elif self._enabled_for_drop:
            border, bg, fg = "#b9c2cf", "rgba(0,0,0,0.015)", "#4a5565"
        else:
            border, bg, fg = "#d8dde5", "transparent", "#9aa4b2"
        self.setStyleSheet(
            f"""
            DropZone {{
                border: 2px dashed {border};
                border-radius: 12px;
                background: {bg};
            }}
            QLabel {{ color: {fg}; background: transparent; }}
            """
        )
        self.warning_label.setStyleSheet(
            "color:#8a5a1b; background:transparent; font-weight:600;"
        )

    # -- 拖放 -------------------------------------------------------------

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._enabled_for_drop and event.mimeData().hasUrls():
            event.acceptProposedAction()
            self._active = True
            self._restyle()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802, ARG002
        self._active = False
        self._restyle()

    def dropEvent(self, event) -> None:  # noqa: N802
        self._active = False
        self._restyle()
        paths = [
            url.toLocalFile()
            for url in event.mimeData().urls()
            if url.isLocalFile() and url.toLocalFile()
        ]
        if paths:
            event.acceptProposedAction()
            self.dropped.emit(paths)
        else:
            event.ignore()


class RemoteList(QListWidget):
    """iPhone 上的目录列表。也能直接把文件拖到某个文件夹行上。"""

    dropped_on = Signal(object, object)  # (paths, folder_name_or_None)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragDropMode(QListWidget.DragDropMode.DropOnly)
        self.setAlternatingRowColors(True)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        paths = [
            url.toLocalFile()
            for url in event.mimeData().urls()
            if url.isLocalFile() and url.toLocalFile()
        ]
        if not paths:
            event.ignore()
            return
        item = self.itemAt(event.position().toPoint())
        folder = None
        if item is not None and item.data(ROLE_IS_DIR):
            folder = item.data(ROLE_NAME)
        event.acceptProposedAction()
        self.dropped_on.emit(paths, folder)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        # 标题里带上架构：分了 amd64 / arm64 两个安装包，
        # 出问题时第一件要确认的事就是装的是哪个
        self.setWindowTitle(f"iFastDrop {__version__} ({process_arch()}) — 拖拽传文件到 iPhone")
        self.setWindowIcon(app_icon())
        self.resize(1080, 680)

        self.runner = AsyncRunner()
        self.runner.start()
        self.signals = Signals()

        self.devices: list[backend.DeviceSummary] = []
        self.targets: list[backend.Target] = []
        self.lockdown = None
        self.browse_afc = None
        self.cwd = "/"
        self.browse_root = "/"
        self.engine: TransferEngine | None = None
        self.busy = False

        self._build_ui()
        self._wire()
        QTimer.singleShot(200, self.refresh_devices)

    # -- 界面搭建 ---------------------------------------------------------

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # 顶部：设备 + 链路
        top = QHBoxLayout()
        top.addWidget(QLabel("设备"))
        self.device_combo = QComboBox()
        self.device_combo.setMinimumWidth(300)
        top.addWidget(self.device_combo)
        self.refresh_btn = QPushButton("刷新")
        top.addWidget(self.refresh_btn)
        top.addSpacing(16)
        self.link_label = QLabel("链路：未连接")
        self.link_label.setStyleSheet("color:#4a5565;")
        top.addWidget(self.link_label, 1)
        root.addLayout(top)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(splitter, 1)

        # 左侧：落点 + 目录浏览 + 性能
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)

        left_layout.addWidget(QLabel("落点"))
        self.target_combo = QComboBox()
        left_layout.addWidget(self.target_combo)
        self.target_hint = QLabel("")
        self.target_hint.setWordWrap(True)
        self.target_hint.setStyleSheet("color:#6b7684; font-size:11px;")
        left_layout.addWidget(self.target_hint)

        self.path_label = QLabel("/")
        self.path_label.setStyleSheet(
            "font-family:Consolas,monospace; padding:4px 6px;"
            "background:rgba(0,0,0,0.04); border-radius:4px;"
        )
        self.path_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        left_layout.addWidget(self.path_label)

        self.remote_list = RemoteList()
        left_layout.addWidget(self.remote_list, 1)

        nav = QHBoxLayout()
        self.up_btn = QPushButton("上一级")
        self.mkdir_btn = QPushButton("新建文件夹")
        self.reload_btn = QPushButton("重新载入")
        for btn in (self.up_btn, self.mkdir_btn, self.reload_btn):
            nav.addWidget(btn)
        left_layout.addLayout(nav)

        perf = QFrame()
        perf.setFrameShape(QFrame.Shape.StyledPanel)
        perf_layout = QGridLayout(perf)
        perf_layout.setContentsMargins(8, 8, 8, 8)
        perf_layout.addWidget(QLabel("性能档"), 0, 0)
        self.profile_combo = QComboBox()
        self.profile_combo.addItems(list(PROFILES.keys()))
        perf_layout.addWidget(self.profile_combo, 0, 1, 1, 3)

        perf_layout.addWidget(QLabel("块大小"), 1, 0)
        self.chunk_spin = QSpinBox()
        self.chunk_spin.setRange(64, 16384)
        self.chunk_spin.setSingleStep(64)
        self.chunk_spin.setSuffix(" KiB")
        perf_layout.addWidget(self.chunk_spin, 1, 1)

        perf_layout.addWidget(QLabel("在途"), 1, 2)
        self.depth_spin = QSpinBox()
        self.depth_spin.setRange(1, 64)
        perf_layout.addWidget(self.depth_spin, 1, 3)

        perf_layout.addWidget(QLabel("连接数"), 2, 0)
        self.conn_spin = QSpinBox()
        self.conn_spin.setRange(1, 16)
        perf_layout.addWidget(self.conn_spin, 2, 1)

        perf_layout.addWidget(QLabel("小文件并发"), 2, 2)
        self.small_spin = QSpinBox()
        self.small_spin.setRange(1, 128)
        perf_layout.addWidget(self.small_spin, 2, 3)

        self.effective_label = QLabel("")
        self.effective_label.setWordWrap(True)
        self.effective_label.setStyleSheet("color:#6b7684; font-size:11px;")
        perf_layout.addWidget(self.effective_label, 3, 0, 1, 4)

        self.bench_btn = QPushButton("测一下实际速度")
        perf_layout.addWidget(self.bench_btn, 4, 0, 1, 4)
        left_layout.addWidget(perf)

        splitter.addWidget(left)

        # 右侧：投放区 + 进度 + 队列
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)

        self.drop_zone = DropZone()
        right_layout.addWidget(self.drop_zone)

        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(10)
        right_layout.addWidget(self.progress_bar)

        self.stat_label = QLabel("空闲")
        stat_font = QFont()
        stat_font.setPointSize(11)
        self.stat_label.setFont(stat_font)
        right_layout.addWidget(self.stat_label)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["文件", "大小", "状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        right_layout.addWidget(self.table, 1)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self.cancel_btn = QPushButton("取消传输")
        self.cancel_btn.setEnabled(False)
        actions.addWidget(self.cancel_btn)
        right_layout.addLayout(actions)

        splitter.addWidget(right)
        splitter.setSizes([400, 680])

        self.statusBar().showMessage("就绪")

    def _wire(self) -> None:
        self.refresh_btn.clicked.connect(self.refresh_devices)
        self.device_combo.currentIndexChanged.connect(self.on_device_changed)
        self.target_combo.currentIndexChanged.connect(self.on_target_changed)
        self.remote_list.itemDoubleClicked.connect(self.on_item_activated)
        self.remote_list.dropped_on.connect(self.on_dropped_on_list)
        self.up_btn.clicked.connect(self.go_up)
        self.mkdir_btn.clicked.connect(self.make_dir)
        self.reload_btn.clicked.connect(self.reload_listing)
        self.drop_zone.dropped.connect(lambda paths: self.start_transfer(paths, None))
        self.cancel_btn.clicked.connect(self.cancel_transfer)
        self.bench_btn.clicked.connect(self.run_benchmark)
        self.profile_combo.currentTextChanged.connect(self.apply_profile_preset)
        for spin in (self.chunk_spin, self.depth_spin, self.conn_spin, self.small_spin):
            spin.valueChanged.connect(self.update_effective_label)

        self.signals.devices.connect(self.on_devices)
        self.signals.targets.connect(self.on_targets)
        self.signals.listing.connect(self.on_listing)
        self.signals.progress.connect(self.on_progress)
        self.signals.finished.connect(self.on_finished)
        self.signals.bench_done.connect(self.on_bench_done)
        self.signals.error.connect(self.on_error)
        self.signals.browse_failed.connect(self.on_browse_failed)
        self.signals.status.connect(self.statusBar().showMessage)

        self.apply_profile_preset(self.profile_combo.currentText())

    # -- 性能参数 ---------------------------------------------------------

    def apply_profile_preset(self, name: str) -> None:
        profile = PROFILES.get(name)
        if profile is None:
            return
        self.chunk_spin.setValue(profile.chunk_size // 1024)
        self.depth_spin.setValue(profile.depth)
        self.conn_spin.setValue(profile.connections)
        self.small_spin.setValue(profile.small_file_parallel)
        self.update_effective_label()

    def update_effective_label(self) -> None:
        """并发不是想开多少就有多少：内存预算会把在途块数压下来，照实说。"""
        chunk = self.chunk_spin.value() * 1024
        wanted = self.depth_spin.value() * self.conn_spin.value()
        allowed = max(2, DEFAULT_MEMORY_BUDGET // chunk)
        actual = min(wanted, allowed)
        text = (
            f"在途上限 {actual} 块 × {self.chunk_spin.value() / 1024:.1f} MiB "
            f"≈ {actual * chunk / 1024 / 1024:.0f} MiB 内存"
        )
        if actual < wanted:
            text += f"（想要 {wanted} 块，被 {DEFAULT_MEMORY_BUDGET >> 20} MiB 内存预算限到 {allowed}）"
        self.effective_label.setText(text)

    def current_profile(self) -> LinkProfile:
        return LinkProfile(
            name="自定义",
            chunk_size=self.chunk_spin.value() * 1024,
            depth=self.depth_spin.value(),
            connections=self.conn_spin.value(),
            small_file_parallel=self.small_spin.value(),
        )

    # -- 设备 -------------------------------------------------------------

    def refresh_devices(self) -> None:
        self.signals.status.emit("正在查找通过 USB 连接的设备…")
        self.runner.submit_with_callbacks(
            backend.list_devices(usb_only=True),
            on_done=lambda result: self.signals.devices.emit(result),
            on_error=lambda exc: self.signals.error.emit(
                str(exc)
                if isinstance(exc, backend.UsbmuxUnavailable)
                else f"查找设备失败：\n{exc}"
            ),
        )

    def on_devices(self, devices: list[backend.DeviceSummary]) -> None:
        self.devices = devices
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        for device in devices:
            self.device_combo.addItem(device.display)
        self.device_combo.blockSignals(False)

        if not devices:
            self.link_label.setText("链路：未检测到 USB 设备")
            self.drop_zone.set_ready(False)
            self.signals.status.emit(
                "没找到设备。请用数据线连上 iPhone，在手机上点「信任此电脑」。"
            )
            self.remote_list.clear()
            self.target_combo.clear()
            return

        self.device_combo.setCurrentIndex(0)
        self.on_device_changed(0)

    def on_device_changed(self, index: int) -> None:
        if index < 0 or index >= len(self.devices):
            return
        device = self.devices[index]
        self._show_verdict(device.verdict)
        self.signals.status.emit(f"正在连接 {device.name}…")

        async def connect():
            if self.browse_afc is not None:
                try:
                    await self.browse_afc.aclose()
                except Exception:
                    pass
                self.browse_afc = None
            if self.lockdown is not None:
                try:
                    await self.lockdown.close()
                except Exception:
                    pass
            self.lockdown = await backend.open_lockdown(device.udid)
            return await backend.list_targets(self.lockdown)

        self.runner.submit_with_callbacks(
            connect(),
            on_done=lambda result: self.signals.targets.emit(result),
            on_error=lambda exc: self.signals.error.emit(f"连接设备失败：\n{exc}"),
        )

    def _show_verdict(self, verdict: UsbVerdict | None) -> None:
        if verdict is None:
            self.link_label.setText("链路：未知")
            return
        if verdict.generation == 3:
            text, color = "USB 3 · 最高 10 Gb/s", "#1f9d55"
        elif verdict.generation == 2:
            text, color = "USB 2 · 上限约 48 MB/s", "#c05621"
        else:
            text, color = "链路未知", "#4a5565"
        self.link_label.setText(f"链路：{text}（{verdict.source}）")
        self.link_label.setStyleSheet(f"color:{color};")
        self.link_label.setToolTip(verdict.note)
        self.signals.status.emit(verdict.note)

    # -- 落点与目录 -------------------------------------------------------

    def on_targets(self, targets: list[backend.Target]) -> None:
        self.targets = targets
        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        for target in targets:
            self.target_combo.addItem(target.label)
        self.target_combo.blockSignals(False)

        app_count = sum(1 for t in targets if t.kind is backend.TargetKind.APP)
        if app_count == 0:
            self.signals.status.emit(
                "手机上没有开启了「文件共享」的 App，只能写媒体目录。"
                "想传任意文件到「文件」App，先装一个支持文件共享的 App"
                "（如 VLC、Documents）。"
            )
        self.target_combo.setCurrentIndex(0)
        self.on_target_changed(0)

    def current_target(self) -> backend.Target | None:
        idx = self.target_combo.currentIndex()
        if idx < 0 or idx >= len(self.targets):
            return None
        return self.targets[idx]

    def on_target_changed(self, index: int) -> None:
        target = self.current_target()
        if target is None or self.lockdown is None:
            return
        self.target_hint.setText(target.hint)

        async def reopen():
            if self.browse_afc is not None:
                try:
                    await self.browse_afc.aclose()
                except Exception:
                    pass
                self.browse_afc = None
            afc, effective, path, entries = await backend.open_and_list(
                self.lockdown, target
            )
            self.browse_afc = afc
            # 落点可能已经从 VendDocuments 退到 VendContainer，记下实际生效的那个，
            # 后续传输必须用同一种开法，否则路径对不上
            self.targets[index] = effective
            self.browse_root = path
            return entries, path

        def done(result):
            entries, path = result
            self.signals.listing.emit(entries, path)

        self.runner.submit_with_callbacks(
            reopen(),
            on_done=done,
            on_error=lambda exc: self.signals.browse_failed.emit(f"打开落点失败：\n{exc}"),
        )

    def reload_listing(self) -> None:
        if self.browse_afc is None:
            return
        path = self.cwd
        self.runner.submit_with_callbacks(
            backend.list_dir(self.browse_afc, path),
            on_done=lambda entries: self.signals.listing.emit(entries, path),
            on_error=lambda exc: self.signals.error.emit(f"读取目录失败：\n{exc}"),
        )

    def on_listing(self, entries: list[backend.Entry], path: str) -> None:
        self.cwd = path
        self.path_label.setText(path)
        self.remote_list.clear()
        for entry in entries:
            label = f"📁  {entry.name}" if entry.is_dir else f"📄  {entry.name}"
            if not entry.is_dir:
                label += f"    {human_bytes(entry.size)}"
            item = QListWidgetItem(label)
            item.setData(ROLE_IS_DIR, entry.is_dir)
            item.setData(ROLE_NAME, entry.name)
            self.remote_list.addItem(item)
        self.up_btn.setEnabled(
            path.rstrip("/") != self.browse_root.rstrip("/") and path not in ("/", "")
        )

        target = self.current_target()
        warning = ""
        if target is not None:
            has_apps = any(t.kind is backend.TargetKind.APP for t in self.targets)
            warning = backend.visibility_warning(target, path, has_apps)
        self.drop_zone.set_ready(True, path, warning)

        self.signals.status.emit(
            f"{path} — {len(entries)} 项" + (f"　{warning}" if warning else "")
        )

    def on_item_activated(self, item: QListWidgetItem) -> None:
        if not item.data(ROLE_IS_DIR):
            return
        self.navigate(posixpath.join(self.cwd, item.data(ROLE_NAME)))

    def navigate(self, path: str) -> None:
        if self.browse_afc is None:
            return
        self.runner.submit_with_callbacks(
            backend.list_dir(self.browse_afc, path),
            on_done=lambda entries: self.signals.listing.emit(entries, path),
            on_error=lambda exc: self.signals.error.emit(f"进入目录失败：\n{exc}"),
        )

    def go_up(self) -> None:
        # 不能退到 browse_root 之上：VendDocuments 模式下容器根目录是
        # PERM_DENIED 的，退上去只会弹一个没意义的错误
        if self.cwd.rstrip("/") == self.browse_root.rstrip("/") or self.cwd in ("/", ""):
            return
        parent = posixpath.dirname(self.cwd.rstrip("/")) or "/"
        if len(parent) < len(self.browse_root.rstrip("/")):
            parent = self.browse_root
        self.navigate(parent)

    def make_dir(self) -> None:
        if self.browse_afc is None:
            return
        name, ok = QInputDialog.getText(self, "新建文件夹", "文件夹名称")
        if not ok or not name.strip():
            return
        path = posixpath.join(self.cwd, name.strip())

        async def create():
            await backend.ensure_dir(self.browse_afc, path)
            return await backend.list_dir(self.browse_afc, self.cwd)

        self.runner.submit_with_callbacks(
            create(),
            on_done=lambda entries: self.signals.listing.emit(entries, self.cwd),
            on_error=lambda exc: self.signals.error.emit(f"新建文件夹失败：\n{exc}"),
        )

    # -- 传输 -------------------------------------------------------------

    def on_dropped_on_list(self, paths: list[str], folder: str | None) -> None:
        self.start_transfer(paths, folder)

    def start_transfer(self, paths: list[str], subfolder: str | None) -> None:
        if self.busy:
            QMessageBox.information(self, "正在传输", "当前还有任务在传，等它完成或先取消。")
            return
        target = self.current_target()
        if target is None or self.lockdown is None:
            QMessageBox.warning(self, "还没选好", "请先选择设备和落点。")
            return

        remote_dir = posixpath.join(self.cwd, subfolder) if subfolder else self.cwd

        # 往手机上看不到的地方传，传完才发现白传 —— 拦一道
        has_apps = any(t.kind is backend.TargetKind.APP for t in self.targets)
        warning = backend.visibility_warning(target, remote_dir, has_apps)
        if warning.startswith("⚠"):
            answer = QMessageBox.warning(
                self,
                "这个位置 iPhone 上看不到",
                f"{warning}\n\n目标：{remote_dir}\n\n仍然要传吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        profile = self.current_profile()
        jobs = build_jobs(paths, remote_dir)
        if not jobs:
            QMessageBox.information(self, "没有可传的文件", "拖进来的内容里没有文件。")
            return

        self.table.setRowCount(0)
        for job in jobs[:500]:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(job.remote_path))
            self.table.setItem(row, 1, QTableWidgetItem(human_bytes(job.size)))
            self.table.setItem(row, 2, QTableWidgetItem("等待"))
        if len(jobs) > 500:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(f"…另外 {len(jobs) - 500} 个文件"))

        self.busy = True
        self.cancel_btn.setEnabled(True)
        self.progress_bar.setRange(0, 1000)
        self.engine = TransferEngine(self.lockdown, target, profile)

        total = sum(j.size for j in jobs)
        self.signals.status.emit(
            f"开始传输 {len(jobs)} 个文件 / {human_bytes(total)} → {remote_dir}"
        )

        engine = self.engine

        async def run():
            return await engine.run(
                jobs, on_progress=lambda p: self.signals.progress.emit(p)
            )

        self.runner.submit_with_callbacks(
            run(),
            on_done=lambda result: self.signals.finished.emit(result),
            on_error=lambda exc: self.signals.error.emit(f"传输失败：\n{exc}"),
        )

    def cancel_transfer(self) -> None:
        if self.engine is not None:
            self.engine.cancel()
            self.signals.status.emit("已请求取消，正在收尾…")
        self.cancel_btn.setEnabled(False)

    def on_progress(self, progress: Progress) -> None:
        self.progress_bar.setValue(int(progress.percent * 10))
        self.stat_label.setText(
            f"{human_bytes(progress.bytes_done)} / {human_bytes(progress.bytes_total)}"
            f"   ·   {progress.speed_mbps:.1f} MB/s"
            f"   ·   {progress.files_done}/{progress.files_total} 个文件"
            f"   ·   剩余 {human_duration(progress.eta_seconds)}"
        )

    def on_finished(self, progress: Progress) -> None:
        self.busy = False
        self.engine = None
        self.cancel_btn.setEnabled(False)
        self.progress_bar.setValue(1000 if not progress.failures else self.progress_bar.value())

        avg = (
            progress.bytes_done / progress.elapsed / 1024 / 1024
            if progress.elapsed > 0
            else 0.0
        )
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 2)
            if item is not None and item.text() == "等待":
                item.setText("完成")

        summary = (
            f"完成：{progress.files_done}/{progress.files_total} 个文件，"
            f"{human_bytes(progress.bytes_done)}，耗时 {human_duration(progress.elapsed)}，"
            f"平均 {avg:.1f} MB/s"
        )
        if progress.discarded:
            # 半截文件已经删掉了，但必须说出来 —— 否则用户只会发现
            # 手机上比预期少了几个文件，却不知道少在哪
            summary += f"（{progress.discarded} 个未传完的文件已删除）"
        self.stat_label.setText(summary)
        self.signals.status.emit(summary)
        self.reload_listing()

        if progress.failures:
            detail = "\n".join(
                f"· {f.job.remote_path} — {f.error}" for f in progress.failures[:15]
            )
            if len(progress.failures) > 15:
                detail += f"\n…还有 {len(progress.failures) - 15} 个"
            QMessageBox.warning(
                self, f"{len(progress.failures)} 个文件失败", detail
            )

    # -- 测速 -------------------------------------------------------------

    def run_benchmark(self) -> None:
        target = self.current_target()
        if target is None or self.lockdown is None or self.busy:
            return
        self.bench_btn.setEnabled(False)
        self.signals.status.emit("正在往设备写入 192 MB 测试数据…")

        self.runner.submit_with_callbacks(
            benchmark(
                self.lockdown,
                target,
                self.current_profile(),
                on_progress=lambda p: self.signals.progress.emit(p),
            ),
            on_done=lambda mbps: self.signals.bench_done.emit(mbps),
            on_error=lambda exc: self.signals.error.emit(f"测速失败：\n{exc}"),
        )

    def on_bench_done(self, mbps: float) -> None:
        self.bench_btn.setEnabled(True)
        verdict = verdict_from_measurement(mbps)
        self._show_verdict(verdict)
        self.progress_bar.setValue(0)
        self.stat_label.setText(f"实测写入速度 {mbps:.1f} MB/s")
        QMessageBox.information(self, "测速结果", f"{mbps:.1f} MB/s\n\n{verdict.note}")
        self.reload_listing()

    # -- 收尾 -------------------------------------------------------------

    def on_browse_failed(self, message: str) -> None:
        """打不开落点时，必须把上一个落点的内容清掉。

        否则界面上还列着上一次浏览的东西，用户会以为那就是当前落点的内容 ——
        真实踩过一次：切到 VLC 失败后，屏幕上仍然是媒体目录的文件。
        """
        self.remote_list.clear()
        self.path_label.setText("—")
        self.drop_zone.set_ready(False)
        self.up_btn.setEnabled(False)
        self.on_error(message)

    def on_error(self, message: str) -> None:
        self.busy = False
        self.cancel_btn.setEnabled(False)
        self.bench_btn.setEnabled(True)
        self.signals.status.emit(message.splitlines()[0] if message else "出错了")
        QMessageBox.critical(self, "出错了", message)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self.engine is not None:
            self.engine.cancel()

        async def shutdown():
            if self.browse_afc is not None:
                try:
                    await self.browse_afc.aclose()
                except Exception:
                    pass
            if self.lockdown is not None:
                try:
                    await self.lockdown.close()
                except Exception:
                    pass

        try:
            self.runner.submit(shutdown()).result(timeout=3)
        except Exception:
            pass
        self.runner.stop()
        super().closeEvent(event)


def main(argv: list[str] | None = None) -> int:
    enable_utf8_console()
    args = list(sys.argv if argv is None else argv)

    # --selfcheck：构造一遍主窗口就退出，不进事件循环。
    # 用来在 CI 上直接运行打包好的 exe —— 打包产物能不能起来，
    # 只有真的运行它才知道。入口脚本的相对导入问题就是这么漏出去的：
    # 源码跑得好好的，exe 一启动就 ImportError。
    selfcheck = "--selfcheck" in args
    if selfcheck:
        args.remove("--selfcheck")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    app = QApplication(args)
    app.setApplicationName("iFastDrop")
    app.setWindowIcon(app_icon())
    window = MainWindow()

    if selfcheck:
        report = "\n".join(
            [
                f"selfcheck ok: {window.windowTitle()}",
                f"  图标 {'已加载' if not window.windowIcon().isNull() else '缺失'}",
                f"  {window.effective_label.text()}",
            ]
        )
        print(report)
        # --windowed 打出来的 exe 没有控制台，sys.stdout 是 None，print 会被静默丢掉。
        # 所以结果同时写一份到文件，CI 才看得到自检到底检了什么。
        out = os.environ.get("IFASTDROP_SELFCHECK_OUT")
        if out:
            try:
                Path(out).write_text(report + "\n", encoding="utf-8")
            except OSError:
                pass
        return 0

    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
