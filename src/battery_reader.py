"""
Модуль для взаимодействия с мышью Delux M800 Ultra по протоколу HID.
"""

from collections import deque
from dataclasses import dataclass
from statistics import median
import time
from typing import Deque, List, Optional, Tuple
import hid  # type: ignore


@dataclass
class BatteryStatus:
    percentage: int
    is_charging: bool
    is_connected: bool
    is_wireless: bool
    timestamp: float
    is_sleeping: bool = False
    raw_response: Optional[list] = None


class DeluxBatteryReader:
    """Класс для опроса статуса батареи мыши Delux M800 Ultra через HID."""

    # Поддерживаемые Vendor ID и Product ID
    SUPPORTED_DEVICES = [
        {"vid": 0x320F, "pid": 0x225B},  # Delux M800 Ultra Receiver / Wired
        {"vid": 0x320F, "pid": 0x225A},
        {"vid": 0x320F, "pid": 0x225C},
    ]

    TARGET_USAGE_PAGE = 0xFF1C
    TARGET_USAGE = 0x0092

    REPORT_ID = 0x04
    CMD_ONLINE_CHECK = 0xAA
    CMD_BATTERY = 0x1A

    # Если приемник подключен, но мышь спит дольше этого времени, считаем её отключенной
    SLEEP_GRACE_SECONDS = 300.0

    def __init__(self):
        self._last_status: Optional[BatteryStatus] = None
        self._last_live_time: float = 0.0
        self._was_charging: Optional[bool] = None
        self._was_sleeping_or_offline: bool = False
        self._post_charge_until: float = 0.0
        self._settle_until: float = time.time() + 45.0

        # Буфер для подавления кратковременного дребезга (просадка напряжения под нагрузкой / отскок в простое)
        self._up_streak: int = 0
        self._down_streak: int = 0
        self._pending_pct: Optional[int] = None
        self._recent_raw: Deque[int] = deque(maxlen=5)

        self.needs_fast_recheck: bool = False

    @property
    def in_post_charge_window(self) -> bool:
        """Возвращает True в первые минуты после отключения кабеля зарядки."""
        return time.time() < self._post_charge_until

    def _calc_checksum(self, buf: bytearray) -> bytearray:
        """Расчет 16-битной контрольной суммы пакета Delux."""
        s = sum(buf[3:64])
        buf[1] = s & 0xFF
        buf[2] = (s >> 8) & 0xFF
        return buf

    def _build_command_packet(self, cmd: int, length: int = 0) -> bytes:
        """Формирование 64-байтового пакета команды Delux."""
        pkt = bytearray(64)
        pkt[0] = self.REPORT_ID
        pkt[3] = cmd
        pkt[4] = length
        return bytes(self._calc_checksum(pkt))

    def _build_request_packet(self) -> bytes:
        """Формирование 64-байтового пакета запроса статуса питания (0x1A)."""
        return self._build_command_packet(self.CMD_BATTERY, 0x06)

    def seed_status(
        self,
        percentage: int,
        is_charging: bool = False,
        is_wireless: bool = True,
    ):
        """Инициализация последнего известного статуса."""
        if percentage > 0:
            now = time.time()
            self._last_status = BatteryStatus(
                percentage=percentage,
                is_charging=is_charging,
                is_connected=True,
                is_wireless=is_wireless,
                timestamp=now,
            )
            self._last_live_time = now

    def find_target_device_paths(self, retries: int = 1) -> List[Tuple[bytes, bool]]:
        """
        Поиск путей ко всем подходящим HID-интерфейсам мыши/приемника.
        Возвращает список (path, is_receiver), приоритет у проводных устройств.
        """
        for attempt in range(max(1, retries)):
            wired_paths: List[Tuple[bytes, bool]] = []
            receiver_paths: List[Tuple[bytes, bool]] = []
            fallback_paths: List[Tuple[bytes, bool]] = []
            seen = set()

            try:
                for dev_info in hid.enumerate():
                    vid = dev_info.get("vendor_id", 0)
                    pid = dev_info.get("product_id", 0)
                    up = dev_info.get("usage_page", 0)
                    u = dev_info.get("usage", 0)
                    path = dev_info.get("path")
                    if not path:
                        continue

                    is_supported_vid_pid = any(
                        d["vid"] == vid and d["pid"] == pid for d in self.SUPPORTED_DEVICES
                    )
                    if not is_supported_vid_pid:
                        continue

                    product = (dev_info.get("product_string") or "").lower()
                    is_receiver = "receiver" in product or "dongle" in product

                    is_primary_endpoint = (
                        (up == self.TARGET_USAGE_PAGE and u == self.TARGET_USAGE)
                        or (dev_info.get("interface_number") == 1 and b"Col04" in path)
                    )

                    if is_primary_endpoint and path not in seen:
                        seen.add(path)
                        if is_receiver:
                            receiver_paths.append((path, True))
                        else:
                            wired_paths.append((path, False))
                    elif dev_info.get("interface_number") == 1 and path not in seen:
                        fallback_paths.append((path, is_receiver))

                result = wired_paths + receiver_paths
                if result:
                    return result
                if fallback_paths:
                    return fallback_paths

            except Exception as e:
                print(f"[BatteryReader] Ошибка при перечислении устройств: {e}")

            if attempt < retries - 1:
                time.sleep(0.25)

        return []

    def find_target_device_path(self, retries: int = 1) -> Optional[bytes]:
        """Поиск пути к первому подходящему HID-интерфейсу мыши/приемника."""
        paths = self.find_target_device_paths(retries=retries)
        return paths[0][0] if paths else None

    def _flush_input_reports(self, dev: hid.device):
        """Очищает устаревшие входящие HID-репорты из буфера перед запросом."""
        try:
            dev.set_nonblocking(True)
            for _ in range(20):
                if not dev.read(64):
                    break
        except Exception:
            pass
        finally:
            try:
                dev.set_nonblocking(False)
            except Exception:
                pass

    def _send_and_read_cmd(
        self,
        dev: hid.device,
        cmd: int,
        length: int = 0,
        timeout_ms: int = 450,
    ) -> Optional[list]:
        """
        Отправляет HID-команду и ждет ответ, проверяя заголовок Report ID (0x04)
        и эхо кода команды (res[3] == cmd), отбрасывая посторонние пакеты.
        """
        self._flush_input_reports(dev)
        req = self._build_command_packet(cmd, length)
        written = dev.write(req)
        if written <= 0:
            raise IOError("Не удалось отправить пакет запроса")

        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while True:
            rem_ms = int((deadline - time.monotonic()) * 1000)
            if rem_ms <= 0:
                return None
            res = dev.read(64, timeout_ms=rem_ms)
            if not res:
                return None
            if len(res) >= 12 and res[0] == self.REPORT_ID and res[3] == cmd:
                return res

    def _is_mouse_online(self, dev: hid.device, timeout_ms: int = 350) -> Optional[bool]:
        """
        Проверка активности беспроводной мыши через команду 0xAA (как в официальном ПО Delux).
        Возвращает True (на связи), False (спит/выключена), или None (если ответ не получен).
        """
        res = self._send_and_read_cmd(dev, self.CMD_ONLINE_CHECK, 0, timeout_ms=timeout_ms)
        if not res:
            return None
        # По протоколу Delux M800 Ultra: байт 8 == 0xFF и байт 7 не равен 0xFE/0xFF -> мышь на связи
        if res[8] == 0xFF and res[7] not in (0xFE, 0xFF):
            return True
        return False

    def _reset_smoothing(self):
        """Сброс счетчиков сглаживания при смене режима питания."""
        self._up_streak = 0
        self._down_streak = 0
        self._pending_pct = None
        self._recent_raw.clear()
        self.needs_fast_recheck = False

    def _apply_smoothing(
        self, raw_pct: int, is_charging: bool, now: float, force: bool = False
    ) -> int:
        """
        Умное сглаживание скачков процента заряда.
        Убирает колебания от просадки/восстановления напряжения Li-Po батареи под нагрузкой
        и корректно отслеживает спад напряжения после отключения зарядки.
        """
        self.needs_fast_recheck = False

        # Если был реальный перерыв (сон ПК > 15 мин, либо мышь выходила из сна/отключения)
        if self._was_sleeping_or_offline or (
            self._last_live_time > 0 and (now - self._last_live_time) > 900.0
        ):
            self._reset_smoothing()
            self._settle_until = now + 45.0
            self._was_sleeping_or_offline = False

        # Смена состояния зарядки (подключили или отключили кабель)
        if self._was_charging is not None and self._was_charging != is_charging:
            self._reset_smoothing()
            if self._was_charging and not is_charging:
                # После отключения кабеля даем напряжению быстро устаканиться
                self._post_charge_until = now + 180.0
                self.needs_fast_recheck = True

        self._was_charging = is_charging

        # Ручное обновление, первый замер или активная зарядка — показываем живое значение сразу
        if force or self._last_status is None or is_charging:
            self._up_streak = 0
            self._down_streak = 0
            self._pending_pct = None
            self._recent_raw.append(raw_pct)
            return raw_pct

        prev_pct = self._last_status.percentage
        self._recent_raw.append(raw_pct)

        # В первые 3 минуты после отключения кабеля напряжение падает с ~99% до реального
        # уровня покоя (например ~70%) — принимаем снижение сразу без задержки.
        if now < self._post_charge_until:
            if raw_pct <= prev_pct:
                self._up_streak = 0
                self._down_streak = 0
                self._pending_pct = None
                return raw_pct
            # Не даем проценту отскакивать вверх сразу после снятия с зарядки
            return prev_pct

        diff = raw_pct - prev_pct

        if diff == 0:
            self._up_streak = 0
            self._down_streak = 0
            self._pending_pct = None
            return prev_pct

        if diff > 0:
            self._down_streak = 0
            self._up_streak += 1
            # В первые 45 сек после запуска/пробуждения напряжение может чуть подняться и устаканиться
            if now < self._settle_until and diff <= 5:
                self._up_streak = 0
                self._pending_pct = None
                return raw_pct

            if diff >= 3:
                # Заметный рост >= 3% (восстановление после нагрузки или внешняя зарядка):
                # подтверждаем за 2 опроса (через 3 сек), а не держим минутами.
                if self._up_streak >= 2:
                    self._up_streak = 0
                    self._pending_pct = None
                    return raw_pct
                self.needs_fast_recheck = True
                return prev_pct
            else:
                # Мелкий рост +1..2%: защищает от мигания 81->82->81, принимаем если держится 2 опроса
                if self._up_streak >= 2:
                    self._up_streak = 0
                    return raw_pct
                return prev_pct

        # diff < 0 (процент уменьшился)
        self._up_streak = 0
        drop = prev_pct - raw_pct
        if drop <= 2:
            # Плавный естественный разряд на 1-2% принимаем сразу
            self._down_streak = 0
            self._pending_pct = None
            return raw_pct

        # Резкий провал >= 3% (может быть кратковременная просадка при 4K-опросе или
        # реальная разрядка): требуем подтверждения на следующем быстром опросе (через 3 сек).
        self._down_streak += 1
        if self._down_streak >= 2:
            # Берем верхнее (более мягкое) из двух низких значений, чтобы не занизить пик
            confirmed = max(self._pending_pct, raw_pct) if self._pending_pct is not None else raw_pct
            self._down_streak = 0
            self._pending_pct = None
            return confirmed

        self._pending_pct = raw_pct
        self.needs_fast_recheck = True
        return prev_pct

    def _query_device(
        self, path: bytes, is_receiver: bool, timeout_ms: int, retries: int
    ) -> Optional[Tuple[int, bool, bool, list]]:
        """
        Опрос конкретного HID-устройства.
        Возвращает (percentage, is_charging, is_wireless, raw_response) или None если мышь недоступна/спит.
        """
        dev = None
        try:
            dev = hid.device()
            dev.open_path(path)

            for attempt in range(max(1, retries)):
                try:
                    # Для беспроводного приемника проверяем, на связи ли мышь (0xAA)
                    if is_receiver:
                        online = self._is_mouse_online(dev, timeout_ms=min(350, timeout_ms))
                        if online is False:
                            if attempt < retries - 1:
                                time.sleep(0.15)
                                continue
                            return None

                    # Считываем до 3 быстрых семплов команды 0x1A и берем медиану,
                    # чтобы отсечь случайные единичные выбросы АЦП.
                    samples: List[Tuple[int, bool, bool, list]] = []
                    for s_idx in range(3):
                        res = self._send_and_read_cmd(
                            dev, self.CMD_BATTERY, 0x06, timeout_ms=timeout_ms
                        )
                        if res and len(res) >= 12:
                            pct = min(100, max(0, int(res[8])))
                            chg_byte = int(res[9])
                            # Байт 9: 1 = заряжается, 2 = заряжена на кабеле, 0 = от батареи
                            is_chg = chg_byte in (1, 2)
                            is_wls = bool(res[11] == 0) and not is_chg
                            if pct > 0 or is_chg:
                                samples.append((pct, is_chg, is_wls, list(res[:16])))
                        if s_idx < 2:
                            time.sleep(0.02)

                    if samples:
                        pcts = [s[0] for s in samples]
                        med_pct = int(median(pcts))
                        # Берем метаданные из последнего валидного ответа
                        _, last_chg, last_wls, last_raw = samples[-1]
                        return (med_pct, last_chg, last_wls, last_raw)

                    if attempt < retries - 1:
                        time.sleep(0.2)

                except Exception as ex:
                    if attempt < retries - 1:
                        time.sleep(0.2)
                    else:
                        raise ex

        finally:
            if dev:
                try:
                    dev.close()
                except Exception:
                    pass

        return None

    def read_battery_status(
        self, timeout_ms: int = 500, retries: int = 2, force: bool = False
    ) -> BatteryStatus:
        """
        Опрос мыши и получение текущего процента заряда и статуса.
        """
        now = time.time()
        device_paths = self.find_target_device_paths(
            retries=retries if not self._last_status else 1
        )

        if not device_paths:
            self.needs_fast_recheck = False
            self._was_sleeping_or_offline = True
            return BatteryStatus(
                percentage=(self._last_status.percentage if self._last_status else 0),
                is_charging=False,
                is_connected=False,
                is_wireless=True,
                is_sleeping=False,
                timestamp=now,
            )

        for path, is_receiver in device_paths:
            try:
                result = self._query_device(
                    path,
                    is_receiver=is_receiver,
                    timeout_ms=timeout_ms,
                    retries=retries,
                )
            except Exception as e:
                print(f"[BatteryReader] Ошибка опроса устройства: {e}")
                result = None

            if result is not None:
                raw_pct, is_charging, is_wireless, raw_resp = result
                smoothed_pct = self._apply_smoothing(
                    raw_pct, is_charging, now, force=force
                )
                self._last_live_time = now
                self._last_status = BatteryStatus(
                    percentage=smoothed_pct,
                    is_charging=is_charging,
                    is_connected=True,
                    is_wireless=is_wireless,
                    is_sleeping=False,
                    timestamp=now,
                    raw_response=raw_resp,
                )
                return self._last_status

        # Приемник подключен, но мышь сейчас спит / не отвечает
        self.needs_fast_recheck = False
        self._was_sleeping_or_offline = True
        if self._last_status and (now - self._last_live_time) < self.SLEEP_GRACE_SECONDS:
            return BatteryStatus(
                percentage=self._last_status.percentage,
                is_charging=False,
                is_connected=True,
                is_wireless=True,
                is_sleeping=True,
                timestamp=now,
            )

        return BatteryStatus(
            percentage=(self._last_status.percentage if self._last_status else 0),
            is_charging=False,
            is_connected=False,
            is_wireless=True,
            is_sleeping=False,
            timestamp=now,
        )


if __name__ == "__main__":
    reader = DeluxBatteryReader()
    print("Чтение заряда Delux M800 Ultra...")
    status = reader.read_battery_status()
    print(f"Подключено: {status.is_connected}")
    print(f"Спит: {status.is_sleeping}")
    print(f"Заряд: {status.percentage}%")
    print(f"Заряжается: {status.is_charging}")
    print(f"Беспроводной режим: {status.is_wireless}")
    if status.raw_response:
        print(f"Raw data: {status.raw_response}")
