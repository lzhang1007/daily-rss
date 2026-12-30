"""Configuration loader and shared path constants for daily-rss."""

from __future__ import annotations

import os
import re
from datetime import date
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
WEEKLY_DIR = DATA_DIR / "weekly"
DIST_DIR = ROOT_DIR / "dist"
TEMPLATES_DIR = ROOT_DIR / "templates"
STATIC_DIR = ROOT_DIR / "static"
FEEDS_FILE = ROOT_DIR / "feeds.yaml"
RUN_RESULT_FILE = ROOT_DIR / ".tmp_run_result.json"
WEEKLY_RESULT_FILE = ROOT_DIR / ".tmp_weekly_result.json"
AUDIO_CACHE_DIR = ROOT_DIR / ".tmp_audio"
FEED_HEALTH_FILE = DATA_DIR / "feed-health.json"

DEFAULT_SITE_CONFIG: dict[str, Any] = {
    "title": "老张的每日书签",
    "subtitle": "时政 · 财经 · 科技前沿",
    "url": "https://news.lzhang.tech",
    "timezone": "Asia/Shanghai",
    "retention_days": 30,
    "lookback_hours": 24,
    "default_max_items": 10,
    "notify_max_per_category": 3,
    "notify_max_total": 12,
    "wechat_author": "老张",
    "wechat_max_per_category": 20,
    "wechat_max_total": 40,
    "issue_start_date": "2026-12-29",
    "wechat_footer_cta": "觉得有启发？点个「在看」或转发给同频的朋友，明天早 8:30「老张的每日书签」继续为你降噪。",
    "weekly_retention_weeks": 12,
    "weekly_max_items": 20,
    "repo_url": "",
}

DEFAULT_EDITOR_PICKS: dict[str, Any] = {
    "enabled": True,
    "label": "pick",
    "category": "主理人私藏",
    "source_name": "主理人推荐",
}

DEFAULT_GITHUB_TRENDING: dict[str, Any] = {
    "enabled": True,
    "category": "科技与前沿",
    "since": "daily",
    "max_items": 4,
    "languages": [""],
}


def _normalize_keywords(raw: Any) -> list[str]:
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"关键词配置必须为列表: {raw!r}")
    result: list[str] = []
    for item in raw:
        kw = str(item or "").strip().lower()
        if kw and kw not in result:
            result.append(kw)
    return result


def matches_compliance_exclude(item_or_text: dict[str, Any] | str, keywords: list[str]) -> bool:
    """Return True if an item dict or raw string matches any compliance exclude keyword."""
    if not keywords:
        return False
    if isinstance(item_or_text, dict):
        haystack = " ".join(
            str(item_or_text.get(k) or "")
            for k in ("title", "title_zh", "summary", "summary_zh", "editor_note")
        ).lower()
    else:
        haystack = str(item_or_text or "").lower()
    if not haystack:
        return False
    return any(kw and kw.lower() in haystack for kw in keywords)


def _kw_matches(text: str, kw: str) -> bool:
    if not text or not kw:
        return False
    if kw.isascii():
        return re.search(rf"\b{re.escape(kw)}\b", text, re.IGNORECASE) is not None
    return kw.lower() in text.lower()


def match_priority_tier(item: dict[str, Any], keywords: list[str]) -> int:
    """Return priority tier for an item: 2 (title/source), 1 (summary), or 0 (no match)."""
    if not keywords:
        return 0
    primary_blob = " ".join(
        str(item.get(k) or "") for k in ("title", "title_zh", "source")
    )
    if any(_kw_matches(primary_blob, kw) for kw in keywords):
        return 2
    secondary_blob = " ".join(
        str(item.get(k) or "") for k in ("summary", "summary_zh")
    )
    if any(_kw_matches(secondary_blob, kw) for kw in keywords):
        return 1
    return 0


def prioritize_category_items(
    items: list[dict[str, Any]],
    priority_keywords: list[str],
    priority_slots: int,
) -> list[dict[str, Any]]:
    """Promote up to priority_slots matching items to the front (Tier 2 before Tier 1)."""
    if not items or not priority_keywords or priority_slots <= 0:
        return list(items)
    tier2: list[int] = []
    tier1: list[int] = []
    for idx, it in enumerate(items):
        tier = match_priority_tier(it, priority_keywords)
        if tier == 2:
            tier2.append(idx)
        elif tier == 1:
            tier1.append(idx)
    promoted = (tier2 + tier1)[:priority_slots]
    if not promoted:
        return list(items)
    promoted_set = set(promoted)
    return [items[i] for i in promoted] + [it for i, it in enumerate(items) if i not in promoted_set]


def compute_issue_number(target_date_str: str, site_cfg: dict[str, Any]) -> int:
    """Compute sequential issue number starting from site.issue_start_date."""
    start_str = str(site_cfg.get("issue_start_date") or "2026-12-29").strip()
    try:
        start_d = date.fromisoformat(start_str)
        target_d = date.fromisoformat(target_date_str)
        return max(1, (target_d - start_d).days + 1)
    except ValueError:
        return 1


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
        "weekly_retention_weeks",
        "weekly_max_items",
    ):
        value = int(site[key])
        if value <= 0:
            raise ValueError(f"site.{key} 必须为正整数，当前为: {value}")
        site[key] = value

    ep_raw = raw.get("editor_picks") or {}
    if not isinstance(ep_raw, dict):
        raise ValueError("feeds.yaml 中的 editor_picks 必须为字典结构")
    editor_picks = {**DEFAULT_EDITOR_PICKS, **ep_raw}
    editor_picks["enabled"] = bool(editor_picks["enabled"])
    editor_picks["label"] = str(editor_picks["label"] or "pick").strip()
    editor_picks["category"] = str(editor_picks["category"] or "主理人私藏").strip()
    editor_picks["source_name"] = str(editor_picks["source_name"] or "主理人推荐").strip()

    gt_raw = raw.get("github_trending") or {}
    if not isinstance(gt_raw, dict):
        raise ValueError("feeds.yaml 中的 github_trending 必须为字典结构")
    github_trending = {**DEFAULT_GITHUB_TRENDING, **gt_raw}
    github_trending["enabled"] = bool(github_trending["enabled"])
    github_trending["category"] = str(github_trending["category"] or "科技与前沿").strip()
    since_val = str(github_trending["since"] or "daily").strip().lower()
    if since_val not in ("daily", "weekly", "monthly"):
        since_val = "daily"
    github_trending["since"] = since_val
    github_trending["max_items"] = max(1, int(github_trending["max_items"]))
    langs_raw = github_trending.get("languages")
    if isinstance(langs_raw, list) and langs_raw:
        github_trending["languages"] = [str(x or "").strip().lower() for x in langs_raw]
    else:
        github_trending["languages"] = [""]

    filters_raw = raw.get("filters") or {}
    if not isinstance(filters_raw, dict):
        raise ValueError("feeds.yaml 中的 filters 必须为字典结构")
    env_extra_raw = (os.getenv("COMPLIANCE_EXTRA_KEYWORDS") or "").strip()
    env_extra = [p.strip().lower() for p in re.split(r"[,，\n]+", env_extra_raw) if p.strip()]
    compliance_keywords = list(
        dict.fromkeys(
            _normalize_keywords(filters_raw.get("compliance_exclude_keywords")) + env_extra
        )
    )
    global_filters = {
        "include_keywords": _normalize_keywords(filters_raw.get("include_keywords")),
        "exclude_keywords": _normalize_keywords(filters_raw.get("exclude_keywords")),
        "compliance_exclude_keywords": compliance_keywords,
    }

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
        quota_val = int(cat.get("quota") or 0)
        if quota_val < 0:
            quota_val = 0
        ratio_label = str(cat.get("ratio_label") or "").strip()
        cat_include = _normalize_keywords(cat.get("include_keywords"))
        cat_exclude = _normalize_keywords(cat.get("exclude_keywords"))
        priority_keywords = _normalize_keywords(cat.get("priority_keywords"))
        priority_slots = max(0, int(cat.get("priority_slots") or 0))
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
            feeds.append(
                {
                    "name": name,
                    "url": url,
                    "max_items": max_items,
                    "include_keywords": _normalize_keywords(feed.get("include_keywords")),
                    "exclude_keywords": _normalize_keywords(feed.get("exclude_keywords")),
                }
            )
        categories.append(
            {
                "name": cat_name,
                "quota": quota_val,
                "ratio_label": ratio_label,
                "include_keywords": cat_include,
                "exclude_keywords": cat_exclude,
                "priority_keywords": priority_keywords,
                "priority_slots": priority_slots,
                "feeds": feeds,
            }
        )

    return {
        "site": site,
        "editor_picks": editor_picks,
        "github_trending": github_trending,
        "filters": global_filters,
        "categories": categories,
    }


def get_timezone(cfg: dict[str, Any]) -> ZoneInfo:
    """Return configured ZoneInfo object."""
    tz_name = str(cfg.get("site", {}).get("timezone") or "Asia/Shanghai")
    return ZoneInfo(tz_name)
