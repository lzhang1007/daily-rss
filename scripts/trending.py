"""Fetch GitHub Trending repositories via HTML scraping with Search API fallback."""

from __future__ import annotations

import hashlib
import html
import os
import re
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Any

import requests

WHITESPACE_RE = re.compile(r"\s+")
REPO_HREF_RE = re.compile(r"^/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$")
STARS_TODAY_RE = re.compile(r"([\d,]+)\s+stars?\s+(?:today|this week|this month)", re.IGNORECASE)


class _TrendingHTMLParser(HTMLParser):
    """Parse GitHub Trending <article class='Box-row'> items using stdlib HTMLParser."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.repos: list[dict[str, str]] = []
        self._in_article = False
        self._article_depth = 0
        self._current: dict[str, str] | None = None
        self._in_h2 = False
        self._in_desc = False
        self._in_lang = False
        self._in_stars_today = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        cls = attr_map.get("class", "")
        classes = set(cls.split())

        if tag == "article" and "Box-row" in classes:
            self._in_article = True
            self._article_depth = 1
            self._current = {"repo": "", "description": "", "language": "", "stars_today": ""}
            return

        if not self._in_article or self._current is None:
            return

        if tag == "article":
            self._article_depth += 1

        if tag == "h2":
            self._in_h2 = True
        elif self._in_h2 and tag == "a" and not self._current["repo"]:
            href = attr_map.get("href", "").strip()
            match = REPO_HREF_RE.match(href)
            if match:
                self._current["repo"] = match.group(1)
        elif tag == "p" and not self._current["description"]:
            self._in_desc = True
            self._buf = []
        elif tag == "span" and attr_map.get("itemprop") == "programmingLanguage":
            self._in_lang = True
            self._buf = []
        elif tag == "span" and "float-sm-right" in classes:
            self._in_stars_today = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if not self._in_article or self._current is None:
            return

        if tag == "h2":
            self._in_h2 = False
        elif tag == "p" and self._in_desc:
            self._current["description"] = WHITESPACE_RE.sub(" ", html.unescape("".join(self._buf))).strip()
            self._in_desc = False
            self._buf = []
        elif tag == "span" and self._in_lang:
            self._current["language"] = WHITESPACE_RE.sub(" ", "".join(self._buf)).strip()
            self._in_lang = False
            self._buf = []
        elif tag == "span" and self._in_stars_today:
            raw_stars = WHITESPACE_RE.sub(" ", "".join(self._buf)).strip()
            match = STARS_TODAY_RE.search(raw_stars)
            self._current["stars_today"] = match.group(1) if match else raw_stars
            self._in_stars_today = False
            self._buf = []
        elif tag == "article":
            self._article_depth -= 1
            if self._article_depth <= 0:
                if self._current.get("repo"):
                    self.repos.append(self._current)
                self._in_article = False
                self._current = None

    def handle_data(self, data: str) -> None:
        if self._in_desc or self._in_lang or self._in_stars_today:
            self._buf.append(data)


def parse_trending_html(markup: str, max_items: int = 5) -> list[dict[str, str]]:
    """Extract trending repo dicts from GitHub Trending HTML markup."""
    parser = _TrendingHTMLParser()
    parser.feed(markup)
    parser.close()
    return parser.repos[:max_items]


def _repo_to_item(
    repo: dict[str, str],
    *,
    category: str,
    now_utc: datetime,
    local_tz: Any,
    since_label: str = "today",
) -> dict[str, Any]:
    repo_name = repo["repo"].strip()
    desc = repo.get("description", "").strip()
    lang = repo.get("language", "").strip()
    stars = repo.get("stars_today", "").strip()
    link = f"https://github.com/{repo_name}"
    item_id = hashlib.sha256(link.lower().encode("utf-8")).hexdigest()[:16]

    title = f"{repo_name} — {desc}" if desc else repo_name
    if len(title) > 120:
        title = title[:119].rstrip() + "…"

    meta_bits = [b for b in (lang, f"★ {stars} {since_label}" if stars else "") if b]
    prefix = f"[{' · '.join(meta_bits)}] " if meta_bits else ""
    summary = f"{prefix}{desc}".strip()
    if len(summary) > 180:
        summary = summary[:179].rstrip() + "…"

    local_dt = now_utc.astimezone(local_tz)
    return {
        "id": item_id,
        "title": title,
        "link": link,
        "summary": summary,
        "source": "GitHub Trending",
        "category": category,
        "published_at": local_dt.isoformat(),
        "published_display": local_dt.strftime("%H:%M"),
    }


def _fetch_via_search_api(
    *,
    language: str,
    since: str,
    max_items: int,
    now_utc: datetime,
    timeout: int,
) -> list[dict[str, str]]:
    lookback_days = {"daily": 2, "weekly": 7, "monthly": 30}.get(since, 2)
    since_date = (now_utc - timedelta(days=lookback_days)).date().isoformat()
    q = f"created:>={since_date}"
    if language:
        q += f" language:{language}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "daily-rss/1.0",
    }
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.get(
        "https://api.github.com/search/repositories",
        params={"q": q, "sort": "stars", "order": "desc", "per_page": max_items},
        headers=headers,
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    results: list[dict[str, str]] = []
    for row in data.get("items") or []:
        full_name = str(row.get("full_name") or "").strip()
        if not full_name:
            continue
        results.append(
            {
                "repo": full_name,
                "description": str(row.get("description") or "").strip(),
                "language": str(row.get("language") or "").strip(),
                "stars_today": str(row.get("stargazers_count") or ""),
            }
        )
    return results[:max_items]


def fetch_github_trending(
    cfg: dict[str, Any],
    now_utc: datetime,
    local_tz: Any,
    *,
    timeout: int = 15,
) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
    """Fetch GitHub Trending repositories using HTML scraping with Search API fallback."""
    gt_cfg = cfg.get("github_trending") or {}
    if not gt_cfg.get("enabled", True):
        return [], None

    category = str(gt_cfg.get("category") or "开源热榜").strip()
    since = str(gt_cfg.get("since") or "daily").strip().lower()
    max_items = max(1, int(gt_cfg.get("max_items", 5)))
    languages = list(gt_cfg.get("languages") or [""])
    since_label = {"daily": "today", "weekly": "this week", "monthly": "this month"}.get(since, "today")

    items: list[dict[str, Any]] = []
    seen_repos: set[str] = set()
    last_error: str | None = None

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; daily-rss/1.0; +https://github.com/lzhang1007/daily-rss)",
        "Accept": "text/html,application/xhtml+xml",
    }

    for lang in languages:
        if len(items) >= max_items:
            break
        remaining = max_items - len(items)
        url = f"https://github.com/trending/{lang}" if lang else "https://github.com/trending"
        repos: list[dict[str, str]] = []
        used_label = since_label
        try:
            resp = requests.get(url, params={"since": since}, headers=headers, timeout=timeout)
            resp.raise_for_status()
            repos = parse_trending_html(resp.text, max_items=remaining + 3)
        except Exception as exc:
            last_error = str(exc)[:200]

        if not repos:
            try:
                repos = _fetch_via_search_api(
                    language=lang,
                    since=since,
                    max_items=remaining + 3,
                    now_utc=now_utc,
                    timeout=timeout,
                )
                used_label = "stars"
                last_error = None
            except Exception as exc:
                last_error = str(exc)[:200]

        for repo in repos:
            if len(items) >= max_items:
                break
            key = repo["repo"].lower()
            if key in seen_repos:
                continue
            seen_repos.add(key)
            items.append(
                _repo_to_item(
                    repo,
                    category=category,
                    now_utc=now_utc,
                    local_tz=local_tz,
                    since_label=used_label,
                )
            )

    if not items and last_error:
        return [], {"name": "GitHub Trending", "url": "https://github.com/trending", "error": last_error}
    return items, None
