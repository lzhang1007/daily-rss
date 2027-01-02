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
    "subtitle": "时政 · 财经 · 科技 · 文娱体育",
    "wechat_subtitle": "国际 · 财经 · 科技 · 文娱体育",
    "url": "https://news.lzhang.tech",
    "timezone": "Asia/Shanghai",
    "retention_days": 30,
    "lookback_hours": 24,
    "default_max_items": 10,
    "notify_max_per_category": 3,
    "notify_max_total": 12,
    "wechat_author": "老张",
    "wechat_max_per_category": 12,
    "wechat_max_total": 30,
    "issue_start_date": "2026-12-29",
    "wechat_footer_cta": "「老张的每日书签」每日早 8:30 更新，为你整理国际、财经、科技与文娱体育每日精选。",
    "wechat_compliance_notice": (
        "声明：本文资讯标题翻译、摘要与要点梳理由 AI 辅助整理，内容整理自公开媒体与官方技术博客，"
        "版权归原作者及原发布机构所有。文中涉及的市场与财经信息仅供参考，不构成任何投资建议。"
    ),
    "weekly_retention_weeks": 12,
    "weekly_max_items": 20,
    "repo_url": "",
}

DEFAULT_WECHAT_COMPLIANCE: dict[str, Any] = {
    "enabled": True,
    "exclude_categories": [],
    "category_renames": {"时政要闻": "国际要闻"},
    "category_quotas": {},
    "exclude_sources": [
        "BBC 中文",
        "纽约时报中文网",
        "DW 德国之声中文",
        "RFI 华语",
    ],
    "trusted_sources": [],
    "extra_exclude_keywords": [],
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


def get_wechat_compliance_keywords(cfg: dict[str, Any]) -> list[str]:
    """Return deduplicated compliance keywords combining global and WeChat-specific lists."""
    base = list((cfg.get("filters") or {}).get("compliance_exclude_keywords") or [])
    wc = cfg.get("wechat_compliance") or {}
    extra = list(wc.get("extra_exclude_keywords") or []) if wc.get("enabled", True) else []
    return list(dict.fromkeys(base + extra))


def is_wechat_compliant_text(text: str, compliance_keywords: list[str] | None = None) -> bool:
    """Return True if a text snippet does not hit any WeChat compliance keyword."""
    if not text:
        return True
    if not compliance_keywords:
        return True
    return not matches_compliance_exclude(text, compliance_keywords)


def is_wechat_compliant_item(
    item: dict[str, Any],
    wechat_compliance_cfg: dict[str, Any] | None = None,
    compliance_keywords: list[str] | None = None,
) -> bool:
    """Return True if an article item passes all WeChat Official Account compliance checks."""
    if not isinstance(item, dict):
        return False

    wc = wechat_compliance_cfg if wechat_compliance_cfg is not None else {}
    enabled = bool(wc.get("enabled", True))
    src = str(item.get("source") or "").strip().lower()
    trusted_srcs = (
        {str(s or "").strip().lower() for s in (wc.get("trusted_sources") or []) if str(s or "").strip()}
        if enabled
        else set()
    )
    if item.get("wechat_safe") is False and src not in trusted_srcs:
        return False

    if enabled:
        cat = str(item.get("category") or "").strip().lower()
        exc_cats = {str(c or "").strip().lower() for c in (wc.get("exclude_categories") or []) if str(c or "").strip()}
        if cat and cat in exc_cats:
            return False

        exc_srcs = {str(s or "").strip().lower() for s in (wc.get("exclude_sources") or []) if str(s or "").strip()}
        if src and src in exc_srcs:
            return False

    combined_kws = list(compliance_keywords or [])
    if enabled and wc.get("extra_exclude_keywords"):
        combined_kws = list(dict.fromkeys(combined_kws + list(wc.get("extra_exclude_keywords") or [])))
    if combined_kws and matches_compliance_exclude(item, combined_kws):
        return False
    return True


def filter_wechat_compliant_items(items: list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Filter a list of items using the WeChat compliance configuration in cfg."""
    wc_cfg = cfg.get("wechat_compliance") or DEFAULT_WECHAT_COMPLIANCE
    kws = get_wechat_compliance_keywords(cfg)
    return [it for it in items if is_wechat_compliant_item(it, wc_cfg, kws)]


def resolve_wechat_category(
    category: str,
    wechat_compliance_cfg: dict[str, Any] | None = None,
) -> str:
    """Rename sensitive category labels (e.g. 时政要闻 -> 国际要闻) for WeChat display."""
    cleaned = str(category or "").strip()
    if not cleaned:
        return "未分类"
    wc = wechat_compliance_cfg if wechat_compliance_cfg is not None else {}
    if not wc.get("enabled", True):
        return cleaned
    renames = wc.get("category_renames") or {}
    if isinstance(renames, dict):
        mapped = renames.get(cleaned)
        if mapped:
            return str(mapped).strip()
    return cleaned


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

    wc_raw = raw.get("wechat_compliance")
    if wc_raw is None:
        wc_raw = {}
    if not isinstance(wc_raw, dict):
        raise ValueError("feeds.yaml 中的 wechat_compliance 必须为字典结构")
    wc_env_raw = (os.getenv("WECHAT_COMPLIANCE_EXTRA_KEYWORDS") or "").strip()
    wc_env_extra = [p.strip().lower() for p in re.split(r"[,，\n]+", wc_env_raw) if p.strip()]
    wc_extra_kws = list(
        dict.fromkeys(
            _normalize_keywords(wc_raw.get("extra_exclude_keywords")) + wc_env_extra
        )
    )
    raw_renames = (
        wc_raw["category_renames"]
        if "category_renames" in wc_raw
        else DEFAULT_WECHAT_COMPLIANCE["category_renames"]
    )
    category_renames: dict[str, str] = {}
    if isinstance(raw_renames, dict):
        for k, v in raw_renames.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if ks and vs:
                category_renames[ks] = vs

    raw_quotas = (
        wc_raw["category_quotas"]
        if "category_quotas" in wc_raw
        else DEFAULT_WECHAT_COMPLIANCE["category_quotas"]
    )
    category_quotas: dict[str, int] = {}
    if isinstance(raw_quotas, dict):
        for k, v in raw_quotas.items():
            ks = str(k or "").strip()
            try:
                vi = int(v)
            except (TypeError, ValueError):
                continue
            if ks and vi > 0:
                category_quotas[ks] = vi

    wechat_compliance = {
        "enabled": bool(wc_raw.get("enabled", DEFAULT_WECHAT_COMPLIANCE["enabled"])),
        "exclude_categories": [
            str(x or "").strip()
            for x in (
                wc_raw["exclude_categories"]
                if "exclude_categories" in wc_raw
                else DEFAULT_WECHAT_COMPLIANCE["exclude_categories"]
            )
            if str(x or "").strip()
        ],
        "category_renames": category_renames,
        "category_quotas": category_quotas,
        "exclude_sources": [
            str(x or "").strip()
            for x in (
                wc_raw["exclude_sources"]
                if "exclude_sources" in wc_raw
                else DEFAULT_WECHAT_COMPLIANCE["exclude_sources"]
            )
            if str(x or "").strip()
        ],
        "trusted_sources": [
            str(x or "").strip()
            for x in (
                wc_raw["trusted_sources"]
                if "trusted_sources" in wc_raw
                else DEFAULT_WECHAT_COMPLIANCE["trusted_sources"]
            )
            if str(x or "").strip()
        ],
        "extra_exclude_keywords": wc_extra_kws,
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
        "wechat_compliance": wechat_compliance,
        "categories": categories,
    }


def get_timezone(cfg: dict[str, Any]) -> ZoneInfo:
    """Return configured ZoneInfo object."""
    tz_name = str(cfg.get("site", {}).get("timezone") or "Asia/Shanghai")
    return ZoneInfo(tz_name)
