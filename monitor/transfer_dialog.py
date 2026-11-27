"""配置文件选择；仅导入早期加密文件时才询问口令。"""

from pathlib import Path

from PySide6.QtCore import QStandardPaths
from PySide6.QtWidgets import QDialog, QFileDialog, QInputDialog, QLineEdit

from .transfer import TransferError


def desktop_directory():
    location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DesktopLocation)
    if location and Path(location).is_absolute():
        return Path(location)
    return Path.home() / 'Desktop'


def choose_file(parent, importing):
    desktop = desktop_directory()
    chooser = QFileDialog(parent, "导入配置" if importing else "导出 JSON 配置", str(desktop))
    try:
        if importing:
            chooser.setNameFilters(["监控配置 (*.json *.mt5cfg)", "JSON 配置 (*.json)", "旧版加密配置 (*.mt5cfg)", "所有文件 (*)"])
            chooser.setFileMode(QFileDialog.FileMode.ExistingFile)
        else:
            chooser.setNameFilter("JSON 配置 (*.json)")
            chooser.setDefaultSuffix("json")
            chooser.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        chooser.setDirectory(str(desktop))
        if not importing:
            chooser.selectFile("MT5TradesMonitor.json")
        if chooser.exec() != QDialog.DialogCode.Accepted:
            return None
        selected = chooser.selectedFiles()
        if len(selected) != 1 or not (selected[0] or '').strip():
            return None
        path = Path(selected[0])
        if not path.is_absolute() or not path.name:
            raise TransferError('未取得文件的完整路径，请重新选择。')
        if not importing and not path.suffix:
            path = path.with_suffix('.json')
            if path.exists():
                raise TransferError('同名 JSON 文件已存在。请在保存窗口填写含 .json 的完整文件名，以确认是否覆盖。')
        if path.suffix.lower() not in (('.json', '.mt5cfg') if importing else ('.json',)):
            raise TransferError('请选择 .json 或旧版 .mt5cfg 配置文件。' if importing else '请以 .json 扩展名保存。')
        return path
    finally:
        chooser.deleteLater()


def legacy_password(parent):
    password, accepted = QInputDialog.getText(parent, "导入旧版配置", "原迁移口令", QLineEdit.EchoMode.Password)
    return password if accepted else None
