"""Aggregate the past 7 days of daily JSON archives into a weekly Tech Dispatch digest."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from scripts import ai, fetch
from scripts.config import (
    DATA_DIR,
    FEEDS_FILE,
    WEEKLY_DIR,
    WEEKLY_RESULT_FILE,
    filter_wechat_compliant_items,
    get_timezone,
    load_config,
    resolve_wechat_category,
)
from scripts.text_utils import smart_truncate, to_simplified

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
WEEK_FILE_RE = re.compile(r"^(\d{4})-W(\d{2})\.json$")


def _week_sort_key(week_label: str) -> tuple[int, int]:
    match = re.match(r"^(\d{4})-W(\d{2})$", week_label)
    if not match:
        return (0, 0)
    return int(match.group(1)), int(match.group(2))


def prune_old_weeklies(weekly_dir: Path, keep_weeks: int) -> list[str]:
    """Keep only the most recent keep_weeks weekly JSON files."""
    if not weekly_dir.exists():
        return []
    files = [
        p for p in weekly_dir.glob("*.json") if WEEK_FILE_RE.match(p.name)
    ]
    files.sort(key=lambda p: _week_sort_key(p.stem), reverse=True)
    removed: list[str] = []
    for old_file in files[keep_weeks:]:
        old_file.unlink(missing_ok=True)
        removed.append(old_file.name)
    return removed


def build_weekly_timelines(all_items: list[dict[str, Any]], max_timelines: int = 4) -> list[dict[str, Any]]:
    """Group multi-day recurring topics across >= 2 distinct source_dates into chronological timelines."""
    if len(all_items) < 2:
        return []

    clusters: list[dict[str, Any]] = []
    for it in sorted(all_items, key=lambda x: str(x.get("source_date") or "")):
        toks = fetch._topic_tokens(it)
        slug = fetch._extract_repo_slug(it)
        if not toks and not slug:
            continue

        matched_idx = -1
        for idx, cl in enumerate(clusters):
            if slug and cl["slug"] and slug == cl["slug"]:
                matched_idx = idx
                break
            c_toks = cl["tokens"]
            if toks and c_toks:
                shared = len(toks & c_toks)
                min_len = min(len(toks), len(c_toks))
                if (shared >= 2 and min_len > 0 and (shared / min_len) >= 0.35) or shared >= 3:
                    matched_idx = idx
                    break

        if matched_idx >= 0:
            cl = clusters[matched_idx]
            cl["items"].append(it)
            cl["tokens"] |= toks
            if not cl["slug"] and slug:
                cl["slug"] = slug
        else:
            clusters.append(
                {
                    "tokens": set(toks),
                    "slug": slug,
                    "items": [it],
                }
            )

    timelines: list[dict[str, Any]] = []
    for cl in clusters:
        c_items = cl["items"]
        distinct_dates = sorted({str(x.get("source_date") or "") for x in c_items if x.get("source_date")})
        if len(distinct_dates) < 2:
            continue
        # Deduplicate keeping up to 1 representative item per date/source pair, sorted chronologically
        c_items.sort(key=lambda x: (str(x.get("source_date") or ""), str(x.get("published_at") or "")))
        events: list[dict[str, str]] = []
        seen_keys: set[tuple[str, str]] = set()
        for it in c_items:
            d_str = str(it.get("source_date") or "")
            src = str(it.get("source") or "")
            key = (d_str, src)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            title = to_simplified(str(it.get("title_zh") or it.get("title") or ""))
            note = smart_truncate(to_simplified(str(it.get("summary_zh") or it.get("summary") or "")), 42)
            events.append(
                {
                    "date": d_str,
                    "title": title,
                    "source": src,
                    "link": str(it.get("link") or ""),
                    "note": note,
                }
            )
            if len(events) >= 5:
                break
        if len(events) < 2:
            continue
        topic_title = smart_truncate(events[0]["title"], 26)
        cat = str(c_items[0].get("category") or "")
        timelines.append(
            {
                "topic": topic_title,
                "category": cat,
                "summary": f"横跨 {len(distinct_dates)} 天、共 {len(c_items)} 篇相关报道。",
                "days_span": len(distinct_dates),
                "events": events,
            }
        )

    timelines.sort(key=lambda t: (t["days_span"], len(t["events"])), reverse=True)
    return timelines[:max_timelines]


def build_weekly_digest(
    *,
    days: int = 7,
    end_date_str: str | None = None,
    dry_run: bool = False,
    config_path: Path = FEEDS_FILE,
    data_dir: Path = DATA_DIR,
    weekly_dir: Path = WEEKLY_DIR,
    result_file: Path = WEEKLY_RESULT_FILE,
) -> dict[str, Any]:
    """Aggregate recent daily archives into data/weekly/YYYY-Www.json."""
    cfg = load_config(config_path)
    site = cfg["site"]
    local_tz = get_timezone(cfg)
    now_local = datetime.now(timezone.utc).astimezone(local_tz)
    end_date = date.fromisoformat(end_date_str) if end_date_str else now_local.date()
    start_date = end_date - timedelta(days=max(1, days) - 1)

    iso_year, iso_week, _ = end_date.isocalendar()
    week_label = f"{iso_year}-W{iso_week:02d}"
    date_range = f"{start_date.strftime('%m.%d')} – {end_date.strftime('%m.%d')}"

    daily_files_used = 0
    seen_ids: set[str] = set()
    highlighted_ids: set[str] = set()
    all_items: list[dict[str, Any]] = []
    category_order = [c["name"] for c in cfg["categories"]]

    if data_dir.exists():
        for file_path in sorted(data_dir.glob("*.json")):
            match = DATE_FILE_RE.match(file_path.name)
            if not match:
                continue
            try:
                file_date = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if not (start_date <= file_date <= end_date):
                continue
            try:
                payload = json.loads(file_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            daily_files_used += 1
            ai_brief = payload.get("ai_brief") or {}
            for hid in ai_brief.get("highlight_ids") or []:
                highlighted_ids.add(str(hid))
            for item in payload.get("items") or []:
                if not isinstance(item, dict):
                    continue
                iid = str(item.get("id") or "")
                if not iid or iid in seen_ids:
                    continue
                seen_ids.add(iid)
                enriched = {**item, "source_date": file_date.isoformat()}
                all_items.append(enriched)

    # Sort highlighted first, then newest published_at
    all_items.sort(
        key=lambda it: (
            1 if str(it.get("id") or "") in highlighted_ids else 0,
            str(it.get("published_at") or ""),
        ),
        reverse=True,
    )

    # Select balanced pool up to weekly_max_items, prioritizing highlights
    max_total = int(site.get("weekly_max_items", 20))
    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()

    # First pass: all highlighted items
    for it in all_items:
        if len(selected) >= max_total:
            break
        if str(it.get("id") or "") in highlighted_ids:
            selected.append(it)
            selected_ids.add(str(it["id"]))

    # Second pass: round-robin across categories for diversity
    remaining_by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in all_items:
        if str(it.get("id") or "") not in selected_ids:
            remaining_by_cat[str(it.get("category") or "未分类")].append(it)

    ordered_cats = list(category_order) + [c for c in remaining_by_cat if c not in category_order]
    while len(selected) < max_total:
        added_any = False
        for cat in ordered_cats:
            bucket = remaining_by_cat.get(cat)
            if bucket and len(selected) < max_total:
                item = bucket.pop(0)
                selected.append(item)
                selected_ids.add(str(item["id"]))
                added_any = True
        if not added_any:
            break

    # Final display order: newest first within each day/category
    selected.sort(
        key=lambda it: (
            1 if str(it.get("id") or "") in highlighted_ids else 0,
            str(it.get("published_at") or ""),
        ),
        reverse=True,
    )

    cat_counts = Counter(str(it.get("category") or "未分类") for it in selected)
    candidate_timelines = build_weekly_timelines(all_items, max_timelines=4)
    weekly_brief = ai.synthesize_weekly(
        selected,
        week_label,
        date_range,
        candidate_timelines=candidate_timelines,
    )
    if not weekly_brief:
        top_cats = "、".join(f"{name}({cnt})" for name, cnt in cat_counts.most_common(3))
        weekly_brief = {
            "theme_title": f"{week_label} 科技与思考精选",
            "intro": (
                f"本期汇总 {date_range} 共 {daily_files_used} 天归档、"
                f"累计收录 {len(all_items)} 篇文章，精选出 {len(selected)} 篇高价值书签。"
            ),
            "trends": [
                f"本周主要分布在：{top_cats}" if top_cats else "本周暂无足够分布数据。",
                f"共标记 {len([x for x in selected if str(x.get('id')) in highlighted_ids])} 篇每日必读亮点。",
            ],
            "top_picks": [
                {
                    "id": str(it["id"]),
                    "reason": f"来自 {it.get('source') or '精选源'} 的热门内容",
                }
                for it in selected[:3]
            ],
            "model": "rule-based",
        }

    final_timelines = list(weekly_brief.get("timelines") or []) or candidate_timelines

    # Generate a dedicated WeChat-compliant weekly brief & timelines from compliant items only
    wc_cfg = cfg.get("wechat_compliance") or {}
    wx_all_items = [
        {**it, "category": resolve_wechat_category(str(it.get("category") or ""), wc_cfg)}
        for it in filter_wechat_compliant_items(all_items, cfg)
    ]
    wx_selected = [
        {**it, "category": resolve_wechat_category(str(it.get("category") or ""), wc_cfg)}
        for it in filter_wechat_compliant_items(selected, cfg)
    ]
    wx_candidate_timelines = build_weekly_timelines(wx_all_items, max_timelines=4)
    wx_weekly_brief: dict[str, Any] | None = None
    if wx_selected:
        wx_weekly_brief = ai.synthesize_weekly(
            wx_selected,
            week_label,
            date_range,
            candidate_timelines=wx_candidate_timelines,
            wechat_compliant=True,
        )
        if not wx_weekly_brief:
            wx_cat_counts = Counter(str(it.get("category") or "未分类") for it in wx_selected)
            wx_top_cats = "、".join(f"{name}({cnt})" for name, cnt in wx_cat_counts.most_common(3))
            wx_weekly_brief = {
                "theme_title": f"{week_label} 国际、财经、科技与文娱精选",
                "intro": (
                    f"本期汇总 {date_range} 共 {daily_files_used} 天归档，"
                    f"精选 {len(wx_selected)} 篇国际、财经、科技与文娱体育资讯。"
                ),
                "trends": [
                    f"本周主要分布在：{wx_top_cats}" if wx_top_cats else "本周聚焦国际、财经、科技与文娱体育动态。",
                ],
                "top_picks": [
                    {
                        "id": str(it["id"]),
                        "reason": f"来自 {it.get('source') or '精选源'} 的热门内容",
                    }
                    for it in wx_selected[:3]
                ],
                "model": "rule-based",
            }
    wx_final_timelines = list((wx_weekly_brief or {}).get("timelines") or []) or wx_candidate_timelines

    digest_payload: dict[str, Any] = {
        "week": week_label,
        "date_range": date_range,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "generated_at": now_local.isoformat(),
        "days_covered": daily_files_used,
        "source_total_count": len(all_items),
        "total_count": len(selected),
        "categories": ordered_cats,
        "highlight_ids": sorted(highlighted_ids & selected_ids),
        "weekly_brief": weekly_brief,
        "timelines": final_timelines,
        "items": selected,
    }
    if wx_weekly_brief:
        digest_payload["wechat_weekly_brief"] = wx_weekly_brief
        digest_payload["wechat_timelines"] = wx_final_timelines

    if dry_run:
        print(
            f"[DRY-RUN] 周刊 {week_label} ({date_range}): 覆盖 {daily_files_used} 天，"
            f"去重池 {len(all_items)} 篇，精选 {len(selected)} 篇，主题: {weekly_brief['theme_title']}"
        )
        return digest_payload

    weekly_dir.mkdir(parents=True, exist_ok=True)
    out_path = weekly_dir / f"{week_label}.json"
    out_path.write_text(
        json.dumps(digest_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    pruned = prune_old_weeklies(weekly_dir, int(site.get("weekly_retention_weeks", 12)))
    result_file.write_text(
        json.dumps(digest_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"[{week_label}] 周刊生成完成 ({date_range}): 精选 {len(selected)} 篇 "
        f"(原始池 {len(all_items)} 篇 / 覆盖 {daily_files_used} 天) -> {out_path}"
    )
    if pruned:
        print(f"  [清理过期周刊] {', '.join(pruned)}")
    return digest_payload


def main() -> None:
    parser = argparse.ArgumentParser(description="生成每周 RSS 精选周刊 JSON")
    parser.add_argument("--days", type=int, default=7, help="汇总最近天数（默认 7）")
    parser.add_argument("--end-date", type=str, default=None, help="截止日期 YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="仅预览汇总结果，不写文件")
    args = parser.parse_args()

    build_weekly_digest(days=args.days, end_date_str=args.end_date, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
