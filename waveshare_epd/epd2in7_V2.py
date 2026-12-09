# /*****************************************************************************
# * | File        :   epd2in7_V2.py
# * | Author      :   Waveshare team
# * | Function    :   Electronic paper driver
# * | Info        :
# *----------------
# * | This version:   V1.0
# * | Date        :   2022-09-17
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

import logging

from . import epdconfig

EPD_WIDTH = 176
EPD_HEIGHT = 264

logger = logging.getLogger(__name__)


class EPD:
    """Waveshare 2.7-inch e-Paper V2 (SSD1680) driver."""

    def __init__(self) -> None:
        self.reset_pin = epdconfig.RST_PIN
        self.dc_pin = epdconfig.DC_PIN
        self.busy_pin = epdconfig.BUSY_PIN
        self.cs_pin = epdconfig.CS_PIN
        self.width = EPD_WIDTH
        self.height = EPD_HEIGHT

    def reset(self) -> None:
        epdconfig.digital_write(self.reset_pin, 1)
        epdconfig.delay_ms(20)
        epdconfig.digital_write(self.reset_pin, 0)
        epdconfig.delay_ms(10)
        epdconfig.digital_write(self.reset_pin, 1)
        epdconfig.delay_ms(20)

    def send_command(self, command: int) -> None:
        epdconfig.digital_write(self.dc_pin, 0)
        epdconfig.spi_writebyte([command])

    def send_data(self, data: int) -> None:
        epdconfig.digital_write(self.dc_pin, 1)
        epdconfig.spi_writebyte([data])

    def send_data_bulk(self, data: bytes | bytearray | list[int]) -> None:
        epdconfig.digital_write(self.dc_pin, 1)
        epdconfig.spi_writebyte2(data)

    def ReadBusy(self) -> None:
        logger.debug("e-Paper busy")
        while epdconfig.digital_read(self.busy_pin) == 1:
            epdconfig.delay_ms(10)
        logger.debug("e-Paper busy release")

    def TurnOnDisplay(self) -> None:
        self.send_command(0x22)
        self.send_data(0xF7)
        self.send_command(0x20)
        self.ReadBusy()

    def TurnOnDisplay_Fast(self) -> None:
        self.send_command(0x22)
        self.send_data(0xC7)
        self.send_command(0x20)
        self.ReadBusy()

    def TurnOnDisplay_Partial(self) -> None:
        self.send_command(0x22)
        self.send_data(0xFF)
        self.send_command(0x20)
        self.ReadBusy()

    def _set_ram_window(
        self, x_byte_start: int, x_byte_end: int, y_start: int, y_end: int
    ) -> None:
        self.send_command(0x44)  # RAM X start/end
        self.send_data(x_byte_start & 0xFF)
        self.send_data(x_byte_end & 0xFF)
        self.send_command(0x45)  # RAM Y start/end
        self.send_data(y_start & 0xFF)
        self.send_data((y_start >> 8) & 0x01)
        self.send_data(y_end & 0xFF)
        self.send_data((y_end >> 8) & 0x01)

    def _set_ram_cursor(self, x_byte: int, y: int) -> None:
        self.send_command(0x4E)  # RAM X cursor
        self.send_data(x_byte & 0xFF)
        self.send_command(0x4F)  # RAM Y cursor
        self.send_data(y & 0xFF)
        self.send_data((y >> 8) & 0x01)

    def init(self) -> int:
        if epdconfig.module_init() != 0:
            return -1

        self.reset()
        self.ReadBusy()

        self.send_command(0x12)  # SWRESET
        self.ReadBusy()

        self.send_command(0x11)  # Data entry mode: X+, Y+
        self.send_data(0x03)

        self.send_command(0x3C)  # BorderWaveform for full refresh
        self.send_data(0x05)

        self.send_command(0x18)  # Internal temperature sensor (fixes POR 0x48 default)
        self.send_data(0x80)

        self._set_ram_window(0x00, 0x15, 0x0000, 0x0107)
        self._set_ram_cursor(0x00, 0x0000)

        self.ReadBusy()
        return 0

    def init_Fast(self) -> int:
        if epdconfig.module_init() != 0:
            return -1

        self.reset()
        self.ReadBusy()

        self.send_command(0x12)  # SWRESET
        self.ReadBusy()

        self.send_command(0x18)  # Internal temperature sensor
        self.send_data(0x80)

        self.send_command(0x22)  # Load temperature value
        self.send_data(0xB1)
        self.send_command(0x20)
        self.ReadBusy()

        self.send_command(0x1A)  # Write temperature register
        self.send_data(0x64)
        self.send_data(0x00)

        self.send_command(0x11)  # Data entry mode: X+, Y+
        self.send_data(0x03)

        self._set_ram_window(0x00, 0x15, 0x0000, 0x0107)
        self._set_ram_cursor(0x00, 0x0000)

        self.send_command(0x22)  # Load temperature value
        self.send_data(0x91)
        self.send_command(0x20)
        self.ReadBusy()
        return 0

    def getbuffer(self, image) -> bytearray:
        """Convert a PIL Image (176x264 or 264x176) to SSD1680 1-bit RAM bytes."""
        row_bytes = self.width // 8 if self.width % 8 == 0 else self.width // 8 + 1
        buf = bytearray([0xFF] * (row_bytes * self.height))

        image_monocolor = image.convert("1")
        imwidth, imheight = image_monocolor.size
        pixels = image_monocolor.load()

        if imwidth == self.width and imheight == self.height:
            for y in range(imheight):
                row_off = y * row_bytes
                for x in range(imwidth):
                    if pixels[x, y] == 0:
                        buf[row_off + (x >> 3)] &= ~(0x80 >> (x & 7))
        elif imwidth == self.height and imheight == self.width:
            for y in range(imheight):
                x_byte = y >> 3
                bit_mask = ~(0x80 >> (y & 7))
                for x in range(imwidth):
                    if pixels[x, y] == 0:
                        buf[x_byte + (self.height - 1 - x) * row_bytes] &= bit_mask
        else:
            raise ValueError(
                f"Invalid image size {imwidth}x{imheight}; expected "
                f"{self.width}x{self.height} or {self.height}x{self.width}"
            )
        return buf

    def display(self, image: bytes | bytearray | list[int]) -> None:
        self.send_command(0x24)
        self.send_data_bulk(image)
        self.TurnOnDisplay()

    def display_Fast(self, image: bytes | bytearray | list[int]) -> None:
        self.send_command(0x24)
        self.send_data_bulk(image)
        self.TurnOnDisplay_Fast()

    def _write_full_planes(self, image: bytes | bytearray | list[int]) -> None:
        self._set_ram_window(0x00, 0x15, 0x0000, 0x0107)
        self._set_ram_cursor(0x00, 0x0000)
        self.send_command(0x24)
        self.send_data_bulk(image)
        self._set_ram_cursor(0x00, 0x0000)
        self.send_command(0x26)
        self.send_data_bulk(image)

    def display_Base(self, image: bytes | bytearray | list[int]) -> None:
        self.send_command(0x11)
        self.send_data(0x03)
        self._write_full_planes(image)
        self.TurnOnDisplay()

    def display_Fast_Base(self, image: bytes | bytearray | list[int]) -> None:
        self.send_command(0x11)
        self.send_data(0x03)
        self._write_full_planes(image)
        self.TurnOnDisplay_Fast()

        # Clear synthetic 0x1A=0x64 override without driving the panel so
        # subsequent Mode 2 partial updates resume internal temperature sensing.
        self.send_command(0x12)  # SWRESET
        self.ReadBusy()

        self.send_command(0x11)
        self.send_data(0x03)
        self.send_command(0x3C)
        self.send_data(0x80)
        self.send_command(0x18)
        self.send_data(0x80)
        self._write_full_planes(image)

    def prepare_partial(self) -> None:
        """Configure SSD1680 for Mode 2 partial updates without resetting controller state."""
        self.send_command(0x3C)  # BorderWaveform: VCOM (no border flash)
        self.send_data(0x80)
        self.send_command(0x18)  # Internal temperature sensor
        self.send_data(0x80)
        self.send_command(0x11)  # Data entry mode: X+, Y+
        self.send_data(0x03)

    def write_window(
        self,
        x_byte_start: int,
        x_byte_end: int,
        y_start: int,
        y_end: int,
        old_chunk: bytes | bytearray | None = None,
        new_chunk: bytes | bytearray | None = None,
    ) -> None:
        """Set a RAM window and optionally write 0x26 (old) and/or 0x24 (new) chunks."""
        self._set_ram_window(x_byte_start, x_byte_end, y_start, y_end)
        if old_chunk is not None:
            self._set_ram_cursor(x_byte_start, y_start)
            self.send_command(0x26)
            self.send_data_bulk(old_chunk)
        if new_chunk is not None:
            self._set_ram_cursor(x_byte_start, y_start)
            self.send_command(0x24)
            self.send_data_bulk(new_chunk)

    def display_Base_color(self, color: int) -> None:
        total = (self.width // 8) * self.height
        payload = bytes([color & 0xFF]) * total
        self.display_Base(payload)

    def display_Partial(
        self,
        image: bytes | bytearray | list[int],
        Xstart: int,
        Ystart: int,
        Xend: int,
        Yend: int,
    ) -> None:
        if (
            (Xstart % 8 + Xend % 8 == 8 and Xstart % 8 > Xend % 8)
            or Xstart % 8 + Xend % 8 == 0
            or (Xend - Xstart) % 8 == 0
        ):
            Xstart = Xstart // 8
            Xend = Xend // 8
        else:
            Xstart = Xstart // 8
            if Xend % 8 == 0:
                Xend = Xend // 8
            else:
                Xend = Xend // 8 + 1

        row_bytes = self.width // 8
        x_end_reg = Xend - 1
        y_end_reg = Yend - 1

        self.reset()
        self.ReadBusy()

        self.send_command(0x3C)  # BorderWaveform
        self.send_data(0x80)

        self.send_command(0x11)  # Data entry mode X+, Y+
        self.send_data(0x03)

        self.send_command(0x44)  # RAM X start/end
        self.send_data(Xstart & 0xFF)
        self.send_data(x_end_reg & 0xFF)

        self.send_command(0x45)  # RAM Y start/end
        self.send_data(Ystart & 0xFF)
        self.send_data((Ystart >> 8) & 0x01)
        self.send_data(y_end_reg & 0xFF)
        self.send_data((y_end_reg >> 8) & 0x01)

        self.send_command(0x4E)
        self.send_data(Xstart & 0xFF)
        self.send_command(0x4F)
        self.send_data(Ystart & 0xFF)
        self.send_data((Ystart >> 8) & 0x01)

        chunk = bytearray()
        for j in range(Ystart, Yend):
            row_off = j * row_bytes
            chunk.extend(image[row_off + Xstart : row_off + Xend])

        self.send_command(0x24)
        self.send_data_bulk(chunk)

        self.TurnOnDisplay_Partial()

    def Clear(self) -> None:
        total = (self.width // 8) * self.height
        blank = bytes([0xFF]) * total
        self.display_Base(blank)

    def sleep(self) -> None:
        self.send_command(0x10)
        self.send_data(0x01)
        epdconfig.delay_ms(200)
        epdconfig.module_exit()
