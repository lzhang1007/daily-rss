"""Zero-cost 3-minute daily Chinese commute audio briefing generator using edge-tts."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

from scripts.config import AUDIO_CACHE_DIR, DATA_DIR, FEEDS_FILE, load_config
from scripts.text_utils import clean_summary_noise, smart_truncate, to_simplified

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
URL_RE = re.compile(r"https?://\S+")
DEFAULT_VOICE = "zh-CN-YunxiNeural"
DEFAULT_RATE = "+5%"


def _clean_for_speech(text: str, max_len: int = 0) -> str:
    cleaned = URL_RE.sub("", text or "")
    cleaned = clean_summary_noise(to_simplified(cleaned))
    cleaned = re.sub(r"[#*`_~|<>]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if max_len > 0:
        cleaned = smart_truncate(cleaned, max_len)
    return cleaned


def _format_spoken_date(date_str: str) -> str:
    parts = date_str.split("-")
    if len(parts) == 3:
        try:
            return f"{int(parts[1])}月{int(parts[2])}日"
        except ValueError:
            pass
    return date_str


def estimate_duration_str(char_count: int, chars_per_minute: int = 260) -> str:
    """Estimate spoken Chinese duration string like '2:45'."""
    if char_count <= 0:
        return "0:00"
    total_sec = max(15, int(math.ceil((char_count / max(1, chars_per_minute)) * 60)))
    mins, secs = divmod(total_sec, 60)
    return f"{mins}:{secs:02d}"


def build_audio_script(archive: dict[str, Any], site_cfg: dict[str, Any]) -> str:
    """Compose a natural ~650-900 char Simplified Chinese commute briefing script."""
    site_title = _clean_for_speech(str(site_cfg.get("title") or "老张的每日书签"))
    issue_no = int(archive.get("issue_number") or 1)
    date_str = str(archive.get("date") or "")
    spoken_date = _format_spoken_date(date_str)
    items: list[dict[str, Any]] = list(archive.get("items") or [])
    brief = archive.get("ai_brief") or {}

    parts: list[str] = [
        f"早上好，欢迎收听{site_title}通勤早报。今天是{spoken_date}，第{issue_no}期。"
        f"本期为你精选了{len(items)}条重要动态，接下来用三分钟带你抓重点。"
    ]

    cross_insight = _clean_for_speech(str(brief.get("cross_insight") or ""), 110)
    if cross_insight:
        parts.append(f"今天的整体脉络是：{cross_insight}")

    tldr_list = [_clean_for_speech(str(x), 75) for x in (brief.get("tldr") or []) if str(x).strip()][:3]
    if tldr_list:
        joined = "。".join(f"第{idx}，{line.rstrip('。！？')}" for idx, line in enumerate(tldr_list, start=1))
        parts.append(f"先看三条核心信号。{joined}。")

    # Resolve 3 major news recommendations
    item_map = {str(it.get("id") or ""): it for it in items}
    used_ids: set[str] = set()
    major_spoken: list[str] = []
    for entry in brief.get("major_news") or []:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        src_it = item_map.get(mid)
        if not src_it or mid in used_ids:
            continue
        used_ids.add(mid)
        title = _clean_for_speech(str(entry.get("title") or src_it.get("title_zh") or src_it.get("title") or ""), 45)
        summary = _clean_for_speech(str(entry.get("summary") or src_it.get("summary_zh") or src_it.get("summary") or ""), 95)
        impact = _clean_for_speech(str(entry.get("impact") or entry.get("reason") or ""), 65)
        seg = f"{title.rstrip('。！？')}。"
        if summary:
            seg += f"{summary.rstrip('。！？')}。"
        if impact:
            seg += f"值得关注的是，{impact.rstrip('。！？')}。"
        major_spoken.append(seg)
        if len(major_spoken) >= 3:
            break

    if not major_spoken and items:
        seen_cats: set[str] = set()
        for it in items:
            cat = str(it.get("category") or "")
            if cat in seen_cats:
                continue
            seen_cats.add(cat)
            cid = str(it.get("id") or "")
            used_ids.add(cid)
            title = _clean_for_speech(str(it.get("title_zh") or it.get("title") or ""), 45)
            summary = _clean_for_speech(str(it.get("summary_zh") or it.get("summary") or ""), 85)
            major_spoken.append(f"{title.rstrip('。！？')}。{summary.rstrip('。！？')}。" if summary else f"{title.rstrip('。！？')}。")
            if len(major_spoken) >= 3:
                break

    if major_spoken:
        labels = ("第一条", "第二条", "第三条")
        body = " ".join(f"{labels[i]}，{seg}" for i, seg in enumerate(major_spoken))
        parts.append(f"接下来详细聊三条重磅焦点。{body}")

    # Add up to 3 extra headlines from distinct categories not yet covered
    extra_heads: list[str] = []
    extra_cats: set[str] = set()
    for it in items:
        cid = str(it.get("id") or "")
        cat = str(it.get("category") or "")
        if cid in used_ids or cat in extra_cats:
            continue
        title = _clean_for_speech(str(it.get("title_zh") or it.get("title") or ""), 40)
        if title:
            extra_cats.add(cat)
            extra_heads.append(f"{cat}方面，{title.rstrip('。！？')}")
        if len(extra_heads) >= 3:
            break
    if extra_heads:
        parts.append("再快速浏览几条分类快讯。" + "；".join(extra_heads) + "。")

    parts.append(f"以上就是本期{site_title}通勤早报。完整图文和中英文对照，欢迎在网页版浏览。祝你今天顺利，明天见。")
    script = "\n\n".join(parts)
    if len(script) > 1200:
        script = smart_truncate(script, 1180)
    return script


async def _run_edge_tts(script_text: str, output_path: Path, voice: str, rate: str) -> None:
    import edge_tts  # imported lazily so offline tests/builds work cleanly

    communicate = edge_tts.Communicate(script_text, voice=voice, rate=rate)
    await communicate.save(str(output_path))


def synthesize_audio_mp3(
    script_text: str,
    output_path: Path,
    *,
    voice: str = DEFAULT_VOICE,
    rate: str = DEFAULT_RATE,
) -> Path:
    """Synthesize Simplified Chinese MP3 using free edge-tts."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(_run_edge_tts(script_text, output_path, voice=voice, rate=rate))
    return output_path


def _find_target_archive(data_dir: Path, target_date: str | None) -> Path | None:
    if target_date:
        path = data_dir / f"{target_date}.json"
        return path if path.exists() else None
    if not data_dir.exists():
        return None
    files = sorted(
        (p for p in data_dir.glob("*.json") if DATE_FILE_RE.match(p.name)),
        reverse=True,
    )
    return files[0] if files else None


def generate_daily_audio(
    *,
    target_date: str | None = None,
    dry_run: bool = False,
    voice: str | None = None,
    rate: str = DEFAULT_RATE,
    data_dir: Path = DATA_DIR,
    output_dir: Path = AUDIO_CACHE_DIR,
    config_path: Path = FEEDS_FILE,
) -> int:
    """Generate <output_dir>/<date>.mp3 and metadata JSON. Never fails the pipeline."""
    archive_path = _find_target_archive(data_dir, target_date)
    if not archive_path:
        print("跳过音频早报生成: 未找到每日归档 JSON。")
        return 0

    try:
        cfg = load_config(config_path)
        site_cfg = cfg["site"]
        archive = json.loads(archive_path.read_text(encoding="utf-8"))
        items = archive.get("items") or []
        if not items:
            print(f"[{archive.get('date')}] 今日无文章，跳过音频早报生成。")
            return 0

        date_str = str(archive.get("date") or archive_path.stem)
        resolved_voice = (voice or os.getenv("TTS_VOICE") or DEFAULT_VOICE).strip() or DEFAULT_VOICE
        script = build_audio_script(archive, site_cfg)
        est_duration = estimate_duration_str(len(script))

        if dry_run:
            print(f"[DRY-RUN] 日期: {date_str} | 语音: {resolved_voice} | 字数: {len(script)} | 预计时长: {est_duration}")
            print("--- 播报稿预览 ---")
            print(script)
            return 0

        mp3_path = output_dir / f"{date_str}.mp3"
        meta_path = output_dir / f"{date_str}.json"
        synthesize_audio_mp3(script, mp3_path, voice=resolved_voice, rate=rate)

        meta = {
            "date": date_str,
            "voice": resolved_voice,
            "chars": len(script),
            "est_duration": est_duration,
            "bytes": mp3_path.stat().st_size if mp3_path.exists() else 0,
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            f"[成功] 已生成通勤早报音频: {mp3_path} "
            f"({meta['bytes']} bytes, 预计 {est_duration}, {resolved_voice})"
        )
        return 0
    except Exception as exc:
        print(f"[警告] 音频早报生成失败，已跳过（不影响发布）: {exc}", file=sys.stderr)
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="使用免费 edge-tts 生成每日 3 分钟通勤早报 MP3")
    parser.add_argument("--date", type=str, default=None, help="指定日期 YYYY-MM-DD")
    parser.add_argument("--voice", type=str, default=None, help="覆盖 TTS 语音名（默认 zh-CN-YunxiNeural）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览播报稿与预计时长，不生成 MP3")
    args = parser.parse_args()

    sys.exit(generate_daily_audio(target_date=args.date, dry_run=args.dry_run, voice=args.voice))


if __name__ == "__main__":
    main()
