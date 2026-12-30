"""Build the Tech Dispatch mobile-first static RSS site (daily, weekly, search index, rss.xml)."""

from __future__ import annotations

import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from scripts.ai import is_mostly_english
from scripts.config import (
    AUDIO_CACHE_DIR,
    DATA_DIR,
    DIST_DIR,
    FEEDS_FILE,
    STATIC_DIR,
    TEMPLATES_DIR,
    compute_issue_number,
    get_timezone,
    load_config,
    prioritize_category_items,
)
from scripts.cover import generate_cover
from scripts.fetch import sanitize_url
from scripts.text_utils import to_simplified

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
WEEK_FILE_RE = re.compile(r"^(\d{4})-W(\d{2})\.json$")
ATOM_NS = "http://www.w3.org/2005/Atom"


def _load_all_days(data_dir: Path, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    site = cfg["site"]
    days: list[dict[str, Any]] = []
    if data_dir.exists():
        for file_path in sorted(data_dir.glob("*.json"), reverse=True):
            if not DATE_FILE_RE.match(file_path.name):
                continue
            try:
                payload = json.loads(file_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and payload.get("date"):
                if not payload.get("issue_number"):
                    payload["issue_number"] = compute_issue_number(str(payload["date"]), site)
                days.append(payload)

    if not days:
        local_tz = get_timezone(cfg)
        now_local = datetime.now(timezone.utc).astimezone(local_tz)
        date_str = now_local.date().isoformat()
        days.append(
            {
                "date": date_str,
                "issue_number": compute_issue_number(date_str, site),
                "generated_at": now_local.isoformat(),
                "total_count": 0,
                "filtered_count": 0,
                "clustered_count": 0,
                "editor_pick_count": 0,
                "categories": [c["name"] for c in cfg["categories"]],
                "failed_feeds": [],
                "items": [],
            }
        )
    return days


def _load_all_weeklies(weekly_dir: Path) -> list[dict[str, Any]]:
    weeklies: list[dict[str, Any]] = []
    if not weekly_dir.exists():
        return weeklies
    files = [p for p in weekly_dir.glob("*.json") if WEEK_FILE_RE.match(p.name)]
    files.sort(key=lambda p: p.stem, reverse=True)
    for file_path in files:
        try:
            payload = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and payload.get("week"):
            weeklies.append(payload)
    return weeklies


def _format_generated_at(iso_str: str, local_tz: Any) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.astimezone(local_tz).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_str


def _build_category_tabs(
    items: list[dict[str, Any]],
    day_categories: list[str],
    cfg_categories: list[str],
) -> list[dict[str, Any]]:
    counts = Counter(str(it.get("category") or "未分类") for it in items)

    ordered_names: list[str] = []
    for name in list(day_categories or []) + cfg_categories:
        if name and name not in ordered_names:
            ordered_names.append(name)
    for name in counts:
        if name not in ordered_names:
            ordered_names.append(name)

    return [
        {"name": name, "count": counts.get(name, 0)}
        for name in ordered_names
        if counts.get(name, 0) > 0
    ]


def build_search_index(days: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build compact deduplicated 30-day search index (newest date wins)."""
    seen: set[str] = set()
    index: list[dict[str, Any]] = []
    for day in days:
        d_str = str(day.get("date") or "")
        highlight_ids = {str(x) for x in ((day.get("ai_brief") or {}).get("highlight_ids") or [])}
        for it in day.get("items") or []:
            iid = str(it.get("id") or "")
            if not iid or iid in seen:
                continue
            seen.add(iid)
            raw_title = to_simplified(str(it.get("title") or ""))
            title_zh = to_simplified(str(it.get("title_zh") or ""))
            summary = to_simplified(str(it.get("summary_zh") or it.get("summary") or ""))
            entry: dict[str, Any] = {
                "id": iid,
                "d": d_str,
                "t": title_zh or raw_title,
                "src": str(it.get("source") or ""),
                "cat": str(it.get("category") or ""),
                "l": str(it.get("link") or ""),
            }
            if title_zh and title_zh != raw_title:
                entry["ot"] = raw_title
            if summary:
                entry["s"] = summary[:160]
            if it.get("is_editor_pick"):
                entry["ep"] = 1
                if it.get("editor_note"):
                    entry["note"] = str(it["editor_note"])[:140]
            if it.get("is_hot_topic"):
                entry["ht"] = 1
            if iid in highlight_ids:
                entry["hl"] = 1
            index.append(entry)
    return index


def build_rss_feed(
    days: list[dict[str, Any]],
    site_cfg: dict[str, Any],
    site_url: str,
    max_items: int = 50,
) -> str:
    """Generate standards-compliant RSS 2.0 XML with Atom self-link."""
    ET.register_namespace("atom", ATOM_NS)
    base_url = (site_url or str(site_cfg.get("url") or "https://news.lzhang.tech")).strip().rstrip("/")
    rss_url = f"{base_url}/rss.xml"

    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = str(site_cfg.get("title") or "老张的每日书签")
    ET.SubElement(channel, "link").text = base_url
    ET.SubElement(channel, "description").text = str(
        site_cfg.get("subtitle") or "TECH DISPATCH · 科技 / AI / 独立思考"
    )
    ET.SubElement(channel, "language").text = "zh-CN"
    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {"href": rss_url, "rel": "self", "type": "application/rss+xml"},
    )
    now_dt = datetime.now(timezone.utc)
    ET.SubElement(channel, "lastBuildDate").text = format_datetime(now_dt)

    seen: set[str] = set()
    emitted = 0
    for day in days:
        if emitted >= max_items:
            break
        d_str = str(day.get("date") or "")
        for it in day.get("items") or []:
            if emitted >= max_items:
                break
            iid = str(it.get("id") or "")
            if not iid or iid in seen:
                continue
            seen.add(iid)

            title = str(it.get("title_zh") or it.get("title") or "无标题")
            prefix = "📌 " if it.get("is_editor_pick") else ("🔥 " if it.get("is_hot_topic") else "")
            link = str(it.get("link") or f"{base_url}/archive/{d_str}.html")
            source = str(it.get("source") or "")
            summary = str(it.get("summary_zh") or it.get("summary") or "")
            note = str(it.get("editor_note") or "")
            desc_parts = []
            if note:
                desc_parts.append(f"【老张点评】{note}")
            if summary and summary != note:
                desc_parts.append(summary)
            if source:
                desc_parts.append(f"来源：{source} · 收录于 {d_str}")
            description = "\n\n".join(desc_parts)

            item_el = ET.SubElement(channel, "item")
            ET.SubElement(item_el, "title").text = f"{prefix}{title}"
            ET.SubElement(item_el, "link").text = link
            ET.SubElement(item_el, "guid", {"isPermaLink": "false"}).text = f"daily-rss:{iid}"
            if it.get("category"):
                ET.SubElement(item_el, "category").text = str(it["category"])
            if description:
                ET.SubElement(item_el, "description").text = description

            pub_iso = str(it.get("published_at") or day.get("generated_at") or "")
            if pub_iso:
                try:
                    pub_dt = datetime.fromisoformat(pub_iso.replace("Z", "+00:00"))
                    ET.SubElement(item_el, "pubDate").text = format_datetime(pub_dt)
                except ValueError:
                    pass
            emitted += 1

    ET.indent(rss, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode") + "\n"


def build_site(
    config_path: Path = FEEDS_FILE,
    data_dir: Path = DATA_DIR,
    weekly_dir: Path | None = None,
    audio_dir: Path = AUDIO_CACHE_DIR,
    dist_dir: Path = DIST_DIR,
    templates_dir: Path = TEMPLATES_DIR,
    static_dir: Path = STATIC_DIR,
    site_url: str = "",
) -> dict[str, Any]:
    """Generate dist/ daily pages, weekly pages, search-index.json, rss.xml, and assets."""
    cfg = load_config(config_path)
    site = cfg["site"]
    local_tz = get_timezone(cfg)
    cfg_categories = [c["name"] for c in cfg["categories"]]
    cat_prio_map = {
        c["name"]: (c.get("priority_keywords") or [], int(c.get("priority_slots") or 0))
        for c in cfg["categories"]
    }
    resolved_weekly_dir = weekly_dir if weekly_dir is not None else (data_dir / "weekly")
    resolved_site_url = (
        site_url or os.getenv("SITE_URL") or str(site.get("url") or "https://news.lzhang.tech")
    ).strip().rstrip("/")

    days = _load_all_days(data_dir, cfg)
    weeklies = _load_all_weeklies(resolved_weekly_dir)
    latest_day = days[0]
    latest_date = str(latest_day["date"])
    latest_issue = int(latest_day.get("issue_number") or compute_issue_number(latest_date, site))

    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    assets_dir = dist_dir / "assets"
    archive_dir = dist_dir / "archive"
    weekly_out_dir = dist_dir / "weekly"
    dist_audio_dir = dist_dir / "audio"
    assets_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    weekly_out_dir.mkdir(parents=True, exist_ok=True)

    if audio_dir and audio_dir.exists():
        audio_files = list(audio_dir.glob("*.mp3")) + list(audio_dir.glob("*.json"))
        if audio_files:
            dist_audio_dir.mkdir(parents=True, exist_ok=True)
            for af in audio_files:
                shutil.copy2(af, dist_audio_dir / af.name)

    for filename in ("style.css", "app.js"):
        src = static_dir / filename
        if src.exists():
            shutil.copy2(src, assets_dir / filename)

    try:
        generate_cover(
            assets_dir / "og-cover.png",
            title=str(site.get("title") or "老张的每日书签"),
            subtitle=str(site.get("subtitle") or "科技 · AI · 独立思考"),
            badge_text=f"#{latest_issue:03d} · {latest_date}",
            stats_text=f"{len(latest_day.get('items') or [])} articles  ·  news.lzhang.tech",
        )
    except Exception:
        fallback = static_dir / "wechat-cover.png"
        if fallback.exists():
            shutil.copy2(fallback, assets_dir / "og-cover.png")

    archive_index = [
        {
            "date": str(d["date"]),
            "issue_number": int(d.get("issue_number") or compute_issue_number(str(d["date"]), site)),
            "total_count": int(d.get("total_count", len(d.get("items") or []))),
            "url": f"archive/{d['date']}.html",
        }
        for d in days
    ]
    (dist_dir / "archive.json").write_text(
        json.dumps(archive_index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 30-day global search index
    search_index = build_search_index(days)
    (dist_dir / "search-index.json").write_text(
        json.dumps(search_index, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    # Outbound RSS 2.0 feed
    rss_xml = build_rss_feed(days, site, site_url=resolved_site_url, max_items=50)
    (dist_dir / "rss.xml").write_text(rss_xml, encoding="utf-8")

    weekly_index = [
        {
            "week": str(w["week"]),
            "date_range": str(w.get("date_range") or ""),
            "theme_title": str((w.get("weekly_brief") or {}).get("theme_title") or ""),
            "total_count": int(w.get("total_count", len(w.get("items") or []))),
            "url": f"weekly/{w['week']}.html",
        }
        for w in weeklies
    ]
    (dist_dir / "weekly.json").write_text(
        json.dumps(weekly_index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    day_template = env.get_template("day.html")
    weekly_template = env.get_template("weekly.html")

    def resolve_major_news(
        prepared_items: list[dict[str, Any]],
        ai_brief: dict[str, Any],
        ordered_cats: list[str],
    ) -> list[dict[str, Any]]:
        item_map = {str(it.get("id") or ""): it for it in prepared_items}
        resolved: list[dict[str, Any]] = []
        used_ids: set[str] = set()

        for entry in ai_brief.get("major_news") or []:
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("id") or "").strip()
            src_it = item_map.get(mid)
            if not src_it or mid in used_ids:
                continue
            used_ids.add(mid)
            resolved.append(
                {
                    "id": mid,
                    "title": to_simplified(str(entry.get("title") or src_it["display_title"]).strip()),
                    "summary": to_simplified(str(entry.get("summary") or src_it["display_summary"]).strip()),
                    "reason": to_simplified(str(entry.get("reason") or "").strip()),
                    "impact": to_simplified(str(entry.get("impact") or "").strip()),
                    "link": sanitize_url(str(src_it.get("link") or "")),
                    "source": str(src_it.get("source") or ""),
                    "category": str(src_it.get("category") or ""),
                }
            )
            if len(resolved) >= 3:
                return resolved

        # Automatic fallback: pick top 1 from each category (时政 → 财经 → 科技)
        for cat_name in ordered_cats:
            if len(resolved) >= 3:
                break
            candidate = next(
                (it for it in prepared_items if it.get("category") == cat_name and str(it.get("id") or "") not in used_ids),
                None,
            )
            if candidate:
                cid = str(candidate.get("id") or "")
                used_ids.add(cid)
                resolved.append(
                    {
                        "id": cid,
                        "title": candidate["display_title"],
                        "summary": candidate["display_summary"],
                        "reason": "",
                        "link": sanitize_url(str(candidate.get("link") or "")),
                        "source": str(candidate.get("source") or ""),
                        "category": str(candidate.get("category") or ""),
                    }
                )
        for it in prepared_items:
            if len(resolved) >= 3:
                break
            cid = str(it.get("id") or "")
            if cid and cid not in used_ids:
                used_ids.add(cid)
                resolved.append(
                    {
                        "id": cid,
                        "title": it["display_title"],
                        "summary": it["display_summary"],
                        "reason": "",
                        "link": sanitize_url(str(it.get("link") or "")),
                        "source": str(it.get("source") or ""),
                        "category": str(it.get("category") or ""),
                    }
                )
        return resolved

    def prepare_items(raw_items: list[dict[str, Any]], highlight_ids: set[str]) -> list[dict[str, Any]]:
        prepared = []
        for it in raw_items:
            iid = str(it.get("id") or "")
            raw_title = to_simplified(str(it.get("title") or ""))
            title_zh = to_simplified(str(it.get("title_zh") or ""))
            raw_summary = to_simplified(str(it.get("summary") or ""))
            summary_zh = to_simplified(str(it.get("summary_zh") or ""))
            note = to_simplified(str(it.get("editor_note") or ""))
            related = [
                {**r, "link": sanitize_url(str(r.get("link") or ""))}
                for r in (it.get("related_sources") or [])
                if isinstance(r, dict)
            ]
            has_zh_title = bool(title_zh and title_zh != raw_title)
            has_zh_summary = bool(summary_zh and summary_zh != raw_summary)
            is_english = bool(is_mostly_english(raw_title) or has_zh_title)
            search_blob = " ".join(
                (
                    raw_title,
                    title_zh,
                    str(it.get("source") or ""),
                    str(it.get("category") or ""),
                    raw_summary,
                    summary_zh,
                    note,
                )
            ).lower()
            prepared.append(
                {
                    **it,
                    "link": sanitize_url(str(it.get("link") or "")),
                    "raw_title": raw_title,
                    "title_zh": title_zh,
                    "raw_summary": raw_summary,
                    "summary_zh": summary_zh,
                    "editor_note": note,
                    "display_title": title_zh or raw_title,
                    "original_title": raw_title if has_zh_title else "",
                    "display_summary": summary_zh or raw_summary,
                    "has_bilingual": bool(is_english and (has_zh_title or has_zh_summary)),
                    "is_english": is_english,
                    "is_highlight": iid in highlight_ids,
                    "is_editor_pick": bool(it.get("is_editor_pick")),
                    "is_hot_topic": bool(it.get("is_hot_topic") or related),
                    "related_sources": related,
                    "search_blob": search_blob,
                }
            )
        return prepared

    def render_day(day: dict[str, Any], *, is_index: bool) -> str:
        ai_brief = dict(day.get("ai_brief") or {})
        if ai_brief.get("tldr"):
            ai_brief["tldr"] = [to_simplified(str(x)) for x in ai_brief["tldr"] if str(x).strip()]
        if ai_brief.get("cross_insight"):
            ai_brief["cross_insight"] = to_simplified(str(ai_brief["cross_insight"]).strip())
        highlight_ids = {str(x) for x in (ai_brief.get("highlight_ids") or [])}
        prepared_items = prepare_items(day.get("items") or [], highlight_ids)
        issue_number = int(day.get("issue_number") or compute_issue_number(str(day["date"]), site))

        audio_info: dict[str, str] | None = None
        mp3_cand = dist_audio_dir / f"{day['date']}.mp3"
        if mp3_cand.exists():
            meta_cand = dist_audio_dir / f"{day['date']}.json"
            dur = ""
            voice_name = ""
            if meta_cand.exists():
                try:
                    m = json.loads(meta_cand.read_text(encoding="utf-8"))
                    dur = str(m.get("est_duration") or "")
                    voice_name = str(m.get("voice") or "")
                except (OSError, json.JSONDecodeError):
                    pass
            audio_prefix = "audio/" if is_index else "../audio/"
            audio_info = {
                "src": f"{audio_prefix}{day['date']}.mp3",
                "duration": dur,
                "voice": voice_name,
            }

        ordered_cats: list[str] = []
        ep_cat = str((cfg.get("editor_picks") or {}).get("category") or "主理人私藏")
        if any(it["is_editor_pick"] for it in prepared_items):
            ordered_cats.append(ep_cat)
        for c_name in list(cfg_categories) + list(day.get("categories") or []):
            if c_name and c_name not in ordered_cats:
                ordered_cats.append(c_name)
        for it in prepared_items:
            c_name = str(it.get("category") or "未分类")
            if c_name not in ordered_cats:
                ordered_cats.append(c_name)

        grouped_map: dict[str, list[dict[str, Any]]] = {}
        for it in prepared_items:
            cat_name = str(it.get("category") or "未分类")
            grouped_map.setdefault(cat_name, []).append(it)

        category_sections: list[dict[str, Any]] = []
        sec_idx = 0
        for cat_name in ordered_cats:
            cat_items = grouped_map.get(cat_name)
            if not cat_items:
                continue
            p_kw, p_slots = cat_prio_map.get(cat_name, ([], 0))
            if p_kw and p_slots > 0:
                cat_items = prioritize_category_items(cat_items, p_kw, p_slots)
            sec_idx += 1
            category_sections.append(
                {
                    "index": sec_idx,
                    "name": cat_name,
                    "is_editor_section": all(it["is_editor_pick"] for it in cat_items),
                    "items": cat_items,
                }
            )

        major_news = resolve_major_news(prepared_items, ai_brief, ordered_cats)

        return day_template.render(
            site=site,
            site_url=resolved_site_url,
            day=day,
            issue_number=issue_number,
            ai_brief=ai_brief,
            audio_info=audio_info,
            major_news=major_news,
            has_bilingual=any(it["has_bilingual"] for it in prepared_items),
            has_highlights=any(it["is_highlight"] or it["is_editor_pick"] for it in prepared_items),
            filtered_count=int(day.get("filtered_count", 0)),
            clustered_count=int(day.get("clustered_count", 0)),
            editor_pick_count=sum(1 for it in prepared_items if it["is_editor_pick"]),
            items=prepared_items,
            category_sections=category_sections,
            total_count=len(prepared_items),
            category_tabs=[
                {"name": s["name"], "count": len(s["items"])}
                for s in category_sections
            ],
            failed_feeds=day.get("failed_feeds") or [],
            generated_display=_format_generated_at(str(day.get("generated_at") or ""), local_tz),
            archive_index=archive_index,
            has_weekly=bool(weeklies),
            active_nav="daily",
            current_date=str(day["date"]),
            is_latest=(str(day["date"]) == latest_date),
            asset_prefix="assets" if is_index else "../assets",
            root_prefix="" if is_index else "../",
        )

    (dist_dir / "index.html").write_text(render_day(latest_day, is_index=True), encoding="utf-8")
    for day in days:
        (archive_dir / f"{day['date']}.html").write_text(
            render_day(day, is_index=False), encoding="utf-8"
        )

    def render_weekly(weekly: dict[str, Any] | None) -> str:
        if weekly is None:
            return weekly_template.render(
                site=site,
                site_url=resolved_site_url,
                weekly=None,
                weekly_brief={},
                timelines=[],
                pick_reasons={},
                items=[],
                total_count=0,
                category_tabs=[],
                generated_display="",
                weekly_index=weekly_index,
                current_week="",
                has_weekly=False,
                active_nav="weekly",
                asset_prefix="../assets",
                root_prefix="../",
            )
        brief = weekly.get("weekly_brief") or {}
        top_picks = list(brief.get("top_picks") or [])
        pick_reasons = {
            str(p.get("id") or ""): str(p.get("reason") or "")
            for p in top_picks
            if isinstance(p, dict)
        }
        highlight_ids = {str(x) for x in (weekly.get("highlight_ids") or [])} | set(pick_reasons.keys())
        prepared_items = prepare_items(weekly.get("items") or [], highlight_ids)
        timelines = [
            {
                **tl,
                "events": [
                    {**ev, "link": sanitize_url(str(ev.get("link") or ""))}
                    for ev in (tl.get("events") or [])
                    if isinstance(ev, dict)
                ],
            }
            for tl in (weekly.get("timelines") or [])
            if isinstance(tl, dict)
        ]
        return weekly_template.render(
            site=site,
            site_url=resolved_site_url,
            weekly=weekly,
            weekly_brief=brief,
            timelines=timelines,
            pick_reasons=pick_reasons,
            items=prepared_items,
            total_count=len(prepared_items),
            category_tabs=_build_category_tabs(
                prepared_items, list(weekly.get("categories") or []), cfg_categories
            ),
            generated_display=_format_generated_at(str(weekly.get("generated_at") or ""), local_tz),
            weekly_index=weekly_index,
            current_week=str(weekly["week"]),
            has_weekly=True,
            active_nav="weekly",
            asset_prefix="../assets",
            root_prefix="../",
        )

    if weeklies:
        (weekly_out_dir / "index.html").write_text(render_weekly(weeklies[0]), encoding="utf-8")
        for wk in weeklies:
            (weekly_out_dir / f"{wk['week']}.html").write_text(
                render_weekly(wk), encoding="utf-8"
            )
    else:
        (weekly_out_dir / "index.html").write_text(render_weekly(None), encoding="utf-8")

    return {
        "latest_date": latest_date,
        "days_built": len(days),
        "weeklies_built": len(weeklies),
        "search_index_count": len(search_index),
        "latest_count": len(latest_day.get("items") or []),
    }


def main() -> None:
    stats = build_site()
    print(
        f"静态站点构建完成: 最新日期 {stats['latest_date']} "
        f"({stats['latest_count']} 篇)，日报 {stats['days_built']} 天，"
        f"周刊 {stats['weeklies_built']} 期，全局索引 {stats['search_index_count']} 条 -> {DIST_DIR}"
    )


if __name__ == "__main__":
    main()
