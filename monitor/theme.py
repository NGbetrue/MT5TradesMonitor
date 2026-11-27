"""本地绘制的窗口/托盘图标，以及适用于浅色监控台的全局 Qt 样式。"""

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontDatabase, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap


_STYLE = """
QMainWindow, QWidget#workspace, QDialog { background: #f4f7f8; }
QLabel { color: #203c47; }
QLabel#hint, QLabel#pageSubtitle { color: #506572; }
QLabel#hint { font-size: 12px; }
QLabel#pageTitle { color: #152f3a; font-size: 26px; font-weight: bold; }
QLabel#eyebrow { color: #24665f; font-size: 12px; font-weight: bold; }

QFrame#rail { background: #10373e; border: 0; }
QFrame#rail QLabel { color: #eef8f5; }
QLabel#brand { color: white; font-size: 18px; font-weight: bold; }
QLabel#brandMark { color: #d2fff2; background: #225455; border: 1px solid #306a68; border-radius: 8px; }
QLabel#railHint { color: #bed5d4; font-size: 12px; }
QLabel#machineName { font-weight: bold; }
QPushButton#nav {
    color: #e3eeed; background: transparent; text-align: left; padding: 8px 11px;
    border: 1px solid transparent; border-radius: 6px; min-height: 20px;
}
QPushButton#nav:hover { background: #204a50; color: white; }
QPushButton#nav:checked { color: white; background: #2d5a5f; border-left: 3px solid #83e1c6; padding-left: 9px; font-weight: bold; }
QPushButton#nav:focus { border: 1px solid #8cc5bd; }

QFrame#panel, QFrame#card { background: white; border: 1px solid #d4e1e3; border-radius: 9px; }

QPushButton {
    color: #22494e; background: white; border: 1px solid #b8cdd0;
    border-radius: 5px; min-height: 20px; padding: 4px 10px;
}
QPushButton:hover { background: #f0f8f7; border-color: #6f9b98; }
QPushButton:pressed { background: #d9ece7; }
QPushButton:focus { border-color: #16766d; }
QPushButton:checked { color: #135a50; background: #def0eb; border-color: #6ea79a; }
QPushButton#primary { color: white; background: #156b60; border-color: #156b60; font-weight: bold; }
QPushButton#primary:hover { background: #10584f; }
QPushButton#primary:pressed { background: #0c473e; }
QPushButton#primary:focus { border-color: #133e38; }
QPushButton:disabled, QPushButton#primary:disabled { color: #627177; background: #f1f4f4; border-color: #d5dfe0; }
QLineEdit, QComboBox, QPlainTextEdit, QTextEdit {
    color: #1a3741; background: white; border: 1px solid #b9c9ce; border-radius: 4px; padding: 5px 7px;
    selection-background-color: #c7e9df; selection-color: #103e36;
}
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus, QTextEdit:focus { border-color: #197b6e; }
QLineEdit:disabled, QComboBox:disabled { color: #647379; background: #f0f3f3; }
QCheckBox { color: #263f47; spacing: 5px; }
QCheckBox:disabled { color: #63727a; }

QTableView {
    color: #253f4a; background: white; alternate-background-color: #f8fafb;
    border: 1px solid #d8e2e5; border-radius: 5px; gridline-color: #e4ebed;
    selection-background-color: #d7eee8; selection-color: #123c43;
}
QTableView::item { padding: 2px 4px; border-bottom: 1px solid #e4ebeb; }
QTableView::item:selected { color: #133e43; background: #d7eee8; }
QTableView::item:focus { border: 1px solid #548f86; }
QHeaderView::section {
    color: #415d65; background: #eef4f4; font-size: 12px; font-weight: bold;
    padding: 5px 3px; border: 0; border-bottom: 1px solid #d3e1df;
}
QTableCornerButton::section { background: #eef4f4; border: 0; }
QTableView QLineEdit { padding: 3px 4px; min-height: 18px; }
QTableView QPushButton { min-height: 18px; padding: 3px 6px; }
QMenu { background: white; color: #203e45; border: 1px solid #c5d5d7; padding: 3px; }
QMenu::item { padding: 5px 17px; }
QMenu::item:selected { color: #133e39; background: #d7eee8; }
QToolTip { color: #f9ffff; background: #23444b; border: 1px solid #23444b; padding: 4px; }
"""


def apply_theme(app) -> None:
    app.setStyle("Fusion")
    palette = QPalette()
    for role, color in (
        (QPalette.ColorRole.Window, "#f4f7f8"), (QPalette.ColorRole.WindowText, "#203c47"),
        (QPalette.ColorRole.Base, "#ffffff"), (QPalette.ColorRole.AlternateBase, "#f8fafb"),
        (QPalette.ColorRole.Text, "#203c47"), (QPalette.ColorRole.Button, "#ffffff"),
        (QPalette.ColorRole.ButtonText, "#203c47"), (QPalette.ColorRole.Highlight, "#d7eee8"),
        (QPalette.ColorRole.HighlightedText, "#133e43"), (QPalette.ColorRole.PlaceholderText, "#61747c"),
        (QPalette.ColorRole.Link, "#146d60"), (QPalette.ColorRole.ToolTipBase, "#23444b"),
        (QPalette.ColorRole.ToolTipText, "#f9ffff"),
    ):
        palette.setColor(role, QColor(color))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#65747b"))
    app.setPalette(palette)
    installed = set(QFontDatabase.families())
    font = app.font()
    for family in ("Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC"):
        if family in installed:
            font.setFamily(family)
            break
    if font.pointSizeF() < 9.0:
        font.setPointSizeF(9.0)
    app.setFont(font)
    app.setStyleSheet(_STYLE)


def app_icon() -> QIcon:
    icon = QIcon()
    for size in (16, 20, 24, 32, 48, 64, 128):
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.scale(size / 32, size / 32)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#14584f"))
        painter.drawRoundedRect(QRectF(0.5, 0.5, 31, 31), 7, 7)
        stroke = QPen(QColor("#ddfff4"), 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(stroke)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        line = QPainterPath(QPointF(5.7, 19.6))
        for point in (QPointF(10.8, 19.6), QPointF(14.7, 9.8), QPointF(18.8, 22.8), QPointF(22.1, 14.1), QPointF(26.2, 14.1)):
            line.lineTo(point)
        painter.drawPath(line)
        painter.end()
        icon.addPixmap(pixmap)
    return icon
