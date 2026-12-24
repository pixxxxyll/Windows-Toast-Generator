"""
ToastGeneratorReal - build and send Windows toast notifications.

Install:  pip install PySide6-Fluent-Widgets windows-toasts pillow
Run:      python TOASTGEN.py

Optional files next to this script:
  icon.ico                  taskbar / app icon
  notification10_blank.svg  preview card background on Windows 10
  notification11_blank.svg  preview card background on Windows 11
"""

import json
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

from PIL import Image, ImageDraw
from PySide6.QtCore import QObject, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLayout,
    QPushButton, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel, CaptionLabel, CardWidget, ComboBox, FluentIcon as FIF,
    FluentWindow, InfoBar, InfoBarPosition, LineEdit, NavigationItemPosition,
    PrimaryPushButton, PushButton, ScrollArea, StrongBodyLabel, TextEdit, Theme,
    TitleLabel, setTheme,
)
from windows_toasts import (
    InteractableWindowsToaster, Toast, ToastButton, ToastDisplayImage, ToastImagePosition,
)

DEFAULT_APP_NAME = "Command Prompt"
DEFAULT_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\cmd.exe"
MIN_BUILD = 10240          # Windows 10 1507 and newer
WIN11_BUILD = 22000        # First Windows 11 build
HERO_SIZE = (728, 360)     # Hero banner at 200% scale (364x180 at 100%)
LOGO_SIZE = 96             # App logo at 200% scale (48x48 at 100%)
MIN_CROP = 24              # Smallest crop frame, in image pixels
ICON_PATH = Path(__file__).with_name("icon.ico")
BG_SVG_WIN10 = Path(__file__).with_name("notification10_blank.svg")
BG_SVG_WIN11 = Path(__file__).with_name("notification11_blank.svg")
OUT_DIR = Path(tempfile.gettempdir()) / "ToastGeneratorReal"

# Internal kind -> dropdown label. Both logo kinds go into the app-logo slot of the toast.
IMAGE_KINDS = ["none", "Inline", "Hero", "AppLogoCircle", "AppLogoSquare"]
IMAGE_LABELS = ["No image", "Inline image", "Hero image", "App logo (circle)", "App logo (square)"]
POSITIONS = {
    "Inline": ToastImagePosition.Inline,
    "Hero": ToastImagePosition.Hero,
    "AppLogoCircle": ToastImagePosition.AppLogo,
    "AppLogoSquare": ToastImagePosition.AppLogo,
}

PS_COMMAND = (
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
    "Get-StartApps | Sort-Object Name | Select-Object Name, AppID | ConvertTo-Json -Depth 2"
)


def preview_background_svg():
    """The preview card background that matches this Windows version."""
    if sys.getwindowsversion().build >= WIN11_BUILD:
        return BG_SVG_WIN11
    return BG_SVG_WIN10


def is_logo(kind):
    return kind in ("AppLogoCircle", "AppLogoSquare")


def is_crop_kind(kind):
    return kind == "Hero" or is_logo(kind)


def load_start_apps():
    """Installed apps as the Start menu sees them: [{'Name': ..., 'AppID': ...}, ...]."""
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", PS_COMMAND],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        raw = result.stdout.strip()
        data = json.loads(raw) if raw else []
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        data = []

    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        data = []

    apps = []
    for item in data:
        if isinstance(item, dict):
            name = str(item.get("Name", "")).strip()
            app_id = str(item.get("AppID", "")).strip()
            if name and app_id:
                apps.append({"Name": name, "AppID": app_id})

    apps.sort(key=lambda app: app["Name"].casefold())
    return apps or [{"Name": DEFAULT_APP_NAME, "AppID": DEFAULT_APP_ID}]


def center_crop(img, width, height):
    """Crop to the target aspect ratio around the middle, then resize."""
    target_ratio = width / height
    img_w, img_h = img.size
    if img_w / img_h > target_ratio:
        new_w = round(img_h * target_ratio)
        left = (img_w - new_w) // 2
        box = (left, 0, left + new_w, img_h)
    else:
        new_h = round(img_w / target_ratio)
        top = (img_h - new_h) // 2
        box = (0, top, img_w, top + new_h)
    return img.crop(box).resize((width, height), Image.Resampling.LANCZOS)


def square_logo(img, size):
    """Square-crop the middle and resize."""
    side = min(img.size)
    left = (img.width - side) // 2
    top = (img.height - side) // 2
    return img.crop((left, top, left + side, top + side)).resize((size, size), Image.Resampling.LANCZOS)


def circle_logo(img, size):
    """Square-crop the middle, then cut it into a circle with a transparent background."""
    square = square_logo(img, size)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    circle = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    circle.paste(square, (0, 0), mask)
    return circle


def render_image(path, kind, box=None):
    """
    Build the image for a Hero or app-logo slot.
    box is (x, y, w, h) in source-image pixels from the crop dialog; None means auto-crop.
    """
    img = Image.open(path).convert("RGBA")
    if box:
        x, y, w, h = box
        img = img.crop((x, y, x + w, y + h))
    if kind == "Hero":
        return center_crop(img, *HERO_SIZE)
    if kind == "AppLogoCircle":
        return circle_logo(img, LOGO_SIZE)
    return square_logo(img, LOGO_SIZE)


def pil_to_qpixmap(img):
    img = img.convert("RGBA")
    data = img.tobytes("raw", "RGBA")
    qimg = QImage(data, img.width, img.height, img.width * 4, QImage.Format_RGBA8888)
    return QPixmap.fromImage(qimg.copy())


class Bus(QObject):
    """Carries results from background threads back to the UI thread."""
    apps_loaded = Signal(object)
    status = Signal(str, str)   # message, level: "success" | "error" | "info"


class ToastPreview(QFrame):
    """Windows toast card. Background is the SVG for this Windows version, stretched to fit."""

    WIDTH = 380

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(self.WIDTH)

        self._svg = None
        svg_path = preview_background_svg()
        if svg_path.exists():
            renderer = QSvgRenderer(str(svg_path))
            if renderer.isValid():
                self._svg = renderer

        self.setStyleSheet(
            "QLabel { background: transparent; color: #f2f2f2; }"
            "QPushButton { background: #3b3b3b; color: #f2f2f2; border: none; "
            "border-radius: 4px; padding: 8px; font-size: 10pt; }"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 16)
        layout.setSpacing(10)

        # Header: source app name and close button
        self.source_label = QLabel()
        self.source_label.setStyleSheet("color: #c9c9c9; font-size: 9pt;")
        close_label = QLabel("✕")
        close_label.setStyleSheet("color: #c9c9c9; font-size: 9pt;")
        header = QHBoxLayout()
        header.addWidget(self.source_label)
        header.addStretch(1)
        header.addWidget(close_label)
        layout.addLayout(header)

        # Hero banner (full width, above the text)
        self.hero_label = QLabel()
        self.hero_label.setAlignment(Qt.AlignCenter)
        self.hero_label.hide()
        layout.addWidget(self.hero_label)

        # Logo on the left, title and text on the right
        body = QHBoxLayout()
        body.setSpacing(12)
        self.logo_label = QLabel()
        self.logo_label.setFixedSize(48, 48)
        self.logo_label.hide()
        text = QVBoxLayout()
        text.setSpacing(2)
        self.title_label = QLabel()
        self.title_label.setStyleSheet("font-size: 11pt; font-weight: 600;")
        self.body_label = QLabel()
        self.body_label.setWordWrap(True)
        self.body_label.setStyleSheet("color: #d4d4d4; font-size: 10pt;")
        text.addWidget(self.title_label)
        text.addWidget(self.body_label)
        body.addWidget(self.logo_label, 0, Qt.AlignTop)
        body.addLayout(text, 1)
        layout.addLayout(body)

        # Inline image (below the text)
        self.inline_label = QLabel()
        self.inline_label.setAlignment(Qt.AlignCenter)
        self.inline_label.hide()
        layout.addWidget(self.inline_label)

        # Buttons
        button_row = QHBoxLayout()
        button_row.setSpacing(8)
        self.button_1 = QPushButton()
        self.button_2 = QPushButton()
        for button in (self.button_1, self.button_2):
            button.setFocusPolicy(Qt.NoFocus)
            button.hide()
            button_row.addWidget(button)
        layout.addLayout(button_row)

    @staticmethod
    def _show_pixmap(label, pixmap, max_w, max_h):
        if pixmap is None:
            label.clear()
            label.hide()
            return
        label.setPixmap(pixmap.scaled(max_w, max_h, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        label.show()

    def set_content(self, source, title, body, hero=None, logo=None, inline=None, buttons=()):
        self.source_label.setText(source)
        self.title_label.setText(title)
        self.body_label.setText(body)

        inner_w = self.WIDTH - 32
        self._show_pixmap(self.hero_label, hero, inner_w, 180)
        self._show_pixmap(self.logo_label, logo, 48, 48)
        self._show_pixmap(self.inline_label, inline, inner_w, 180)

        labels = [text for text in buttons if text][:2]
        for index, button in enumerate((self.button_1, self.button_2)):
            if index < len(labels):
                button.setText(labels[index])
                button.show()
            else:
                button.hide()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect())
        if self._svg is not None:
            self._svg.render(painter, rect)
        else:
            painter.setPen(QPen(QColor(64, 64, 64), 1))
            painter.setBrush(QColor(32, 32, 32))
            painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        painter.end()


class CropCanvas(QWidget):
    """Shows the image with a crop frame. Drag inside to move, drag a corner to resize, scroll to zoom."""
    changed = Signal()

    CORNER_GRAB = 14   # pixels on screen
    OPPOSITE = {"tl": "br", "tr": "bl", "bl": "tr", "br": "tl"}

    def __init__(self, pixmap, kind, box=None, parent=None):
        super().__init__(parent)
        self.pixmap = pixmap
        self.img_w = pixmap.width()
        self.img_h = pixmap.height()
        self.kind = kind
        self.circle = kind == "AppLogoCircle"
        self.ratio = HERO_SIZE[0] / HERO_SIZE[1] if kind == "Hero" else 1.0
        self.box = list(box) if box else self.default_box()   # [x, y, w, h] in image pixels
        self.drag_mode = None
        self.drag_anchor = None
        self.drag_last = None
        self.corner = None
        self.setMinimumSize(560, 420)

    def default_box(self):
        """Largest frame with the right ratio, centered."""
        if self.img_w / self.img_h > self.ratio:
            h = self.img_h
            w = h * self.ratio
        else:
            w = self.img_w
            h = w / self.ratio
        return [(self.img_w - w) / 2, (self.img_h - h) / 2, w, h]

    # Mapping between the image and the widget (the image is shown fitted and centered)
    def _scale_offset(self):
        scale = min(self.width() / self.img_w, self.height() / self.img_h)
        ox = (self.width() - self.img_w * scale) / 2
        oy = (self.height() - self.img_h * scale) / 2
        return scale, ox, oy

    def to_view(self, x, y):
        scale, ox, oy = self._scale_offset()
        return QPointF(ox + x * scale, oy + y * scale)

    def to_image(self, point):
        scale, ox, oy = self._scale_offset()
        return ((point.x() - ox) / scale, (point.y() - oy) / scale)

    def image_view_rect(self):
        scale, ox, oy = self._scale_offset()
        return QRectF(ox, oy, self.img_w * scale, self.img_h * scale)

    def view_crop_rect(self):
        x, y, w, h = self.box
        return QRectF(self.to_view(x, y), self.to_view(x + w, y + h))

    def crop_box(self):
        """Final crop as integer (x, y, w, h) that keeps the exact ratio."""
        x, y, w, _ = self.box
        w_i = min(int(round(w)), self.img_w)
        h_i = min(int(round(w_i / self.ratio)), self.img_h)
        x_i = min(max(int(round(x)), 0), self.img_w - w_i)
        y_i = min(max(int(round(self.box[1])), 0), self.img_h - h_i)
        return (x_i, y_i, w_i, h_i)

    # Drawing

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(24, 24, 24))

        image_rect = self.image_view_rect()
        painter.drawPixmap(image_rect, self.pixmap, QRectF(self.pixmap.rect()))

        crop = self.view_crop_rect()
        outside = QPainterPath()
        outside.addRect(image_rect)
        hole = QPainterPath()
        if self.circle:
            hole.addEllipse(crop)
        else:
            hole.addRect(crop)
        painter.fillPath(outside.subtracted(hole), QColor(0, 0, 0, 160))

        painter.setPen(QPen(QColor(255, 255, 255), 2))
        painter.setBrush(Qt.NoBrush)
        if self.circle:
            painter.drawEllipse(crop)
        else:
            painter.drawRect(crop)

        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 255, 255))
        for point in (crop.topLeft(), crop.topRight(), crop.bottomLeft(), crop.bottomRight()):
            painter.drawRect(QRectF(point.x() - 5, point.y() - 5, 10, 10))
        painter.end()

    # Mouse and wheel

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        pos = event.position()
        crop = self.view_crop_rect()
        corners = {
            "tl": crop.topLeft(),
            "tr": crop.topRight(),
            "bl": crop.bottomLeft(),
            "br": crop.bottomRight(),
        }
        for name, point in corners.items():
            if (pos - point).manhattanLength() <= self.CORNER_GRAB:
                self.drag_mode = "resize"
                self.corner = name
                x, y, w, h = self.box
                image_corners = {"tl": (x, y), "tr": (x + w, y), "bl": (x, y + h), "br": (x + w, y + h)}
                self.drag_anchor = image_corners[self.OPPOSITE[name]]
                return
        if crop.contains(pos):
            self.drag_mode = "move"
            self.drag_last = self.to_image(pos)

    def mouseMoveEvent(self, event):
        if self.drag_mode is None:
            return
        mx, my = self.to_image(event.position())
        x, y, w, h = self.box

        if self.drag_mode == "move":
            last_x, last_y = self.drag_last
            x = min(max(x + mx - last_x, 0), self.img_w - w)
            y = min(max(y + my - last_y, 0), self.img_h - h)
            self.drag_last = (mx, my)
        else:
            ax, ay = self.drag_anchor
            dir_x = 1 if mx >= ax else -1
            dir_y = 1 if my >= ay else -1
            new_w = max(abs(mx - ax), abs(my - ay) * self.ratio, MIN_CROP)
            max_w_x = self.img_w - ax if dir_x > 0 else ax
            max_h_y = self.img_h - ay if dir_y > 0 else ay
            new_w = min(new_w, max_w_x, max_h_y * self.ratio)
            w, h = new_w, new_w / self.ratio
            x = ax if dir_x > 0 else ax - w
            y = ay if dir_y > 0 else ay - h

        self.box = [x, y, w, h]
        self.update()
        self.changed.emit()

    def mouseReleaseEvent(self, _event):
        self.drag_mode = None

    def wheelEvent(self, event):
        factor = 1.05 if event.angleDelta().y() > 0 else 1 / 1.05
        x, y, w, h = self.box
        cx, cy = x + w / 2, y + h / 2
        max_w = min(2 * cx, 2 * (self.img_w - cx), 2 * min(cy, self.img_h - cy) * self.ratio)
        new_w = min(max(w * factor, MIN_CROP), max_w)
        new_h = new_w / self.ratio
        x = min(max(cx - new_w / 2, 0), self.img_w - new_w)
        y = min(max(cy - new_h / 2, 0), self.img_h - new_h)
        self.box = [x, y, new_w, new_h]
        self.update()
        self.changed.emit()


class CropDialog(QDialog):
    """Crop window for one image. Returns the crop as (x, y, w, h) in source pixels."""

    def __init__(self, path, kind, box=None, parent=None):
        super().__init__(parent)
        self.kind = kind
        titles = {
            "Hero": "Crop hero image",
            "AppLogoCircle": "Crop app logo (circle)",
            "AppLogoSquare": "Crop app logo (square)",
        }
        self.setWindowTitle(titles.get(kind, "Crop image"))
        self.resize(1040, 680)

        self.canvas = CropCanvas(QPixmap(path), kind, box)
        self.canvas.changed.connect(self.refresh_preview)

        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignCenter)
        self.size_label = CaptionLabel()

        hint = CaptionLabel(
            "Drag the frame to move it, drag a corner to resize, "
            "scroll to zoom. The shape is locked to the toast slot."
        )
        hint.setWordWrap(True)

        reset_btn = PushButton("Reset")
        reset_btn.clicked.connect(self.reset_crop)
        cancel_btn = PushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        apply_btn = PrimaryPushButton("Apply crop")
        apply_btn.clicked.connect(self.accept)

        side = QVBoxLayout()
        side.setSpacing(12)
        side.addWidget(StrongBodyLabel("Preview"))
        side.addWidget(self.preview, 0, Qt.AlignCenter)
        side.addWidget(self.size_label)
        side.addWidget(hint)
        side.addStretch(1)

        buttons = QHBoxLayout()
        buttons.addWidget(reset_btn)
        buttons.addStretch(1)
        buttons.addWidget(cancel_btn)
        buttons.addWidget(apply_btn)
        side.addLayout(buttons)

        root = QHBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(20)
        root.addWidget(self.canvas, 3)
        root.addLayout(side, 2)

        self.refresh_preview()

    def crop_box(self):
        return self.canvas.crop_box()

    def reset_crop(self):
        self.canvas.box = self.canvas.default_box()
        self.canvas.update()
        self.refresh_preview()

    def refresh_preview(self):
        x, y, w, h = self.canvas.crop_box()
        part = self.canvas.pixmap.copy(QRect(x, y, w, h))

        if is_logo(self.kind):
            width, height = 220, 220
        else:
            width, height = 320, round(320 * HERO_SIZE[1] / HERO_SIZE[0])

        out = QPixmap(width, height)
        out.fill(Qt.transparent)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        if self.kind == "AppLogoCircle":
            clip = QPainterPath()
            clip.addEllipse(QRectF(0, 0, width, height))
            painter.setClipPath(clip)
        painter.drawPixmap(QRectF(0, 0, width, height), part, QRectF(part.rect()))
        painter.end()

        self.preview.setPixmap(out)
        self.size_label.setText(f"Crop: {w} × {h} px")


class ToastWindow(FluentWindow):
    def __init__(self):
        super().__init__()
        self.bus = Bus(self)
        self.apps = []
        self.image_slots = []
        self._hero = None
        self._logo = None
        self._inline = None
        self._toaster = None
        self._toast = None

        self.setWindowTitle("ToastGeneratorReal")
        self.resize(1120, 740)

        self.bus.apps_loaded.connect(self.populate_apps)
        self.bus.status.connect(self.notify)

        self.create_page = self.build_create_page()
        self.about_page = self.build_about_page()
        self.addSubInterface(self.create_page, FIF.ADD, "Create")
        self.addSubInterface(self.about_page, FIF.INFO, "About", NavigationItemPosition.BOTTOM)

        self._hide_title_icon()
        threading.Thread(target=self._load_apps, daemon=True).start()

    def _hide_title_icon(self):
        """The icon is for the taskbar only, so hide the copy drawn inside the window's title bar."""
        bar = getattr(self, "titleBar", None)
        if bar is None:
            return
        for label in bar.findChildren(QLabel):
            pixmap = label.pixmap()
            if pixmap is not None and not pixmap.isNull():
                label.hide()

    # ----- Layout helpers -------------------------------------------------

    def _card(self, title):
        card = CardWidget()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 20)
        layout.setSpacing(12)
        layout.addWidget(StrongBodyLabel(title))
        return card, layout

    def _field(self, label, item):
        box = QVBoxLayout()
        box.setSpacing(6)
        box.addWidget(BodyLabel(label))
        if isinstance(item, QLayout):
            box.addLayout(item)
        else:
            box.addWidget(item)
        return box

    # ----- Create page ----------------------------------------------------

    def build_create_page(self):
        page = QWidget(self)
        page.setObjectName("createInterface")

        self.toast_preview = ToastPreview()

        outer = QVBoxLayout(page)
        outer.setContentsMargins(36, 24, 36, 24)
        outer.setSpacing(16)
        outer.addWidget(TitleLabel("Create notification", page))

        columns = QHBoxLayout()
        columns.setSpacing(20)
        outer.addLayout(columns, 1)

        # Left: scrollable editor cards
        holder = QWidget()
        holder.setStyleSheet("background: transparent;")
        form = QVBoxLayout(holder)
        form.setContentsMargins(0, 0, 8, 0)
        form.setSpacing(16)
        form.addWidget(self._source_card())
        form.addWidget(self._content_card())
        form.addStretch(1)

        scroll = ScrollArea(page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("background: transparent; border: none;")
        scroll.setWidget(holder)
        columns.addWidget(scroll, 3)

        # Right: live preview and send button
        side = QVBoxLayout()
        side.setSpacing(12)
        side.addWidget(CaptionLabel("Live preview"))
        side.addWidget(self.toast_preview, 0, Qt.AlignHCenter)
        self.send_btn = PrimaryPushButton("Create notification")
        self.send_btn.clicked.connect(self.create_toast)
        side.addWidget(self.send_btn)
        side.addStretch(1)
        columns.addLayout(side, 2)

        self.source_edit.textChanged.connect(self.update_preview)
        self.title_edit.textChanged.connect(self.update_preview)
        self.body_edit.textChanged.connect(self.update_preview)
        self.btn1_edit.textChanged.connect(self.update_preview)
        self.btn2_edit.textChanged.connect(self.update_preview)
        self.refresh_images()
        return page

    def _source_card(self):
        card, layout = self._card("Source")

        self.source_edit = LineEdit()
        self.source_edit.setText(DEFAULT_APP_NAME)
        self.source_edit.setPlaceholderText("Toast source name")

        self.app_combo = ComboBox()
        self.app_combo.addItem("Loading apps...")
        self.app_combo.currentIndexChanged.connect(self.on_app_picked)

        self.aumid_edit = LineEdit()
        self.aumid_edit.setText(DEFAULT_APP_ID)
        self.aumid_edit.setPlaceholderText("AppUserModelID")

        layout.addLayout(self._field("Toast source name", self.source_edit))
        layout.addLayout(self._field("Installed app", self.app_combo))
        layout.addLayout(self._field("AppUserModelID", self.aumid_edit))

        note = CaptionLabel(
            "The source name is shown above the toast. "
            "Picking an installed app fills in its AppUserModelID."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        return card

    def _content_card(self):
        card, layout = self._card("Notification")

        self.title_edit = LineEdit()
        self.title_edit.setText("Title")

        self.body_edit = TextEdit()
        self.body_edit.setPlainText("Text")
        self.body_edit.setFixedHeight(90)

        layout.addLayout(self._field("Title", self.title_edit))
        layout.addLayout(self._field("Text", self.body_edit))

        self.image_slots = [
            self._image_row(layout, "Image 1"),
            self._image_row(layout, "Image 2"),
        ]

        self.btn1_edit = LineEdit()
        self.btn1_edit.setPlaceholderText("Optional")
        self.btn2_edit = LineEdit()
        self.btn2_edit.setPlaceholderText("Optional")
        layout.addLayout(self._field("Button 1", self.btn1_edit))
        layout.addLayout(self._field("Button 2", self.btn2_edit))
        return card

    def _image_row(self, layout, label):
        row = QHBoxLayout()
        row.setSpacing(8)

        path_edit = LineEdit()
        path_edit.setPlaceholderText("Path to an image")

        browse = PushButton("Browse")
        crop_btn = PushButton("Crop...")
        crop_btn.setFixedWidth(96)

        type_combo = ComboBox()
        for text in IMAGE_LABELS:
            type_combo.addItem(text)
        type_combo.setCurrentIndex(0)
        type_combo.setFixedWidth(170)

        slot = {"path": path_edit, "type": type_combo, "crop": None, "button": crop_btn}

        browse.clicked.connect(lambda: self._browse(path_edit))
        crop_btn.clicked.connect(lambda: self._open_crop(slot))
        path_edit.textChanged.connect(lambda _: self._reset_crop(slot))
        type_combo.currentIndexChanged.connect(lambda _: self._reset_crop(slot))

        row.addWidget(path_edit, 1)
        row.addWidget(browse)
        row.addWidget(crop_btn)
        row.addWidget(type_combo)
        layout.addLayout(self._field(label, row))
        return slot

    def build_about_page(self):
        page = QWidget(self)
        page.setObjectName("aboutInterface")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(36, 24, 36, 24)
        layout.addWidget(TitleLabel("About", page))

        card, card_layout = self._card("ToastGeneratorReal")
        card_layout.addWidget(BodyLabel("Build Windows toast notifications from any installed app."))
        credit = CaptionLabel("this made my @pixxxxyll (Effan), ps this not virus 😂😂🐓🐓🤣🤣🤣🤣🤣🤣")
        credit.setWordWrap(True)
        card_layout.addWidget(credit)

        layout.addWidget(card)
        layout.addStretch(1)
        return page

    # ----- Behavior -------------------------------------------------------

    def _load_apps(self):
        self.bus.apps_loaded.emit(load_start_apps())

    def populate_apps(self, apps):
        self.apps = apps
        self.app_combo.blockSignals(True)
        self.app_combo.clear()
        default_index = 0
        for index, app in enumerate(apps):
            self.app_combo.addItem(app["Name"])
            if app["AppID"] == DEFAULT_APP_ID:
                default_index = index
        self.app_combo.setCurrentIndex(default_index)
        self.app_combo.blockSignals(False)

    def on_app_picked(self, index):
        if 0 <= index < len(self.apps):
            app = self.apps[index]
            self.source_edit.setText(app["Name"])
            self.aumid_edit.setText(app["AppID"])

    def _browse(self, target):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select image", "", "Images (*.png *.jpg *.jpeg *.bmp *.gif)"
        )
        if path:
            target.setText(path)

    def _reset_crop(self, slot):
        slot["crop"] = None
        slot["button"].setText("Crop...")
        self.refresh_images()

    def _open_crop(self, slot):
        path = slot["path"].text().strip()
        kind = IMAGE_KINDS[slot["type"].currentIndex()]
        if not path or not Path(path).is_file():
            self.notify("Choose an image before cropping it.", "error")
            return
        if not is_crop_kind(kind):
            self.notify("Set the image type to Hero image or an app logo to crop it.", "info")
            return

        dialog = CropDialog(path, kind, slot["crop"], self)
        if dialog.exec():
            slot["crop"] = dialog.crop_box()
            slot["button"].setText("Edit crop")
            self.refresh_images()

    def refresh_images(self):
        """Re-render the hero, logo and inline images for the preview."""
        self._hero = self._logo = self._inline = None
        for slot in self.image_slots:
            kind = IMAGE_KINDS[slot["type"].currentIndex()]
            path = slot["path"].text().strip()
            if kind == "none" or not path or not Path(path).is_file():
                continue
            try:
                if kind == "Inline":
                    pixmap = QPixmap(path)
                else:
                    pixmap = pil_to_qpixmap(render_image(path, kind, slot["crop"]))
            except Exception:
                continue
            if kind == "Hero":
                self._hero = pixmap
            elif is_logo(kind):
                self._logo = pixmap
            else:
                self._inline = pixmap
        self.update_preview()

    def update_preview(self):
        self.toast_preview.set_content(
            source=self.source_edit.text().strip() or DEFAULT_APP_NAME,
            title=self.title_edit.text().strip() or "Title",
            body=self.body_edit.toPlainText().strip() or "Text",
            hero=self._hero,
            logo=self._logo,
            inline=self._inline,
            buttons=[self.btn1_edit.text().strip(), self.btn2_edit.text().strip()],
        )

    def save_for_toast(self, path, kind, box):
        """Return the image path to send. Hero and logo images are rendered to a PNG first."""
        if not is_crop_kind(kind):
            return str(Path(path).resolve())
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out = OUT_DIR / f"{uuid.uuid4().hex}.png"
        render_image(path, kind, box).save(out, "PNG")
        return str(out)

    def on_activated(self, event):
        arguments = getattr(event, "arguments", "")
        message = f"Toast action clicked: {arguments}" if arguments else "Toast clicked."
        self.bus.status.emit(message, "info")

    def create_toast(self):
        if sys.getwindowsversion().build < MIN_BUILD:
            self.notify("Windows 10 build 10240 or newer is required.", "error")
            return

        source = self.source_edit.text().strip() or DEFAULT_APP_NAME
        app_id = self.aumid_edit.text().strip()
        if not app_id:
            self.notify("Enter an AppUserModelID or pick an app from the list.", "error")
            return

        title = self.title_edit.text().strip() or "Title"
        body = self.body_edit.toPlainText().strip() or "Text"

        images = []
        used_slots = set()   # Windows has one hero slot and one app-logo slot
        for number, slot in enumerate(self.image_slots, start=1):
            label = f"Image {number}"
            kind = IMAGE_KINDS[slot["type"].currentIndex()]
            path = slot["path"].text().strip()
            if kind == "none" or not path:
                continue
            slot_key = "AppLogo" if is_logo(kind) else kind
            if slot_key in used_slots:
                self.notify("Image 1 and Image 2 cannot use the same image type.", "error")
                return
            if not Path(path).is_file():
                self.notify(f"{label} not found: {path}", "error")
                return
            used_slots.add(slot_key)
            images.append((label, path, kind, slot["crop"]))

        try:
            toast = Toast()
            toast.text_fields = [title, body]

            for label, path, kind, box in images:
                image_path = self.save_for_toast(path, kind, box)
                toast.AddImage(ToastDisplayImage.fromPath(
                    image_path, position=POSITIONS[kind], altText=label,
                ))

            for number, edit in enumerate((self.btn1_edit, self.btn2_edit), start=1):
                text = edit.text().strip()
                if text:
                    toast.AddAction(ToastButton(text, arguments=f"action={number}"))

            toast.on_activated = self.on_activated
            toast.on_dismissed = lambda _: self.bus.status.emit("Toast dismissed.", "info")
            toast.on_failed = lambda ev: self.bus.status.emit(f"Toast failed: {ev}", "error")

            toaster = InteractableWindowsToaster(source, app_id)
            # Keep references alive so clicks on the toast are still handled.
            self._toaster = toaster
            self._toast = toast
            toaster.show_toast(toast)
        except Exception as exc:
            self.notify(f"Toast failed: {exc}", "error")
            return

        self.notify(f"Sent toast as '{source}' using AppID '{app_id}'.", "success")

    def notify(self, message, level="info"):
        titles = {"success": "Sent", "error": "Error", "info": "Info"}
        show = {
            "success": InfoBar.success,
            "error": InfoBar.error,
            "info": InfoBar.info,
        }.get(level, InfoBar.info)
        show(
            title=titles.get(level, "Info"),
            content=message,
            orient=Qt.Orientation.Horizontal,
            isClosable=True,
            position=InfoBarPosition.TOP_RIGHT,
            duration=4000,
            parent=self,
        )


def main():
    app = QApplication(sys.argv)
    # Setting the icon on the application (not the window) gives the taskbar icon.
    if ICON_PATH.exists():
        app.setWindowIcon(QIcon(str(ICON_PATH)))
    setTheme(Theme.AUTO)
    window = ToastWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()