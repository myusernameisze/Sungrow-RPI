"""Generate deterministic documentation renders in docs/images/ using dashboard.py."""

from __future__ import annotations

from pathlib import Path
import random
import sys

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dashboard  # noqa: E402
from sungrow_modbus import SolarMetrics  # noqa: E402

OUT_DIR = ROOT / "docs" / "images"
PAPER_BG = (244, 243, 238)  # #F4F3EE
EINK_INK = (24, 26, 27)     # #181A1B


def to_epaper_rgb(
    mono: Image.Image,
    scale: int = 1,
    paper_texture: bool = False,
    seed: int = 42,
) -> Image.Image:
    """Convert a 1-bit dashboard canvas to crisp paper-toned RGB."""
    bw = mono.convert("1")
    w, h = bw.size
    rgb = Image.new("RGB", (w, h), PAPER_BG)
    src = bw.load()
    dst = rgb.load()
    rng = random.Random(seed) if paper_texture else None

    for y in range(h):
        for x in range(w):
            base = PAPER_BG if src[x, y] else EINK_INK
            if rng is not None:
                d = rng.randint(-2, 2)
                dst[x, y] = (
                    max(0, min(255, base[0] + d)),
                    max(0, min(255, base[1] + d)),
                    max(0, min(255, base[2] + d)),
                )
            else:
                dst[x, y] = base

    if scale > 1:
        rgb = rgb.resize((w * scale, h * scale), Image.Resampling.NEAREST)
    return rgb


def generate_hero_render() -> Path:
    """Render high-resolution Waveshare 2.7-inch e-Paper HAT V2 technical hero image."""
    w, h = 1280, 760
    img = Image.new("RGB", (w, h), (15, 20, 29))
    draw = ImageDraw.Draw(img)

    # Subtle vertical studio gradient
    for y in range(h):
        t = y / (h - 1)
        r = int(14 + 10 * (1.0 - t))
        g = int(19 + 13 * (1.0 - t))
        b = int(28 + 18 * (1.0 - t))
        draw.line((0, y, w, y), fill=(r, g, b))

    # PCB dimensions centered
    pcb_w, pcb_h = 980, 620
    px0 = (w - pcb_w) // 2
    py0 = (h - pcb_h) // 2 - 14
    px1, py1 = px0 + pcb_w, py0 + pcb_h

    # Soft drop shadow
    for off in range(18, 0, -2):
        shade = 8 + (18 - off) // 3
        draw.rounded_rectangle(
            (px0 + off, py0 + off + 8, px1 + off, py1 + off + 8),
            radius=20,
            fill=(shade, shade + 3, shade + 7),
        )

    # Dark navy Waveshare PCB
    draw.rounded_rectangle(
        (px0, py0, px1, py1),
        radius=18,
        fill=(18, 44, 78),
        outline=(42, 84, 134),
        width=2,
    )
    # Silkscreen inner perimeter
    draw.rounded_rectangle(
        (px0 + 14, py0 + 14, px1 - 14, py1 - 14),
        radius=12,
        outline=(110, 148, 190),
        width=1,
    )

    # 40-pin GPIO header silkscreen footprint along top PCB edge
    gpio_x0 = px0 + 180
    gpio_y0 = py0 + 18
    draw.rounded_rectangle(
        (gpio_x0, gpio_y0, gpio_x0 + 420, gpio_y0 + 34),
        radius=4,
        fill=(12, 31, 56),
        outline=(175, 198, 224),
        width=1,
    )
    for col in range(20):
        gx = gpio_x0 + 14 + col * 20
        for row in range(2):
            gy = gpio_y0 + 9 + row * 14
            draw.ellipse((gx - 4, gy - 4, gx + 4, gy + 4), fill=(212, 175, 55), outline=(90, 72, 20))
            draw.ellipse((gx - 2, gy - 2, gx + 2, gy + 2), fill=(10, 14, 20))

    # 4 corner mounting holes with copper pads
    for hx, hy in (
        (px0 + 38, py0 + 38),
        (px1 - 38, py0 + 38),
        (px0 + 38, py1 - 38),
        (px1 - 38, py1 - 38),
    ):
        draw.ellipse((hx - 22, hy - 22, hx + 22, hy + 22), fill=(214, 175, 68), outline=(140, 108, 28), width=2)
        draw.ellipse((hx - 11, hy - 11, hx + 11, hy + 11), fill=(13, 18, 26))

    # Matte light bezel around the e-ink glass
    bezel_w, bezel_h = 852, 514
    bx0 = px0 + (pcb_w - bezel_w) // 2 + 12
    by0 = py0 + 62
    bx1, by1 = bx0 + bezel_w, by0 + bezel_h
    draw.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=8,
        fill=(232, 234, 229),
        outline=(180, 184, 178),
        width=2,
    )
    # Recessed inner frame
    draw.rectangle(
        (bx0 + 24, by0 + 18, bx1 - 24, by1 - 18),
        fill=(213, 216, 210),
        outline=(168, 172, 166),
        width=1,
    )

    # FPC ribbon cable stub on left side of bezel
    draw.rectangle((px0 + 24, by0 + 195, bx0, by0 + 315), fill=(196, 134, 48), outline=(145, 96, 28))
    for i in range(6):
        ry = by0 + 208 + i * 18
        draw.line((px0 + 28, ry, bx0 - 2, ry), fill=(232, 182, 92), width=2)

    # Render real 264x176 daytime solar frame scaled 3x (792x528 -> crop/fit inside bezel 792x468? No! Use 3x = 792x528? Let's make bezel fit 792x528 cleanly!)
    # Adjust: 3x of 264x176 is 792x528. Let's size PCB & bezel so 792x528 fits with zero distortion!
    return _render_hero_exact()


def _render_hero_exact() -> Path:
    w, h = 1280, 760
    img = Image.new("RGB", (w, h), (15, 20, 29))
    draw = ImageDraw.Draw(img)

    for y in range(h):
        t = y / (h - 1)
        draw.line(
            (0, y, w, y),
            fill=(int(13 + 9 * (1 - t)), int(18 + 12 * (1 - t)), int(27 + 17 * (1 - t))),
        )

    screen_scale = 3
    sw = dashboard.WIDTH * screen_scale   # 792
    sh = dashboard.HEIGHT * screen_scale  # 528

    pcb_w, pcb_h = 980, 650
    px0 = (w - pcb_w) // 2
    py0 = (h - pcb_h) // 2 - 12
    px1, py1 = px0 + pcb_w, py0 + pcb_h

    for off in range(18, 0, -2):
        shade = 8 + (18 - off) // 3
        draw.rounded_rectangle(
            (px0 + off, py0 + off + 8, px1 + off, py1 + off + 8),
            radius=20,
            fill=(shade, shade + 3, shade + 7),
        )

    draw.rounded_rectangle(
        (px0, py0, px1, py1),
        radius=18,
        fill=(18, 44, 78),
        outline=(48, 92, 146),
        width=2,
    )
    draw.rounded_rectangle(
        (px0 + 14, py0 + 14, px1 - 14, py1 - 14),
        radius=12,
        outline=(98, 138, 182),
        width=1,
    )

    # 40-pin GPIO footprint at top edge
    gpio_x0 = px0 + 270
    gpio_y0 = py0 + 14
    draw.rounded_rectangle(
        (gpio_x0, gpio_y0, gpio_x0 + 440, gpio_y0 + 30),
        radius=4,
        fill=(12, 30, 54),
        outline=(168, 192, 218),
        width=1,
    )
    for col in range(20):
        gx = gpio_x0 + 16 + col * 21
        for row in range(2):
            gy = gpio_y0 + 9 + row * 12
            draw.ellipse((gx - 4, gy - 4, gx + 4, gy + 4), fill=(214, 175, 68), outline=(92, 74, 20))
            draw.ellipse((gx - 2, gy - 2, gx + 2, gy + 2), fill=(10, 14, 20))

    # 4 mounting holes with gold copper pads
    for hx, hy in (
        (px0 + 36, py0 + 36),
        (px1 - 36, py0 + 36),
        (px0 + 36, py1 - 36),
        (px1 - 36, py1 - 36),
    ):
        draw.ellipse((hx - 20, hy - 20, hx + 20, hy + 20), fill=(214, 175, 68), outline=(140, 108, 28), width=2)
        draw.ellipse((hx - 10, hy - 10, hx + 10, hy + 10), fill=(13, 18, 26))

    # Bezel framing exact 792x528 active e-ink area
    sx0 = px0 + (pcb_w - sw) // 2 + 12
    sy0 = py0 + 54
    sx1, sy1 = sx0 + sw, sy0 + sh

    draw.rounded_rectangle(
        (sx0 - 24, sy0 - 12, sx1 + 24, sy1 + 12),
        radius=8,
        fill=(232, 234, 229),
        outline=(176, 180, 174),
        width=2,
    )
    draw.rectangle(
        (sx0 - 4, sy0 - 4, sx1 + 4, sy1 + 4),
        fill=(206, 209, 203),
        outline=(164, 168, 162),
        width=1,
    )

    # FPC ribbon tab on left edge
    draw.rectangle((px0 + 26, sy0 + 204, sx0 - 24, sy0 + 324), fill=(198, 136, 48), outline=(148, 98, 28))
    for i in range(6):
        ry = sy0 + 218 + i * 18
        draw.line((px0 + 30, ry, sx0 - 26, ry), fill=(236, 186, 94), width=2)

    # Bottom PCB edge: 4 tactile buttons KEY1..KEY4 + Waveshare silkscreen
    label_font = dashboard.get_font(12, bold=True)
    for idx in range(4):
        kx = px0 + 185 + idx * 175
        ky = py1 - 38
        draw.rounded_rectangle(
            (kx - 20, ky - 11, kx + 20, ky + 11),
            radius=4,
            fill=(205, 210, 216),
            outline=(120, 128, 136),
            width=1,
        )
        draw.ellipse((kx - 8, ky - 8, kx + 8, ky + 8), fill=(52, 58, 66), outline=(28, 32, 38))
        draw.text((kx + 26, ky - 7), f"KEY{idx + 1}", fill=(224, 234, 244), font=label_font)

    silk_font = dashboard.get_font(13, bold=True)
    draw.text((px1 - 240, py0 + 20), "2.7inch e-Paper HAT V2", fill=(214, 228, 242), font=silk_font)

    # Paste real rendered e-ink screen
    daytime = SolarMetrics(
        timestamp=0.0,
        home_power=1200,
        solar_power=3400,
        battery_charging_power=2100,
        battery_discharging_power=0,
        battery_soc=68.0,
        home_energy_today=8.4,
        solar_energy_today=14.2,
        grid_import_today=1.6,
        grid_export_today=0.4,
    )
    screen_rgb = to_epaper_rgb(dashboard.render(daytime), scale=screen_scale, paper_texture=True)
    img.paste(screen_rgb, (sx0, sy0))

    cap_font = dashboard.get_font(14, bold=False)
    caption = "Sungrow-RPI  ·  Waveshare 2.7\" e-Paper HAT V2 (264×176)  ·  Direct Read-Only Modbus TCP"
    cb = draw.textbbox((0, 0), caption, font=cap_font)
    draw.text(((w - (cb[2] - cb[0])) // 2, h - 34), caption, fill=(176, 190, 208), font=cap_font)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "hero-epaper-hat.png"
    img.save(out, format="PNG")
    return out


def generate_partial_refresh_gif() -> Path:
    """Render crisp 3-frame animated GIF highlighting SSD1680 partial windows."""
    scale = 3
    sw = dashboard.WIDTH * scale   # 792
    sh = dashboard.HEIGHT * scale  # 528
    cw, ch = 860, 646
    sx0 = (cw - sw) // 2
    sy0 = 84

    frames_spec = [
        (
            "t = 0s  ·  Base Refresh (0x24 / 0x26)",
            "Full 264×176 frame initialization",
            SolarMetrics(0.0, 1200, 3400, 2100, 0, 68.0, 8.4, 14.2, 1.6, 0.4),
            (),
        ),
        (
            "t = 2s  ·  Fast Partial Window (Δ ≥ 250 W)",
            "SSD1680 0x44/0x45 updates only 3 tiles (~635 ms, no full flash)",
            SolarMetrics(2.0, 2600, 1900, 0, 710, 68.0, 8.4, 14.2, 1.6, 0.4),
            ((0, 0), (1, 0), (2, 0)),
        ),
        (
            "t = 6s  ·  4s Normal Partial (small delta)",
            "SSD1680 0x44/0x45 updates only 2 tiles (CASA + SOC)",
            SolarMetrics(6.0, 2500, 1900, 0, 710, 67.0, 8.4, 14.2, 1.6, 0.4),
            ((0, 0), (3, 0)),
        ),
    ]

    title_font = dashboard.get_font(18, bold=True)
    sub_font = dashboard.get_font(13, bold=False)
    badge_font = dashboard.get_font(11, bold=True)

    gif_frames: list[Image.Image] = []
    for header_text, sub_text, metrics, dirty_coords in frames_spec:
        card = Image.new("RGB", (cw, ch), (20, 26, 36))
        draw = ImageDraw.Draw(card)

        draw.text((sx0, 20), header_text, fill=(236, 241, 248), font=title_font)
        draw.text((sx0, 48), sub_text, fill=(148, 166, 188), font=sub_font)

        # Bezel shadow/frame
        draw.rounded_rectangle(
            (sx0 - 10, sy0 - 10, sx0 + sw + 10, sy0 + sh + 10),
            radius=8,
            fill=(224, 226, 220),
            outline=(110, 122, 138),
            width=2,
        )

        screen_rgb = to_epaper_rgb(dashboard.render(metrics), scale=scale, paper_texture=False)
        card.paste(screen_rgb, (sx0, sy0))

        # Highlight exact SSD1680 dynamic tile windows (ly=16..87 for row 0)
        for col, row in dirty_coords:
            lx0 = col * dashboard.CELL_W + 1
            lx1 = (col + 1) * dashboard.CELL_W - 1
            ly0 = 16 if row == 0 else 104
            ly1 = 87 if row == 0 else 175
            rx0 = sx0 + lx0 * scale
            ry0 = sy0 + ly0 * scale
            rx1 = sx0 + lx1 * scale - 1
            ry1 = sy0 + ly1 * scale - 1
            draw.rectangle((rx0, ry0, rx1, ry1), outline=(37, 99, 235), width=3)
            draw.rectangle((rx0 + 4, ry0 + 3, rx0 + 70, ry0 + 21), fill=(37, 99, 235))
            draw.text((rx0 + 8, ry0 + 5), "0x44/0x45", fill=(255, 255, 255), font=badge_font)

        gif_frames.append(card.convert("P", palette=Image.Palette.ADAPTIVE, colors=128))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "live-partial-refresh.gif"
    gif_frames[0].save(
        out,
        save_all=True,
        append_images=gif_frames[1:],
        duration=[1800, 2000, 2200],
        loop=0,
        optimize=False,
    )
    return out


def generate_display_states() -> Path:
    """Render 2x pixel-accurate side-by-side strip of 3 real operating states."""
    scale = 2
    sw = dashboard.WIDTH * scale   # 528
    sh = dashboard.HEIGHT * scale  # 352
    pad = 28
    gap = 24
    top_h = 54
    bot_h = 44

    states = [
        (
            "Solar Surplus & Charging",
            "PV 3.4 kW → Home 1.2 kW + Batt CAR 2.1 kW",
            SolarMetrics(0.0, 1200, 3400, 2100, 0, 68.0, 8.4, 14.2, 1.6, 0.4),
        ),
        (
            "Evening Battery Discharge",
            "Batt SCA 1.4 kW → Home 1.5 kW",
            SolarMetrics(0.0, 1480, 90, 0, 1390, 52.0, 13.7, 19.6, 1.8, 4.1),
        ),
        (
            "Night Grid Import",
            "Battery empty (12%) · Home 620 W from grid",
            SolarMetrics(0.0, 620, 0, 0, 0, 12.0, 18.2, 19.6, 4.9, 4.1),
        ),
    ]

    total_w = pad * 2 + sw * 3 + gap * 2
    total_h = top_h + sh + bot_h + pad
    strip = Image.new("RGB", (total_w, total_h), (24, 30, 40))
    draw = ImageDraw.Draw(strip)

    title_font = dashboard.get_font(16, bold=True)
    sub_font = dashboard.get_font(12, bold=False)

    for idx, (title, subtitle, metrics) in enumerate(states):
        x0 = pad + idx * (sw + gap)
        y0 = top_h

        draw.rounded_rectangle(
            (x0 - 8, y0 - 8, x0 + sw + 8, y0 + sh + 8),
            radius=6,
            fill=(228, 230, 224),
            outline=(110, 120, 134),
            width=2,
        )
        screen_rgb = to_epaper_rgb(dashboard.render(metrics), scale=scale, paper_texture=True, seed=42 + idx)
        strip.paste(screen_rgb, (x0, y0))

        draw.text((x0, 18), title, fill=(238, 242, 248), font=title_font)
        draw.text((x0, y0 + sh + 18), subtitle, fill=(166, 180, 198), font=sub_font)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "display-states.png"
    strip.save(out, format="PNG")
    return out


def main() -> int:
    paths = [
        generate_hero_render(),
        generate_partial_refresh_gif(),
        generate_display_states(),
    ]
    for p in paths:
        print(f"Generated {p.relative_to(ROOT)} ({p.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
