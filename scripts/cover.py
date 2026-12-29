"""Generate dynamic Tech Dispatch (900x383) cover PNGs with Pillow."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Tuple

from PIL import Image, ImageDraw, ImageFont

from scripts.config import STATIC_DIR

COVER_WIDTH = 900
COVER_HEIGHT = 383

CJK_BOLD_CANDIDATES = (
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)

MONO_CANDIDATES = (
    "/System/Library/Fonts/SFNSMono.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
)

LATIN_BOLD_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


def _hex_to_rgb(color: str) -> Tuple[int, int, int]:
    c = color.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _find_font(candidates: tuple[str, ...]) -> str | None:
    for path in candidates:
        if Path(path).exists():
            return path
    return None


def _load_font(path: str | None, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if path:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            pass
    return ImageFont.load_default()


def _has_non_ascii(text: str) -> bool:
    return any(ord(ch) > 127 for ch in text)


def generate_cover(
    output_path: Path,
    *,
    title: str = "老张的每日书签",
    subtitle: str = "TECH DISPATCH · 科技 / AI / 独立思考",
    badge_text: str = "ISSUE #001 // 2026-12-29",
    stats_text: str = "[ DAILY DIGEST ]  ·  news.lzhang.tech",
    accent_hex: str = "#38BDF8",
    secondary_hex: str = "#10B981",
) -> Path:
    """Render a crisp 900x383 Tech Dispatch cover PNG and return its path."""
    accent = _hex_to_rgb(accent_hex)
    secondary = _hex_to_rgb(secondary_hex)

    # 1. Deep obsidian-navy vertical/diagonal gradient background
    img = Image.new("RGB", (COVER_WIDTH, COVER_HEIGHT), (8, 13, 24))
    px = img.load()
    for y in range(COVER_HEIGHT):
        ty = y / (COVER_HEIGHT - 1)
        for x in range(COVER_WIDTH):
            tx = x / (COVER_WIDTH - 1)
            r = int(8 + 9 * tx + 5 * ty)
            g = int(13 + 18 * tx + 11 * ty)
            b = int(24 + 34 * tx + 18 * (1 - ty))
            px[x, y] = (r, g, b)

    draw = ImageDraw.Draw(img, "RGBA")

    # 2. Subtle tech grid lines + dot intersections
    grid_color = (56, 189, 248, 16)
    for x in range(36, COVER_WIDTH, 36):
        draw.line([(x, 0), (x, COVER_HEIGHT)], fill=grid_color, width=1)
    for y in range(36, COVER_HEIGHT, 36):
        draw.line([(0, y), (COVER_WIDTH, y)], fill=grid_color, width=1)

    # 3. Soft glow orb on the right side
    cx, cy = 735, 192
    for radius, alpha in ((165, 14), (125, 22), (88, 30)):
        draw.ellipse(
            (cx - radius, cy - radius, cx + radius, cy + radius),
            fill=(*accent, alpha),
        )
    # Concentric radar rings
    draw.ellipse((cx - 112, cy - 112, cx + 112, cy + 112), outline=(*accent, 85), width=2)
    draw.ellipse((cx - 72, cy - 72, cx + 72, cy + 72), outline=(*secondary, 110), width=2)
    draw.ellipse((cx - 32, cy - 32, cx + 32, cy + 32), outline=(*accent, 145), width=2)
    draw.line([(cx - 126, cy), (cx + 126, cy)], fill=(*accent, 55), width=1)
    draw.line([(cx, cy - 126), (cx, cy + 126)], fill=(*accent, 55), width=1)
    # Stylized signal dot
    draw.ellipse((cx + 46, cy - 56, cx + 58, cy - 44), fill=(*secondary, 255))
    draw.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), fill=(248, 250, 252, 240))

    # 4. Top terminal window frame + outer border
    draw.rounded_rectangle(
        (24, 22, COVER_WIDTH - 24, COVER_HEIGHT - 22),
        radius=16,
        outline=(148, 163, 184, 58),
        width=2,
    )
    draw.line([(24, 72), (COVER_WIDTH - 24, 72)], fill=(148, 163, 184, 42), width=1)

    # Terminal traffic lights
    dot_colors = [(*secondary, 245), (245, 158, 11, 245), (*accent, 245)]
    for idx, color in enumerate(dot_colors):
        dx = 52 + idx * 22
        draw.ellipse((dx - 6, 47 - 6, dx + 6, 47 + 6), fill=color)

    # 5. Load fonts with safe fallbacks (no tofu boxes!)
    cjk_font_path = _find_font(CJK_BOLD_CANDIDATES)
    mono_font_path = _find_font(MONO_CANDIDATES)
    latin_bold_path = _find_font(LATIN_BOLD_CANDIDATES)

    display_title = title
    display_subtitle = subtitle
    display_badge = badge_text
    display_stats = stats_text

    if cjk_font_path:
        title_font = _load_font(cjk_font_path, 52)
        sub_font = _load_font(cjk_font_path, 22)
    else:
        title_font = _load_font(latin_bold_path or mono_font_path, 44)
        sub_font = _load_font(mono_font_path or latin_bold_path, 19)
        if _has_non_ascii(display_title):
            display_title = "LAOZHANG BOOKMARKS"
        if _has_non_ascii(display_subtitle):
            display_subtitle = "TECH DISPATCH // TECH · AI · THINKING"
        if _has_non_ascii(display_badge):
            display_badge = "TECH DISPATCH"
        if _has_non_ascii(display_stats):
            display_stats = "[ DAILY DIGEST ]  ·  news.lzhang.tech"

    mono_sm = _load_font(mono_font_path or latin_bold_path, 16)
    mono_xs = _load_font(mono_font_path or latin_bold_path, 15)

    # Top-right issue badge pill
    badge_bbox = draw.textbbox((0, 0), display_badge, font=mono_sm)
    badge_w = badge_bbox[2] - badge_bbox[0]
    badge_h = badge_bbox[3] - badge_bbox[1]
    bx2 = COVER_WIDTH - 46
    bx1 = bx2 - badge_w - 28
    by1 = 47 - (badge_h // 2) - 8
    by2 = by1 + badge_h + 16
    draw.rounded_rectangle(
        (bx1, by1, bx2, by2),
        radius=999,
        fill=(*accent, 34),
        outline=(*accent, 145),
        width=1,
    )
    draw.text((bx1 + 14, by1 + 6), display_badge, font=mono_sm, fill=(224, 242, 254, 255))

    # Terminal prompt tag
    draw.text((54, 108), "> ./dispatch --today", font=mono_sm, fill=(*secondary, 235))

    # Main Title
    draw.text((52, 144), display_title, font=title_font, fill=(248, 250, 252, 255))

    # Accent underline bar
    draw.rounded_rectangle((54, 224, 196, 230), radius=3, fill=(*accent, 240))
    draw.rounded_rectangle((204, 224, 248, 230), radius=3, fill=(*secondary, 240))

    # Subtitle
    draw.text((54, 248), display_subtitle, font=sub_font, fill=(148, 163, 184, 245))

    # Bottom telemetry bar
    draw.line([(52, 304), (COVER_WIDTH - 52, 304)], fill=(148, 163, 184, 48), width=1)
    draw.ellipse((54, 325, 62, 333), fill=(*secondary, 255))
    draw.text((72, 319), display_stats, font=mono_xs, fill=(203, 213, 225, 240))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, format="PNG", optimize=True)
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 900x383 终端情报局风格封面图")
    parser.add_argument(
        "--out",
        type=str,
        default=str(STATIC_DIR / "wechat-cover.png"),
        help="输出 PNG 文件路径",
    )
    parser.add_argument("--title", type=str, default="老张的每日书签")
    parser.add_argument("--subtitle", type=str, default="TECH DISPATCH · 科技 / AI / 独立思考")
    parser.add_argument("--badge", type=str, default="ISSUE #001 // 2026-12-29")
    parser.add_argument("--stats", type=str, default="[ DAILY DIGEST ]  ·  news.lzhang.tech")
    args = parser.parse_args()

    out = generate_cover(
        Path(args.out),
        title=args.title,
        subtitle=args.subtitle,
        badge_text=args.badge,
        stats_text=args.stats,
    )
    print(f"封面图已生成: {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
