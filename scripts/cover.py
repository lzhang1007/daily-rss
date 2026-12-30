"""Generate dynamic Tech Dispatch (900x383) cover PNGs with Pillow."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Tuple

from PIL import Image, ImageDraw, ImageFont

from scripts.config import STATIC_DIR
from scripts.text_utils import clean_summary_noise, smart_truncate, to_simplified

COVER_WIDTH = 900
COVER_HEIGHT = 383

CJK_BOLD_CANDIDATES = (
    str(Path.home() / ".local/share/fonts/NotoSansCJK-Bold.ttc"),
    str(Path.home() / ".local/share/fonts/NotoSansCJK-Regular.ttc"),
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


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 3,
) -> list[str]:
    """Pixel-width-aware text wrapping for mixed CJK/ASCII strings without false ellipses."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return []
    lines: list[str] = []
    pos = 0
    n = len(cleaned)
    while pos < n and len(lines) < max_lines:
        is_last = len(lines) == max_lines - 1
        while pos < n and cleaned[pos] == " " and not lines:
            pos += 1
        if lines:
            while pos < n and cleaned[pos] == " ":
                pos += 1
        if pos >= n:
            break
        cur = ""
        while pos < n:
            cand = cur + cleaned[pos]
            if draw.textlength(cand, font=font) <= max_width or not cur:
                cur = cand
                pos += 1
            else:
                break
        if is_last and pos < n:
            last = cur.rstrip()
            while last and draw.textlength(last + "…", font=font) > max_width:
                last = last[:-1]
            lines.append((last.rstrip() + "…") if last else "…")
        else:
            lines.append(cur.rstrip())
    return lines


def generate_brief_card(
    output_path: Path,
    *,
    site_title: str = "老张的每日书签",
    issue_number: int = 1,
    digest_date: str = "",
    total_count: int = 40,
    tldr: list[str] | None = None,
    major_news: list[dict[str, str]] | None = None,
    cross_insight: str = "",
    footer_host: str = "news.lzhang.tech",
) -> Path:
    """Render a crisp 1080px-wide inline WeChat '今日速览' infographic PNG with large mobile-friendly typography."""
    width = 1080
    pad_x = 36
    inner_w = width - pad_x * 2

    cjk_path = _find_font(CJK_BOLD_CANDIDATES)
    mono_path = _find_font(MONO_CANDIDATES)
    latin_path = _find_font(LATIN_BOLD_CANDIDATES)

    def safe_txt(val: str, fallback: str) -> str:
        t = clean_summary_noise(to_simplified(val or ""))
        if not cjk_path and _has_non_ascii(t):
            return fallback
        return t

    if cjk_path:
        f_brand = _load_font(cjk_path, 50)
        f_section = _load_font(cjk_path, 42)
        f_body = _load_font(cjk_path, 40)
        f_card_title = _load_font(cjk_path, 44)
        f_small = _load_font(cjk_path, 34)
        f_meta = _load_font(mono_path or cjk_path, 36)
        f_footer = _load_font(cjk_path, 30)
    else:
        f_brand = _load_font(latin_path or mono_path, 44)
        f_section = _load_font(latin_path or mono_path, 36)
        f_body = _load_font(mono_path or latin_path, 34)
        f_card_title = _load_font(latin_path or mono_path, 36)
        f_small = _load_font(mono_path or latin_path, 28)
        f_meta = _load_font(mono_path or latin_path, 30)
        f_footer = _load_font(mono_path or latin_path, 26)

    # Scratch draw for exact measurement
    tmp_img = Image.new("RGB", (width, 100), (11, 18, 32))
    md = ImageDraw.Draw(tmp_img)

    title_txt = safe_txt(site_title, "LAOZHANG BOOKMARKS")
    badge_txt = f"#{issue_number:03d}" + (f" · {digest_date}" if digest_date else "")
    count_txt = safe_txt(f"共 {total_count} 篇精选", f"{total_count} articles")

    tldr_lines_list: list[list[str]] = []
    for item in (tldr or [])[:3]:
        s = safe_txt(str(item), "Key signal summary")
        if s:
            tldr_lines_list.append(_wrap_text(md, s, f_body, inner_w - 102, max_lines=4))

    cross_txt = safe_txt(cross_insight, "")
    cross_lines = _wrap_text(md, f"跨界脉络：{cross_txt}", f_small, inner_w - 56, max_lines=4) if cross_txt else []

    major_blocks: list[dict[str, Any]] = []
    for idx, mn in enumerate((major_news or [])[:3], start=1):
        cat = safe_txt(str(mn.get("category") or ""), "NEWS")
        src = safe_txt(str(mn.get("source") or ""), "")
        m_title = safe_txt(str(mn.get("title") or ""), f"Top Story {idx}")
        m_impact = safe_txt(str(mn.get("impact") or mn.get("reason") or ""), "")
        t_lines = _wrap_text(md, m_title, f_card_title, inner_w - 56, max_lines=3)
        imp_label = "影响：" if mn.get("impact") else "看点："
        i_lines = _wrap_text(md, f"{imp_label}{m_impact}", f_small, inner_w - 56, max_lines=3) if m_impact else []
        major_blocks.append(
            {
                "idx": idx,
                "meta": f"TOP {idx}" + (f" · {cat}" if cat else "") + (f" · {src}" if src else ""),
                "title_lines": t_lines,
                "impact_lines": i_lines,
            }
        )

    # Compute exact dynamic height
    y = 40
    header_h = 138
    y += header_h + 28

    tldr_box_h = 0
    if tldr_lines_list or cross_lines:
        tldr_box_h = 84  # section header
        for lines in tldr_lines_list:
            tldr_box_h += max(1, len(lines)) * 56 + 22
        if cross_lines:
            tldr_box_h += 24 + len(cross_lines) * 48 + 14
        tldr_box_h += 20
        y += tldr_box_h + 30

    major_box_h = 0
    if major_blocks:
        major_box_h = 72
        for blk in major_blocks:
            ch = 24 + 44 + 12 + max(1, len(blk["title_lines"])) * 60
            if blk["impact_lines"]:
                ch += 14 + len(blk["impact_lines"]) * 48
            ch += 26
            blk["card_h"] = ch
            major_box_h += ch + 20
        major_box_h += 4
        y += major_box_h + 24

    footer_h = 80
    total_h = max(860, y + footer_h + 28)

    img = Image.new("RGB", (width, total_h), (11, 18, 32))
    draw = ImageDraw.Draw(img, "RGBA")

    # Subtle grid background
    for gx in range(54, width, 54):
        draw.line([(gx, 0), (gx, total_h)], fill=(56, 189, 248, 12), width=1)
    for gy in range(54, total_h, 54):
        draw.line([(0, gy), (width, gy)], fill=(56, 189, 248, 12), width=1)

    # Outer accent border
    draw.rounded_rectangle((16, 16, width - 16, total_h - 16), radius=24, outline=(56, 189, 248, 70), width=2)

    cur_y = 40
    # 1. Header bar
    draw.rounded_rectangle((pad_x, cur_y, width - pad_x, cur_y + header_h), radius=18, fill=(17, 28, 51, 255))
    draw.rounded_rectangle((pad_x, cur_y + 22, pad_x + 7, cur_y + header_h - 22), radius=3, fill=(56, 189, 248, 255))
    draw.text((pad_x + 28, cur_y + 24), f"{title_txt} · {badge_txt}", font=f_brand, fill=(248, 250, 252, 255))
    draw.text((pad_x + 28, cur_y + 84), f"{count_txt} · 今日速览卡", font=f_small, fill=(125, 211, 252, 245))
    cur_y += header_h + 28

    # 2. 今日核心信号
    if tldr_box_h:
        draw.rounded_rectangle(
            (pad_x, cur_y, width - pad_x, cur_y + tldr_box_h),
            radius=18,
            fill=(16, 42, 40, 255),
            outline=(16, 185, 129, 140),
            width=2,
        )
        draw.text((pad_x + 24, cur_y + 24), safe_txt("今日核心信号", "KEY SIGNALS"), font=f_section, fill=(110, 231, 183, 255))
        iy = cur_y + 84
        for idx, lines in enumerate(tldr_lines_list, start=1):
            draw.text((pad_x + 24, iy + 4), f"{idx:02d}", font=f_meta, fill=(16, 185, 129, 255))
            for ln in lines:
                draw.text((pad_x + 76, iy), ln, font=f_body, fill=(241, 245, 249, 255))
                iy += 56
            iy += 22
        if cross_lines:
            draw.line([(pad_x + 24, iy - 4), (width - pad_x - 24, iy - 4)], fill=(52, 211, 153, 90), width=1)
            iy += 16
            for ln in cross_lines:
                draw.text((pad_x + 24, iy), ln, font=f_small, fill=(167, 243, 208, 245))
                iy += 48
        cur_y += tldr_box_h + 30

    # 3. 三大重磅焦点
    if major_blocks:
        draw.text((pad_x + 6, cur_y + 4), safe_txt("三大重磅焦点", "TOP 3 FOCUS"), font=f_section, fill=(252, 211, 77, 255))
        my = cur_y + 66
        for blk in major_blocks:
            ch = blk["card_h"]
            draw.rounded_rectangle(
                (pad_x, my, width - pad_x, my + ch),
                radius=16,
                fill=(17, 28, 51, 255),
                outline=(245, 158, 11, 130),
                width=2,
            )
            draw.rounded_rectangle((pad_x, my + 20, pad_x + 7, my + ch - 20), radius=3, fill=(245, 158, 11, 255))
            draw.text((pad_x + 28, my + 20), blk["meta"], font=f_small, fill=(251, 191, 36, 255))
            ty = my + 72
            for ln in blk["title_lines"]:
                draw.text((pad_x + 28, ty), ln, font=f_card_title, fill=(248, 250, 252, 255))
                ty += 60
            if blk["impact_lines"]:
                ty += 12
                for ln in blk["impact_lines"]:
                    draw.text((pad_x + 28, ty), ln, font=f_small, fill=(203, 213, 225, 245))
                    ty += 48
            my += ch + 20
        cur_y += major_box_h + 24

    # 4. Footer bar
    fy = total_h - footer_h - 28
    draw.line([(pad_x, fy), (width - pad_x, fy)], fill=(148, 163, 184, 55), width=1)
    draw.ellipse((pad_x, fy + 33, pad_x + 12, fy + 45), fill=(16, 185, 129, 255))
    footer_msg = safe_txt(
        f"{footer_host} · 早 8:30 为你降噪 · 完整 {total_count} 篇见下文",
        f"{footer_host} · Daily Briefing · {total_count} articles below",
    )
    draw.text((pad_x + 24, fy + 22), footer_msg, font=f_footer, fill=(203, 213, 225, 240))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, format="PNG", optimize=True)
    return output_path


def generate_cover(
    output_path: Path,
    *,
    title: str = "老张的每日书签",
    subtitle: str = "科技 · AI · 独立思考",
    badge_text: str = "#001 · 2026-12-29",
    stats_text: str = "news.lzhang.tech",
    accent_hex: str = "#38BDF8",
    secondary_hex: str = "#10B981",
) -> Path:
    """Render a crisp 900x383 Tech Dispatch cover PNG and return its path."""
    accent = _hex_to_rgb(accent_hex)
    secondary = _hex_to_rgb(secondary_hex)

    # 1. Deep obsidian-navy vertical/diagonal gradient background (vectorized 2x2 bilinear upscale)
    grad = Image.new("RGB", (2, 2))
    grad.putdata(
        [
            (8, 13, 42),     # top-left (tx=0, ty=0)
            (17, 31, 76),    # top-right (tx=1, ty=0)
            (13, 24, 24),    # bottom-left (tx=0, ty=1)
            (22, 42, 58),    # bottom-right (tx=1, ty=1)
        ]
    )
    img = grad.resize((COVER_WIDTH, COVER_HEIGHT), Image.Resampling.BILINEAR)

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
            display_subtitle = "TECH · AI · THINKING"
        if _has_non_ascii(display_badge):
            display_badge = "DAILY"
        if _has_non_ascii(display_stats):
            display_stats = "news.lzhang.tech"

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

    # Main Title
    draw.text((52, 126), display_title, font=title_font, fill=(248, 250, 252, 255))

    # Accent underline bar
    draw.rounded_rectangle((54, 208, 196, 214), radius=3, fill=(*accent, 240))
    draw.rounded_rectangle((204, 208, 248, 214), radius=3, fill=(*secondary, 240))

    # Subtitle
    draw.text((54, 234), display_subtitle, font=sub_font, fill=(148, 163, 184, 245))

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
    parser.add_argument("--subtitle", type=str, default="科技 · AI · 独立思考")
    parser.add_argument("--badge", type=str, default="#001 · 2026-12-29")
    parser.add_argument("--stats", type=str, default="news.lzhang.tech")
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
