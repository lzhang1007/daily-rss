"""Build the mobile-first static RSS digest site into dist/."""

from __future__ import annotations

import json
import re
import shutil
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from scripts.config import (
    DATA_DIR,
    DIST_DIR,
    FEEDS_FILE,
    STATIC_DIR,
    TEMPLATES_DIR,
    get_timezone,
    load_config,
)

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")


def _load_all_days(data_dir: Path, cfg: dict[str, Any]) -> list[dict[str, Any]]:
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
                days.append(payload)

    if not days:
        local_tz = get_timezone(cfg)
        now_local = datetime.now(timezone.utc).astimezone(local_tz)
        days.append(
            {
                "date": now_local.date().isoformat(),
                "generated_at": now_local.isoformat(),
                "total_count": 0,
                "categories": [c["name"] for c in cfg["categories"]],
                "failed_feeds": [],
                "items": [],
            }
        )
    return days


def _format_generated_at(iso_str: str, local_tz: Any) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.astimezone(local_tz).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_str


def _build_category_tabs(day: dict[str, Any], cfg_categories: list[str]) -> list[dict[str, Any]]:
    items = day.get("items") or []
    counts = Counter(str(it.get("category") or "未分类") for it in items)

    ordered_names: list[str] = []
    for name in list(day.get("categories") or []) + cfg_categories:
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


def build_site(
    config_path: Path = FEEDS_FILE,
    data_dir: Path = DATA_DIR,
    dist_dir: Path = DIST_DIR,
    templates_dir: Path = TEMPLATES_DIR,
    static_dir: Path = STATIC_DIR,
) -> dict[str, Any]:
    """Generate dist/index.html, dist/archive/<date>.html, dist/archive.json, and assets."""
    cfg = load_config(config_path)
    site = cfg["site"]
    local_tz = get_timezone(cfg)
    cfg_categories = [c["name"] for c in cfg["categories"]]

    days = _load_all_days(data_dir, cfg)
    latest_date = str(days[0]["date"])

    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    assets_dir = dist_dir / "assets"
    archive_dir = dist_dir / "archive"
    assets_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)

    for filename in ("style.css", "app.js"):
        src = static_dir / filename
        if src.exists():
            shutil.copy2(src, assets_dir / filename)

    archive_index = [
        {
            "date": str(d["date"]),
            "total_count": int(d.get("total_count", len(d.get("items") or []))),
            "url": f"archive/{d['date']}.html",
        }
        for d in days
    ]
    (dist_dir / "archive.json").write_text(
        json.dumps(archive_index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template("day.html")

    def render_day(day: dict[str, Any], *, is_index: bool) -> str:
        items = day.get("items") or []
        prepared_items = []
        for it in items:
            search_blob = " ".join(
                str(it.get(k) or "") for k in ("title", "source", "category", "summary")
            ).lower()
            prepared_items.append({**it, "search_blob": search_blob})

        return template.render(
            site=site,
            day=day,
            items=prepared_items,
            total_count=len(prepared_items),
            category_tabs=_build_category_tabs(day, cfg_categories),
            failed_feeds=day.get("failed_feeds") or [],
            generated_display=_format_generated_at(str(day.get("generated_at") or ""), local_tz),
            archive_index=archive_index,
            current_date=str(day["date"]),
            is_latest=(str(day["date"]) == latest_date),
            asset_prefix="assets" if is_index else "../assets",
            root_prefix="" if is_index else "../",
        )

    # Latest day as index.html
    (dist_dir / "index.html").write_text(render_day(days[0], is_index=True), encoding="utf-8")

    # Every archived day under archive/YYYY-MM-DD.html
    for day in days:
        out_path = archive_dir / f"{day['date']}.html"
        out_path.write_text(render_day(day, is_index=False), encoding="utf-8")

    return {
        "latest_date": latest_date,
        "days_built": len(days),
        "latest_count": len(days[0].get("items") or []),
    }


def main() -> None:
    stats = build_site()
    print(
        f"静态站点构建完成: 最新日期 {stats['latest_date']} "
        f"({stats['latest_count']} 篇)，共生成 {stats['days_built']} 天归档页 -> {DIST_DIR}"
    )


if __name__ == "__main__":
    main()
