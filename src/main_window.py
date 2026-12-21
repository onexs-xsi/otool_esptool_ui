import json
import os
import re
import subprocess
import sys
from http.client import HTTPException
from pathlib import Path
from threading import Thread

from PyQt6.QtCore import (
    QEasingCurve,
    QEvent,
    QProcess,
    QProcessEnvironment,
    QPropertyAnimation,
    QPoint,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    pyqtProperty,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QPainter,
    QPainterPath,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QSplitter,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)
from serial.tools import list_ports

from .app_update import PreparedUpdate, Release, UpdateError, acknowledge_updated_startup, check_for_release
from .constants import (
    APP_AUTHOR,
    APP_GITHUB_URL,
    APP_TITLE,
    APP_VERSION,
    _INTERNAL_WORKER_EVENT_PREFIX,
    DEFAULT_FIRMWARE_DIR,
    EFUSE_CHIP_PRESETS,
    FLASH_BAUD_DEFAULT,
    FLASH_BAUD_OPTIONS,
    LOCAL_ESPTOOL_DIR,
    TOOL_DIR,
    _FROZEN,
    _build_tool_command,
    _build_tool_worker_command,
    _inject_local_esptool_pythonpath,
    _local_esptool_available,
    _resolve_build_timestamp_text,
    _tool_backend_available,
    resolve_chip_arg,
)
from .dialog_memory import get_existing_directory, get_open_file_name
from .device_card import DeviceCard
from .chip_probe import ChipInfoProbe, chip_information
from .auto_flash import (
    AUTO_DETECT_TIMEOUT_ENV, AUTO_DETECT_TIMEOUT_SECONDS, AUTO_RETRY_DELAY_MS,
    AUTO_REMOVAL_POLL_INTERVAL_MS, AutoFlashCycle,
)
from .device_policy import DeviceIdentity, DevicePolicyStore, canonical_port
from .efuse_batch_dialog import BurnEfuseBatchWidget
from .jump_list import setup_jump_list
from .efuse_dialog import EFuseDialog
from .esptool_commands import build_erase_flash_args, is_erase_flash_command, resolve_existing_path, validate_flash_entries
from .idf_build import BuildFlashConfig, load_idf_build
from .export_dialog import ExportFlashDialog
from .flow_layout import FlowLayout
from .firmware_history import (
    FirmwareHistoryStore, FirmwareSource, HISTORY_LABEL_MAX_CHARS,
    HISTORY_LABEL_MAX_WIDTH, shorten_source_path,
)
from .flash_timing import FlashRunTimer, normalize_mac
from .flash_history import FlashHistoryStore, HistoryPreferences
from .flash_history_widget import FlashHistoryPanel
from .helpers import BackgroundResult, _build_avatar_icon, _build_github_icon, _fetch_remote_avatar_bytes
from .merge_split_widget import MergeSplitWidget
from .models import DeviceInfo
from .port_ownership import PortLease, PortOwnershipRegistry
from .reference_components import (
    build_reference_notice_html,
    build_reference_notice_text,
)
from .styles import BASE_STYLESHEET
from .terminal_widget import TerminalWidget
from .update_dialog import NewReleaseButton, ReleaseUpdateDialog
from .verify_widget import VerifyWidget


JUMP_LIST_TASKS: tuple[tuple[str, str], ...] = (
    ("烧录", "--tab 0"),
    ("合成", "--tab 3"),
    ("终端 - 标准终端", "--tab 4 --terminal-mode terminal"),
    ("终端 - Unix 终端", "--tab 4 --terminal-mode unix"),
)


def terminal_mode_from_argv(argv: list[str]) -> str | None:
    """Return a validated terminal type requested by a Jump List launch."""

    try:
        value = argv[argv.index("--terminal-mode") + 1]
    except (ValueError, IndexError):
        return None
    return value if value in {"terminal", "unix", "plain"} else None


def is_bluetooth_serial_port(port_info) -> bool:
    """Return whether a Windows serial entry is a Bluetooth virtual COM port."""

    description = str(getattr(port_info, "description", "") or "")
    metadata = " ".join(
        str(getattr(port_info, field, "") or "")
        for field in ("hwid", "location", "interface", "product")
    )
    if re.search(r"\bBTH(?:ENUM|MODEM)\b", metadata, re.IGNORECASE):
        return True
    return bool(
        re.search(r"蓝牙.*标准串行|标准串行.*蓝牙", description, re.IGNORECASE)
        or re.search(
            r"standard\s+serial.*bluetooth|bluetooth.*standard\s+serial",
            description,
            re.IGNORECASE,
        )
        or re.search(r"bluetooth[-\s]+(?:incoming|outgoing)[-\s]+port", description, re.IGNORECASE)
    )


def is_default_hidden_serial_port(port_info) -> bool:
    """Return whether the flash workbench should hide a port by default."""

    description = str(getattr(port_info, "description", "") or "")
    return bool(
        re.search(r"通信端口|Communications Port", description, re.IGNORECASE)
        or is_bluetooth_serial_port(port_info)
    )


class ReferenceNoticeDialog(QDialog):
    """Scrollable component/version notice with copyable offline details."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"引用说明 - {APP_TITLE}")
        self.setModal(True)
        self.setMinimumSize(600, 320)
        available = self.screen().availableGeometry().size() - QSize(24, 48)
        self.resize(QSize(1120, 720).boundedTo(available))

        build_time = _resolve_build_timestamp_text()
        self._plain_text = build_reference_notice_text(
            APP_TITLE,
            APP_VERSION,
            APP_AUTHOR,
            APP_GITHUB_URL,
            build_time,
        )

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(14, 14, 14, 12)
        root_layout.setSpacing(10)

        browser = QTextBrowser(self)
        browser.setObjectName("referenceNoticeBrowser")
        browser.setOpenExternalLinks(True)
        browser.setHtml(
            build_reference_notice_html(
                APP_TITLE,
                APP_VERSION,
                APP_AUTHOR,
                APP_GITHUB_URL,
                build_time,
            )
        )
        browser.setStyleSheet(
            "QTextBrowser#referenceNoticeBrowser {"
            "  background: #ffffff; border: 1px solid #d8e0eb;"
            "  border-radius: 8px; padding: 6px;"
            "}"
        )
        root_layout.addWidget(browser, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        copy_button = buttons.addButton(
            "复制全部", QDialogButtonBox.ButtonRole.ActionRole
        )
        copy_button.clicked.connect(self._copy_all)
        buttons.rejected.connect(self.reject)
        root_layout.addWidget(buttons)

    def _copy_all(self) -> None:
        QApplication.clipboard().setText(self._plain_text)


class TabSwitcher(QWidget):
    """左下角页面切换滑块控件：可点击切换，也可鼠标拖动。"""

    currentChanged = pyqtSignal(int)

    _PILL_COLOR   = QColor("#2560e0")
    _TXT_ACTIVE   = QColor("#ffffff")
    _TXT_INACTIVE = QColor("#6b7a94")
    _HOVER_TINT   = QColor(37, 96, 224, 18)   # 微弱蓝色悬停高亮

    def __init__(self, tabs: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._tabs     = tabs
        self._n        = len(tabs)
        self._current  = 0
        self._hover    = -1
        self._slide    = 0.0          # float index：0 .. n-1
        self._drag_on  = False
        self._is_drag  = False
        self._drag_x0  = 0.0
        self._drag_s0  = 0.0

        self._anim = QPropertyAnimation(self, b"slidePos", self)
        self._anim.setDuration(220)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(self._n * 90)
        self.setFixedHeight(36)

    # ── property ──────────────────────────────────────────────────
    @pyqtProperty(float)
    def slidePos(self) -> float:          # type: ignore[override]
        return self._slide

    @slidePos.setter
    def slidePos(self, val: float) -> None:
        self._slide = float(val)
        self.update()

    # ── geometry helpers ──────────────────────────────────────────
    def _tw(self) -> float:
        return self.width() / self._n

    def _idx_at(self, x: float) -> int:
        return max(0, min(self._n - 1, int(x / self._tw())))

    # ── public API ────────────────────────────────────────────────
    def current(self) -> int:
        return self._current

    def set_current(self, idx: int, animated: bool = True) -> None:
        idx = max(0, min(self._n - 1, idx))
        prev = self._current
        self._current = idx
        if animated:
            self._anim.stop()
            self._anim.setStartValue(self._slide)
            self._anim.setEndValue(float(idx))
            self._anim.start()
        else:
            self._slide = float(idx)
            self.update()
        if idx != prev:
            self.currentChanged.emit(idx)

    # ── mouse ─────────────────────────────────────────────────────
    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_on = True
            self._is_drag = False
            self._drag_x0 = e.position().x()
            self._drag_s0 = self._slide
            self._anim.stop()

    def mouseMoveEvent(self, e) -> None:
        x = e.position().x()
        if self._drag_on:
            dx = x - self._drag_x0
            if abs(dx) > 5:
                self._is_drag = True
            if self._is_drag:
                raw = self._drag_s0 + dx / self._tw()
                self._slide = max(0.0, min(float(self._n - 1), raw))
                self.update()
        else:
            new_h = self._idx_at(x)
            if new_h != self._hover:
                self._hover = new_h
                self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self._drag_on:
            self._drag_on = False
            if self._is_drag:
                nearest = max(0, min(self._n - 1, round(self._slide)))
                if nearest != self._current:
                    self._current = nearest
                    self.currentChanged.emit(nearest)
                self.set_current(self._current)   # snap+animate
            else:
                clicked = self._idx_at(e.position().x())
                if clicked != self._current:
                    self.set_current(clicked)

    def leaveEvent(self, e) -> None:
        self._hover = -1
        self.update()

    # ── paint ─────────────────────────────────────────────────────
    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = self.width()
        h = self.height()
        tw = w / self._n
        pad = 3
        ph = h - 2 * pad
        pr = ph / 2

        # hover tint
        if not self._drag_on and self._hover >= 0:
            hx = self._hover * tw
            path = QPainterPath()
            path.addRoundedRect(hx + 2, pad, tw - 4, ph, pr, pr)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._HOVER_TINT)
            p.drawPath(path)

        # sliding pill
        pill_x = self._slide * tw + pad
        pill_w = tw - 2 * pad
        path2 = QPainterPath()
        path2.addRoundedRect(pill_x, pad, pill_w, ph, pr - 1, pr - 1)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._PILL_COLOR)
        p.drawPath(path2)

        # labels — color interpolated by proximity to slider
        ar, ag, ab = 255, 255, 255
        ir, ig, ib = 107, 122, 148
        font = QFont()
        font.setPointSize(10)
        for i, name in enumerate(self._tabs):
            t = max(0.0, 1.0 - abs(i - self._slide))
            r = int(ar * t + ir * (1 - t))
            g = int(ag * t + ig * (1 - t))
            bv = int(ab * t + ib * (1 - t))
            font.setBold(t > 0.5)
            p.setFont(font)
            p.setPen(QColor(r, g, bv))
            p.drawText(QRectF(i * tw, 0, tw, h), Qt.AlignmentFlag.AlignCenter, name)

        p.end()


class FlashEntryRow(QWidget):
    """单条烧录条目：地址 + 固件路径 + 浏览 + 移除。"""

    remove_requested = pyqtSignal()
    build_import_requested = pyqtSignal(str)
    firmware_used = pyqtSignal(str)

    def __init__(
        self, addr: str = "0x0", path: str = "", parent: "QWidget | None" = None,
        history: FirmwareHistoryStore | None = None,
    ) -> None:
        super().__init__(parent)
        self._history = history if history is not None else FirmwareHistoryStore()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 1, 0, 1)
        lay.setSpacing(6)

        addr_lbl = QLabel("地址")
        addr_lbl.setObjectName("configLabel")
        self.addr_edit = QLineEdit(addr)
        self.addr_edit.setPlaceholderText("0x0")
        self.addr_edit.setFixedWidth(90)

        path_lbl = QLabel("固件")
        path_lbl.setObjectName("configLabel")
        self.path_edit = QLineEdit(path)
        self.path_edit.setPlaceholderText("选择 .bin 固件文件或 ESP-IDF build 目录")
        self._accepted_path = path
        self.path_edit.editingFinished.connect(self._finish_path_edit)

        self.browse_btn = QPushButton("选择")
        self.browse_btn.setFixedWidth(70)
        self.browse_menu = QMenu(self.browse_btn)
        self.browse_menu.setToolTipsVisible(True)
        self.browse_menu.installEventFilter(self)
        self.browse_menu.aboutToShow.connect(self._populate_browse_menu)
        self.browse_menu.hovered.connect(self._highlight_history_source)
        self.browse_btn.setMenu(self.browse_menu)
        self._populate_browse_menu()

        self.remove_btn = QPushButton("✕")
        self.remove_btn.setObjectName("entryRemoveButton")
        self.remove_btn.setFixedSize(26, 26)
        self.remove_btn.clicked.connect(self.remove_requested)

        lay.addWidget(addr_lbl)
        lay.addWidget(self.addr_edit)
        lay.addSpacing(4)
        lay.addWidget(path_lbl)
        lay.addWidget(self.path_edit, 1)
        lay.addWidget(self.browse_btn)
        lay.addWidget(self.remove_btn)

    def _browse(self) -> None:
        file_path, _ = get_open_file_name(
            self,
            "选择固件",
            "Binary Files (*.bin);;All Files (*.*)",
        )
        if file_path:
            self.set_firmware_path(file_path, auto_address=True)
            self.firmware_used.emit(file_path)

    def _populate_browse_menu(self) -> None:
        menu = self.browse_menu
        menu.clear()
        menu.addAction("选择 bin 文件", self._browse)
        menu.addAction("导入 build 目录", self._browse_build)
        menu.addSeparator()
        if not self._history.entries:
            action = menu.addAction("暂无使用记录")
            action.setEnabled(False)
            if self._history.load_error:
                action.setToolTip(f"历史记录读取失败：{self._history.load_error}")
            return
        metrics = menu.fontMetrics()
        for source in self._history.entries:
            prefix = "build · " if source.kind == "build" else "bin · "
            limit = HISTORY_LABEL_MAX_CHARS
            text = prefix + shorten_source_path(source, limit)
            while limit > 12 and metrics.horizontalAdvance(text) > HISTORY_LABEL_MAX_WIDTH:
                limit -= 1
                text = prefix + shorten_source_path(source, limit)
            action = QWidgetAction(menu)
            action.setText(text.replace("&", "&&"))
            action.setData({"kind": source.kind, "path": source.path})
            available = source.available
            action.setToolTip(source.path if available else f"{source.path}\n路径已不存在，请重新选择。")
            entry = QWidget()
            layout = QHBoxLayout(entry)
            layout.setContentsMargins(3, 0, 4, 0)
            layout.setSpacing(2)
            remove = QToolButton()
            remove.setObjectName("forgetFirmwareButton")
            remove.setText("×")
            remove.setAutoRaise(True)
            remove.setCursor(Qt.CursorShape.PointingHandCursor)
            remove.setFixedSize(24, 24)
            remove.setAccessibleName(f"移除最近使用记录 {source.path}")
            remove.setToolTip(f"移除这条使用记录（Delete）\n{source.path}")
            remove.clicked.connect(lambda checked=False, item=source: self._forget_source(item))
            open_source = QPushButton(action.text())
            open_source.setObjectName("recentFirmwareButton")
            open_source.setFlat(True)
            open_source.setEnabled(available)
            open_source.setAccessibleName(source.path)
            open_source.setToolTip(action.toolTip())
            open_source.clicked.connect(action.trigger)
            if available:
                open_source.setCursor(Qt.CursorShape.PointingHandCursor)
                action.triggered.connect(lambda checked=False, item=source: self._use_history_source(item))
            layout.addWidget(remove)
            layout.addWidget(open_source, 1)
            action.setDefaultWidget(entry)
            menu.addAction(action)

    def _highlight_history_source(self, active) -> None:
        for action in self.browse_menu.actions():
            if isinstance(action, QWidgetAction):
                button = action.defaultWidget().findChild(QPushButton)
                button.setDown(action == active)

    def eventFilter(self, watched, event):
        if watched is self.browse_menu and event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Delete:
            action = self.browse_menu.activeAction()
            if isinstance(action, QWidgetAction):
                self._forget_source(FirmwareSource(**action.data()))
                return True
        return super().eventFilter(watched, event)

    def _forget_source(self, source: FirmwareSource) -> None:
        try:
            self._history.forget(source)
        except OSError as exc:
            QMessageBox.warning(self, "移除使用记录失败", f"{source.path}\n{exc}")
            return
        self._populate_browse_menu()

    def _use_history_source(self, source: FirmwareSource) -> None:
        self.browse_menu.close()
        if source.kind == "build":
            self.build_import_requested.emit(source.path)
        else:
            self.set_firmware_path(source.path, auto_address=True)
            self.firmware_used.emit(source.path)

    def set_firmware_path(self, path: str, auto_address: bool = False) -> None:
        self._accepted_path = path
        self.path_edit.setText(path)
        if auto_address:
            self._auto_set_addr(path)

    def restore_path(self) -> None:
        self.path_edit.setText(self._accepted_path)

    def _browse_build(self) -> None:
        directory = get_existing_directory(self, "导入 ESP-IDF build 目录（替换整个烧录清单）")
        if directory:
            self.build_import_requested.emit(directory)

    def _finish_path_edit(self) -> None:
        text = self.path_edit.text().strip()
        try:
            path = resolve_existing_path(text)
            is_build = bool(text) and (path.is_dir() or (not path.is_file() and path.suffix.lower() != ".bin"))
        except OSError:
            is_build = bool(text)
        if is_build:
            self.build_import_requested.emit(text)
        else:
            self._accepted_path = self.path_edit.text()
            if text and path.is_file():
                self.firmware_used.emit(str(path))

    def _auto_set_addr(self, path: str) -> None:
        """从文件名中提取地址标记（如 _0x10000），无则置 0x0。"""
        stem = Path(path).stem
        match = re.search(r'_(0[xX][0-9a-fA-F]+)$', stem)
        self.addr_edit.setText(match.group(1).lower() if match else "0x0")


class OtoolEsptoolUI(QMainWindow):

    def __init__(self, policy_store: DevicePolicyStore | None = None) -> None:
        super().__init__()
        self._available_release: Release | None = None
        self._prepared_update: PreparedUpdate | None = None
        self._update_close_error = ""
        self._startup_reveal_timer = QTimer(self)
        self._startup_reveal_timer.setSingleShot(True)
        self._startup_reveal_timer.timeout.connect(self._finish_startup)
        self.device_cards: dict[str, DeviceCard] = {}
        self.device_infos: dict[str, DeviceInfo] = {}
        self.new_device_ids: set[str] = set()
        self.acknowledged_device_ids: set[str] = set()
        self._device_policy = policy_store if policy_store is not None else DevicePolicyStore.persistent()
        self._firmware_history = FirmwareHistoryStore(
            self._device_policy.path.with_name("firmware_history.json") if self._device_policy.path is not None else None
        )
        state_dir = self._device_policy.path.parent if self._device_policy.path is not None else None
        self._flash_history = FlashHistoryStore(state_dir / "flash_history.json" if state_dir else None)
        self._flash_history_save_error = ""
        self._history_preferences = HistoryPreferences(state_dir / "ui_preferences.json" if state_dir else None)
        self._active_flash_runs: dict[str, FlashRunTimer] = {}
        self._history_timer = QTimer(self)
        self._history_timer.setInterval(1000)
        self._history_timer.timeout.connect(self._refresh_flash_history)
        self._port_registry = PortOwnershipRegistry(self._device_policy)
        self._port_auto_flash: set[str] = set()
        self._port_auto_generations: dict[str, int] = {}
        self._device_port_leases: dict[str, PortLease] = {}
        self._pending_retries: dict[str, QTimer] = {}
        self._pending_auto_flash: dict[str, QTimer] = {}
        self._auto_flash_cycles: dict[str, AutoFlashCycle] = {}
        self._auto_flash_removal_timers: dict[str, QTimer] = {}
        self._chip_probes: dict[str, ChipInfoProbe] = {}
        self._auto_flash_generation = 0
        self._build_flash_config: BuildFlashConfig | None = None
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(2500)
        self.refresh_timer.timeout.connect(self.refresh_ports)
        self.setWindowTitle(f"{APP_TITLE} v{APP_VERSION}")
        self.resize(1320, 816)
        self._init_ui()
        self._device_policy.changed.connect(self._on_device_policy_changed)
        self._apply_style()
        self._refresh_flash_history()
        self._card_scale: float = 1.0
        QApplication.instance().installEventFilter(self)
        self.auto_pick_firmware()
        QTimer.singleShot(0, self.refresh_ports)

    def _init_ui(self) -> None:
        central = QWidget(self)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(16, 12, 16, 12)
        root_layout.setSpacing(10)

        # 页 1 — 熔丝台（提前创建，供 toolbar 引用其控件）
        self._efuse_batch_widget = BurnEfuseBatchWidget(port_registry=self._port_registry)
        self._verify_widget = VerifyWidget(port_registry=self._port_registry)

        # ── 顶部工具栏 ─────────────────────────────────────
        toolbar = QFrame()
        toolbar.setObjectName("toolbar")
        self._toolbar = toolbar
        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(16, 10, 16, 10)
        toolbar_layout.setSpacing(8)

        # 第一行：标题 + 统计 badge + 操作按钮
        row1 = QHBoxLayout()
        row1.setSpacing(8)

        title = QLabel("烧录台")
        title.setObjectName("heroTitle")
        self.hero_title = title

        self.total_stat = QLabel("总数 0")
        self.total_stat.setObjectName("statBadge")
        self.running_stat = QLabel("运行中 0")
        self.running_stat.setObjectName("statBadgeBusy")
        self.success_stat = QLabel("成功 0")
        self.success_stat.setObjectName("statBadgeSuccess")
        self.failed_stat = QLabel("失败 0")
        self.failed_stat.setObjectName("statBadgeError")

        self.refresh_ports_button = QPushButton("刷新设备")
        self.refresh_ports_button.clicked.connect(self.refresh_ports)
        self.clear_devices_button = QPushButton("清空设备")
        self.clear_devices_button.clicked.connect(self.clear_devices)
        self.show_all_devices_button = QPushButton("显示全部")
        self.show_all_devices_button.setCheckable(True)
        self.show_all_devices_button.setToolTip(
            "显示默认屏蔽的系统通信端口和蓝牙虚拟串口"
        )
        self.show_all_devices_button.toggled.connect(self._toggle_show_all_devices)
        self.auto_refresh_button = QPushButton("自动刷新: 关")
        self.auto_refresh_button.setCheckable(True)
        self.auto_refresh_button.toggled.connect(self.toggle_auto_refresh)
        self.auto_flash_button = QPushButton("自动烧录: 关")
        self.auto_flash_button.setCheckable(True)
        self.auto_flash_button.toggled.connect(self.toggle_auto_flash)
        self.flash_all_button = QPushButton("全部烧录")
        self.flash_all_button.clicked.connect(self.flash_all_devices)
        self.erase_all_button = QPushButton("全部擦除")
        self.erase_all_button.clicked.connect(self.erase_all_devices)
        self.show_history_button = QPushButton("显示历史")
        self.show_history_button.setObjectName("historyToggle")
        self.show_history_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.show_history_button.setStyleSheet("QPushButton:checked { background:#2560e0; color:#ffffff; border-color:#1a4db5; }")
        self.show_history_button.setCheckable(True)
        self.show_history_button.setChecked(self._history_preferences.show_history)
        self.show_history_button.setToolTip("显示按 MAC 汇总的烧录历史与阶段耗时")
        self.show_history_button.toggled.connect(self._toggle_flash_history)
        self.stop_all_button = QPushButton("全部停止")
        self.stop_all_button.setObjectName("dangerButton")
        self.stop_all_button.clicked.connect(self.stop_all_devices)
        self.stop_all_button.clicked.connect(self._efuse_batch_widget._stop_all)
        self.stop_all_button.clicked.connect(self._verify_widget.stop_all_tasks)

        row1.addWidget(title)
        row1.addSpacing(12)
        row1.addWidget(self.total_stat)
        row1.addWidget(self.running_stat)
        row1.addWidget(self.success_stat)
        row1.addWidget(self.failed_stat)
        row1.addStretch(1)
        self._flash_btns_group = QWidget()
        _fbg = QHBoxLayout(self._flash_btns_group)
        _fbg.setContentsMargins(0, 0, 0, 0)
        _fbg.setSpacing(8)
        _fbg.addWidget(self.auto_refresh_button)
        _fbg.addWidget(self.auto_flash_button)
        _fbg.addWidget(self.flash_all_button)
        _fbg.addWidget(self.erase_all_button)
        _fbg.addWidget(self.show_history_button)
        # 熔丝台控件组（初始隐藏）
        self._efuse_btns_group = QWidget()
        _ebg = QHBoxLayout(self._efuse_btns_group)
        _ebg.setContentsMargins(0, 0, 0, 0)
        _ebg.setSpacing(8)
        _chip_lbl2 = QLabel("芯片型号")
        _chip_lbl2.setObjectName("configLabel")
        _ebg.addWidget(_chip_lbl2)
        _ebg.addWidget(self._efuse_batch_widget._chip_combo)
        _ebg.addWidget(self._efuse_batch_widget._auto_burn_btn)
        self._efuse_btns_group.setVisible(False)
        row1.addWidget(self._flash_btns_group)
        row1.addWidget(self._efuse_btns_group)
        row1.addWidget(self.stop_all_button)

        # 第二行：烧录台 row2
        self._flash_row2 = QWidget()
        _fr2 = QHBoxLayout(self._flash_row2)
        _fr2.setContentsMargins(0, 0, 0, 0)
        _fr2.setSpacing(8)

        baud_label = QLabel("波特率")
        baud_label.setObjectName("configLabel")
        self.baud_edit = QComboBox()
        self.baud_edit.setEditable(True)
        for _baud in FLASH_BAUD_OPTIONS:
            self.baud_edit.addItem(_baud)
        self.baud_edit.setCurrentText(FLASH_BAUD_DEFAULT)
        self.baud_edit.setFixedWidth(110)
        self.baud_edit.lineEdit().setPlaceholderText("波特率")

        self.status_label = QLabel("状态: 正在等待设备")
        self.status_label.setObjectName("statusLabel")

        _fr2.addWidget(baud_label)
        _fr2.addWidget(self.baud_edit)
        _fr2.addSpacing(4)
        _fr2.addWidget(self.refresh_ports_button)
        _fr2.addWidget(self.clear_devices_button)
        _fr2.addWidget(self.show_all_devices_button)
        _fr2.addStretch(1)
        _fr2.addWidget(self.status_label)

        # 第二行：熔丝台 row2
        self._efuse_row2 = QWidget()
        _er2 = QHBoxLayout(self._efuse_row2)
        _er2.setContentsMargins(0, 0, 0, 0)
        _er2.setSpacing(8)
        self._efuse_refresh_btn = QPushButton("刷新设备")
        self._efuse_refresh_btn.clicked.connect(self._efuse_batch_widget._poll_ports)
        self._efuse_clear_btn = QPushButton("清空设备")
        self._efuse_clear_btn.clicked.connect(self._efuse_batch_widget._clear_all_devices)
        _er2.addWidget(self._efuse_refresh_btn)
        _er2.addWidget(self._efuse_clear_btn)
        _er2.addStretch(1)
        self._efuse_row2.setVisible(False)

        row2 = QHBoxLayout()
        row2.setSpacing(0)
        row2.addWidget(self._flash_row2)
        row2.addWidget(self._efuse_row2)

        # 烧录条目区（整体作为 _flash_cfg_group，便于 tab 切换时统一隐藏）
        entries_outer = QWidget()
        entries_layout = QVBoxLayout(entries_outer)
        entries_layout.setContentsMargins(0, 2, 0, 2)
        entries_layout.setSpacing(2)

        entries_header = QHBoxLayout()
        entries_header.setSpacing(8)
        entries_lbl = QLabel("烧录条目")
        entries_lbl.setObjectName("configLabel")
        self._add_entry_btn = QPushButton("＋ 添加条目")
        self._add_entry_btn.setObjectName("addEntryButton")
        self._add_entry_btn.clicked.connect(lambda: self._add_flash_entry())
        entries_header.addWidget(entries_lbl)
        entries_header.addStretch(1)
        entries_header.addWidget(self._add_entry_btn)

        self._build_params_group = QWidget()
        build_params_layout = QHBoxLayout(self._build_params_group)
        build_params_layout.setContentsMargins(0, 0, 0, 0)
        self._build_params_label = QLabel()
        self._build_params_label.setWordWrap(True)
        self._reset_build_params_btn = QPushButton("恢复默认参数")
        self._reset_build_params_btn.clicked.connect(self._reset_build_params)
        build_params_layout.addWidget(self._build_params_label, 1)
        build_params_layout.addWidget(self._reset_build_params_btn)
        self._build_params_group.setVisible(False)

        self._entries_inner = QWidget()
        self._entries_vbox = QVBoxLayout(self._entries_inner)
        self._entries_vbox.setContentsMargins(0, 0, 0, 0)
        self._entries_vbox.setSpacing(2)

        entries_layout.addLayout(entries_header)
        entries_layout.addWidget(self._build_params_group)
        entries_layout.addWidget(self._entries_inner)

        self._flash_cfg_group = entries_outer
        self._flash_rows: list[FlashEntryRow] = []

        toolbar_layout.addLayout(row1)
        toolbar_layout.addLayout(row2)
        toolbar_layout.addWidget(entries_outer)

        device_header = QHBoxLayout()
        device_header.setSpacing(8)
        device_title = QLabel("已识别设备")
        device_title.setObjectName("sectionTitle")
        self.device_count_label = QLabel("0 台")
        self.device_count_label.setObjectName("countBadge")
        device_header.addWidget(device_title)
        device_header.addWidget(self.device_count_label, 0, Qt.AlignmentFlag.AlignVCenter)
        device_header.addStretch(1)

        self.device_container = QWidget()
        self.device_layout = FlowLayout(self.device_container, h_spacing=12, v_spacing=12)
        self.device_layout.setContentsMargins(0, 0, 0, 0)
        self.empty_hint = QLabel(
            "暂无设备，点击\u201c刷新设备\u201d或开启自动刷新后等待设备接入。"
        )
        self.empty_hint.setObjectName("emptyHint")
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.device_layout.addWidget(self.empty_hint)

        scroll = QScrollArea()
        self.scroll_area = scroll
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self.device_container)

        # ── 页面容器 ────────────────────────────────────────────
        self.page_stack = QStackedWidget()

        # 页 0 — 烧录台
        page_flash = QWidget()
        pg0_layout = QVBoxLayout(page_flash)
        pg0_layout.setContentsMargins(0, 0, 0, 0)
        pg0_layout.setSpacing(8)
        live_devices = QWidget()
        live_layout = QVBoxLayout(live_devices)
        live_layout.setContentsMargins(0, 0, 0, 0)
        live_layout.setSpacing(8)
        live_layout.addLayout(device_header)
        live_layout.addWidget(scroll, 1)
        self._history_panel = FlashHistoryPanel()
        self._history_panel.close_requested.connect(lambda: self.show_history_button.setChecked(False))
        self._history_panel.setVisible(self.show_history_button.isChecked())
        self._flash_splitter = QSplitter(Qt.Orientation.Horizontal)
        self._flash_splitter.setChildrenCollapsible(False)
        self._flash_splitter.setHandleWidth(10)
        self._flash_splitter.addWidget(live_devices)
        self._flash_splitter.addWidget(self._history_panel)
        self._flash_splitter.setStretchFactor(0, 1)
        self._flash_splitter.setStretchFactor(1, 0)
        self._flash_splitter.setSizes([900, 390])
        pg0_layout.addWidget(self._flash_splitter, 1)

        # 页 1 — 熔丝台
        page_efuse = QWidget()
        pg1_layout = QVBoxLayout(page_efuse)
        pg1_layout.setContentsMargins(0, 0, 0, 0)
        pg1_layout.addWidget(self._efuse_batch_widget)

        # 页 2 — 校验台
        page_verify = QWidget()
        pg2_layout = QVBoxLayout(page_verify)
        pg2_layout.setContentsMargins(0, 0, 0, 0)
        pg2_layout.addWidget(self._verify_widget)

        # 页 3 — 分合台
        page_merge_split = QWidget()
        pg3_layout = QVBoxLayout(page_merge_split)
        pg3_layout.setContentsMargins(0, 0, 0, 0)
        self._merge_split_widget = MergeSplitWidget(port_registry=self._port_registry)
        self._merge_split_widget.send_to_flash_station.connect(
            self._receive_merged_firmware
        )
        pg3_layout.addWidget(self._merge_split_widget)

        # 页 4 — 终端台
        page_terminal = QWidget()
        pg4_layout = QVBoxLayout(page_terminal)
        pg4_layout.setContentsMargins(0, 0, 0, 0)
        self._terminal_page_layout = pg4_layout
        self._terminal_widget = TerminalWidget(port_registry=self._port_registry)
        self._terminal_widget.compactModeChanged.connect(
            self._set_terminal_compact_mode
        )
        pg4_layout.addWidget(self._terminal_widget)

        self.page_stack.addWidget(page_flash)
        self.page_stack.addWidget(page_efuse)
        self.page_stack.addWidget(page_verify)
        self.page_stack.addWidget(page_merge_split)
        self.page_stack.addWidget(page_terminal)

        root_layout.addWidget(toolbar)
        root_layout.addWidget(self.page_stack, 1)
        # Keep every control reachable on small/high-DPI desktops. The content
        # retains its natural minimum size inside a scrollable viewport; the
        # workbench switcher stays outside it, so horizontal scrolling cannot
        # hide navigation. At normal sizes the scrollbar disappears.
        shell = QWidget()
        shell_layout = QVBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)
        self._content_scroll = QScrollArea()
        self._content_scroll.setWidgetResizable(True)
        self._content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._content_scroll.setWidget(central)
        shell_layout.addWidget(self._content_scroll, 1)
        self._footer = QWidget()
        self._footer.setFixedHeight(62)
        shell_layout.addWidget(self._footer)
        self.setCentralWidget(shell)
        self._init_floating_info_panel(self._footer)
        self._init_floating_tab_panel(self._footer)
        self._position_floating_panels()
        self._add_flash_entry()  # 初始化第一条烧录条目

    def _init_floating_info_panel(self, parent: QWidget) -> None:
        self.floating_info_panel = QFrame(parent)
        self.floating_info_panel.setObjectName("floatingInfoPanel")

        panel_layout = QHBoxLayout(self.floating_info_panel)
        panel_layout.setContentsMargins(8, 6, 8, 6)
        panel_layout.setSpacing(6)

        self.release_update_button = NewReleaseButton(self.floating_info_panel)
        self.release_update_button.clicked.connect(self._open_release_update)
        self.version_badge = QLabel(f"v{APP_VERSION} · {_resolve_build_timestamp_text()}")
        self.version_badge.setObjectName("floatingMetaPrimary")
        self.version_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.author_badge = QLabel(f"Coder {APP_AUTHOR}")
        self.author_badge.setObjectName("floatingMetaSecondary")
        self.author_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.floating_info_divider = QFrame()
        self.floating_info_divider.setObjectName("floatingInfoDivider")
        self.floating_info_divider.setFixedWidth(1)

        self.references_button = QPushButton("引用说明")
        self.references_button.setObjectName("floatingActionButton")
        self.references_button.setMinimumWidth(74)
        self.references_button.clicked.connect(self.show_reference_notice)
        self.github_button = QPushButton("GitHub")
        self.github_button.setObjectName("floatingActionButton")
        self.github_button.setIcon(_build_github_icon())
        self.github_button.setIconSize(QSize(20, 20))
        self.github_button.setMinimumWidth(74)
        self.github_button.clicked.connect(self.open_github_url)
        _fetch_remote_avatar_bytes(BackgroundResult(self._update_github_icon).deliver)

        panel_layout.addWidget(self.release_update_button)
        panel_layout.addWidget(self.version_badge)
        panel_layout.addWidget(self.author_badge)
        panel_layout.addWidget(self.floating_info_divider)
        panel_layout.addWidget(self.references_button)
        panel_layout.addWidget(self.github_button)

        self.floating_info_panel.setFixedHeight(44)
        self.floating_info_panel.adjustSize()
        self.floating_info_panel.raise_()

    def _init_floating_tab_panel(self, parent: QWidget) -> None:
        panel = QFrame(parent)
        panel.setObjectName("floatingInfoPanel")
        panel.setFixedHeight(44)
        layout = QHBoxLayout(panel)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(0)
        self.tab_switcher = TabSwitcher(["烧录台", "熔丝台", "校验台", "分合台", "终端台"], panel)
        self.tab_switcher.currentChanged.connect(self.page_stack.setCurrentIndex)
        self.tab_switcher.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self.tab_switcher)
        panel.adjustSize()
        self.floating_tab_panel = panel
        panel.raise_()

    def _position_floating_panels(self) -> None:
        central = self.centralWidget()
        if central is None:
            return
        margin = 18
        panel_h = 44
        y = 0

        if hasattr(self, "floating_info_panel"):
            ps = self.floating_info_panel.sizeHint()
            ps.setHeight(panel_h)
            self.floating_info_panel.resize(ps)
            x = max(margin, central.width() - ps.width() - margin)
            self.floating_info_panel.move(x, y)
            self.floating_info_panel.raise_()

        if hasattr(self, "floating_tab_panel"):
            self.floating_tab_panel.adjustSize()
            self.floating_tab_panel.setFixedHeight(panel_h)
            self.floating_tab_panel.move(margin, y)
            self.floating_tab_panel.raise_()
        if hasattr(self, "floating_info_panel") and hasattr(self, "floating_tab_panel"):
            info_width = self.floating_info_panel.width()
            if self.release_update_button.isHidden():
                info_width += self.release_update_button.width() + self.floating_info_panel.layout().spacing()
            stacked = (
                self.floating_tab_panel.width() + info_width + 3 * margin > central.width()
            )
            self._footer.setFixedHeight(112 if stacked else 62)
            if stacked:
                self.floating_info_panel.move(self.floating_info_panel.x(), 50)

    def _position_floating_info_panel(self) -> None:
        self._position_floating_panels()

    def _set_terminal_compact_mode(self, enabled: bool) -> None:
        """Show only the serial terminal workbench while compact mode is active."""

        self._toolbar.setVisible(not enabled)
        self.floating_tab_panel.setVisible(not enabled)
        self.floating_info_panel.setVisible(not enabled)
        self._footer.setVisible(not enabled)
        if enabled:
            self.page_stack.setCurrentIndex(4)
        else:
            self._position_floating_panels()

    _TAB_TITLES = ["烧录台", "熔丝台", "校验台", "分合台", "终端台"]

    def _on_tab_changed(self, idx: int) -> None:
        self.hero_title.setText(self._TAB_TITLES[idx])
        is_flash = idx == 0
        is_efuse = idx == 1
        self._flash_btns_group.setVisible(is_flash)
        self._flash_cfg_group.setVisible(is_flash)
        self._flash_row2.setVisible(is_flash)
        self._efuse_btns_group.setVisible(is_efuse)
        self._efuse_row2.setVisible(is_efuse)
        for widget in (
            self.total_stat,
            self.running_stat,
            self.success_stat,
            self.failed_stat,
        ):
            widget.setVisible(is_flash)

    def _receive_merged_firmware(self, output_path: str) -> None:
        """从分合台接收合成文件，跳转到烧录台并将其填入烧录条目。"""
        if self.tab_switcher.current() != 0:
            self.tab_switcher.set_current(0)
        if self._flash_rows:
            row = self._flash_rows[0]
            row.set_firmware_path(output_path)
            row.addr_edit.setText("0x0")

    def _apply_style(self) -> None:
        # __file__ points into the onefile bundle; TOOL_DIR is the user's EXE directory.
        _arrow_path = (Path(__file__).resolve().parent / "assets" / "chevron_down.svg").as_posix()
        self.setStyleSheet(
            BASE_STYLESHEET
            + """
            QMainWindow {
                background: #f0f2f5;
            }
            QFrame#toolbar {
                background: #ffffff;
                border: 1px solid #e0e4ea;
                border-radius: 10px;
            }
            QFrame#deviceCard {
                background: #ffffff;
                border: 1px solid #e0e4ea;
                border-radius: 12px;
            }
            QFrame#deviceCard[cardState="busy"] {
                background: #fffbf0;
                border: 1px solid #f59e0b;
            }
            QFrame#deviceCard[cardState="success"] {
                background: #f0faf5;
                border: 1px solid #14a05c;
            }
            QFrame#deviceCard[cardState="new"] {
                background: #f0f5ff;
                border: 1px solid #2560e0;
            }
            QFrame#deviceCard[cardState="error"] {
                background: #fff5f5;
                border: 1px solid #e53935;
            }
            QFrame#deviceCard[cardState="disconnected"] {
                background: #f7f8fa;
                border: 1px solid #c5cad4;
            }
            QFrame#deviceCard[cardState="blocked"] {
                border: 1px solid #9ca3af;
                background: #f3f4f6;
            }
            QToolButton#deviceMenuButton {
                background: transparent;
                border: 1px solid transparent;
                border-radius: 4px;
                padding: 2px;
            }
            QToolButton#deviceMenuButton:hover, QToolButton#deviceMenuButton:focus {
                background: #dbeafe;
                border-color: #93b4f0;
            }
            QToolButton#deviceMenuButton:pressed {
                background: #bfdbfe;
            }
            QLabel#stateBlocked {
                color: #6b7280;
                font-weight: 600;
            }
            QLabel#heroTitle {
                font-size: 18px;
                font-weight: 700;
                color: #1a2333;
            }
            QLabel#sectionTitle {
                font-size: 14px;
            }
            QFrame#floatingInfoPanel {
                background: rgba(255, 255, 255, 248);
                border: 1px solid #dbe2ea;
                border-radius: 12px;
            }
            QLabel#floatingMetaPrimary, QLabel#floatingMetaSecondary {
                border-radius: 4px;
                padding: 2px 8px;
                font-size: 10px;
                font-weight: 600;
            }
            QLabel#floatingMetaPrimary {
                background: #eff6ff;
                border: 1px solid #bfdbfe;
                color: #1d4ed8;
            }
            QLabel#floatingMetaSecondary {
                background: #f8fafc;
                border: 1px solid #e2e8f0;
                color: #475569;
            }
            QFrame#floatingInfoDivider {
                background: #e2e8f0;
                min-width: 1px;
                max-width: 1px;
                margin-top: 1px;
                margin-bottom: 1px;
            }
            QLabel#infoBadge, QLabel#authorBadge {
                border-radius: 4px;
                padding: 3px 10px;
                font-weight: 700;
                font-size: 12px;
            }
            QLabel#infoBadge {
                background: #eef2ff;
                border: 1px solid #c7d2fe;
                color: #3730a3;
            }
            QLabel#authorBadge {
                background: #ecfdf5;
                border: 1px solid #a7f3d0;
                color: #047857;
            }
            QLabel#countBadge {
                background: #e8edf7;
                border: 1px solid #c5cfe8;
                border-radius: 4px;
                padding: 3px 10px;
                color: #2560e0;
                font-weight: 600;
                font-size: 12px;
            }
            QLabel#newBadge {
                background: #dbeafe;
                border: 1px solid #93c5fd;
                border-radius: 4px;
                padding: 2px 8px;
                color: #1d4ed8;
                font-weight: 700;
                font-size: 11px;
            }
            QLabel#capBadgeCpu, QLabel#capBadgeWifi, QLabel#capBadgeBt, QLabel#capBadgeIeee {
                border-radius: 4px;
                padding: 1px 7px;
                font-size: 11px;
                font-weight: 700;
            }
            QLabel#capBadgeCpu   { background: #fef3c7; border: 1px solid #f59e0b; color: #92400e; }
            QLabel#capBadgeWifi  { background: #eff6ff; border: 1px solid #93c5fd; color: #1d4ed8; }
            QLabel#capBadgeBt    { background: #ede9fe; border: 1px solid #c4b5fd; color: #5b21b6; }
            QLabel#capBadgeIeee  { background: #d1fae5; border: 1px solid #6ee7b7; color: #065f46; }
            QLabel#statBadge, QLabel#statBadgeBusy, QLabel#statBadgeSuccess, QLabel#statBadgeError {
                border-radius: 4px;
                padding: 3px 10px;
                font-weight: 700;
                font-size: 12px;
            }
            QLabel#statBadge {
                background: #e8edf7;
                border: 1px solid #c5cfe8;
                color: #2560e0;
            }
            QLabel#statBadgeBusy {
                background: #fef3c7;
                border: 1px solid #f59e0b;
                color: #b45309;
            }
            QLabel#statBadgeSuccess {
                background: #d1fae5;
                border: 1px solid #14a05c;
                color: #065f46;
            }
            QLabel#statBadgeError {
                background: #fee2e2;
                border: 1px solid #e53935;
                color: #991b1b;
            }
            QLabel#deviceTitle {
                font-size: 14px;
                font-weight: 700;
                color: #1a2333;
            }
            QLabel#statusLabel {
                color: #9aa5bc;
                font-size: 12px;
            }
            QLabel#metaKey {
                color: #9aa5bc;
                font-weight: 600;
                font-size: 12px;
            }
            QLabel#stateIdle {
                color: #14a05c;
                font-weight: 700;
                font-size: 12px;
            }
            QLabel#stateBusy {
                color: #b45309;
                font-weight: 700;
                font-size: 12px;
            }
            QLabel#stateSuccess {
                color: #065f46;
                font-weight: 700;
                font-size: 12px;
            }
            QLabel#stateError {
                color: #991b1b;
                font-weight: 700;
                font-size: 12px;
            }
            QLabel#stateDisconnected {
                color: #9aa5bc;
                font-weight: 700;
                font-size: 12px;
            }
            QLineEdit {
                selection-background-color: #c3d4f8;
            }
            QPlainTextEdit {
                background: #ffffff;
                border: 1px solid #dde1ea;
                border-radius: 7px;
                padding: 6px 8px;
                color: #1e2a3a;
                font-size: 11px;
                selection-background-color: #c3d4f8;
                selection-color: #1a2333;
            }
            QPlainTextEdit QScrollBar:vertical {
                background: transparent;
                width: 5px;
                border-radius: 2px;
                margin: 2px 0;
            }
            QPlainTextEdit QScrollBar::handle:vertical {
                background: rgba(180, 190, 210, 200);
                border-radius: 2px;
                min-height: 24px;
            }
            QPlainTextEdit QScrollBar::handle:vertical:hover {
                background: rgba(140, 155, 180, 240);
            }
            QPlainTextEdit QScrollBar::add-line:vertical,
            QPlainTextEdit QScrollBar::sub-line:vertical {
                height: 0;
            }
            QPlainTextEdit QScrollBar:horizontal {
                height: 0;
            }
            QProgressBar {
                background: #eef0f5;
                border: none;
                border-radius: 5px;
                text-align: center;
                color: #2560e0;
                font-size: 11px;
                font-weight: 600;
                min-height: 14px;
                max-height: 14px;
            }
            QProgressBar::chunk {
                border-radius: 5px;
                background: #2560e0;
            }
            QPushButton:hover {
                border-color: #b0b8cd;
            }
            QPushButton:pressed {
                background: #d8dde8;
            }
            QPushButton#primaryButton:pressed {
                background: #153d91;
            }
            QPushButton#resetButton {
                background: #fff7ed;
                border: 1px solid #fb923c;
                color: #c2410c;
            }
            QPushButton#resetButton:hover {
                background: #ffedd5;
            }
            QPushButton#resetButton:disabled {
                background: #f5f6f8;
                color: #b0b8cd;
                border-color: #e8eaef;
            }
            QPushButton#ghostButton {
                background: #ffffff;
                border: 1px solid #cbd5e1;
                color: #334155;
            }
            QPushButton#ghostButton:hover {
                background: #f8fafc;
            }
            QPushButton#linkButton {
                background: #111827;
                border: 1px solid #0f172a;
                color: #ffffff;
                padding-right: 14px;
            }
            QPushButton#linkButton:hover {
                background: #1f2937;
            }
            QPushButton#floatingActionButton {
                background: #ffffff;
                border: 1px solid #cbd5e1;
                border-radius: 7px;
                min-height: 26px;
                padding: 0 10px;
                color: #334155;
                font-size: 10px;
                font-weight: 600;
                text-align: center;
            }
            QPushButton#floatingActionButton:hover {
                background: #f8fafc;
            }
            QPushButton:checked {
                background: #2560e0;
                border-color: #1a4db5;
                color: #ffffff;
            }
            QPushButton#entryRemoveButton {
                background: #fff0f0;
                border: 1px solid #f5c0c0;
                border-radius: 4px;
                color: #991b1b;
                font-size: 12px;
                padding: 0px;
                min-width: 26px;
                max-width: 26px;
            }
            QPushButton#entryRemoveButton:hover {
                background: #fee2e2;
            }
            QPushButton#entryRemoveButton:disabled {
                background: #f5f5f5;
                border-color: #e0e0e0;
                color: #c0c0c0;
            }
            QPushButton#recentFirmwareButton, QToolButton#forgetFirmwareButton {
                background: transparent;
                border: 0;
                border-radius: 4px;
                padding: 2px 4px;
                font-weight: normal;
            }
            QPushButton#recentFirmwareButton { text-align: left; }
            QPushButton#recentFirmwareButton:hover, QPushButton#recentFirmwareButton:pressed,
            QPushButton#recentFirmwareButton:focus { background: #dce8ff; }
            QToolButton#forgetFirmwareButton:hover, QToolButton#forgetFirmwareButton:focus,
            QToolButton#forgetFirmwareButton:pressed {
                background: #fee2e2;
                color: #991b1b;
            }
            QPushButton#addEntryButton {
                background: #f0f5ff;
                border: 1px solid #c3d4f8;
                border-radius: 6px;
                color: #2560e0;
                font-size: 12px;
                padding: 3px 10px;
            }
            QPushButton#addEntryButton:hover {
                background: #dce8ff;
            }
            QScrollArea {
                border: none;
                background: transparent;
            }
            QScrollBar:vertical {
                background: #f0f2f5;
                width: 8px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical {
                background: #c5cad4;
                border-radius: 4px;
                min-height: 20px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QWidget#qt_scrollarea_viewport {
                background: transparent;
            }
            QLabel#emptyHint {
                color: #9aa5bc;
                font-size: 14px;
                padding: 40px 12px;
            }
            QFrame#mergeSplitFrame {
                background: #ffffff;
                border: 1px solid #e0e4ea;
                border-radius: 10px;
            }
            QTableWidget {
                background: #ffffff;
                alternate-background-color: #f6f8fb;
                border: 1px solid #e0e4ea;
                border-radius: 8px;
                gridline-color: transparent;
                outline: 0;
                font-size: 13px;
            }
            QTableWidget::item {
                padding: 5px 8px;
                border: none;
            }
            QTableWidget::item:selected {
                background: #dbeafe;
                color: #1d4ed8;
            }
            QHeaderView::section {
                background: #f0f3f9;
                color: #6b7a94;
                font-size: 11px;
                font-weight: 700;
                letter-spacing: 0.5px;
                padding: 4px 8px;
                border: none;
                border-bottom: 1px solid #e0e4ea;
            }
            QHeaderView::section:first {
                border-top-left-radius: 8px;
            }
            QHeaderView::section:last {
                border-top-right-radius: 8px;
            }
            QTableWidget QPushButton {
                font-size: 13px;
                padding: 0px 6px;
                border-radius: 5px;
                min-height: 28px;
                max-height: 28px;
            }
            QComboBox {
                background: #f8f9fb;
                border: 1px solid #dde1ea;
                border-radius: 7px;
                padding: 4px 8px;
                color: #1a2333;
                selection-background-color: #c3d4f8;
                min-height: 20px;
            }
            QComboBox:focus {
                border: 1.5px solid #2560e0;
                background: #ffffff;
            }
            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 22px;
                border-left: 1px solid #dde1ea;
                border-top-right-radius: 7px;
                border-bottom-right-radius: 7px;
                background: #eef0f5;
            }
            QComboBox::down-arrow {
                image: url("__ARROW_PATH__");
                width: 10px;
                height: 10px;
            }
            QComboBox QAbstractItemView {
                background: #ffffff;
                border: 1px solid #dde1ea;
                border-radius: 4px;
                selection-background-color: #dbeafe;
                selection-color: #1d4ed8;
                padding: 2px;
                outline: 0;
            }
            QComboBox QAbstractItemView::item {
                min-height: 24px;
                padding: 2px 8px;
                border-radius: 3px;
            }
            QLabel#terminalPlaceholderIcon {
                font-size: 52px;
                font-weight: 700;
                color: #c5cad4;
                letter-spacing: 4px;
            }
            QLabel#terminalPlaceholderTitle {
                font-size: 20px;
                font-weight: 700;
                color: #9aa5bc;
            }
            """.replace("__ARROW_PATH__", _arrow_path)
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_floating_panels()

    def show_for_startup(self) -> None:
        # Tear down the widget tree while Qt can still process deferred deletes.
        # Letting SIP collect it at interpreter shutdown can crash on Windows.
        QApplication.instance().aboutToQuit.connect(self.deleteLater)
        if sys.platform == "win32":
            self.setWindowOpacity(0.0)
            self._startup_reveal_timer.start(1500)  # Fallback for a minimized launch.
        else:
            self._startup_reveal_timer.start(0)
        self.show()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._startup_reveal_timer.isActive() and self._startup_reveal_timer.interval() > 0:
            # The next event-loop turn runs after Qt finishes painting this frame.
            self._startup_reveal_timer.start(0)

    def _finish_startup(self) -> None:
        if sys.platform == "win32":
            self.setWindowOpacity(1.0)
        if self.isVisible():
            acknowledge_updated_startup(sys.argv)
            QTimer.singleShot(250, self.check_for_release_update)

    def open_github_url(self) -> None:
        if not QDesktopServices.openUrl(QUrl(APP_GITHUB_URL)):
            QMessageBox.warning(self, "提示", f"无法打开链接：\n{APP_GITHUB_URL}")

    @pyqtSlot(object)
    def _update_github_icon(self, avatar_bytes: bytes) -> None:
        icon = _build_avatar_icon(avatar_bytes)
        if icon is not None:
            self.github_button.setIcon(icon)

    def show_reference_notice(self) -> None:
        ReferenceNoticeDialog(self).exec()

    def check_for_release_update(self) -> None:
        result = BackgroundResult(self._show_release_update)

        def check() -> None:
            try:
                release = check_for_release()
                if release is not None:
                    result.deliver(release)
            except (OSError, HTTPException, ValueError, UpdateError, RuntimeError):
                # GitHub availability must not affect the workbench at startup.
                pass

        Thread(target=check, daemon=True, name="release-check").start()

    @pyqtSlot(object)
    def _show_release_update(self, release: Release) -> None:
        self._available_release = release
        self.release_update_button.setToolTip(f"查看 {release.tag} 更新说明")
        self.release_update_button.show()
        self._position_floating_panels()

    def _open_release_update(self) -> None:
        if self._available_release is None:
            return
        arguments = ["--tab", str(self.tab_switcher.current())]
        dialog = ReleaseUpdateDialog(
            self._available_release, self._update_blocked_reason,
            self._close_for_release_update, arguments, self,
        )
        result = dialog.exec()
        dialog.deleteLater()
        if result == QDialog.DialogCode.Accepted:
            # Qt closes any remaining dialogs on quit. Let the handoff finish first.
            QApplication.instance().quit()
        elif self.isVisible():
            self.release_update_button.setFocus()

    def _close_for_release_update(self, update: PreparedUpdate) -> str:
        self._prepared_update = update
        try:
            return "" if self.close() else self._update_close_error
        finally:
            self._prepared_update = None

    def auto_pick_firmware(self) -> None:
        if not self._flash_rows or self._flash_rows[0].path_edit.text().strip():
            return
        if not DEFAULT_FIRMWARE_DIR.exists():
            return
        # 优先选有十六进制地址标记的文件，其次所有 .bin，均按修改时间降序
        hex_stamped = sorted(
            DEFAULT_FIRMWARE_DIR.glob("*_0x*.bin"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        all_bins = sorted(
            DEFAULT_FIRMWARE_DIR.glob("*.bin"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        candidates = hex_stamped or all_bins
        if candidates:
            chosen = str(candidates[0])
            first = self._flash_rows[0]
            first.set_firmware_path(chosen, auto_address=True)

    def _sync_new_badge(self, device_id: str) -> None:
        card = self.device_cards.get(device_id)
        if card is None:
            return
        info = self.device_infos.get(device_id)
        card.set_newly_detected(
            device_id in self.new_device_ids
            and device_id not in self.acknowledged_device_ids
            and (info is None or info.connected)
        )

    def _acknowledge_device(self, device_id: str) -> None:
        self.acknowledged_device_ids.add(device_id)
        self.new_device_ids.discard(device_id)
        self._sync_new_badge(device_id)

    def refresh_ports(self) -> None:
        try:
            enumerated_ports = list(list_ports.comports())
        except Exception as exc:
            self.status_label.setText(f"状态: 串口扫描失败：{exc}")
            return
        previous_ids = set(self.device_cards)
        ports = []
        all_active_ids: set[str] = set()
        default_hidden_count = 0
        show_all = self.show_all_devices_button.isChecked()
        for port_info in enumerated_ports:
            self._port_registry.observe_device(port_info)
            device_id = self._make_device_id(port_info)
            all_active_ids.add(device_id)
            default_hidden = is_default_hidden_serial_port(port_info)
            if default_hidden:
                default_hidden_count += 1
            if default_hidden and not show_all:
                continue
            label = (
                port_info.description
                if port_info.description and port_info.description != "n/a"
                else "串口设备"
            )
            previous = self.device_infos.get(device_id)
            device = DeviceInfo(
                device_id=device_id,
                port=port_info.device,
                label=label,
                chip_name=previous.chip_name if previous is not None else "未识别",
                features=previous.features if previous is not None else "",
                mac=previous.mac if previous is not None else "",
                flash_size=previous.flash_size if previous is not None else "",
                crystal=previous.crystal if previous is not None else "",
                connected=True,
                serial_number=getattr(port_info, "serial_number", "") or "",
                hwid=getattr(port_info, "hwid", "") or "",
                vid=getattr(port_info, "vid", None),
                pid=getattr(port_info, "pid", None),
                location=getattr(port_info, "location", "") or "",
            )
            ports.append(device)

        active_ids = {device.device_id for device in ports}
        removed_ids = [
            device_id for device_id in self.device_cards if device_id not in active_ids
        ]
        for device_id in removed_ids:
            card = self.device_cards.get(device_id)
            if card is None:
                continue
            if card.process is not None:
                if device_id in all_active_ids:
                    continue
                disconnected = self.device_infos.get(
                    device_id,
                    DeviceInfo(
                        device_id=device_id, port=card.device.port, label="串口设备"
                    ),
                )
                disconnected.connected = False
                self.device_infos[device_id] = disconnected
                card.update_device(disconnected)
                card.set_result_state("设备已断开", "disconnected")
            else:
                self._cancel_auto_flash(device_id)
                self._cancel_retry(device_id)
                if any(cycle.device_id == device_id for cycle in self._auto_flash_cycles.values()):
                    # Keep the successful result and removal/ready messages visible.
                    card.device.connected = False
                    card.update_device(card.device)
                    continue
                self.device_cards.pop(device_id, None)
                self.device_infos.pop(device_id, None)
                card.setParent(None)
                card.deleteLater()

        for device in ports:
            pending_station = self._waiting_auto_flash_cycle(device)
            if (pending_station is not None and pending_station.device_id != device.device_id
                    and pending_station.device_id in self.device_cards):
                # A USB adapter changing identity is not evidence of a new chip.
                # Retain one station card until a MAC probe confirms the target.
                continue
            resumed_cycle = self._resume_auto_flash_cycle(device)
            self.device_infos[device.device_id] = device
            if device.device_id in self.device_cards:
                existing_card = self.device_cards[device.device_id]
                # Excluded cards remain visible for recovery, but polling does
                # not refresh their chip metadata or enqueue any work.
                if self._port_registry.is_blocked(device):
                    existing_card.device.connected = True
                else:
                    existing_card.update_device(device)
                self._sync_device_policy(device.device_id)
                self._sync_new_badge(device.device_id)
                if resumed_cycle and not existing_card.blocked:
                    self._schedule_auto_flash(device.device_id, existing_card)
            else:
                card = DeviceCard(device)
                card.menu_requested.connect(
                    lambda position, target=card: self._show_device_menu(target.device.device_id, position)
                )
                card.erase_button.clicked.connect(
                    lambda _checked=False,
                    target=card: self._handle_device_action(
                        target.device.device_id, "erase"
                    )
                )
                card.flash_button.clicked.connect(
                    lambda _checked=False,
                    target=card: self._handle_device_action(
                        target.device.device_id, "flash"
                    )
                )
                card.reset_button.clicked.connect(
                    lambda _checked=False,
                    target=card: self._handle_device_action(
                        target.device.device_id, "reset"
                    )
                )
                card.export_button.clicked.connect(
                    lambda _checked=False,
                    target=card: self._handle_device_action(
                        target.device.device_id, "export"
                    )
                )
                card.efuse_button.clicked.connect(
                    lambda _checked=False,
                    target=card: self._open_efuse_dialog(target.device.device_id)
                )
                card.efuse_button.setContextMenuPolicy(
                    Qt.ContextMenuPolicy.CustomContextMenu
                )
                card.efuse_button.customContextMenuRequested.connect(
                    lambda pos, target=card: self._show_efuse_context_menu(
                        target.device.device_id, pos
                    )
                )
                self.device_cards[device.device_id] = card
                self._sync_device_policy(device.device_id)
                if device.device_id not in self.acknowledged_device_ids:
                    self.new_device_ids.add(device.device_id)
                self._sync_new_badge(device.device_id)
                if self._card_scale != 1.0:
                    card.apply_scale(self._card_scale)
                if self._auto_flash_enabled(device.port) and not card.blocked:
                    self._schedule_auto_flash(device.device_id, card)

        self._rebuild_device_grid()
        self._update_stats()
        self.device_count_label.setText(f"{len(self.device_cards)} 台")
        hidden_note = (
            f"，已屏蔽 {default_hidden_count} 个系统/蓝牙串口"
            if default_hidden_count and not show_all
            else ""
        )
        status = (
            "状态: 未发现可用设备"
            if not self.device_cards
            else f"状态: 已识别 {len(self.device_cards)} 台设备，新增 {len(set(self.device_cards) - previous_ids)} 台"
        )
        self.status_label.setText(status + hidden_note)
        if self._device_policy.load_error:
            self.status_label.setText(f"状态: {self._device_policy.load_error}；设备操作已暂停")
        if show_all:
            self.show_all_devices_button.setToolTip(
                f"正在显示全部串口，其中 {default_hidden_count} 个通常会被屏蔽"
            )
        else:
            self.show_all_devices_button.setToolTip(
                f"当前已屏蔽 {default_hidden_count} 个系统/蓝牙虚拟串口，点击显示全部"
            )

    def _update_stats(self) -> None:
        total = len(self.device_cards)
        running = sum(
            1 for did, card in self.device_cards.items()
            if card.process is not None or did in self._pending_retries
        )
        success = sum(
            1
            for card in self.device_cards.values()
            if card.property("cardState") == "success"
        )
        failed = sum(
            1
            for card in self.device_cards.values()
            if card.property("cardState") in {"error", "disconnected"}
        )
        self.total_stat.setText(f"总数 {total}")
        self.running_stat.setText(f"运行中 {running}")
        self.success_stat.setText(f"成功 {success}")
        self.failed_stat.setText(f"失败 {failed}")

    def _rebuild_device_grid(self) -> None:
        cards = sorted(
            self.device_cards.values(),
            key=lambda card: self._port_sort_key(card.device.port),
        )
        desired = cards or [self.empty_hint]
        if [self.device_layout.itemAt(i).widget()
                for i in range(self.device_layout.count())] == desired:
            return
        while self.device_layout.count() > 0:
            self.device_layout.takeAt(0)
        self.empty_hint.setVisible(not cards)
        for widget in desired:
            self.device_layout.addWidget(widget)
            widget.show()

    def _port_sort_key(self, port: str) -> tuple[int, str]:
        match = re.search(r"(\d+)$", port)
        if match:
            return (int(match.group(1)), port)
        return (10**9, port)

    def _make_device_id(self, port_info) -> str:
        serial_number = getattr(port_info, "serial_number", "") or ""
        location = getattr(port_info, "location", "") or ""
        vid = getattr(port_info, "vid", None)
        pid = getattr(port_info, "pid", None)
        hwid = getattr(port_info, "hwid", "") or ""
        description = getattr(port_info, "description", "") or ""
        if serial_number:
            return f"sn:{serial_number}:port:{port_info.device}"
        if location and vid is not None and pid is not None:
            return f"loc:{vid:04x}:{pid:04x}:{location}:port:{port_info.device}"
        if hwid and hwid.lower() != "n/a":
            return f"hwid:{hwid}:port:{port_info.device}"
        return f"port:{port_info.device}:{description}"

    def _extract_with_patterns(self, text: str, patterns: list[str]) -> str:
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return match.group(1).strip()
        return ""

    # ── 多条目烧录管理 ──────────────────────────────────────────

    def _add_flash_entry(self, addr: str = "0x0", path: str = "") -> "FlashEntryRow":
        row = FlashEntryRow(addr, path, parent=self._entries_inner, history=self._firmware_history)
        row.remove_requested.connect(lambda r=row: self._remove_flash_entry(r))
        row.build_import_requested.connect(lambda directory, r=row: self._import_idf_build(directory, r))
        row.firmware_used.connect(lambda filename: self._remember_firmware_source("bin", filename))
        self._flash_rows.append(row)
        self._entries_vbox.addWidget(row)
        self._update_remove_btns()
        return row

    def _import_idf_build(self, directory: str, source_row: FlashEntryRow | None = None) -> bool:
        try:
            config = load_idf_build(Path(directory))
        except ValueError as exc:
            if source_row is not None:
                source_row.restore_path()
            QMessageBox.warning(self, "导入 build 失败", str(exc))
            return False
        old_rows = self._flash_rows
        self._flash_rows = []
        for row in old_rows:
            self._entries_vbox.removeWidget(row)
            row.hide()
            row.deleteLater()
        self._build_flash_config = config
        for address, path in config.entries:
            self._add_flash_entry(address, path)
        self._build_params_label.setText(config.summary)
        self._build_params_label.setToolTip(f"构建目录：{config.directory}\n清单或参数变化后，请重新导入。")
        self._build_params_group.setVisible(True)
        self._remember_firmware_source("build", config.directory)
        return True

    def _remember_firmware_source(self, kind: str, path: str | Path) -> None:
        try:
            self._firmware_history.remember(kind, path)
        except OSError as exc:
            self.status_label.setText(f"状态: 历史记录保存失败：{exc}；当前固件选择仍有效")

    def _reset_build_params(self) -> None:
        self._build_flash_config = None
        self._build_params_group.setVisible(False)
        self._build_params_label.clear()

    def _remove_flash_entry(self, row: "FlashEntryRow") -> None:
        if len(self._flash_rows) <= 1:
            return
        self._flash_rows.remove(row)
        self._entries_vbox.removeWidget(row)
        row.deleteLater()
        self._update_remove_btns()

    def _update_remove_btns(self) -> None:
        can_remove = len(self._flash_rows) > 1
        for r in self._flash_rows:
            r.remove_btn.setEnabled(can_remove)

    def _get_valid_flash_entries(self) -> "list[tuple[str, str]] | None":
        """
        校验所有烧录条目并返回 [(addr, path), ...]；任一条目不合法则弹窗并返回 None。
        空行（地址和路径均为空）直接跳过。
        """
        try:
            return validate_flash_entries([
                (row.addr_edit.text(), row.path_edit.text()) for row in self._flash_rows
            ])
        except ValueError as exc:
            QMessageBox.warning(self, "提示", str(exc))
            return None

    def _validate_common_inputs(self, require_bin: bool) -> bool:
        if not _tool_backend_available("esptool"):
            QMessageBox.critical(
                self,
                "错误",
                "未找到可用 esptool。请保留仓库内 esptool 目录，或先执行 pip install -r requirements.txt。",
            )
            return False
        baud_text = self.baud_edit.currentText().strip()
        if not re.fullmatch(r"[0-9]+", baud_text) or not 0 < int(baud_text) <= 0x7FFFFFFF:
            QMessageBox.warning(self, "提示", "公共波特率必须是有效的正整数。")
            return False
        if require_bin:
            return self._get_valid_flash_entries() is not None
        return True

    def _build_esptool_base_args(self, device_id: str) -> list[str]:
        info = self.device_infos.get(device_id)
        port = info.port if info else ""
        chip_arg = resolve_chip_arg(info.chip_name if info else "")
        return [
            "--chip",
            chip_arg,
            "--port",
            port,
            "--baud",
            self.baud_edit.currentText().strip(),
        ]

    def _handle_device_action(self, device_id: str, action: str) -> None:
        card = self.device_cards.get(device_id)
        if card is not None and self._port_registry.is_blocked(card.device):
            return
        if card is not None and (card.process is not None or device_id in self._pending_retries):
            self.stop_process(device_id)
            return
        if action == "erase":
            self.erase_flash(device_id)
        elif action == "flash":
            self.flash_firmware(device_id)
        elif action == "reset":
            self.reset_device(device_id)
        elif action == "export":
            self.export_firmware(device_id)

    @staticmethod
    def _normalize_read_flash_size(size: str) -> str:
        value = size.strip()
        if value.lower() == "all":
            return "ALL"
        if value.endswith("m"):
            return value[:-1] + "M"
        if value.endswith("K"):
            return value[:-1] + "k"
        return value

    def reset_device(self, device_id: str, acknowledge: bool = True) -> None:
        card = self.device_cards.get(device_id)
        if card is None or not card.device.connected or self._port_registry.is_blocked(card.device):
            return
        if not self._validate_common_inputs(require_bin=False):
            return
        if acknowledge:
            self._acknowledge_device(device_id)
        esptool_args = self._build_esptool_base_args(device_id) + ["run"]
        self._start_process(
            card,
            _build_tool_worker_command("esptool", *esptool_args),
            "正在复位",
            active_action="reset",
            display_command=subprocess.list2cmdline(
                _build_tool_command("esptool", *esptool_args)
            ),
            backend_text="内置 esptool API worker",
        )

    def export_firmware(self, device_id: str, acknowledge: bool = True) -> None:
        if (info := self.device_infos.get(device_id)) is None or self._port_registry.is_blocked(info):
            return
        if not self._validate_common_inputs(require_bin=False):
            return
        baud_text = self.baud_edit.currentText().strip()
        info = self.device_infos.get(device_id)
        card = self.device_cards.get(device_id)
        if info is None or card is None:
            return

        dlg = ExportFlashDialog(info, baud_text, parent=self)
        if not dlg.exec():
            return
        config = dlg.export_config()

        output_dir = get_existing_directory(
            self,
            "选择导出目录",
        )
        if not output_dir:
            return
        output_path = Path(output_dir) / config.filename
        if output_path.exists():
            reply = QMessageBox.question(
                self,
                "确认覆盖",
                f"文件已存在，是否覆盖？\n\n{output_path}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        if acknowledge:
            self._acknowledge_device(device_id)
        size_arg = self._normalize_read_flash_size(config.size)
        esptool_args = self._build_esptool_base_args(device_id) + [
            "read-flash",
            config.address,
            size_arg,
            str(output_path),
        ]
        self._start_process(
            card,
            _build_tool_worker_command("esptool", *esptool_args),
            "正在导出",
            active_action="export",
            display_command=subprocess.list2cmdline(
                _build_tool_command("esptool", *esptool_args)
            ),
            backend_text="内置 esptool API worker",
        )

    def erase_flash(self, device_id: str, acknowledge: bool = True) -> None:
        card = self.device_cards.get(device_id)
        if card is None or not card.device.connected or self._port_registry.is_blocked(card.device):
            return
        if not self._validate_common_inputs(require_bin=False):
            return
        if acknowledge:
            self._acknowledge_device(device_id)
        esptool_args = build_erase_flash_args(
            self._build_esptool_base_args(device_id)
        )
        self._start_process(
            card,
            _build_tool_worker_command("esptool", *esptool_args),
            "正在擦除",
            active_action="erase",
            display_command=subprocess.list2cmdline(
                _build_tool_command("esptool", *esptool_args)
            ),
            backend_text="内置 esptool API worker",
        )

    def flash_firmware(self, device_id: str, acknowledge: bool = True, *, automatic_flash: bool = False) -> None:
        card = self.device_cards.get(device_id)
        if card is None or not card.device.connected or self._port_registry.is_blocked(card.device):
            return
        if not self._validate_common_inputs(require_bin=False):
            return
        entries = self._get_valid_flash_entries()
        if entries is None:
            return
        config = self._build_flash_config
        if config is not None and config.chip:
            info = self.device_infos.get(device_id)
            detected_chip = resolve_chip_arg(info.chip_name if info else "")
            if detected_chip != "auto" and detected_chip != config.chip:
                QMessageBox.warning(
                    self, "芯片不匹配",
                    f"项目芯片 {config.chip} 与设备芯片 {detected_chip} 不一致，请选择匹配的设备或构建产物。",
                )
                return
        if acknowledge:
            self._acknowledge_device(device_id)
        flash_pairs: list[str] = []
        for addr, path in entries:
            flash_pairs += [addr, path]
        base_args = self._build_esptool_base_args(device_id)
        write_args: list[str] = []
        if config is not None:
            global_args = config.global_args
            if config.chip:
                base_args[base_args.index("--chip") + 1] = config.chip
                global_args = global_args[2:]
            base_args.extend(global_args)
            write_args = config.write_flash_args
        esptool_args = base_args + ["write-flash"] + write_args + flash_pairs
        self._start_process(
            card,
            _build_tool_worker_command("esptool", *esptool_args),
            "正在烧录",
            active_action="flash",
            display_command=subprocess.list2cmdline(
                _build_tool_command("esptool", *esptool_args)
            ),
            backend_text="内置 esptool API worker",
            expected_chip=config.chip if config is not None else None,
            automatic_flash=automatic_flash,
        )
        if card.process is not None:
            if config is not None:
                self._remember_firmware_source("build", config.directory)
            else:
                for _, filename in reversed(entries):
                    self._remember_firmware_source("bin", filename)

    def _auto_flash_new_device(
        self, device_id: str, expected_card: DeviceCard | None = None,
        generation: int | None = None,
        port_generation: int | None = None,
    ) -> None:
        card = self.device_cards.get(device_id)
        info = self.device_infos.get(device_id)
        if (
            card is None
            or info is None
            or not info.connected
            or card.process is not None
            or card._stop_requested
            or self._waiting_auto_flash_cycle(info) is not None
            or self._port_registry.is_blocked(info)
            or (device_id not in self.new_device_ids and canonical_port(info.port) not in self._port_auto_flash)
            or device_id in self._pending_retries
            or not self._auto_flash_enabled(info.port)
            or (expected_card is not None and card is not expected_card)
            or (generation is not None and generation != self._auto_flash_generation
                and canonical_port(info.port) not in self._port_auto_flash)
            or (port_generation is not None and port_generation != self._port_auto_generations.get(canonical_port(info.port), 0))
        ):
            return
        if not self._validate_common_inputs(require_bin=True):
            return
        self.flash_firmware(device_id, acknowledge=False, automatic_flash=True)

    def _auto_flash_enabled(self, port: str) -> bool:
        return self.auto_flash_button.isChecked() or canonical_port(port) in self._port_auto_flash

    def _schedule_auto_flash(self, device_id: str, card: DeviceCard) -> None:
        self._cancel_auto_flash(device_id)
        if self._waiting_auto_flash_cycle(card.device) is not None:
            return
        generation = self._auto_flash_generation
        port_generation = self._port_auto_generations.get(canonical_port(card.device.port), 0)
        timer = QTimer(self)
        timer.setSingleShot(True)
        self._pending_auto_flash[device_id] = timer

        def run() -> None:
            if self._pending_auto_flash.get(device_id) is not timer:
                return
            self._cancel_auto_flash(device_id)
            self._auto_flash_new_device(device_id, card, generation, port_generation)

        timer.timeout.connect(run)
        timer.start(100)

    def _cancel_auto_flash(self, device_id: str) -> None:
        timer = self._pending_auto_flash.pop(device_id, None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()

    def _waiting_auto_flash_cycle(self, device: DeviceInfo) -> AutoFlashCycle | None:
        identity = DeviceIdentity.from_device(device)
        return next((cycle for cycle in self._auto_flash_cycles.values()
                     if (cycle.waiting_for_removal or not cycle.next_mac) and (
                         canonical_port(cycle.port) == canonical_port(device.port)
                         or cycle.identity_key == identity.key)), None)

    def _removal_monitor_enabled(self, cycle: AutoFlashCycle) -> bool:
        return bool(
            not cycle.stopped
            and self._auto_flash_enabled(cycle.port)
            and not self._device_policy.load_error
            and not self._device_policy.is_port_rule(cycle.port)
            and cycle.identity_key not in self._device_policy.blocked_devices
        )

    def _cancel_removal_timer(self, key: str) -> None:
        timer = self._auto_flash_removal_timers.pop(key, None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        probe = self._chip_probes.pop(key, None)
        if probe is not None:
            probe.cancel()

    def _sync_removal_monitors(self) -> None:
        for key in list(self._auto_flash_removal_timers):
            cycle = self._auto_flash_cycles.get(key)
            if cycle is None or not self._removal_monitor_enabled(cycle):
                self._cancel_removal_timer(key)
        for key, cycle in self._auto_flash_cycles.items():
            if key in self._auto_flash_removal_timers or not self._removal_monitor_enabled(cycle):
                continue
            timer = QTimer(self)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
            timer.setInterval(AUTO_REMOVAL_POLL_INTERVAL_MS)
            timer.timeout.connect(lambda station=key, expected=cycle: self._poll_auto_flash_removal(station, expected))
            self._auto_flash_removal_timers[key] = timer
            timer.start()

    def _begin_auto_flash_removal_wait(self, card: DeviceCard) -> None:
        key = canonical_port(card.device.port)
        self._cancel_auto_flash(card.device.device_id)
        self._cancel_removal_timer(key)
        cycle = AutoFlashCycle(card.device.device_id, card.device.port, DeviceIdentity.from_device(card.device).key)
        cycle.mac = normalize_mac(card.device.mac)
        self._auto_flash_cycles[key] = cycle
        self.new_device_ids.discard(card.device.device_id)
        card.set_newly_detected(False)
        card.set_result_state("成功，待移除", "success")
        card.set_stage_text("烧录完成，请拔出设备")
        card.append_log("[自动烧录] 本次烧录已完成，请拔出当前设备。")
        card.append_log("[芯片检测] 每 3 秒读取芯片信息与 MAC。")
        card.append_log("[芯片检测] 连续两次无响应后确认离线。")
        if not self._removal_monitor_enabled(cycle):
            card.append_log("[自动烧录] 连接状态检测已暂停。")
            card.append_log("[自动烧录] 重新启用后将先确认设备移除。")
        self.status_label.setText(f"状态: {cycle.port} 烧录成功，等待设备移除")
        self._sync_removal_monitors()

    def _poll_auto_flash_removal(self, key: str, expected: AutoFlashCycle | None = None) -> None:
        cycle = self._auto_flash_cycles.get(key)
        if cycle is None or (expected is not None and cycle is not expected):
            return
        if not self._removal_monitor_enabled(cycle):
            self._cancel_removal_timer(key)
            return
        card = self.device_cards.get(cycle.device_id)
        if key in self._chip_probes or (card is not None and card.process is not None):
            return
        cycle.checks += 1
        try:
            ports = list(list_ports.comports())
        except Exception as exc:
            if card is not None:
                card.append_log(f"[设备检测] 第 {cycle.checks} 次检测失败：{exc}")
                card.append_log("[设备检测] 尚未确认设备移除，3 秒后重试。")
            self.status_label.setText(f"状态: {cycle.port} 连接状态检测失败，等待重新检测")
            return
        candidates = [pi for pi in ports if DeviceIdentity.from_device(pi).key == cycle.identity_key]
        candidates += [pi for pi in ports if canonical_port(pi.device) == key and pi not in candidates]
        if not candidates:
            if cycle.waiting_for_removal:
                self._complete_auto_flash_removal(key, cycle)
            elif card is not None:
                card.append_log("[芯片检测] 端口未接入，继续等待设备。")
            return
        target = candidates[0]
        if self._port_registry.is_blocked(target):
            cycle.stopped = True
            self._sync_removal_monitors()
            return
        probe = ChipInfoProbe(target.device, self._port_registry, self)
        self._chip_probes[key] = probe
        probe.finished.connect(lambda result, station=key, expected=cycle: self._chip_probe_finished(station, expected, result))
        probe.start()

    def _chip_probe_finished(self, key: str, cycle: AutoFlashCycle, result: dict) -> None:
        if self._auto_flash_cycles.get(key) is not cycle:
            return
        self._chip_probes.pop(key, None)
        if not self._removal_monitor_enabled(cycle) or result.get("status") == "canceled":
            return
        card = self.device_cards.get(cycle.device_id)
        state = result.get("status")
        mac = normalize_mac(result.get("mac", ""))
        if state == "present" and mac:
            cycle.absent_checks = 0
            if cycle.waiting_for_removal and (not cycle.mac or mac == cycle.mac):
                cycle.mac = mac
                if card is not None:
                    card.append_log(f"[芯片检测] 第 {cycle.checks} 次：芯片仍在线。")
                    card.append_log(f"[芯片检测] MAC：{mac}")
                    card.append_log(f"[芯片检测] 当前端口：{result.get('port', cycle.port)}")
                return
            cycle.next_mac = mac
            if card is not None:
                card.append_log(f"[芯片检测] 已识别接入芯片：{mac}")
            if cycle.waiting_for_removal:
                self._complete_auto_flash_removal(key, cycle)
            else:
                self.refresh_ports()
            return
        if state == "absent":
            if not cycle.waiting_for_removal:
                if card is not None:
                    card.append_log("[芯片检测] 未读取到芯片，继续等待接入。")
                return
            cycle.absent_checks += 1
            if card is not None:
                card.append_log(f"[芯片检测] 未读取到芯片信息（{cycle.absent_checks}/2）。")
            if cycle.absent_checks >= 2:
                self._complete_auto_flash_removal(key, cycle)
            return
        cycle.absent_checks = 0
        if card is not None:
            card.append_log(f"[芯片检测] {result.get('message', '读取异常，稍后重检')}")

    def _complete_auto_flash_removal(self, key: str, cycle: AutoFlashCycle) -> None:
        card = self.device_cards.get(cycle.device_id)
        cycle.waiting_for_removal = False
        if card is not None:
            card.append_log(f"[芯片检测] 第 {cycle.checks} 次：已确认设备移除。")
            card.append_log("[自动烧录] 已就绪，等待下一台设备接入。")
            card.device.connected = False
            card.update_device(card.device)
            card.set_result_state("就绪，待接入", "success")
            card.set_stage_text("已就绪，等待下一台设备接入")
        self.refresh_ports()
        self.status_label.setText(f"状态: {cycle.port} 已就绪，等待下一台设备接入")

    def _resume_auto_flash_cycle(self, device: DeviceInfo) -> bool:
        if not self._auto_flash_enabled(device.port) or self._port_registry.is_blocked(device):
            return False
        identity = DeviceIdentity.from_device(device)
        found = next(((key, cycle) for key, cycle in self._auto_flash_cycles.items()
                      if not cycle.waiting_for_removal and cycle.next_mac and not cycle.stopped and (
                          key == canonical_port(device.port) or cycle.identity_key == identity.key)), None)
        if found is None:
            return False
        key, cycle = found
        self._auto_flash_cycles.pop(key)
        self._cancel_removal_timer(key)
        previous_card = self.device_cards.get(cycle.device_id)
        card = self.device_cards.get(device.device_id)
        if previous_card is not None and previous_card is not card:
            self.device_cards.pop(cycle.device_id, None)
            self.device_infos.pop(cycle.device_id, None)
            if card is None:
                card = previous_card
                self.device_cards[device.device_id] = card
                card.update_device(device)
            else:
                card.append_log(previous_card.log_edit.toPlainText())
                previous_card.setParent(None)
                previous_card.deleteLater()
        self.new_device_ids.discard(cycle.device_id)
        self.acknowledged_device_ids.discard(cycle.device_id)
        self.acknowledged_device_ids.discard(device.device_id)
        self.new_device_ids.add(device.device_id)
        if card is not None:
            card._stop_requested = False
            device.mac = cycle.next_mac
            card.update_device(device)
            card.append_log("[自动烧录] 检测到设备接入，开始下一轮烧录准备。")
            card.set_result_state("准备下一轮烧录", "idle")
            card.set_stage_text("准备下一轮烧录")
        return True

    def _toggle_flash_history(self, visible: bool) -> None:
        try:
            self._history_preferences.set_visible(visible)
        except OSError as exc:
            self.show_history_button.blockSignals(True)
            self.show_history_button.setChecked(self._history_preferences.show_history)
            self.show_history_button.blockSignals(False)
            self.status_label.setText(f"状态: 历史面板设置保存失败：{exc}")
            return
        self._history_panel.setVisible(visible)
        if visible:
            self._flash_splitter.setSizes([max(420, self.width() - 420), 390])
        self._refresh_flash_history()

    def _refresh_flash_history(self) -> None:
        records = {record["id"]: record for record in self._flash_history.records}
        for timer in self._active_flash_runs.values():
            records[timer.record["id"]] = timer.snapshot()
        if self.show_history_button.isChecked():
            data = list(records.values())
            self._history_panel.set_records(data,
                                            error=self._flash_history_save_error or (
                                                f"历史文件读取失败：{self._flash_history.load_error}"
                                                if self._flash_history.load_error else ""))
        if self._active_flash_runs and self.show_history_button.isChecked():
            if not self._history_timer.isActive():
                self._history_timer.start()
        else:
            self._history_timer.stop()

    def _save_flash_history(self, record: dict) -> None:
        try:
            self._flash_history.upsert(record)
            self._flash_history_save_error = ""
        except (OSError, ValueError) as exc:
            self._flash_history_save_error = f"历史记录未保存：{exc}"
            self.status_label.setText(f"状态: 烧录历史暂未保存：{exc}")

    def _observe_flash_information(self, card: DeviceCard) -> None:
        timer = self._active_flash_runs.get(card.device.device_id)
        if timer is not None:
            info = chip_information(card._operation_output)
            if info["mac"]:
                timer.record["mac"] = info["mac"]
            if info["chip"]:
                timer.record["chip"] = DeviceCard._short_chip_name(info["chip"])

    def _finish_flash_history(self, card: DeviceCard, status: str) -> None:
        self._observe_flash_information(card)
        timer = self._active_flash_runs.pop(card.device.device_id, None)
        if timer is not None:
            self._save_flash_history(timer.finish(status))
            self._refresh_flash_history()

    def _sync_device_policy(self, device_id: str) -> None:
        card = self.device_cards.get(device_id)
        if card is not None:
            card.set_policy_state(self._port_registry.is_blocked(card.device),
                                  canonical_port(card.device.port) in self._port_auto_flash)

    def _on_device_policy_changed(self) -> None:
        for device_id, card in self.device_cards.items():
            self._sync_device_policy(device_id)
            if card.blocked:
                key = canonical_port(card.device.port)
                self._port_auto_generations[key] = self._port_auto_generations.get(key, 0) + 1
                self._cancel_auto_flash(device_id)
                self._cancel_retry(device_id)
                card._stop_requested = True
            self._sync_new_badge(device_id)
        self._update_stats()
        # The same exclusions apply to already queued batch work.
        self._verify_widget._poll_ports()
        self._efuse_batch_widget._poll_ports()
        self._terminal_widget.refresh_ports()
        self._sync_removal_monitors()

    def _set_device_blocked(self, device_id: str, scope: str, enabled: bool) -> None:
        card = self.device_cards.get(device_id)
        if card is None:
            return
        if self._port_registry.device_is_busy(card.device):
            self.status_label.setText("状态: 请先完成或停止设备任务，再修改屏蔽规则")
            return
        identity = self._port_registry.observe_device(card.device)
        try:
            self._device_policy.set_blocked(identity, scope, enabled)
        except OSError as exc:
            QMessageBox.warning(self, "屏蔽记录保存失败", f"{exc}\n规则未修改，请检查本地目录的写入权限。")
            return
        self.status_label.setText(f"状态: {card.device.port} {'已屏蔽' if card.blocked else '已解除屏蔽'}，已保存到本地")

    def _set_port_auto_flash(self, device_id: str, enabled: bool) -> None:
        card = self.device_cards.get(device_id)
        if card is None or self._port_registry.is_blocked(card.device):
            return
        key = canonical_port(card.device.port)
        self._port_auto_generations[key] = self._port_auto_generations.get(key, 0) + 1
        if enabled:
            self._port_auto_flash.add(key)
        else:
            self._port_auto_flash.discard(key)
            for did, other in self.device_cards.items():
                if canonical_port(other.device.port) == key:
                    self._cancel_auto_flash(did)
                    if other._last_command_meta.get("automatic_flash"):
                        self._cancel_retry(did)
        for did, other in self.device_cards.items():
            if canonical_port(other.device.port) == key:
                self._sync_device_policy(did)
        if enabled:
            self.auto_refresh_button.setChecked(True)
            for cycle in self._auto_flash_cycles.values():
                if canonical_port(cycle.port) == key:
                    cycle.stopped = False
            if card.process is None:
                card._stop_requested = False
                self._schedule_auto_flash(device_id, card)
        self._sync_removal_monitors()

    def _create_device_menu(self, device_id: str) -> QMenu | None:
        card = self.device_cards.get(device_id)
        if card is None:
            return None
        menu = QMenu(card.menu_button)
        menu.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        menu.setToolTipsVisible(True)
        identity = self._port_registry.observe_device(card.device)
        block_menu = menu.addMenu("屏蔽")
        busy = self._port_registry.device_is_busy(card.device)
        block_menu.setEnabled(not busy and not self._device_policy.load_error)
        if busy:
            block_menu.menuAction().setToolTip("请先完成或停止设备任务，再修改屏蔽规则")
        elif self._device_policy.load_error:
            block_menu.menuAction().setToolTip(self._device_policy.load_error)
        block_menu.setToolTipsVisible(True)
        for scope, title, checked in (
            ("port", "按端口屏蔽", self._device_policy.is_port_rule(identity.port)),
            ("device", "按设备屏蔽", self._device_policy.is_device_rule(identity)),
        ):
            action = block_menu.addAction(title)
            action.setCheckable(True)
            action.setChecked(checked)
            action.triggered.connect(lambda enabled, rule=scope: self._set_device_blocked(device_id, rule, enabled))
            if scope == "device" and not identity.portable:
                action.setToolTip("设备未提供唯一标识，此规则将绑定当前端口")
        auto_action = menu.addAction("自动烧录")
        auto_action.setCheckable(True)
        auto_action.setChecked(canonical_port(card.device.port) in self._port_auto_flash)
        auto_action.setEnabled(not card.blocked)
        auto_action.setToolTip("对当前串口启用自动烧录（本次运行有效），并开启自动刷新")
        auto_action.triggered.connect(lambda enabled: self._set_port_auto_flash(device_id, enabled))
        return menu

    def _show_device_menu(self, device_id: str, position: QPoint) -> None:
        menu = self._create_device_menu(device_id)
        if menu is not None:
            menu.exec(position)
            menu.deleteLater()

    def erase_all_devices(self) -> None:
        if not self._validate_common_inputs(require_bin=False):
            return
        for port, card in list(self.device_cards.items()):
            info = self.device_infos.get(port)
            if not self._port_registry.is_blocked(card.device) and card.process is None and port not in self._pending_retries and (info is None or info.connected):
                self.erase_flash(port)

    def flash_all_devices(self) -> None:
        if not self._validate_common_inputs(require_bin=True):
            return
        for port, card in list(self.device_cards.items()):
            info = self.device_infos.get(port)
            if not self._port_registry.is_blocked(card.device) and card.process is None and port not in self._pending_retries and (info is None or info.connected):
                self.flash_firmware(port)

    def stop_all_devices(self) -> bool:
        self._auto_flash_generation += 1
        stopped = True
        for device_id in list(self.device_cards):
            stopped = self.stop_process(device_id) and stopped
        for cycle in self._auto_flash_cycles.values():
            cycle.stopped = True
        self._sync_removal_monitors()
        return stopped

    def clear_devices(self) -> None:
        """移除所有设备卡片并重置 NEW 状态，下次刷新时所有设备重新判定为新设备。"""
        self._auto_flash_generation += 1
        for key, cycle in list(self._auto_flash_cycles.items()):
            if not cycle.waiting_for_removal and cycle.next_mac:
                self._auto_flash_cycles.pop(key)
                self._cancel_removal_timer(key)
        retained = 0
        for device_id, card in list(self.device_cards.items()):
            self._cancel_auto_flash(device_id)
            self._cancel_retry(device_id)
            if card.process is not None:
                card._stop_requested = True
                process = card.process
                process.kill()
                if (process.state() != QProcess.ProcessState.NotRunning
                        and not process.waitForFinished(1500)):
                    card.append_log("停止超时，已保留设备卡片和串口所有权。")
                    card.set_result_state("停止超时", "error")
                    retained += 1
                    continue
                self._cleanup_process(device_id)
            self.device_cards.pop(device_id, None)
            self.device_infos.pop(device_id, None)
            self.new_device_ids.discard(device_id)
            self.acknowledged_device_ids.discard(device_id)
            card.setParent(None)
            card.deleteLater()
        self._rebuild_device_grid()
        self._update_stats()
        self.device_count_label.setText(f"{len(self.device_cards)} 台")
        self.status_label.setText(
            f"状态: {retained} 个任务停止超时，已保留"
            if retained
            else "状态: 已清空，等待设备接入"
        )

    def toggle_auto_refresh(self, enabled: bool) -> None:
        self.auto_refresh_button.setText(f"自动刷新: {'开' if enabled else '关'}")
        if enabled:
            self.refresh_timer.start()
            self.refresh_ports()
        else:
            self.refresh_timer.stop()

    def _toggle_show_all_devices(self, _enabled: bool) -> None:
        self.refresh_ports()

    def toggle_auto_flash(self, enabled: bool) -> None:
        self._auto_flash_generation += 1
        self.auto_flash_button.setText(f"自动烧录: {'开' if enabled else '关'}")
        if not enabled:
            for device_id, card in self.device_cards.items():
                if canonical_port(card.device.port) not in self._port_auto_flash:
                    self._cancel_auto_flash(device_id)
                    if card._last_command_meta.get("automatic_flash"):
                        self._cancel_retry(device_id)
        else:
            for cycle in self._auto_flash_cycles.values():
                cycle.stopped = False
        self._sync_removal_monitors()

    def _start_process(
        self,
        card: DeviceCard,
        command: list[str],
        busy_text: str,
        active_action: str | None = None,
        display_command: str | None = None,
        backend_text: str | None = None,
        _is_retry: bool = False,
        expected_chip: str | None = None,
        automatic_flash: bool = False,
    ) -> None:
        if self.device_cards.get(card.device.device_id) is not card or not card.device.connected:
            return
        if self._port_registry.is_blocked(card.device):
            self._sync_device_policy(card.device.device_id)
            return
        if automatic_flash and self._waiting_auto_flash_cycle(card.device) is not None:
            return
        if card.process is not None:
            QMessageBox.information(
                self, "提示", f"{card.device.port} 当前已有任务在运行。"
            )
            return
        if not automatic_flash:
            for key, cycle in self._auto_flash_cycles.items():
                if cycle.device_id == card.device.device_id or canonical_port(cycle.port) == canonical_port(card.device.port):
                    probe = self._chip_probes.pop(key, None)
                    if probe is not None:
                        probe.cancel()
        self._cancel_retry(card.device.device_id)
        if not _is_retry:
            card._auto_retry_count = 0
        card._stop_requested = False
        card._last_command = list(command)
        card._last_command_meta = {
            "busy_text": busy_text,
            "active_action": active_action,
            "display_command": display_command,
            "backend_text": backend_text,
            "expected_chip": expected_chip,
            "automatic_flash": automatic_flash,
            "auto_generation": self._auto_flash_generation,
            "port_generation": self._port_auto_generations.get(canonical_port(card.device.port), 0),
        }
        lease = self._port_registry.acquire(
            card.device.port,
            owner=f"flash:{card.device.device_id}",
            purpose="烧录台任务",
        )
        if lease is None:
            if automatic_flash and self._automatic_retry_allowed(card):
                self._queue_retry(card, card.device.device_id, list(command), dict(card._last_command_meta),
                                  "串口被占用", AUTO_RETRY_DELAY_MS)
                return
            if _is_retry:
                card.set_result_state("重试失败：串口被占用", "error")
                self._update_stats()
            claim = self._port_registry.claim_for(card.device.port)
            detail = f"，当前用途：{claim.purpose}" if claim is not None else ""
            QMessageBox.information(
                self,
                "串口被占用",
                f"{card.device.port} 正由其他工作台使用{detail}。",
            )
            return
        self._device_port_leases[card.device.device_id] = lease
        if active_action == "flash":
            firmware = []
            try:
                offset = command.index("write-flash") + 1
                firmware = [command[i + 1] for i in range(offset, len(command) - 1)
                            if re.fullmatch(r"0[xX][0-9a-fA-F]+", command[i])]
            except ValueError:
                pass
            timer = FlashRunTimer(card.device.port, firmware)
            self._active_flash_runs[card.device.device_id] = timer
            self._save_flash_history(timer.snapshot())
            self._refresh_flash_history()
        card.append_log("=" * 72)
        card.append_log("命令: " + (display_command or subprocess.list2cmdline(command)))
        card.append_log(f"工作目录: {TOOL_DIR}")
        if backend_text is None:
            if _FROZEN:
                backend_text = "内置 EXE 分发入口"
            elif _local_esptool_available():
                backend_text = "本地 esptool 模块"
            else:
                backend_text = "当前 Python 环境模块"
        card.append_log(f"后端: {backend_text}")
        process = QProcess(self)
        card.process = process
        process.setProgram(command[0])
        process.setArguments(command[1:])
        process.setWorkingDirectory(str(TOOL_DIR))
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        env = QProcessEnvironment.systemEnvironment()
        _inject_local_esptool_pythonpath(env)
        env.insert("PYTHONUTF8", "1")
        # Do not inherit an automatic deadline into manual/eFuse workers.
        env.remove(AUTO_DETECT_TIMEOUT_ENV)
        if automatic_flash:
            env.insert(AUTO_DETECT_TIMEOUT_ENV, str(AUTO_DETECT_TIMEOUT_SECONDS))
        process.setProcessEnvironment(env)
        process.readyRead.connect(
            lambda did=card.device.device_id, p=process: self._read_process_output(did, p)
        )
        process.finished.connect(
            lambda exit_code,
            exit_status,
            did=card.device.device_id, p=process: self._process_finished(did, exit_code, exit_status, p)
        )
        process.errorOccurred.connect(
            lambda error, did=card.device.device_id, p=process: self._process_error(did, error, p)
        )
        card.set_running_state(busy_text, True, active_action=active_action)
        initial_stage_text = ""
        if "read-flash" in command or "read_flash" in command:
            initial_stage_text = "准备导出 Flash"
        elif "write-flash" in command:
            initial_stage_text = "准备连接设备"
        elif is_erase_flash_command(command):
            initial_stage_text = "准备擦除 Flash"
        elif "reset-chip" in command or (len(command) > 0 and command[-1] == "run"):
            initial_stage_text = "准备复位设备"
        if initial_stage_text:
            card.set_stage_text(initial_stage_text)
            card.log_stage(initial_stage_text)
        self.status_label.setText(f"状态: {card.device.port} {busy_text}")
        card.append_log("[状态] 正在启动进程...")
        process.started.connect(
            lambda did=card.device.device_id, p=process: self._process_started(did, p)
        )
        self._update_stats()
        process.start()

    def _process_started(self, device_id: str, process: QProcess) -> None:
        card = self.device_cards.get(device_id)
        if card is not None and card.process is process:
            card.append_log(f"[状态] 进程已启动，PID: {process.processId()}")
            card.append_log("[状态] 等待工具输出...")

    def _read_process_output(self, device_id: str, expected_process: QProcess | None = None) -> None:
        card = self.device_cards.get(device_id)
        if card is None or card.process is None:
            return
        if expected_process is not None and card.process is not expected_process:
            return
        data = card._output_decoder.decode(bytes(card.process.readAll()))
        if data:
            self._handle_process_output_chunk(card, data)

    def _handle_process_output_chunk(self, card: DeviceCard, chunk: str) -> None:
        normalized = chunk.replace("\r\n", "\n").replace("\r", "\n")
        card._process_output_buffer += normalized
        lines = card._process_output_buffer.split("\n")
        card._process_output_buffer = lines.pop()
        for line in lines:
            self._handle_process_output_line(card, line)

    def _flush_process_output_buffer(self, card: DeviceCard) -> None:
        tail = card._output_decoder.decode(b"", final=True)
        if tail:
            self._handle_process_output_chunk(card, tail)
        if card._process_output_buffer:
            remaining = card._process_output_buffer
            card._process_output_buffer = ""
            self._handle_process_output_line(card, remaining)

    def _handle_process_output_line(self, card: DeviceCard, line: str) -> None:
        if line.startswith(_INTERNAL_WORKER_EVENT_PREFIX):
            payload = line[len(_INTERNAL_WORKER_EVENT_PREFIX):]
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                card.append_log(line)
                self._update_progress_from_output(card, line)
                return
            if isinstance(event, dict):
                self._handle_worker_event(card, event)
            else:
                card.append_log(line)
            return
        card._operation_output = (card._operation_output + line + "\n")[-262144:]
        card.append_log(line)
        self._update_progress_from_output(card, line)

    def _handle_worker_event(self, card: DeviceCard, event: dict[str, object]) -> None:
        event_type = str(event.get("type", ""))
        if event_type == "phase":
            timer = self._active_flash_runs.get(card.device.device_id)
            if timer is not None:
                self._observe_flash_information(card)
                timer.switch(str(event.get("phase", "")), event.get("elapsed_ms"))
                self._save_flash_history(timer.snapshot())
                self._refresh_flash_history()
            return
        if event_type == "log":
            text = str(event.get("text", ""))
            card._operation_output = (card._operation_output + text + "\n")[-262144:]
            card.append_log(text)
            self._update_progress_from_output(card, text)
            return
        if event_type == "progress":
            try:
                percent = max(0, min(100, int(event.get("percent", 0) or 0)))
            except (ValueError, TypeError, OverflowError):
                return
            prefix = str(event.get("prefix", "") or "执行中")
            suffix = str(event.get("suffix", "") or "")
            if "reading from" in prefix.lower():
                prefix = "正在导出 Flash"
            progress_text = " ".join(part for part in [prefix.strip(), f"{percent}%", suffix.strip()] if part)
            card.set_progress(percent, progress_text)
            return
        if event_type == "fatal":
            text = str(event.get("text", ""))
            if text:
                card._operation_output = (card._operation_output + text + "\n")[-262144:]
                card.append_log(text)
            return

    def _update_progress_from_output(self, card: DeviceCard, text: str) -> None:
        lower_text = text.lower()

        stage_patterns = [
            (r"serial port", "串口连接中"),
            (r"connecting", "正在连接设备"),
            (r"chip is", "已识别芯片"),
            (r"detecting chip type", "正在识别芯片"),
            (r"features:", "正在读取芯片特性"),
            (r"changing baud rate", "正在切换波特率"),
            (r"reading from", "正在导出 Flash"),
            (r"read \d+ bytes from", "导出完成"),
            (r"erasing flash", "正在擦除 Flash"),
            (r"erase completed", "擦除完成"),
            (r"flash will be erased", "准备擦除目标区域"),
            (r"writing at", "正在写入 Flash"),
            (r"wrote", "写入完成，等待校验"),
            (r"hash of data verified", "校验成功"),
            (r"hard resetting via rts pin", "正在复位设备"),
        ]

        stage_text = None
        for pattern, label in stage_patterns:
            if re.search(pattern, lower_text):
                stage_text = label

        matches = re.findall(r"(\d+)%", text)
        if matches:
            try:
                percent = int(matches[-1])
            except ValueError:
                percent = None
            if percent is not None:
                if stage_text:
                    card.log_stage(stage_text)
                prefix = stage_text or "执行中"
                card.set_progress(percent, f"{prefix} {percent}%")
                return

        if stage_text:
            card.log_stage(stage_text)
            current = card.progress_bar.value()
            if stage_text in {"正在连接设备", "串口连接中"}:
                card.set_progress(max(current, 3), stage_text)
            elif stage_text in {"正在识别芯片", "已识别芯片", "正在读取芯片特性"}:
                card.set_progress(max(current, 8), stage_text)
            elif stage_text in {"准备擦除 Flash", "准备擦除目标区域", "正在擦除 Flash"}:
                card.set_progress(max(current, 15), stage_text)
            elif stage_text == "正在导出 Flash":
                card.set_progress(max(current, 15), stage_text)
            elif stage_text in {"擦除完成", "正在写入 Flash"}:
                card.set_progress(max(current, 55), stage_text)
            elif stage_text in {"写入完成，等待校验", "校验成功", "导出完成"}:
                card.set_progress(max(current, 92), stage_text)
            elif stage_text == "正在复位设备":
                card.set_progress(max(current, 97), stage_text)
            else:
                card.set_stage_text(stage_text)

    def _process_finished(
        self, device_id: str, exit_code: int, _exit_status: QProcess.ExitStatus,
        expected_process: QProcess | None = None,
    ) -> None:
        card = self.device_cards.get(device_id)
        if card is None or card.process is None:
            return
        if expected_process is not None and card.process is not expected_process:
            return
        self._read_process_output(device_id)
        self._flush_process_output_buffer(card)
        card.append_log(f"[状态] 进程已结束，退出码: {exit_code}")
        result = "stopped" if card._stop_requested else "success" if exit_code == 0 and _exit_status == QProcess.ExitStatus.NormalExit else "failed"
        self._finish_flash_history(card, result)
        if card._stop_requested:
            card.set_result_state("已停止", "error")
        elif exit_code == 0 and _exit_status == QProcess.ExitStatus.NormalExit:
            card.append_log("任务完成。")
            success_text = (
                "导出成功"
                if card._last_command_meta.get("active_action") == "export"
                else "执行成功"
            )
            card.set_result_state(success_text, "success")
            self._update_device_info_from_log(card, device_id)
        else:
            if self._try_auto_retry(card, device_id):
                return
            card.append_log(f"任务失败，退出码: {exit_code}")
            card.set_result_state(f"执行失败({exit_code})", "error")
        self._update_stats()
        self.status_label.setText(f"状态: {card.device.port} 任务结束")
        self._cleanup_process(device_id)
        if (not card._stop_requested and exit_code == 0
                and _exit_status == QProcess.ExitStatus.NormalExit
                and card._last_command_meta.get("automatic_flash")
                and card._last_command_meta.get("active_action") == "flash"):
            self._begin_auto_flash_removal_wait(card)

    def _process_error(
        self, device_id: str, error: QProcess.ProcessError,
        expected_process: QProcess | None = None,
    ) -> None:
        card = self.device_cards.get(device_id)
        if card is None or card.process is None:
            return
        if expected_process is not None and card.process is not expected_process:
            return
        card.append_log(f"[状态] 进程错误事件: {error}")
        card.append_log(f"进程错误: {error}")
        self.status_label.setText(f"状态: {card.device.port} 发生进程错误")
        # Crashed emits finished next; I/O errors may leave the process alive.
        # Keep its lease and stop button until its actual terminal event.
        if error == QProcess.ProcessError.FailedToStart:
            self._finish_flash_history(card, "failed")
            if card._last_command_meta.get("automatic_flash") and self._try_auto_retry(card, device_id):
                return
            card.set_result_state("启动失败", "error")
            self._cleanup_process(device_id)

    def stop_process(self, device_id: str) -> bool:
        self._cancel_auto_flash(device_id)
        for cycle in self._auto_flash_cycles.values():
            if cycle.device_id == device_id:
                cycle.stopped = True
        self._sync_removal_monitors()
        card = self.device_cards.get(device_id)
        if card is not None:
            card._stop_requested = True
        if self._cancel_retry(device_id) and card is not None:
            card.set_result_state("已停止", "error")
            self._update_stats()
        if card is None or card.process is None:
            return True
        self._acknowledge_device(device_id)
        card.append_log("用户请求停止任务。")
        card._stop_requested = True
        process = card.process
        process.kill()
        if (process.state() != QProcess.ProcessState.NotRunning
                and not process.waitForFinished(1500)):
            card.append_log("进程未在安全等待时间内结束，串口仍保持锁定。")
            card.set_result_state("停止超时", "error")
            self.status_label.setText(f"状态: {card.device.port} 停止超时")
            return False
        card.set_result_state("已停止", "error")
        self._update_stats()
        self.status_label.setText(f"状态: {card.device.port} 已停止")
        self._cleanup_process(device_id)
        return True

    def _open_efuse_dialog(self, device_id: str, preset: tuple[str, str] | None = None) -> None:
        info = self.device_infos.get(device_id)
        if info is not None and self._port_registry.is_blocked(info):
            return
        info = self.device_infos.get(device_id)
        if info is None or not info.connected:
            return
        baud = self.baud_edit.currentText().strip()
        if not re.fullmatch(r"[0-9]+", baud) or not 0 < int(baud) <= 0x7FFFFFFF:
            QMessageBox.warning(self, "提示", "公共波特率必须是有效的正整数。")
            return
        self._acknowledge_device(device_id)
        lease = self._port_registry.acquire(
            info.port,
            owner=f"efuse-dialog:{device_id}",
            purpose="单设备 eFuse",
        )
        if lease is None:
            claim = self._port_registry.claim_for(info.port)
            detail = f"（{claim.purpose}）" if claim is not None else ""
            QMessageBox.information(self, "串口被占用", f"{info.port} 正在使用中{detail}。")
            return
        try:
            dlg = EFuseDialog(info, baud, parent=self)
            if preset is not None:
                dlg._apply_preset(*preset)
            dlg.exec()
        finally:
            lease.release()

    def _show_efuse_context_menu(self, device_id: str, pos) -> None:
        info = self.device_infos.get(device_id)
        if info is None:
            return
        chip_lower = (info.chip_name or "").lower()
        # 查找匹配当前芯片的预设列表（键为子串匹配）
        active_presets = next(
            (v for k, v in EFUSE_CHIP_PRESETS.items() if k in chip_lower), []
        )
        if not active_presets:
            return
        menu = QMenu(self)
        menu.setObjectName("efuseContextMenu")
        actions = []
        for label, name, value, desc in active_presets:
            act = menu.addAction(f"烧录 {name}（{label}）")
            actions.append((act, label, name, value, desc))
        card = self.device_cards.get(device_id)
        sender_btn = card.efuse_button if card else None
        global_pos = sender_btn.mapToGlobal(pos) if sender_btn else self.mapToGlobal(pos)
        chosen = menu.exec(global_pos)
        for act, label, name, value, desc in actions:
            if chosen is act:
                self._burn_efuse_preset(device_id, efuse_name=name, value=value, label=label, description=desc)
                break

    def _burn_efuse_preset(
        self, device_id: str, efuse_name: str, value: str, label: str, description: str = ""
    ) -> None:
        # Use the dialog's confirmation and irreversible-operation protection.
        self._open_efuse_dialog(device_id, preset=(efuse_name, value))

    def _cancel_retry(self, device_id: str) -> bool:
        timer = self._pending_retries.pop(device_id, None)
        if timer is None:
            return False
        timer.stop()
        timer.deleteLater()
        card = self.device_cards.get(device_id)
        if card is not None and card.process is None:
            card.set_result_state("已取消重试", "error")
        self._update_stats()
        return True

    def _automatic_retry_allowed(self, card: DeviceCard) -> bool:
        meta = card._last_command_meta
        key = canonical_port(card.device.port)
        return bool(
            meta.get("automatic_flash") and meta.get("active_action") == "flash"
            and not card._stop_requested and card.device.connected
            and not self._port_registry.is_blocked(card.device)
            and self._waiting_auto_flash_cycle(card.device) is None
            and self._auto_flash_enabled(card.device.port)
            and (meta.get("auto_generation") == self._auto_flash_generation
                 or key in self._port_auto_flash)
            and meta.get("port_generation") == self._port_auto_generations.get(key, 0)
        )

    def _try_auto_retry(self, card: DeviceCard, device_id: str) -> bool:
        """Retry automatic flash failures; retain the manual chip correction rule."""
        if card._stop_requested or not card.device.connected or self._port_registry.is_blocked(card.device):
            return False
        automatic = bool(card._last_command_meta.get("automatic_flash"))
        if automatic and not self._automatic_retry_allowed(card):
            return False
        if not automatic and card._auto_retry_count >= 1:
            return False
        chip_match = re.search(r"This chip is ([\w\-]+), not", card._operation_output)
        if chip_match and card._last_command_meta.get("expected_chip"):
            # An imported build's target is immutable, even in automatic mode.
            return False
        if not automatic and not chip_match:
            return False
        new_cmd = list(card._last_command)
        meta = dict(card._last_command_meta)
        reason = "本次自动烧录失败"
        if chip_match:
            try:
                chip_idx = new_cmd.index("--chip")
            except ValueError:
                return False
            actual_chip = chip_match.group(1).lower().replace("-", "")
            if chip_idx + 1 >= len(new_cmd) or actual_chip == new_cmd[chip_idx + 1]:
                return False
            new_cmd[chip_idx + 1] = actual_chip
            if meta.get("display_command"):
                meta["display_command"] = re.sub(r"--chip\s+\S+", f"--chip {actual_chip}", meta["display_command"])
            card.device.chip_name = chip_match.group(1)
            info = self.device_infos.get(device_id)
            if info is not None:
                info.chip_name = chip_match.group(1)
            card.update_device(card.device)
            reason = f"检测到实际芯片 {chip_match.group(1)}，切换 --chip {actual_chip}"
        card._auto_retry_count += 1
        self._queue_retry(card, device_id, new_cmd, meta, reason,
                          AUTO_RETRY_DELAY_MS if automatic else 300)
        return True

    def _queue_retry(self, card: DeviceCard, device_id: str, command: list[str],
                     meta: dict, reason: str, delay_ms: int) -> None:
        self._cancel_retry(device_id)
        self._cleanup_process(device_id)
        wait_text = f"失败，{delay_ms / 1000:g} 秒后重试"
        card.append_log(f"[自动重试] {reason}；{delay_ms / 1000:g} 秒后重试，可点击停止取消。")
        card.set_running_state(wait_text, True, active_action=meta.get("active_action"))
        card.set_stage_text(wait_text)
        self.status_label.setText(f"状态: {card.device.port} {wait_text}")
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._pending_retries[device_id] = timer

        def retry() -> None:
            if self._pending_retries.get(device_id) is not timer:
                return
            self._cancel_retry(device_id)
            if (self.device_cards.get(device_id) is not card or not card.device.connected
                    or card._stop_requested or self._port_registry.is_blocked(card.device)
                    or (meta.get("automatic_flash") and not self._automatic_retry_allowed(card))):
                return
            self._start_process(
                card, command, meta.get("busy_text", "重试中"),
                active_action=meta.get("active_action"),
                display_command=meta.get("display_command"),
                backend_text=meta.get("backend_text"),
                expected_chip=meta.get("expected_chip"),
                automatic_flash=bool(meta.get("automatic_flash")),
                _is_retry=True,
            )

        timer.timeout.connect(retry)
        timer.start(delay_ms)
        self._update_stats()

    def _update_device_info_from_log(self, card: DeviceCard, device_id: str) -> None:
        """重试成功后从日志文本中解析完整芯片信息并刷新卡片。"""
        log_text = card._operation_output
        info = self.device_infos.get(device_id)
        if info is None:
            return
        chip = self._extract_with_patterns(
            log_text,
            [
                r"Chip type:\s+(.+)",
                r"Chip is\s+(.+)",
                r"Connected to\s+(ESP[\w\-]+(?:\s+\([^)]+\))*)",
            ],
        )
        if chip:
            info.chip_name = chip.strip().rstrip(":")
        features = self._extract_with_patterns(log_text, [r"Features:\s*(.+)"])
        if features:
            info.features = features.strip()
        mac = self._extract_with_patterns(
            log_text, [r"BASE MAC:\s*([0-9a-fA-F:]+)", r"\bMAC:\s*([0-9a-fA-F:]+)"]
        )
        if mac:
            info.mac = mac.strip()
        # Flash: \u4f18\u5148\u4ece Features \u884c\u63d0\u53d6 Embedded Flash\uff0c\u5176\u6b21\u518d\u7528 Detected flash size
        flash = self._extract_with_patterns(
            log_text,
            [r"Detected flash size:\s*(.+)", r"Embedded Flash\s+([\w\-]+)"],
        )
        if flash:
            info.flash_size = flash.strip()
        crystal = self._extract_with_patterns(
            log_text, [r"Crystal frequency:\s*(.+)", r"Crystal is\s+(.+)"]
        )
        if crystal:
            info.crystal = crystal.strip()
        card.update_device(info)
        card.append_log(f"[设备信息] 已更新芯片信息: {info.chip_name}")

    def _cleanup_process(self, device_id: str) -> None:
        card = self.device_cards.get(device_id)
        if card is not None:
            self._finish_flash_history(card, "stopped" if card._stop_requested else "failed")
        if card is not None and card.process is not None:
            card.process.deleteLater()
            card.process = None
        lease = self._device_port_leases.pop(device_id, None)
        if lease is not None:
            lease.release()
        self._update_stats()

    def _adjust_card_scale(self, delta: float) -> None:
        new_scale = max(0.9, min(5.0, self._card_scale + delta))
        if new_scale != self._card_scale:
            self._card_scale = new_scale
            self._apply_card_scale()

    def _set_card_scale(self, scale: float) -> None:
        self._card_scale = scale
        self._apply_card_scale()

    def _apply_card_scale(self) -> None:
        for card in self.device_cards.values():
            card.apply_scale(self._card_scale)

    def eventFilter(self, source, event):
        if (event.type() == QEvent.Type.Wheel
                and self.page_stack.currentIndex() == 0
                and isinstance(source, QWidget)
                and self.scroll_area.isAncestorOf(source)):
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                delta = event.angleDelta().y()
                if delta:
                    self._adjust_card_scale(0.05 if delta > 0 else -0.05)
                    return True
        return super().eventFilter(source, event)

    def _active_work_count(self) -> int:
        running = sum(c.process is not None or did in self._pending_retries for did, c in self.device_cards.items())
        return (
            running
            + self._efuse_batch_widget.active_task_count()
            + self._verify_widget.active_task_count()
            + self._terminal_widget.active_connection_count()
            + int(self._merge_split_widget.has_active_device_read())
            + int(self._merge_split_widget.has_active_merge())
        )

    def _update_blocked_reason(self) -> str:
        if self._efuse_batch_widget.has_irreversible_operation():
            return "请等待 eFuse 操作或结果验证完成后再更新。"
        active = self._active_work_count()
        if active:
            return f"还有 {active} 个任务或串口连接。请完成任务并断开连接后再更新。"
        return ""

    def closeEvent(self, event) -> None:
        update = self._prepared_update
        if update is not None:
            self._update_close_error = self._update_blocked_reason()
            if self._update_close_error:
                event.ignore()
                return
        else:
            if self._efuse_batch_widget.has_irreversible_operation():
                QMessageBox.warning(
                    self,
                    "eFuse 操作尚未完成",
                    "设备正在执行不可逆 eFuse 烧录或结果验证。为避免设备状态未知，"
                    "请等待任务完成后再退出。",
                )
                event.ignore()
                return
            total_active = self._active_work_count()
            if total_active:
                reply = QMessageBox.question(
                    self,
                    "确认退出",
                    f"有 {total_active} 个串口任务或连接仍在运行，确定停止并退出吗？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    event.ignore()
                    return
        main_stopped = self.stop_all_devices()
        self._efuse_batch_widget._stop_all()
        verify_stopped = self._verify_widget.shutdown()
        terminal_stopped = self._terminal_widget.shutdown()
        split_stopped = self._merge_split_widget.shutdown()
        if not (main_stopped and verify_stopped and terminal_stopped and split_stopped):
            if update is not None:
                self._update_close_error = "后台任务尚未退出，请稍后重试更新。"
            else:
                QMessageBox.warning(
                    self,
                    "后台任务尚未退出",
                    "仍有后台串口线程或进程未在安全等待时间内结束，请稍后重试退出。",
                )
            event.ignore()
            return
        if update is not None:
            try:
                update.commit()
            except (OSError, UpdateError):
                self._update_close_error = "无法交接给 Windows 更新程序，请重试。"
                event.ignore()
                return
        super().closeEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            key = event.key()
            if key in (Qt.Key.Key_Equal, Qt.Key.Key_Plus):
                self._adjust_card_scale(0.1)
                return
            elif key == Qt.Key.Key_Minus:
                self._adjust_card_scale(-0.1)
                return
            elif key == Qt.Key.Key_0:
                self._set_card_scale(1.0)
                return
        super().keyPressEvent(event)


def main() -> int:
    # Windows: 设置 AppUserModelID，使开始菜单/任务栏使用本应用图标
    # 必须在 QApplication 创建之前调用，否则 Windows 会将进程归入 Python 分组
    if sys.platform == "win32":
        import ctypes
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "onexs.otool_esptool_ui"
            )
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    # PyInstaller onefile: 打包资源解压到 sys._MEIPASS，而非 TOOL_DIR（EXE 目录）
    _meipass = getattr(sys, "_MEIPASS", None)
    _ico_path = (Path(_meipass) if _meipass else TOOL_DIR) / "logo_all_size.ico"
    _qicon = QIcon(str(_ico_path)) if _ico_path.exists() else None
    if _qicon:
        app.setWindowIcon(_qicon)
    window = OtoolEsptoolUI()
    if _qicon:
        window.setWindowIcon(_qicon)

    # 处理 --tab N 参数（从 Jump List 任务启动时，在 show() 前设置，避免页面闪烁）
    if "--tab" in sys.argv:
        try:
            _tab_idx = int(sys.argv[sys.argv.index("--tab") + 1])
            window.tab_switcher.set_current(_tab_idx, animated=False)
        except (ValueError, IndexError):
            pass

    _terminal_mode = terminal_mode_from_argv(sys.argv)
    if _terminal_mode is not None:
        window._terminal_widget.set_mode(_terminal_mode)

    screen = app.primaryScreen()
    if screen is not None:
        available = screen.availableGeometry().size() - QSize(24, 48)
        window.resize(window.size().boundedTo(available))

    # Windows Jump List：向任务栏注册快捷任务（任务对应 --tab 参数切换页面）
    setup_jump_list(
        app_id="onexs.otool_esptool_ui",
        exe_path=sys.executable,
        tasks=list(JUMP_LIST_TASKS),
        script_path=TOOL_DIR / "otool_esptool_ui.py",
        icon_path=None if _FROZEN else _ico_path,
    )

    # Windows 11: Qt 的 setWindowIcon 在某些情况下不发送 WM_SETICON。
    # 用 LoadImageW + SendMessageW 直接写入窗口句柄，确保任务栏/开始菜单显示正确图标。
    if sys.platform == "win32" and _ico_path.exists():
        try:
            import ctypes
            import ctypes.wintypes
            _WM_SETICON = 0x0080
            _ICON_SMALL = 0
            _ICON_BIG = 1
            _IMAGE_ICON = 1
            _LR_LOADFROMFILE = 0x0010
            _LR_DEFAULTSIZE = 0x0040
            _hwnd = int(window.winId())
            _hicon_big = ctypes.windll.user32.LoadImageW(
                None, str(_ico_path), _IMAGE_ICON, 0, 0,
                _LR_LOADFROMFILE | _LR_DEFAULTSIZE,
            )
            _hicon_small = ctypes.windll.user32.LoadImageW(
                None, str(_ico_path), _IMAGE_ICON, 16, 16,
                _LR_LOADFROMFILE,
            )
            if _hicon_big:
                ctypes.windll.user32.SendMessageW(_hwnd, _WM_SETICON, _ICON_BIG, _hicon_big)
            if _hicon_small:
                ctypes.windll.user32.SendMessageW(_hwnd, _WM_SETICON, _ICON_SMALL, _hicon_small)
        except Exception:
            pass

    window.show_for_startup()
    return app.exec()
