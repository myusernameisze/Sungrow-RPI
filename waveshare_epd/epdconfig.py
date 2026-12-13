# /*****************************************************************************
# * | File        :   epdconfig.py
# * | Author      :   Waveshare team
# * | Function    :   Hardware underlying interface
# * | Info        :
# *----------------
# * | This version:   V1.2
# * | Date        :   2022-10-29
# * | Info        :
# ******************************************************************************
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documnetation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to  whom the Software is
# furished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS OR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.

import functools
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

RST_PIN = 17
DC_PIN = 25
CS_PIN = 8
BUSY_PIN = 24
PWR_PIN = 18

KEY1_PIN = 5   # Physical Pin 29 -> Page 1 (Dashboard)
KEY2_PIN = 6   # Physical Pin 31 -> Page 2 (Solar Detail)
KEY3_PIN = 13  # Physical Pin 33 -> Page 3 (4 Battery Banks)
KEY4_PIN = 19  # Physical Pin 35 -> Page 4 (Grid Detail)
KEY_PAGE_MAP: tuple[tuple[int, int], ...] = (
    (KEY1_PIN, 1),
    (KEY2_PIN, 2),
    (KEY3_PIN, 3),
    (KEY4_PIN, 4),
)

_SPI_CHUNK_SIZE = 4096


def is_raspberry_pi() -> bool:
    """Return True when running on Raspberry Pi hardware."""
    try:
        cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "Raspberry Pi" in cpuinfo or "BCM2" in cpuinfo


class HatButtons:
    """Thread-safe active-low listener for Waveshare 2.7" e-Paper HAT V2 KEY1..KEY4."""

    def __init__(
        self,
        on_press: Callable[[int], None],
        enabled: bool = True,
        button_factory: Callable[[int], Any] | None = None,
    ) -> None:
        self._on_press = on_press
        self._buttons: list[Any] = []
        if not enabled:
            return

        try:
            if button_factory is None:
                import gpiozero

                def factory(pin: int) -> Any:
                    return gpiozero.Button(pin, pull_up=True, bounce_time=0.05)

            else:
                factory = button_factory

            for pin, page in KEY_PAGE_MAP:
                btn = factory(pin)
                btn.when_pressed = functools.partial(self._on_press, page)
                self._buttons.append(btn)
        except Exception as exc:  # noqa: BLE001
            logger.warning("GPIO button initialization failed (%s); continuing without buttons", exc)
            self.close()

    def close(self) -> None:
        """Close all opened button instances cleanly."""
        for btn in self._buttons:
            try:
                btn.close()
            except Exception:  # noqa: BLE001
                pass
        self._buttons.clear()


class RaspberryPi:
    """Raspberry Pi SPI + gpiozero hardware backend."""

    RST_PIN = RST_PIN
    DC_PIN = DC_PIN
    CS_PIN = CS_PIN
    BUSY_PIN = BUSY_PIN
    PWR_PIN = PWR_PIN

    def __init__(self) -> None:
        self.SPI = None
        self._spi_open = False
        self.GPIO_RST_PIN = None
        self.GPIO_DC_PIN = None
        self.GPIO_PWR_PIN = None
        self.GPIO_BUSY_PIN = None

    def _ensure_gpio(self) -> None:
        if self.GPIO_RST_PIN is not None:
            return
        import gpiozero
        import spidev

        self.SPI = spidev.SpiDev()
        self.GPIO_RST_PIN = gpiozero.LED(self.RST_PIN)
        self.GPIO_DC_PIN = gpiozero.LED(self.DC_PIN)
        self.GPIO_PWR_PIN = gpiozero.LED(self.PWR_PIN)
        self.GPIO_BUSY_PIN = gpiozero.Button(self.BUSY_PIN, pull_up=False)

    def digital_write(self, pin: int, value: int) -> None:
        self._ensure_gpio()
        if pin == self.RST_PIN:
            self.GPIO_RST_PIN.on() if value else self.GPIO_RST_PIN.off()
        elif pin == self.DC_PIN:
            self.GPIO_DC_PIN.on() if value else self.GPIO_DC_PIN.off()
        elif pin == self.PWR_PIN:
            self.GPIO_PWR_PIN.on() if value else self.GPIO_PWR_PIN.off()

    def digital_read(self, pin: int) -> int:
        self._ensure_gpio()
        if pin == self.BUSY_PIN:
            return int(self.GPIO_BUSY_PIN.value)
        if pin == self.RST_PIN:
            return int(self.GPIO_RST_PIN.value)
        if pin == self.DC_PIN:
            return int(self.GPIO_DC_PIN.value)
        if pin == self.PWR_PIN:
            return int(self.GPIO_PWR_PIN.value)
        return 0

    def delay_ms(self, delaytime: float) -> None:
        time.sleep(delaytime / 1000.0)

    def spi_writebyte(self, data: list[int] | bytes | bytearray) -> None:
        self.SPI.writebytes(list(data))

    def spi_writebyte2(self, data: list[int] | bytes | bytearray) -> None:
        buf = list(data) if not isinstance(data, (bytes, bytearray)) else data
        for offset in range(0, len(buf), _SPI_CHUNK_SIZE):
            self.SPI.writebytes2(buf[offset : offset + _SPI_CHUNK_SIZE])

    def module_init(self) -> int:
        self._ensure_gpio()
        self.GPIO_PWR_PIN.on()
        if not self._spi_open:
            self.SPI.open(0, 0)
            self.SPI.max_speed_hz = 4000000
            self.SPI.mode = 0b00
            self._spi_open = True
        return 0

    def module_exit(self) -> None:
        logger.debug("spi end")
        if self.SPI is not None:
            try:
                if self._spi_open:
                    self.SPI.close()
            except OSError:
                pass
            self._spi_open = False
            self.SPI = None

        logger.debug("close 5V, Module enters 0 power consumption ...")
        for attr in ("GPIO_RST_PIN", "GPIO_DC_PIN", "GPIO_PWR_PIN"):
            pin_obj = getattr(self, attr, None)
            if pin_obj is not None:
                try:
                    pin_obj.off()
                    pin_obj.close()
                except Exception:
                    pass
                setattr(self, attr, None)

        if self.GPIO_BUSY_PIN is not None:
            try:
                self.GPIO_BUSY_PIN.close()
            except Exception:
                pass
            self.GPIO_BUSY_PIN = None


class _StubHardware:
    """No-op backend used on non-Raspberry Pi hosts (e.g. --preview mode)."""

    RST_PIN = RST_PIN
    DC_PIN = DC_PIN
    CS_PIN = CS_PIN
    BUSY_PIN = BUSY_PIN
    PWR_PIN = PWR_PIN

    def digital_write(self, pin: int, value: int) -> None:
        pass

    def digital_read(self, pin: int) -> int:
        return 0

    def delay_ms(self, delaytime: float) -> None:
        time.sleep(delaytime / 1000.0)

    def spi_writebyte(self, data: list[int] | bytes | bytearray) -> None:
        pass

    def spi_writebyte2(self, data: list[int] | bytes | bytearray) -> None:
        pass

    def module_init(self) -> int:
        raise RuntimeError(
            "Waveshare e-Paper hardware is unavailable on this host; "
            "run with --preview or PREVIEW_ONLY=true."
        )

    def module_exit(self) -> None:
        pass


_implementation: RaspberryPi | _StubHardware | None = None


def _get_impl() -> RaspberryPi | _StubHardware:
    global _implementation
    if _implementation is None:
        preview_only = os.environ.get("PREVIEW_ONLY", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if not preview_only and is_raspberry_pi():
            _implementation = RaspberryPi()
        else:
            _implementation = _StubHardware()
    return _implementation


def digital_write(pin: int, value: int) -> None:
    _get_impl().digital_write(pin, value)


def digital_read(pin: int) -> int:
    return _get_impl().digital_read(pin)


def delay_ms(delaytime: float) -> None:
    _get_impl().delay_ms(delaytime)


def spi_writebyte(data: list[int] | bytes | bytearray) -> None:
    _get_impl().spi_writebyte(data)


def spi_writebyte2(data: list[int] | bytes | bytearray) -> None:
    _get_impl().spi_writebyte2(data)


def module_init() -> int:
    return _get_impl().module_init()


def module_exit() -> None:
    if _implementation is not None:
        _implementation.module_exit()
