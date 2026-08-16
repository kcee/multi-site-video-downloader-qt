from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QTimer, QUrl, QStandardPaths
from PySide6.QtGui import QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .manager import TaskManager
from .models import DownloadTask, TaskPhase, TaskState, TERMINAL_STATES
from .persistence import TaskStore
from .providers.registry import ProviderRegistry


STATE_TEXT = {
    TaskState.QUEUED: "排隊中",
    TaskState.RUNNING: "執行中",
    TaskState.PAUSING: "暫停處理中",
    TaskState.CANCELING: "取消處理中",
    TaskState.PAUSED: "已暫停",
    TaskState.RETRY_WAIT: "等待重試",
    TaskState.COMPLETED: "已完成",
    TaskState.SKIPPED: "已存在，略過",
    TaskState.FAILED: "失敗",
    TaskState.CANCELED: "已取消",
}
PHASE_TEXT = {
    TaskPhase.NONE: "",
    TaskPhase.CHECKING: "檢查結果",
    TaskPhase.RESOLVING: "解析來源",
    TaskPhase.DOWNLOADING: "下載",
    TaskPhase.MERGING: "合併",
    TaskPhase.CLEANING: "清理",
}


def format_bytes(value: float) -> str:
    for suffix, scale in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if value >= scale:
            return f"{value / scale:.2f} {suffix}"
    return f"{int(value)} B"


def format_duration(seconds: float) -> str:
    if seconds <= 0:
        return "—"
    total = int(seconds + 0.5)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


@dataclass
class RowControls:
    progress: QProgressBar
    status: QTableWidgetItem
    speed: QTableWidgetItem
    output: QTableWidgetItem
    start_pause: QPushButton
    cancel: QPushButton
    remove: QPushButton
    open_folder: QPushButton


class MainWindow(QMainWindow):
    def __init__(
        self, registry: ProviderRegistry, manager: TaskManager, settings: QSettings
    ) -> None:
        super().__init__()
        self.registry = registry
        self.manager = manager
        self.settings = settings
        self.rows: dict[str, int] = {}
        self.controls: dict[str, RowControls] = {}
        self.setWindowTitle("Multi-site Video Downloader Qt")
        self.resize(1260, 760)
        self._closing = False

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        input_group = QGroupBox("新增下載任務（每行一個網址）")
        input_layout = QGridLayout(input_group)
        self.url_input = QPlainTextEdit()
        self.url_input.setPlaceholderText(
            "https://missav.ai/...\nhttps://123av.com/en/v/..."
        )
        self.url_input.setMaximumHeight(82)
        self.output_edit = QLineEdit(
            self.settings.value(
                "output_root", str(Path.home() / "Downloads"), type=str
            )
        )
        browse = QPushButton("選擇資料夾")
        browse.clicked.connect(self._browse_output)
        add = QPushButton("加入任務")
        add.clicked.connect(self._add_tasks)
        input_layout.addWidget(self.url_input, 0, 0, 1, 3)
        input_layout.addWidget(QLabel("結果存放資料夾"), 1, 0)
        input_layout.addWidget(self.output_edit, 1, 1)
        input_layout.addWidget(browse, 1, 2)
        input_layout.addWidget(add, 2, 2)
        root.addWidget(input_group)

        limit_group = QGroupBox("同時執行數量")
        limit_layout = QHBoxLayout(limit_group)
        self.global_limit = QSpinBox()
        self.global_limit.setRange(1, 32)
        self.global_limit.setValue(
            self.settings.value("limits/global", 2, type=int)
        )
        self.global_limit.valueChanged.connect(self._limits_changed)
        limit_layout.addWidget(QLabel("整體最多"))
        limit_layout.addWidget(self.global_limit)
        self.provider_spins: dict[str, QSpinBox] = {}
        for provider in registry.providers.values():
            spin = QSpinBox()
            spin.setRange(0, 32)
            spin.setSpecialValueText("停用")
            spin.setValue(
                self.settings.value(
                    f"limits/{provider.provider_id}",
                    provider.default_limit,
                    type=int,
                )
            )
            spin.valueChanged.connect(self._limits_changed)
            self.provider_spins[provider.provider_id] = spin
            limit_layout.addSpacing(12)
            limit_layout.addWidget(QLabel(provider.display_name))
            limit_layout.addWidget(spin)
        start_all = QPushButton("全部啟動／恢復")
        start_all.clicked.connect(manager.start_all)
        pause_all = QPushButton("全部暫停")
        pause_all.clicked.connect(manager.pause_all)
        limit_layout.addStretch(1)
        limit_layout.addWidget(start_all)
        limit_layout.addWidget(pause_all)
        root.addWidget(limit_group)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["網站／網址", "狀態", "進度", "速度／剩餘", "控制", "結果", "資料夾"]
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        root.addWidget(self.table, stretch=2)

        log_group = QGroupBox("選取任務的紀錄")
        log_layout = QVBoxLayout(log_group)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        log_layout.addWidget(self.log)
        root.addWidget(log_group, stretch=1)

        manager.task_added.connect(self._add_row)
        manager.task_changed.connect(self._update_row)
        manager.task_removed.connect(self._remove_row)
        manager.log_added.connect(self._on_log)
        for task in manager.ordered_tasks():
            self._add_row(task.task_id)
        self._limits_changed()

        if registry.errors:
            details = "\n".join(
                f"{error.module}：{error.message}" for error in registry.errors
            )
            QMessageBox.warning(self, "網站模組載入警告", details)

    def _browse_output(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self, "選擇結果存放資料夾", self.output_edit.text()
        )
        if selected:
            self.output_edit.setText(selected)
            self.settings.setValue("output_root", selected)

    def _add_tasks(self) -> None:
        urls = [line.strip() for line in self.url_input.toPlainText().splitlines()]
        urls = [url for url in urls if url]
        if not urls:
            QMessageBox.information(self, "新增任務", "請輸入至少一個網址")
            return
        output = Path(self.output_edit.text().strip() or ".")
        errors: list[str] = []
        for url in urls:
            try:
                self.manager.add_task(url, output)
            except Exception as exc:
                errors.append(f"{url}\n  {exc}")
        self.settings.setValue("output_root", str(output))
        if errors:
            QMessageBox.warning(self, "部分網址無法加入", "\n\n".join(errors))
        if len(errors) != len(urls):
            self.url_input.clear()

    def _limits_changed(self) -> None:
        per_site = {
            provider_id: spin.value()
            for provider_id, spin in self.provider_spins.items()
        }
        self.settings.setValue("limits/global", self.global_limit.value())
        for provider_id, value in per_site.items():
            self.settings.setValue(f"limits/{provider_id}", value)
        self.manager.set_limits(self.global_limit.value(), per_site)

    def _add_row(self, task_id: str) -> None:
        if task_id in self.rows:
            self._update_row(task_id)
            return
        task = self.manager.tasks[task_id]
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.rows[task_id] = row

        provider = self.registry.get(task.provider_id)
        url_item = QTableWidgetItem(f"{provider.display_name}\n{task.url}")
        url_item.setData(Qt.ItemDataRole.UserRole, task_id)
        url_item.setToolTip(task.url)
        status_item = QTableWidgetItem()
        speed_item = QTableWidgetItem()
        output_item = QTableWidgetItem()

        progress = QProgressBar()
        progress.setRange(0, 1000)
        progress.setValue(0)
        progress.setFormat("等待中")

        action_widget = QWidget()
        action_layout = QHBoxLayout(action_widget)
        action_layout.setContentsMargins(2, 2, 2, 2)
        start_pause = QPushButton()
        cancel = QPushButton("取消")
        remove = QPushButton("移除")
        action_layout.addWidget(start_pause)
        action_layout.addWidget(cancel)
        action_layout.addWidget(remove)
        start_pause.clicked.connect(
            lambda _checked=False, value=task_id: self._toggle_task(value)
        )
        cancel.clicked.connect(
            lambda _checked=False, value=task_id: self._cancel_task(value)
        )
        remove.clicked.connect(
            lambda _checked=False, value=task_id: self.manager.remove(value)
        )

        open_folder = QPushButton("開啟")
        open_folder.clicked.connect(
            lambda _checked=False, value=task_id: self._open_task_folder(value)
        )

        self.table.setItem(row, 0, url_item)
        self.table.setItem(row, 1, status_item)
        self.table.setCellWidget(row, 2, progress)
        self.table.setItem(row, 3, speed_item)
        self.table.setCellWidget(row, 4, action_widget)
        self.table.setItem(row, 5, output_item)
        self.table.setCellWidget(row, 6, open_folder)
        self.table.setRowHeight(row, 58)

        self.controls[task_id] = RowControls(
            progress,
            status_item,
            speed_item,
            output_item,
            start_pause,
            cancel,
            remove,
            open_folder,
        )
        self._update_row(task_id)

    def _update_row(self, task_id: str) -> None:
        task = self.manager.tasks.get(task_id)
        controls = self.controls.get(task_id)
        if task is None or controls is None:
            return
        state_text = STATE_TEXT[task.state]
        phase_text = PHASE_TEXT[task.phase]
        prefix = f"{state_text}／{phase_text}" if phase_text else state_text
        controls.status.setText(f"{prefix}\n{task.status_detail}".rstrip())
        controls.status.setToolTip(task.error or task.status_detail)

        if task.progress_total > 0:
            value = int(1000 * task.progress_done / task.progress_total)
            controls.progress.setRange(0, 1000)
            controls.progress.setValue(value)
            controls.progress.setFormat(
                f"{100 * task.progress_done / task.progress_total:.1f}% "
                f"({task.progress_done}/{task.progress_total})"
            )
        elif task.phase in {
            TaskPhase.CHECKING,
            TaskPhase.RESOLVING,
            TaskPhase.MERGING,
            TaskPhase.CLEANING,
        }:
            controls.progress.setRange(0, 0)
            controls.progress.setFormat(PHASE_TEXT[task.phase])
        else:
            controls.progress.setRange(0, 1000)
            controls.progress.setValue(1000 if task.state == TaskState.COMPLETED else 0)
            controls.progress.setFormat(
                (
                    "完成" if task.state == TaskState.COMPLETED
                    else "已略過" if task.state == TaskState.SKIPPED
                    else "等待中"
                )
            )

        speed = (
            f"{format_bytes(task.speed_bps)}/s\n剩餘 {format_duration(task.eta_seconds)}"
            if task.speed_bps > 0
            else "—"
        )
        controls.speed.setText(speed)
        controls.output.setText(task.final_path or task.output_root)
        controls.output.setToolTip(task.final_path or task.output_root)

        if task.state in {
            TaskState.RUNNING,
            TaskState.QUEUED,
            TaskState.RETRY_WAIT,
        }:
            controls.start_pause.setText("暫停")
            controls.start_pause.setEnabled(True)
        elif task.state in {TaskState.PAUSED, TaskState.CANCELED}:
            controls.start_pause.setText("啟動")
            controls.start_pause.setEnabled(True)
        elif task.state == TaskState.FAILED:
            controls.start_pause.setText("重試")
            controls.start_pause.setEnabled(True)
        else:
            controls.start_pause.setText("處理中" if task.state in {
                TaskState.PAUSING, TaskState.CANCELING
            } else "—")
            controls.start_pause.setEnabled(False)
        controls.cancel.setEnabled(task.state not in TERMINAL_STATES)
        controls.remove.setEnabled(
            task.state in TERMINAL_STATES or task.state == TaskState.PAUSED
        )

        selected = self._selected_task_id()
        if selected == task_id:
            self.log.setPlainText("\n".join(task.logs))
            self.log.verticalScrollBar().setValue(
                self.log.verticalScrollBar().maximum()
            )

    def _toggle_task(self, task_id: str) -> None:
        task = self.manager.tasks[task_id]
        if task.state in {
            TaskState.RUNNING,
            TaskState.QUEUED,
            TaskState.RETRY_WAIT,
        }:
            self.manager.pause(task_id)
        else:
            self.manager.start_or_resume(task_id)

    def _cancel_task(self, task_id: str) -> None:
        task = self.manager.tasks[task_id]
        answer = QMessageBox.question(
            self,
            "取消任務",
            f"確定取消這筆任務並清除它的暫存分片嗎？\n\n{task.url}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.manager.cancel(task_id)

    def _open_task_folder(self, task_id: str) -> None:
        task = self.manager.tasks[task_id]
        path = Path(task.final_path).parent if task.final_path else task.output_path
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _remove_row(self, task_id: str) -> None:
        row = self.rows.pop(task_id, None)
        self.controls.pop(task_id, None)
        if row is None:
            return
        self.table.removeRow(row)
        self.rows = {
            str(self.table.item(index, 0).data(Qt.ItemDataRole.UserRole)): index
            for index in range(self.table.rowCount())
        }
        self._selection_changed()

    def _selected_task_id(self) -> str | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return str(item.data(Qt.ItemDataRole.UserRole)) if item else None

    def _selection_changed(self) -> None:
        task_id = self._selected_task_id()
        task = self.manager.tasks.get(task_id or "")
        self.log.setPlainText("\n".join(task.logs) if task else "")

    def _on_log(self, task_id: str, line: str) -> None:
        if self._selected_task_id() == task_id:
            self.log.appendPlainText(line)

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self.manager.runtimes:
            event.accept()
            return
        if not self._closing:
            self._closing = True
            self.manager.pause_all()
            self.statusBar().showMessage(
                "正在讓執行中的任務停在安全位置，完成後會自動關閉…"
            )
            self.url_input.setEnabled(False)
        event.ignore()
        QTimer.singleShot(400, self._close_when_workers_stop)

    def _close_when_workers_stop(self) -> None:
        if self.manager.runtimes:
            QTimer.singleShot(400, self._close_when_workers_stop)
            return
        self.close()


def main() -> None:
    app = QApplication(sys.argv)
    app.setOrganizationName("kcee")
    app.setApplicationName("MultiSiteVideoDownloaderQt")
    settings = QSettings()

    registry = ProviderRegistry()
    registry.discover()
    if not registry.providers:
        QMessageBox.critical(None, "啟動失敗", "沒有任何可用的網站 Provider")
        raise SystemExit(1)

    app_data = Path(
        QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppDataLocation
        )
    )
    manager = TaskManager(registry, TaskStore(app_data / "tasks.json"))
    window = MainWindow(registry, manager, settings)
    window.show()
    raise SystemExit(app.exec())
