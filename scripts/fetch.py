"""Fetch RSS/Atom feeds, GitHub Trending, and editor picks; filter, cluster, deduplicate, and archive."""

from __future__ import annotations

import argparse
import calendar
import hashlib
import html
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import requests

from scripts import picks, trending
from scripts.config import (
    DATA_DIR,
    FEEDS_FILE,
    RUN_RESULT_FILE,
    compute_issue_number,
    get_timezone,
    load_config,
)

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
WHITESPACE_RE = re.compile(r"\s+")
TRACKING_PARAMS = {"spm", "ref", "from", "feature", "fbclid", "gclid"}
USER_AGENT = (
    "Mozilla/5.0 (compatible; daily-rss/1.0; +https://github.com/lzhang1007/daily-rss)"
)

GITHUB_REPO_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.IGNORECASE)
EN_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+.-]{2,}")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
STOP_WORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "under",
    "your", "our", "are", "was", "were", "have", "has", "had", "not", "but", "all",
    "how", "why", "what", "when", "where", "who", "new", "now", "out", "you", "can",
    "will", "use", "using", "used", "about", "more", "than", "just", "one", "two",
    "http", "https", "www", "com", "org", "net", "blog", "post", "show", "ask",
    "release", "released", "launch", "launched", "update", "updated", "guide",
}


class _HTMLTextExtractor(HTMLParser):
    """Strip HTML tags and ignore script/style content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in ("script", "style"):
            self._skip_depth += 1
        elif tag_lower in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag_lower in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        return "".join(self._chunks)


def strip_html(raw: str, max_length: int = 180) -> str:
    """Convert HTML snippet to clean single-line plain text and truncate cleanly."""
    if not raw:
        return ""
    parser = _HTMLTextExtractor()
    parser.feed(raw)
    parser.close()
    text = html.unescape(parser.get_text())
    text = WHITESPACE_RE.sub(" ", text).strip()
    if len(text) <= max_length:
        return text
    return text[: max_length - 1].rstrip() + "…"


def sanitize_url(url: str) -> str:
    """Allow only http/https URLs; return empty string for unsafe or invalid links."""
    if not url:
        return ""
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    return url


def normalize_url(url: str) -> str:
    """Normalize a URL for stable deduplication across feeds and runs."""
    safe = sanitize_url(url)
    if not safe:
        return ""
    parts = urlsplit(safe)
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    filtered_query.sort()
    path = parts.path.rstrip("/") or ""
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            path,
            urlencode(filtered_query),
            "",
        )
    )


def make_item_id(feed_url: str, title: str, link: str) -> str:
    """Generate a deterministic 16-char hex ID for cross-day deduplication."""
    normalized = normalize_url(link)
    seed = normalized if normalized else f"{feed_url.strip()}|{title.strip()}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def matches_filters(
    title: str,
    summary: str,
    include_keywords: list[str] | None = None,
    exclude_keywords: list[str] | None = None,
) -> bool:
    """Return True if an entry passes case-insensitive include/exclude keyword filters."""
    haystack = f"{title} {summary}".lower()
    if exclude_keywords:
        for kw in exclude_keywords:
            if kw and kw.lower() in haystack:
                return False
    if include_keywords:
        return any(kw and kw.lower() in haystack for kw in include_keywords)
    return True


def _extract_repo_slug(item: dict[str, Any]) -> str:
    for field in (str(item.get("link") or ""), str(item.get("title") or "")):
        match = GITHUB_REPO_RE.search(field)
        if match:
            slug = match.group(1).lower().rstrip("/.")
            if slug.endswith(".git"):
                slug = slug[:-4]
            parts = slug.split("/")
            if len(parts) == 2 and parts[0] not in ("topics", "features", "trending", "explore"):
                return slug
    return ""


def _topic_tokens(item: dict[str, Any]) -> set[str]:
    text = f"{item.get('title_zh') or ''} {item.get('title') or ''}".lower()
    tokens: set[str] = set()
    for tok in EN_TOKEN_RE.findall(text):
        if tok not in STOP_WORDS:
            tokens.add(tok)
    for run in CJK_RUN_RE.findall(text):
        if len(run) == 2:
            tokens.add(run)
        else:
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
    return tokens


def cluster_hot_topics(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Merge duplicate/same-topic coverage from DIFFERENT sources into hot-topic clusters."""
    if len(items) < 2:
        return items, 0

    editor_items: list[dict[str, Any]] = []
    regular: list[dict[str, Any]] = []
    for it in items:
        if it.get("is_editor_pick"):
            editor_items.append(it)
        else:
            regular.append(it)

    # Sort best primary candidates first: richer summary + newer published_at
    regular.sort(
        key=lambda it: (
            len(str(it.get("summary") or "")) > 20,
            len(str(it.get("summary") or "")),
            str(it.get("published_at") or ""),
        ),
        reverse=True,
    )

    clusters: list[dict[str, Any]] = []
    cluster_meta: list[tuple[set[str], set[str], str]] = []  # (sources, tokens, repo_slug)
    merged_count = 0

    for item in regular:
        src = str(item.get("source") or "").strip().lower()
        toks = _topic_tokens(item)
        slug = _extract_repo_slug(item)

        matched_idx = -1
        for idx, (c_sources, c_tokens, c_slug) in enumerate(cluster_meta):
            if src and src in c_sources:
                continue
            if slug and c_slug and slug == c_slug:
                matched_idx = idx
                break
            if toks and c_tokens:
                shared = len(toks & c_tokens)
                union = len(toks | c_tokens)
                if shared >= 2 and union > 0 and (shared / union) >= 0.42:
                    matched_idx = idx
                    break

        if matched_idx >= 0:
            primary = clusters[matched_idx]
            related = list(primary.get("related_sources") or [])
            related.append(
                {
                    "source": str(item.get("source") or ""),
                    "title": str(item.get("title_zh") or item.get("title") or ""),
                    "link": str(item.get("link") or ""),
                }
            )
            primary["related_sources"] = related
            primary["is_hot_topic"] = True
            c_sources, c_tokens, c_slug = cluster_meta[matched_idx]
            if src:
                c_sources.add(src)
            c_tokens |= toks
            if not c_slug and slug:
                cluster_meta[matched_idx] = (c_sources, c_tokens, slug)
            merged_count += 1
        else:
            copy_item = dict(item)
            clusters.append(copy_item)
            cluster_meta.append(({src} if src else set(), set(toks), slug))

    return editor_items + clusters, merged_count


def parse_entry_timestamp(entry: Any) -> datetime | None:
    """Extract entry timestamp as UTC datetime from feedparser struct_time fields."""
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        struct_time = entry.get(field)
        if struct_time:
            try:
                ts = calendar.timegm(struct_time)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def extract_entry_summary(entry: Any) -> str:
    """Pick the best summary/description field from a feed entry and strip HTML."""
    raw = entry.get("summary") or entry.get("description") or ""
    if not raw:
        content = entry.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, dict):
                raw = first.get("value") or ""
    return strip_html(str(raw), max_length=180)


def load_existing_archives(
    data_dir: Path, target_date: str
) -> tuple[set[str], list[dict[str, Any]], dict[str, Any] | None]:
    """Load prior-day item IDs, existing items for target_date, and existing ai_brief."""
    seen_prior_ids: set[str] = set()
    today_items: list[dict[str, Any]] = []
    today_ai_brief: dict[str, Any] | None = None

    if not data_dir.exists():
        return seen_prior_ids, today_items, today_ai_brief

    for file_path in sorted(data_dir.glob("*.json")):
        match = DATE_FILE_RE.match(file_path.name)
        if not match:
            continue
        file_date = match.group(1)
        try:
            payload = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        items = payload.get("items") or []
        if not isinstance(items, list):
            continue
        if file_date == target_date:
            today_items = [item for item in items if isinstance(item, dict) and item.get("id")]
            if isinstance(payload.get("ai_brief"), dict):
                today_ai_brief = payload["ai_brief"]
        else:
            for item in items:
                if isinstance(item, dict) and item.get("id"):
                    seen_prior_ids.add(str(item["id"]))
                    for rel in item.get("related_sources") or []:
                        if isinstance(rel, dict) and rel.get("link"):
                            seen_prior_ids.add(make_item_id("", rel.get("title", ""), rel["link"]))

    return seen_prior_ids, today_items, today_ai_brief


def prune_old_archives(data_dir: Path, target_date: date, retention_days: int) -> list[str]:
    """Delete data/YYYY-MM-DD.json files older than retention_days relative to target_date."""
    removed: list[str] = []
    if not data_dir.exists():
        return removed

    cutoff = target_date - timedelta(days=retention_days - 1)
    for file_path in sorted(data_dir.glob("*.json")):
        match = DATE_FILE_RE.match(file_path.name)
        if not match:
            continue
        try:
            file_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if file_date < cutoff:
            file_path.unlink(missing_ok=True)
            removed.append(file_path.name)
    return removed


def fetch_single_feed(
    category_name: str,
    feed: dict[str, Any],
    now_utc: datetime,
    cutoff_utc: datetime,
    local_tz: Any,
    known_ids: set[str],
    include_keywords: list[str] | None = None,
    exclude_keywords: list[str] | None = None,
    timeout: int = 15,
) -> tuple[list[dict[str, Any]], int, dict[str, str] | None]:
    """Fetch, parse, and filter a single RSS/Atom feed."""
    feed_name = feed["name"]
    feed_url = feed["url"]
    max_items = int(feed["max_items"])

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    try:
        resp = requests.get(feed_url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
    except Exception as exc:
        return [], 0, {"name": feed_name, "url": feed_url, "error": str(exc)[:200]}

    entries = list(parsed.get("entries") or [])
    if not entries and parsed.get("bozo"):
        bozo_err = str(parsed.get("bozo_exception") or "RSS 解析失败")
        return [], 0, {"name": feed_name, "url": feed_url, "error": bozo_err[:200]}

    filtered_count = 0
    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for entry in entries:
        title = WHITESPACE_RE.sub(" ", html.unescape(str(entry.get("title") or ""))).strip()
        if not title:
            continue
        link = sanitize_url(str(entry.get("link") or ""))
        item_id = make_item_id(feed_url, title, link)

        published_utc = parse_entry_timestamp(entry)
        if published_utc is not None:
            if published_utc < cutoff_utc:
                continue
            if published_utc > now_utc + timedelta(minutes=5):
                published_utc = now_utc
        else:
            if item_id in known_ids:
                continue
            published_utc = now_utc

        summary = extract_entry_summary(entry)
        if not matches_filters(title, summary, include_keywords, exclude_keywords):
            filtered_count += 1
            continue

        local_dt = published_utc.astimezone(local_tz)
        item = {
            "id": item_id,
            "title": title,
            "link": link,
            "summary": summary,
            "source": feed_name,
            "category": category_name,
            "published_at": local_dt.isoformat(),
            "published_display": local_dt.strftime("%H:%M"),
        }
        candidates.append((published_utc, item))

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in candidates[:max_items]], filtered_count, None


def _sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda it: (
            1 if it.get("is_editor_pick") else 0,
            1 if it.get("is_hot_topic") else 0,
            str(it.get("published_at") or ""),
        ),
        reverse=True,
    )


def run_fetch(
    config_path: Path = FEEDS_FILE,
    data_dir: Path = DATA_DIR,
    result_file: Path = RUN_RESULT_FILE,
    lookback_hours: int | None = None,
    target_date_str: str | None = None,
    now_utc: datetime | None = None,
    close_consumed_picks: bool = False,
) -> dict[str, Any]:
    """Execute full RSS/Trending/Picks fetch, filter, cluster, deduplicate, and archive."""
    cfg = load_config(config_path)
    site = cfg["site"]
    global_filters = cfg.get("filters") or {"include_keywords": [], "exclude_keywords": []}
    local_tz = get_timezone(cfg)

    now = now_utc or datetime.now(timezone.utc)
    if target_date_str:
        target_date = date.fromisoformat(target_date_str)
    else:
        target_date = now.astimezone(local_tz).date()
    date_str = target_date.isoformat()
    issue_number = compute_issue_number(date_str, site)

    effective_lookback = lookback_hours if lookback_hours is not None else int(site["lookback_hours"])
    cutoff_utc = now - timedelta(hours=effective_lookback)

    data_dir.mkdir(parents=True, exist_ok=True)
    seen_prior_ids, existing_today_items, existing_ai_brief = load_existing_archives(
        data_dir, date_str
    )
    existing_today_ids = {str(item["id"]) for item in existing_today_items}
    known_ids = seen_prior_ids | existing_today_ids

    tasks: list[tuple[str, dict[str, Any], list[str], list[str]]] = []
    category_order: list[str] = []
    ep_cfg = cfg.get("editor_picks") or {}
    if ep_cfg.get("enabled", True):
        ep_cat = str(ep_cfg.get("category") or "主理人私藏")
        if ep_cat not in category_order:
            category_order.append(ep_cat)

    for cat in cfg["categories"]:
        cat_name = cat["name"]
        if cat_name not in category_order:
            category_order.append(cat_name)
        cat_inc = cat.get("include_keywords") or []
        cat_exc = cat.get("exclude_keywords") or []
        for feed in cat["feeds"]:
            feed_inc = feed.get("include_keywords") or []
            feed_exc = feed.get("exclude_keywords") or []
            eff_inc = feed_inc or cat_inc or list(global_filters.get("include_keywords") or [])
            eff_exc = list(
                dict.fromkeys(
                    list(global_filters.get("exclude_keywords") or []) + cat_exc + feed_exc
                )
            )
            tasks.append((cat_name, feed, eff_inc, eff_exc))

    gt_cfg = cfg.get("github_trending") or {}
    if gt_cfg.get("enabled", True):
        gt_cat = str(gt_cfg.get("category") or "开源热榜")
        if gt_cat not in category_order:
            category_order.append(gt_cat)

    fetched_items: list[dict[str, Any]] = []
    failed_feeds: list[dict[str, str]] = []
    total_filtered = 0

    # 1. Fetch RSS/Atom feeds concurrently
    if tasks:
        max_workers = min(8, len(tasks))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    fetch_single_feed,
                    cat_name,
                    feed,
                    now,
                    cutoff_utc,
                    local_tz,
                    known_ids,
                    eff_inc,
                    eff_exc,
                ): (cat_name, feed)
                for cat_name, feed, eff_inc, eff_exc in tasks
            }
            for future in as_completed(futures):
                items, filtered_n, err = future.result()
                total_filtered += filtered_n
                if err:
                    failed_feeds.append(err)
                if items:
                    fetched_items.extend(items)

    # 2. Fetch GitHub Trending (optional)
    if gt_cfg.get("enabled", True):
        gt_items, gt_err = trending.fetch_github_trending(cfg, now, local_tz)
        if gt_err:
            failed_feeds.append(gt_err)
        if gt_items:
            fetched_items.extend(gt_items)

    # 3. Fetch Editor Picks from GitHub Issues (optional)
    pick_items, consumed_issue_nums, pick_err = picks.fetch_editor_picks(cfg, now, local_tz)
    if pick_err:
        failed_feeds.append(pick_err)

    # Deduplicate picks & fetched items against prior days and existing today items
    new_items: list[dict[str, Any]] = []
    batch_seen: set[str] = set()
    new_pick_issue_nums: list[int] = []

    for item in pick_items:
        item_id = item["id"]
        if item_id in existing_today_ids or item_id in batch_seen:
            continue
        batch_seen.add(item_id)
        new_items.append(item)
        if item.get("issue_number_ref"):
            new_pick_issue_nums.append(int(item["issue_number_ref"]))

    for item in fetched_items:
        item_id = item["id"]
        if item_id in seen_prior_ids or item_id in existing_today_ids or item_id in batch_seen:
            continue
        batch_seen.add(item_id)
        new_items.append(item)

    # 4. Cross-source hot topic clustering
    merged_raw = existing_today_items + new_items
    merged_items, clustered_count = cluster_hot_topics(merged_raw)
    merged_items = _sort_items(merged_items)
    new_items = _sort_items(new_items)
    failed_feeds.sort(key=lambda f: f["name"])

    editor_pick_count = sum(1 for it in merged_items if it.get("is_editor_pick"))
    generated_at = now.astimezone(local_tz).isoformat()
    archive_payload: dict[str, Any] = {
        "date": date_str,
        "issue_number": issue_number,
        "generated_at": generated_at,
        "total_count": len(merged_items),
        "filtered_count": total_filtered,
        "clustered_count": clustered_count,
        "editor_pick_count": editor_pick_count,
        "categories": category_order,
        "failed_feeds": failed_feeds,
        "items": merged_items,
    }
    if existing_ai_brief:
        archive_payload["ai_brief"] = existing_ai_brief

    archive_path = data_dir / f"{date_str}.json"
    archive_path.write_text(
        json.dumps(archive_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    pruned_files = prune_old_archives(data_dir, target_date, int(site["retention_days"]))

    # 5. Optionally close consumed GitHub Issue picks after archive is safely written
    closed_picks: list[int] = []
    gh_token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if close_consumed_picks and gh_token and new_pick_issue_nums:
        repo_slug = picks.parse_repo_slug(str(site.get("repo_url") or ""))
        closed_picks = picks.close_consumed_picks(
            repo_slug,
            new_pick_issue_nums,
            issue_number,
            date_str,
            gh_token,
            site_title=str(site.get("title") or "老张的每日书签"),
        )

    run_result: dict[str, Any] = {
        "date": date_str,
        "issue_number": issue_number,
        "generated_at": generated_at,
        "new_count": len(new_items),
        "total_today_count": len(merged_items),
        "filtered_count": total_filtered,
        "clustered_count": clustered_count,
        "editor_pick_count": editor_pick_count,
        "closed_picks": closed_picks,
        "failed_feeds": failed_feeds,
        "pruned_files": pruned_files,
        "new_items": new_items,
    }
    if existing_ai_brief:
        run_result["ai_brief"] = existing_ai_brief

    result_file.write_text(
        json.dumps(run_result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return run_result


def main() -> None:
    parser = argparse.ArgumentParser(description="抓取 RSS/Trending/特别推荐并更新每日 JSON 归档")
    parser.add_argument(
        "--lookback-hours",
        type=int,
        default=None,
        help="覆盖 feeds.yaml 中的抓取时间窗口（小时）",
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="指定归档日期（YYYY-MM-DD），默认为配置时区今日",
    )
    parser.add_argument(
        "--close-consumed-picks",
        action="store_true",
        help="收录主理人特别推荐 Issue 后自动留言并关闭",
    )
    args = parser.parse_args()

    result = run_fetch(
        lookback_hours=args.lookback_hours,
        target_date_str=args.date,
        close_consumed_picks=args.close_consumed_picks,
    )
    print(
        f"[{result['date']} · #{result['issue_number']:03d}] 本次新增 {result['new_count']} 篇，"
        f"今日共 {result['total_today_count']} 篇（推荐 {result['editor_pick_count']} / "
        f"聚类合并 {result['clustered_count']} / 关键词过滤 {result['filtered_count']}），"
        f"失败源 {len(result['failed_feeds'])} 个"
    )
    if result["closed_picks"]:
        print(f"  [已关闭推荐 Issue] {', '.join(f'#{n}' for n in result['closed_picks'])}")
    for err in result["failed_feeds"]:
        print(f"  [失败] {err['name']} ({err['url']}): {err['error']}")
    if result["pruned_files"]:
        print(f"  [清理过期归档] {', '.join(result['pruned_files'])}")


if __name__ == "__main__":
    main()
