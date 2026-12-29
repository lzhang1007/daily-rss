"""Configuration loader and shared path constants for daily-rss."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
DIST_DIR = ROOT_DIR / "dist"
TEMPLATES_DIR = ROOT_DIR / "templates"
STATIC_DIR = ROOT_DIR / "static"
FEEDS_FILE = ROOT_DIR / "feeds.yaml"
RUN_RESULT_FILE = ROOT_DIR / ".tmp_run_result.json"

DEFAULT_SITE_CONFIG: dict[str, Any] = {
    "title": "每日 RSS 日报",
    "subtitle": "自动抓取 · 移动端阅读",
    "timezone": "Asia/Shanghai",
    "retention_days": 30,
    "lookback_hours": 24,
    "default_max_items": 10,
    "notify_max_per_category": 3,
    "notify_max_total": 12,
    "wechat_author": "每日RSS",
    "wechat_max_per_category": 6,
    "wechat_max_total": 30,
    "repo_url": "",
}


def load_config(path: Path = FEEDS_FILE) -> dict[str, Any]:
    """Load feeds.yaml, apply defaults, and validate required structure."""
    if not path.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("feeds.yaml 顶层必须为字典结构")

    site_raw = raw.get("site") or {}
    if not isinstance(site_raw, dict):
        raise ValueError("feeds.yaml 中的 site 必须为字典结构")
    site = {**DEFAULT_SITE_CONFIG, **site_raw}

    # Ensure integer fields are positive ints
    for key in (
        "retention_days",
        "lookback_hours",
        "default_max_items",
        "notify_max_per_category",
        "notify_max_total",
        "wechat_max_per_category",
        "wechat_max_total",
    ):
        value = int(site[key])
        if value <= 0:
            raise ValueError(f"site.{key} 必须为正整数，当前为: {value}")
        site[key] = value

    categories_raw = raw.get("categories") or []
    if not isinstance(categories_raw, list):
        raise ValueError("feeds.yaml 中的 categories 必须为列表")

    categories: list[dict[str, Any]] = []
    for cat in categories_raw:
        if not isinstance(cat, dict):
            raise ValueError(f"分类配置必须为字典: {cat!r}")
        cat_name = str(cat.get("name") or "").strip()
        if not cat_name:
            raise ValueError("分类配置缺少 name 字段")
        feeds_raw = cat.get("feeds") or []
        if not isinstance(feeds_raw, list):
            raise ValueError(f"分类 {cat_name!r} 的 feeds 必须为列表")
        feeds: list[dict[str, Any]] = []
        for feed in feeds_raw:
            if not isinstance(feed, dict):
                raise ValueError(f"订阅源配置必须为字典: {feed!r}")
            name = str(feed.get("name") or "").strip()
            url = str(feed.get("url") or "").strip()
            if not name or not url:
                raise ValueError(f"分类 {cat_name!r} 存在缺少 name 或 url 的订阅源")
            max_items = int(feed.get("max_items") or site["default_max_items"])
            if max_items <= 0:
                max_items = site["default_max_items"]
            feeds.append({"name": name, "url": url, "max_items": max_items})
        categories.append({"name": cat_name, "feeds": feeds})

    return {"site": site, "categories": categories}


def get_timezone(cfg: dict[str, Any]) -> ZoneInfo:
    """Return configured ZoneInfo object."""
    tz_name = str(cfg.get("site", {}).get("timezone") or "Asia/Shanghai")
    return ZoneInfo(tz_name)
