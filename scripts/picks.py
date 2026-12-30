"""Fetch and optionally close editor-picked articles submitted via GitHub Issues."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from scripts.text_utils import to_simplified

REPO_SLUG_RE = re.compile(r"github\.com[:/]([^/\s]+/[^/\s\.]+?)(?:\.git)?/?$", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>()\"'\]]+")
FORM_SECTION_RE = re.compile(r"^###\s+(.+?)\s*$", re.MULTILINE)
TRACKING_PARAMS = {"spm", "ref", "from", "feature", "fbclid", "gclid"}
TITLE_PREFIX_RE = re.compile(r"^\s*\[pick\]\s*", re.IGNORECASE)
TRUSTED_AUTHOR_ASSOCIATIONS = {"OWNER", "COLLABORATOR", "MEMBER"}


def _is_safe_host(hostname: str) -> bool:
    host = (hostname or "").strip().lower().strip("[]")
    if not host:
        return False
    if host in ("localhost", "metadata.google.internal") or host.endswith(
        (".localhost", ".local", ".internal")
    ):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    except ValueError:
        pass
    return True


def is_trusted_issue_author(
    issue: dict[str, Any],
    repo_slug: str = "",
    allowed_authors: set[str] | None = None,
) -> bool:
    """Allow editor picks only from repo owner/collaborators/members or explicit allowlist."""
    assoc = str(issue.get("author_association") or "").strip().upper()
    if assoc in TRUSTED_AUTHOR_ASSOCIATIONS:
        return True
    user = issue.get("user")
    login = str(user.get("login") or "").strip().lower() if isinstance(user, dict) else ""
    if not login:
        return False
    allowed = {a.strip().lower() for a in (allowed_authors or set()) if a.strip()}
    if repo_slug and "/" in repo_slug:
        allowed.add(repo_slug.split("/", 1)[0].strip().lower())
    return login in allowed


def _sanitize_url(url: str) -> str:
    if not url:
        return ""
    cleaned = url.strip().rstrip(".,;:!?)")
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    if not _is_safe_host(parts.hostname or ""):
        return ""
    return cleaned


def _normalize_url(url: str) -> str:
    safe = _sanitize_url(url)
    if not safe:
        return ""
    parts = urlsplit(safe)
    filtered = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    filtered.sort()
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/") or "", urlencode(filtered), "")
    )


def _make_pick_id(link: str, title: str, issue_num: int) -> str:
    norm = _normalize_url(link)
    seed = norm if norm else f"issue-pick-{issue_num}|{title}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def parse_repo_slug(repo_url: str = "") -> str:
    """Resolve owner/repo from GITHUB_REPOSITORY env var or site.repo_url."""
    env_slug = (os.getenv("GITHUB_REPOSITORY") or "").strip()
    if env_slug and "/" in env_slug:
        return env_slug
    match = REPO_SLUG_RE.search((repo_url or "").strip())
    return match.group(1) if match else ""


def _parse_issue_form_sections(body: str) -> dict[str, str]:
    """Parse GitHub Issue Form markdown (`### Heading\\nvalue`) into a dict."""
    matches = list(FORM_SECTION_RE.finditer(body))
    if not matches:
        return {}
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        heading = match.group(1).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        val = body[start:end].strip()
        if val.lower() == "_no response_":
            val = ""
        sections[heading] = val
    return sections


def parse_issue_pick(
    issue: dict[str, Any],
    *,
    default_category: str = "主理人私藏",
    source_name: str = "主理人推荐",
    now_utc: datetime | None = None,
    local_tz: Any = None,
) -> dict[str, Any] | None:
    """Convert a GitHub Issue dict into a standard daily-rss editor-pick item."""
    if not isinstance(issue, dict) or "pull_request" in issue:
        return None

    issue_num = int(issue.get("number") or 0)
    raw_title = TITLE_PREFIX_RE.sub("", str(issue.get("title") or "")).strip()
    body = str(issue.get("body") or "").strip()
    sections = _parse_issue_form_sections(body)

    # Extract link
    raw_link = ""
    if sections:
        for key in ("文章链接", "链接", "URL", "url"):
            if sections.get(key):
                raw_link = sections[key]
                break
    link = ""
    for candidate_text in (raw_link, body, raw_title):
        match = URL_RE.search(candidate_text)
        if match:
            link = _sanitize_url(match.group(0))
            if link:
                break

    if not link:
        return None

    # Extract optional editor note
    editor_note = ""
    if sections:
        for key in ("老张点评", "点评", "推荐理由", "备注", "note"):
            if sections.get(key):
                editor_note = " ".join(sections[key].split()).strip()
                break
    else:
        # Plain-text issue: remove the URL from body and keep remaining prose as note
        without_url = URL_RE.sub("", body).strip()
        editor_note = " ".join(without_url.split()).strip()

    # Extract optional category
    category = default_category
    if sections:
        for key in ("推荐分类", "分类", "category"):
            val = sections.get(key, "").strip()
            if val:
                category = val
                break

    title = to_simplified(raw_title if raw_title else link)
    editor_note = to_simplified(editor_note)
    now = now_utc or datetime.now(timezone.utc)
    created_str = str(issue.get("created_at") or "").strip()
    pub_dt = now
    if created_str:
        try:
            pub_dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
        except ValueError:
            pub_dt = now
    if local_tz is not None:
        local_dt = pub_dt.astimezone(local_tz)
    else:
        local_dt = pub_dt

    return {
        "id": _make_pick_id(link, title, issue_num),
        "title": title,
        "link": link,
        "summary": editor_note,
        "editor_note": editor_note,
        "source": source_name,
        "category": category,
        "published_at": local_dt.isoformat(),
        "published_display": local_dt.strftime("%H:%M"),
        "is_editor_pick": True,
        "issue_number_ref": issue_num,
    }


def fetch_editor_picks(
    cfg: dict[str, Any],
    now_utc: datetime,
    local_tz: Any,
    *,
    timeout: int = 15,
) -> tuple[list[dict[str, Any]], list[int], dict[str, str] | None]:
    """Fetch open labeled GitHub Issues as editor picks."""
    ep_cfg = cfg.get("editor_picks") or {}
    if not ep_cfg.get("enabled", True):
        return [], [], None

    repo_slug = parse_repo_slug(str((cfg.get("site") or {}).get("repo_url") or ""))
    if not repo_slug:
        return [], [], None

    label = str(ep_cfg.get("label") or "pick").strip()
    default_category = str(ep_cfg.get("category") or "主理人私藏").strip()
    source_name = str(ep_cfg.get("source_name") or "主理人推荐").strip()

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "daily-rss/1.0",
    }
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = f"https://api.github.com/repos/{repo_slug}/issues"
    try:
        resp = requests.get(
            url,
            params={"labels": label, "state": "open", "per_page": 20},
            headers=headers,
            timeout=timeout,
        )
        resp.raise_for_status()
        issues = resp.json()
    except Exception as exc:
        return [], [], {"name": "主理人特别推荐 (GitHub Issues)", "url": url, "error": str(exc)[:200]}

    if not isinstance(issues, list):
        return [], [], None

    items: list[dict[str, Any]] = []
    consumed_numbers: list[int] = []
    for issue in issues:
        if not isinstance(issue, dict) or "pull_request" in issue:
            continue
        if not is_trusted_issue_author(issue, repo_slug=repo_slug):
            print(f"[安全跳过] 忽略非仓库维护者提交的推荐 Issue #{issue.get('number')}")
            continue
        parsed = parse_issue_pick(
            issue,
            default_category=default_category,
            source_name=source_name,
            now_utc=now_utc,
            local_tz=local_tz,
        )
        if parsed:
            items.append(parsed)
            if parsed.get("issue_number_ref"):
                consumed_numbers.append(int(parsed["issue_number_ref"]))

    return items, consumed_numbers, None


def close_consumed_picks(
    repo_slug: str,
    issue_numbers: list[int],
    issue_no: int,
    date_str: str,
    token: str,
    *,
    site_title: str = "老张的每日书签",
    timeout: int = 15,
) -> list[int]:
    """Comment on and close GitHub Issues that have been included in today's digest."""
    if not repo_slug or not issue_numbers or not token:
        return []

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "daily-rss/1.0",
    }
    closed: list[int] = []
    for num in issue_numbers:
        try:
            comment_url = f"https://api.github.com/repos/{repo_slug}/issues/{num}/comments"
            requests.post(
                comment_url,
                headers=headers,
                json={"body": f"✅ 已收录至 {site_title} #{issue_no:03d}（{date_str}）"},
                timeout=timeout,
            ).raise_for_status()

            issue_url = f"https://api.github.com/repos/{repo_slug}/issues/{num}"
            requests.patch(
                issue_url,
                headers=headers,
                json={"state": "closed"},
                timeout=timeout,
            ).raise_for_status()
            closed.append(num)
        except Exception as exc:
            print(f"[警告] 关闭已收录 Issue #{num} 失败: {exc}")
    return closed
