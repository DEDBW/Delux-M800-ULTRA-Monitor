"""
Модуль системного трея с динамической генерацией иконки заряда.
Отображает крупные, легко читаемые цифры процента заряда прямо на значке в трее Windows.
"""

import threading
from typing import Callable, Optional, Tuple
from PIL import Image, ImageDraw, ImageFont
import pystray


def create_battery_image(
    percentage: int,
    is_charging: bool = False,
    is_connected: bool = True,
    size: int = 64,
) -> Image.Image:
    """
    Динамическая генерация иконки для системного трея.
    Рисует крупные, четкие цифры процентов, отлично видимые на любой теме Windows.
    """
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    if not is_connected:
        # Иконка "Отключено / Ожидание"
        try:
            font = ImageFont.truetype("arialbd.ttf", 38)
        except Exception:
            font = ImageFont.load_default()
        text = "--"
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        tx = (size - tw) // 2
        ty = (size - th) // 2 - 4
        draw.text(
            (tx, ty),
            text,
            font=font,
            fill=(180, 185, 195, 255),
            stroke_width=3,
            stroke_fill=(0, 0, 0, 255),
        )
        return canvas.resize((32, 32), Image.Resampling.LANCZOS)

    # Определение цветовой гаммы
    if is_charging:
        color = (0, 225, 255, 255)      # Яркий бирюзовый (зарядка)
    elif percentage > 40:
        color = (65, 235, 100, 255)     # Сочный зеленый
    elif percentage > 20:
        color = (255, 175, 25, 255)     # Оранжево-желтый
    else:
        color = (255, 65, 80, 255)      # Тревожный красный

    text = str(max(0, min(100, percentage)))

    # Выбор шрифта и размера под количество цифр
    try:
        if len(text) >= 3:
            font = ImageFont.truetype("ARIALNB.TTF", 44)
        elif len(text) == 2:
            font = ImageFont.truetype("arialbd.ttf", 48)
        else:
            font = ImageFont.truetype("arialbd.ttf", 52)
    except Exception:
        try:
            font = ImageFont.truetype("arialbd.ttf", 38 if len(text) >= 3 else 46)
        except Exception:
            font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    tx = (size - tw) // 2
    ty = (size - th) // 2 - 4

    # Если мышь заряжается — сдвигаем текст немного влево и рисуем молнию справа вверху
    if is_charging:
        tx = max(0, tx - 5)
        bolt_pts = [
            (54, 4),
            (43, 22),
            (50, 22),
            (45, 38),
            (61, 18),
            (53, 18),
            (57, 4),
        ]
        draw.polygon(bolt_pts, fill=(255, 255, 255, 255), outline=(0, 0, 0, 255))

    # Рисуем крупные цифры с жирным черным контуром для отличной видимости на любом фоне
    draw.text(
        (tx, ty),
        text,
        font=font,
        fill=color,
        stroke_width=4,
        stroke_fill=(0, 0, 0, 255),
    )

    # Сглаживание и масштабирование в стандартный размер трея 32x32
    return canvas.resize((32, 32), Image.Resampling.LANCZOS)


class TrayIconManager:
    """Управление иконкой в системном трее Windows."""

    def __init__(
        self,
        on_show_gui: Callable[[], None],
        on_refresh: Callable[[], None],
        on_toggle_autostart: Callable[[], None],
        is_autostart_fn: Callable[[], bool],
        on_exit: Callable[[], None],
        initial_percentage: int = 0,
        initial_is_charging: bool = False,
        initial_is_connected: bool = False,
    ):
        self.on_show_gui = on_show_gui
        self.on_refresh = on_refresh
        self.on_toggle_autostart = on_toggle_autostart
        self.is_autostart_fn = is_autostart_fn
        self.on_exit = on_exit

        self.current_percentage = initial_percentage
        self.is_charging = initial_is_charging
        self.is_connected = initial_is_connected
        self.is_sleeping = False

        self._lock = threading.Lock()
        self._ready = False
        self._last_rendered_state: Optional[Tuple[int, bool, bool, bool]] = None
        self.icon: Optional[pystray.Icon] = None

    def _build_title(self) -> str:
        """Формирование текста всплывающей подсказки (tooltip)."""
        if self.is_connected:
            suffix = ""
            if self.is_charging:
                suffix = " (Заряжается)"
            elif self.is_sleeping:
                suffix = " (Спит)"
            return f"Delux M800 Ultra: {self.current_percentage}%{suffix}"
        return "Delux M800 Ultra: Не подключено"

    def _build_menu(self) -> pystray.Menu:
        """Создание контекстного меню трея."""
        if self.is_connected:
            status_text = f"Delux M800 Ultra: {self.current_percentage}%"
            if self.is_charging:
                status_text += " (Заряжается)"
            elif self.is_sleeping:
                status_text += " (Спит)"
        else:
            status_text = "Delux M800 Ultra: Не подключено"

        return pystray.Menu(
            pystray.MenuItem(status_text, lambda: None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Обновить", self.on_refresh),
            pystray.MenuItem("Открыть настройки", self.on_show_gui, default=True),
            pystray.MenuItem(
                "Автозапуск с Windows",
                self.on_toggle_autostart,
                checked=lambda item: self.is_autostart_fn(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Выход", self.on_exit),
        )

    def _apply_to_icon(self, icon: pystray.Icon):
        """Применение текущего состояния к иконке, подсказке и меню (вызывать под _lock)."""
        state = (
            self.current_percentage,
            self.is_charging,
            self.is_connected,
            self.is_sleeping,
        )
        new_img = create_battery_image(
            self.current_percentage, self.is_charging, self.is_connected
        )
        icon.icon = new_img
        icon.title = self._build_title()
        icon.menu = self._build_menu()
        self._last_rendered_state = state

    def _on_setup(self, icon: pystray.Icon):
        """
        Вызывается pystray сразу после инициализации Win32-окна трея.
        Гарантирует, что даже если первый опрос завершился раньше старта трея,
        актуальные проценты появятся сразу без гонки потоков.
        """
        with self._lock:
            self._apply_to_icon(icon)
            icon.visible = True
            self._ready = True

    def update_status(
        self,
        percentage: int,
        is_charging: bool,
        is_connected: bool,
        is_sleeping: bool = False,
    ):
        """Обновление иконки, подсказки и меню в трее."""
        with self._lock:
            self.current_percentage = percentage
            self.is_charging = is_charging
            self.is_connected = is_connected
            self.is_sleeping = is_sleeping

            if not self.icon or not self._ready:
                return

            state = (percentage, is_charging, is_connected, is_sleeping)
            if state == self._last_rendered_state:
                return

            self._apply_to_icon(self.icon)

    def start(self):
        """Запуск иконки в трее."""
        with self._lock:
            initial_img = create_battery_image(
                self.current_percentage, self.is_charging, self.is_connected
            )
            self.icon = pystray.Icon(
                name="DeluxBatteryMonitor",
                icon=initial_img,
                title=self._build_title(),
                menu=self._build_menu(),
            )
        self.icon.run(setup=self._on_setup)

    def stop(self):
        """Остановка и скрытие иконки из трея."""
        with self._lock:
            self._ready = False
            icon = self.icon
        if icon:
            icon.stop()


if __name__ == "__main__":
    # Тест генерации картинок
    img_91 = create_battery_image(91, False, True)
    img_91.save("test_icon_91.png")
    img_chg = create_battery_image(50, True, True)
    img_chg.save("test_icon_chg.png")
    img_low = create_battery_image(15, False, True)
    img_low.save("test_icon_low.png")
    print("Иконки успешно сгенерированы!")
