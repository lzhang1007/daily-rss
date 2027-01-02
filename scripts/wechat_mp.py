"""Publish daily or weekly digests to a certified WeChat Official Account (zero tables, <20k chars)."""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from scripts.config import (
    DATA_DIR,
    DEFAULT_SITE_CONFIG,
    DEFAULT_WECHAT_COMPLIANCE,
    FEEDS_FILE,
    RUN_RESULT_FILE,
    STATIC_DIR,
    WEEKLY_DIR,
    WEEKLY_RESULT_FILE,
    compute_issue_number,
    get_wechat_compliance_keywords,
    is_wechat_compliant_item,
    is_wechat_compliant_text,
    load_config,
    prioritize_category_items,
    resolve_wechat_category,
)
from scripts.cover import generate_brief_card, generate_cover
from scripts.notify import _load_payload
from scripts.text_utils import (
    clean_summary_noise,
    smart_truncate,
    strip_wechat_external_urls,
    to_simplified,
)

DEFAULT_API_BASE = "https://api.weixin.qq.com"
DEFAULT_COVER_PATH = STATIC_DIR / "wechat-cover.png"
VALID_MODES = ("draft", "publish", "sendall")
VALID_KINDS = ("daily", "weekly")
WEEK_FILE_RE = re.compile(r"^(\d{4})-W(\d{2})\.json$")
WECHAT_MAX_HTML_LEN = 19200
MONO_STACK = "ui-monospace,Menlo,Consolas,monospace"
SANS_STACK = "-apple-system,'PingFang SC','Microsoft YaHei',sans-serif"
INDUCEMENT_RE = re.compile(r"点个?[「“\"']?在看|转发给|分享到朋友圈|求转发|求关注|点赞在看")
RAW_URL_CHECK_RE = re.compile(r"https?://", re.IGNORECASE)


def _truncate(text: str, max_len: int) -> str:
    return smart_truncate(text, max_len)


def _sanitize_wechat_text(text: str) -> str:
    """Normalize Traditional->Simplified, strip RSS noise, and remove raw external URLs."""
    return strip_wechat_external_urls(clean_summary_noise(to_simplified(str(text or ""))))


def _resolve_wechat_subtitle(site_cfg: dict[str, Any]) -> str:
    explicit = str(site_cfg.get("wechat_subtitle") or "").strip()
    if explicit:
        return to_simplified(explicit)
    fallback = to_simplified(str(site_cfg.get("subtitle") or "").strip())
    if fallback and "时政" not in fallback:
        return fallback
    return str(DEFAULT_SITE_CONFIG["wechat_subtitle"])


def _effective_compliance_keywords(
    wechat_compliance_cfg: dict[str, Any] | None,
    compliance_exclude_keywords: list[str] | None,
) -> list[str]:
    kws = list(compliance_exclude_keywords or [])
    if wechat_compliance_cfg and wechat_compliance_cfg.get("enabled", True):
        kws.extend(list(wechat_compliance_cfg.get("extra_exclude_keywords") or []))
    return list(dict.fromkeys(kws))


def _resolve_category_quota(
    display_cat: str,
    wechat_compliance_cfg: dict[str, Any] | None,
    default_max: int,
) -> int:
    if not wechat_compliance_cfg or not wechat_compliance_cfg.get("enabled", True):
        return default_max
    quotas = wechat_compliance_cfg.get("category_quotas") or {}
    if not isinstance(quotas, dict) or not quotas:
        return default_max
    if display_cat in quotas:
        return max(1, int(quotas[display_cat]))
    renames = wechat_compliance_cfg.get("category_renames") or {}
    for orig, mapped in renames.items():
        if mapped == display_cat and orig in quotas:
            return max(1, int(quotas[orig]))
    return default_max


def _select_diverse_slice(
    items: list[dict[str, Any]],
    limit: int,
    pinned_prefix: int = 0,
) -> list[dict[str, Any]]:
    """Keep top pinned_prefix priority items, then source-diverse round-robin up to limit."""
    if limit <= 0 or len(items) <= limit:
        return list(items[:limit]) if limit > 0 else []
    pin_n = max(0, min(pinned_prefix, limit, len(items)))
    picked = list(items[:pin_n])
    rest = items[pin_n:]
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    source_order: list[str] = []
    for it in rest:
        src = str(it.get("source") or "unknown")
        if src not in by_source:
            source_order.append(src)
        by_source[src].append(it)
    while len(picked) < limit:
        added = False
        for src in source_order:
            bucket = by_source[src]
            if bucket and len(picked) < limit:
                picked.append(bucket.pop(0))
                added = True
        if not added:
            break
    return picked


def _select_wechat_daily_items(
    raw_items: list[dict[str, Any]],
    *,
    payload_categories: list[str],
    categories_cfg: list[dict[str, Any]] | None,
    wechat_compliance_cfg: dict[str, Any] | None,
    compliance_exclude_keywords: list[str] | None,
    max_per_cat: int,
    max_total: int,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[str], list[dict[str, Any]], int]:
    """Filter compliant items and apply per-category priority + WeChat Plan A quotas."""
    compliant = [
        it for it in raw_items
        if is_wechat_compliant_item(it, wechat_compliance_cfg, compliance_exclude_keywords)
    ]
    editor_picks = [it for it in compliant if it.get("is_editor_pick")]
    regular_items = [it for it in compliant if not it.get("is_editor_pick")]

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in regular_items:
        display_cat = resolve_wechat_category(str(item.get("category") or "未分类"), wechat_compliance_cfg)
        grouped[display_cat].append(item)

    cat_prio_map: dict[str, tuple[list[str], int]] = {}
    if categories_cfg:
        for c in categories_cfg:
            raw_name = str(c.get("name") or "")
            display_name = resolve_wechat_category(raw_name, wechat_compliance_cfg)
            val = (list(c.get("priority_keywords") or []), int(c.get("priority_slots") or 0))
            cat_prio_map[raw_name] = val
            cat_prio_map[display_name] = val
        for c_name, c_items in list(grouped.items()):
            p_kw, p_slots = cat_prio_map.get(c_name, ([], 0))
            if p_kw and p_slots > 0:
                grouped[c_name] = prioritize_category_items(c_items, p_kw, p_slots)

    ordered_cat_names: list[str] = []
    for raw_name in payload_categories:
        name = resolve_wechat_category(str(raw_name or ""), wechat_compliance_cfg)
        if name and name in grouped and name not in ordered_cat_names:
            ordered_cat_names.append(name)
    for name in grouped:
        if name not in ordered_cat_names:
            ordered_cat_names.append(name)

    selected_grouped: dict[str, list[dict[str, Any]]] = {}
    selected_flat: list[dict[str, Any]] = list(editor_picks)
    shown = len(editor_picks)
    for cat_name in ordered_cat_names:
        if shown >= max_total:
            break
        remaining = max_total - shown
        cat_cap = _resolve_category_quota(cat_name, wechat_compliance_cfg, max_per_cat)
        limit = min(cat_cap, remaining)
        _, p_slots = cat_prio_map.get(cat_name, ([], 0))
        sliced = _select_diverse_slice(grouped[cat_name], limit, pinned_prefix=p_slots)
        if sliced:
            selected_grouped[cat_name] = sliced
            selected_flat.extend(sliced)
            shown += len(sliced)

    final_ordered_cats = [c for c in ordered_cat_names if c in selected_grouped]
    hidden_count = max(0, len(compliant) - len(selected_flat))
    return editor_picks, selected_grouped, final_ordered_cats, selected_flat, hidden_count


def _select_compliant_daily_brief(
    payload: dict[str, Any],
    compliant_items: list[dict[str, Any]],
    wechat_compliance_cfg: dict[str, Any] | None = None,
    compliance_exclude_keywords: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Pick payload.wechat_brief if available, else scrub payload.ai_brief strictly against compliance rules."""
    wx_brief = payload.get("wechat_brief")
    used_dedicated = bool(
        isinstance(wx_brief, dict)
        and (wx_brief.get("tldr") or wx_brief.get("major_news") or wx_brief.get("cross_insight"))
    )
    raw_brief = wx_brief if used_dedicated else (payload.get("ai_brief") or {})
    if not isinstance(raw_brief, dict):
        raw_brief = {}

    kws = _effective_compliance_keywords(wechat_compliance_cfg, compliance_exclude_keywords)
    valid_ids = {str(it.get("id") or "") for it in compliant_items if it.get("id")}

    tldr_clean = [
        _sanitize_wechat_text(x)
        for x in (raw_brief.get("tldr") or [])
        if str(x).strip() and is_wechat_compliant_text(str(x), kws)
    ]
    tldr_clean = [x for x in tldr_clean if x]

    raw_cross = _sanitize_wechat_text(str(raw_brief.get("cross_insight") or ""))
    cross_clean = raw_cross if (raw_cross and is_wechat_compliant_text(raw_cross, kws)) else ""

    hl_clean = [
        str(hid).strip()
        for hid in (raw_brief.get("highlight_ids") or [])
        if str(hid).strip() in valid_ids
    ]

    major_clean: list[dict[str, str]] = []
    for entry in raw_brief.get("major_news") or []:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if mid not in valid_ids:
            continue
        blob = " ".join(str(entry.get(k) or "") for k in ("title", "summary", "reason", "impact"))
        if not is_wechat_compliant_text(blob, kws):
            continue
        major_clean.append(entry)

    return (
        {
            "tldr": tldr_clean,
            "cross_insight": cross_clean,
            "highlight_ids": hl_clean,
            "major_news": major_clean,
            "model": str(raw_brief.get("model") or ""),
        },
        used_dedicated,
    )


def _format_api_error(endpoint: str, data: dict[str, Any]) -> str:
    errcode = data.get("errcode")
    errmsg = data.get("errmsg") or ""
    hint = ""
    if errcode == 40164:
        hint = "（提示：当前出口 IP 不在公众号后台 IP 白名单中，请检查代理配置或将出口 IP 加入白名单）"
    elif errcode == 48001:
        hint = "（提示：该公众号无此接口权限，请确认账号为已认证的企业/个体户主体）"
    elif errcode == 45002:
        hint = "（提示：正文超过微信公众号 20000 字符上限）"
    return f"微信接口 {endpoint} 返回错误: errcode={errcode} errmsg={errmsg}{hint}"


def _build_proxies(proxy_url: str) -> dict[str, str] | None:
    cleaned = proxy_url.strip()
    if not cleaned:
        return None
    return {"http": cleaned, "https": cleaned}


def _is_truthy(raw: str | None, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _auth_headers(api_key: str = "", extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    cleaned = api_key.strip()
    if cleaned:
        headers["X-Proxy-Token"] = cleaned
    return headers


def _post_wechat_json(
    url: str,
    body: dict[str, Any],
    *,
    params: dict[str, Any] | None = None,
    proxies: dict[str, str] | None = None,
    api_key: str = "",
    timeout: int = 20,
    endpoint_label: str = "",
) -> dict[str, Any]:
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = _auth_headers(api_key, {"Content-Type": "application/json; charset=utf-8"})
    resp = requests.post(
        url,
        data=encoded,
        params=params,
        headers=headers,
        proxies=proxies,
        timeout=timeout,
    )
    if getattr(resp, "status_code", 200) == 403:
        raise RuntimeError(
            f"反代接口 {endpoint_label or url} 返回 HTTP 403 Forbidden（请检查 GitHub Secret WECHAT_MP_API_KEY 是否与服务器 Nginx X-Proxy-Token 一致）"
        )
    resp.raise_for_status()
    data = resp.json()
    errcode = data.get("errcode", 0)
    if errcode not in (0, None):
        raise RuntimeError(_format_api_error(endpoint_label or url, data))
    return data


def get_stable_access_token(
    appid: str,
    appsecret: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    proxies: dict[str, str] | None = None,
    api_key: str = "",
    timeout: int = 20,
) -> str:
    url = f"{api_base.rstrip('/')}/cgi-bin/stable_token"
    body = {
        "grant_type": "client_credential",
        "appid": appid,
        "secret": appsecret,
        "force_refresh": False,
    }
    data = _post_wechat_json(
        url,
        body,
        proxies=proxies,
        api_key=api_key,
        timeout=timeout,
        endpoint_label="/cgi-bin/stable_token",
    )
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("微信接口 /cgi-bin/stable_token 未返回 access_token")
    return token


def upload_permanent_image(
    access_token: str,
    image_path: Path = DEFAULT_COVER_PATH,
    *,
    api_base: str = DEFAULT_API_BASE,
    proxies: dict[str, str] | None = None,
    api_key: str = "",
    timeout: int = 30,
) -> str:
    if not image_path.exists():
        raise FileNotFoundError(f"封面图不存在: {image_path}")
    url = f"{api_base.rstrip('/')}/cgi-bin/material/add_material"
    content_type = "image/jpeg" if image_path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
    with image_path.open("rb") as fh:
        files = {"media": (image_path.name, fh, content_type)}
        resp = requests.post(
            url,
            params={"access_token": access_token, "type": "image"},
            files=files,
            headers=_auth_headers(api_key),
            proxies=proxies,
            timeout=timeout,
        )
    if getattr(resp, "status_code", 200) == 403:
        raise RuntimeError("反代接口 /cgi-bin/material/add_material 返回 HTTP 403 Forbidden（请检查 WECHAT_MP_API_KEY）")
    resp.raise_for_status()
    data = resp.json()
    errcode = data.get("errcode", 0)
    if errcode not in (0, None):
        raise RuntimeError(_format_api_error("/cgi-bin/material/add_material", data))
    media_id = str(data.get("media_id") or "").strip()
    if not media_id:
        raise RuntimeError("微信接口 /cgi-bin/material/add_material 未返回 media_id")
    return media_id


def upload_article_image(
    access_token: str,
    image_path: Path,
    *,
    api_base: str = DEFAULT_API_BASE,
    proxies: dict[str, str] | None = None,
    api_key: str = "",
    timeout: int = 30,
) -> str:
    """Upload inline article image via /cgi-bin/media/uploadimg and return WeChat HTTPS URL."""
    if not image_path.exists():
        raise FileNotFoundError(f"正文配图不存在: {image_path}")
    url = f"{api_base.rstrip('/')}/cgi-bin/media/uploadimg"
    content_type = "image/jpeg" if image_path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
    with image_path.open("rb") as fh:
        files = {"media": (image_path.name, fh, content_type)}
        resp = requests.post(
            url,
            params={"access_token": access_token},
            files=files,
            headers=_auth_headers(api_key),
            proxies=proxies,
            timeout=timeout,
        )
    if getattr(resp, "status_code", 200) == 403:
        raise RuntimeError("反代接口 /cgi-bin/media/uploadimg 返回 HTTP 403 Forbidden（请检查 WECHAT_MP_API_KEY）")
    resp.raise_for_status()
    data = resp.json()
    errcode = data.get("errcode", 0)
    if errcode not in (0, None):
        raise RuntimeError(_format_api_error("/cgi-bin/media/uploadimg", data))
    img_url = str(data.get("url") or "").strip()
    if not img_url:
        raise RuntimeError("微信接口 /cgi-bin/media/uploadimg 未返回 url")
    if img_url.startswith("http://"):
        img_url = "https://" + img_url[7:]
    return img_url


def create_draft(
    access_token: str,
    article: dict[str, Any],
    *,
    api_base: str = DEFAULT_API_BASE,
    proxies: dict[str, str] | None = None,
    api_key: str = "",
    timeout: int = 25,
) -> str:
    url = f"{api_base.rstrip('/')}/cgi-bin/draft/add"
    data = _post_wechat_json(
        url,
        {"articles": [article]},
        params={"access_token": access_token},
        proxies=proxies,
        api_key=api_key,
        timeout=timeout,
        endpoint_label="/cgi-bin/draft/add",
    )
    media_id = str(data.get("media_id") or "").strip()
    if not media_id:
        raise RuntimeError("微信接口 /cgi-bin/draft/add 未返回 media_id")
    return media_id


def submit_freepublish(
    access_token: str,
    media_id: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    proxies: dict[str, str] | None = None,
    api_key: str = "",
    timeout: int = 20,
) -> str:
    url = f"{api_base.rstrip('/')}/cgi-bin/freepublish/submit"
    data = _post_wechat_json(
        url,
        {"media_id": media_id},
        params={"access_token": access_token},
        proxies=proxies,
        api_key=api_key,
        timeout=timeout,
        endpoint_label="/cgi-bin/freepublish/submit",
    )
    return str(data.get("publish_id") or "")


def sendall_mass(
    access_token: str,
    media_id: str,
    *,
    tag_id: int | None = None,
    api_base: str = DEFAULT_API_BASE,
    proxies: dict[str, str] | None = None,
    api_key: str = "",
    timeout: int = 25,
) -> str:
    url = f"{api_base.rstrip('/')}/cgi-bin/message/mass/sendall"
    filter_obj: dict[str, Any] = {"is_to_all": tag_id is None}
    if tag_id is not None:
        filter_obj["tag_id"] = tag_id
    body = {
        "filter": filter_obj,
        "mpnews": {"media_id": media_id},
        "msgtype": "mpnews",
        "send_ignore_reprint": 0,
    }
    data = _post_wechat_json(
        url,
        body,
        params={"access_token": access_token},
        proxies=proxies,
        api_key=api_key,
        timeout=timeout,
        endpoint_label="/cgi-bin/message/mass/sendall",
    )
    return str(data.get("msg_id") or "")


def _render_masthead(
    *,
    site_title: str,
    subtitle: str,
    badge_text: str,
    meta_line: str,
    accent_hex: str = "#0284c7",
) -> str:
    """Clean editorial masthead using pure <section>/<p> (zero <table> tags)."""
    return (
        f'<section style="background:#0f172a;border-radius:12px;padding:22px 18px 20px;'
        f'margin:0 0 24px;border-left:4px solid {accent_hex};">'
        f'<p style="margin:0 0 6px;font-family:{MONO_STACK};font-size:13.5px;color:#7dd3fc;">'
        f'{html.escape(badge_text)}</p>'
        f'<p style="margin:0;font-size:24px;font-weight:800;color:#f8fafc;line-height:1.35;">'
        f'{html.escape(to_simplified(site_title))}</p>'
        f'<p style="margin:6px 0 12px;font-size:15px;color:#94a3b8;">'
        f'{html.escape(to_simplified(subtitle))}</p>'
        f'<p style="margin:0;font-size:14.5px;color:#e2e8f0;line-height:1.65;">'
        f'{html.escape(to_simplified(meta_line))}</p>'
        '</section>'
    )


def _resolve_major_news(
    items: list[dict[str, Any]],
    ai_brief: dict[str, Any],
    ordered_cats: list[str],
    wechat_compliance_cfg: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    item_map = {str(it.get("id") or ""): it for it in items}
    resolved: list[dict[str, str]] = []
    used: set[str] = set()

    def _cat_of(it: dict[str, Any]) -> str:
        return resolve_wechat_category(str(it.get("category") or ""), wechat_compliance_cfg)

    for entry in ai_brief.get("major_news") or []:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        src_it = item_map.get(mid)
        if not src_it or mid in used:
            continue
        used.add(mid)
        title = _sanitize_wechat_text(str(entry.get("title") or src_it.get("title_zh") or src_it.get("title") or ""))
        summary = _sanitize_wechat_text(str(entry.get("summary") or src_it.get("summary_zh") or src_it.get("summary") or ""))
        reason = _sanitize_wechat_text(str(entry.get("reason") or ""))
        impact = _sanitize_wechat_text(str(entry.get("impact") or ""))
        resolved.append(
            {
                "category": _cat_of(src_it),
                "source": str(src_it.get("source") or ""),
                "title": _truncate(title, 85),
                "summary": _truncate(summary, 115),
                "reason": _truncate(reason, 50),
                "impact": _truncate(impact, 68),
            }
        )
        if len(resolved) >= 3:
            return resolved

    for cat_name in ordered_cats:
        if len(resolved) >= 3:
            break
        cand = next((it for it in items if _cat_of(it) == cat_name and str(it.get("id") or "") not in used), None)
        if cand:
            cid = str(cand.get("id") or "")
            used.add(cid)
            resolved.append(
                {
                    "category": _cat_of(cand),
                    "source": str(cand.get("source") or ""),
                    "title": _truncate(_sanitize_wechat_text(str(cand.get("title_zh") or cand.get("title") or "")), 85),
                    "summary": _truncate(
                        _sanitize_wechat_text(str(cand.get("summary_zh") or cand.get("summary") or "")),
                        115,
                    ),
                    "reason": "",
                }
            )
    for it in items:
        if len(resolved) >= 3:
            break
        cid = str(it.get("id") or "")
        if cid and cid not in used:
            used.add(cid)
            resolved.append(
                {
                    "category": _cat_of(it),
                    "source": str(it.get("source") or ""),
                    "title": _truncate(_sanitize_wechat_text(str(it.get("title_zh") or it.get("title") or "")), 85),
                    "summary": _truncate(
                        _sanitize_wechat_text(str(it.get("summary_zh") or it.get("summary") or "")),
                        115,
                    ),
                    "reason": "",
                }
            )
    return resolved


def _render_major_news_block(major_news: list[dict[str, str]]) -> str:
    if not major_news:
        return ""
    cards = []
    for i, mn in enumerate(major_news, start=1):
        meta = " · ".join(x for x in (mn.get("category", ""), mn.get("source", "")) if x)
        card = (
            '<section style="margin:14px 0 0;padding:15px 14px;background:#fff;border-radius:8px;">'
            f'<p style="margin:0 0 6px;font-size:14px;color:#b45309;font-weight:700;">'
            f'TOP {i}' + (f' · {html.escape(meta)}' if meta else '') + '</p>'
            f'<p style="margin:0;font-size:18px;font-weight:700;color:#0f172a;line-height:1.5;">'
            f'{html.escape(mn["title"])}</p>'
        )
        if mn.get("summary"):
            card += (
                f'<p style="margin:7px 0 0;font-size:16.5px;color:#475569;line-height:1.75;">'
                f'{html.escape(mn["summary"])}</p>'
            )
        if mn.get("reason"):
            card += (
                f'<p style="margin:7px 0 0;font-size:15px;color:#92400e;font-weight:600;line-height:1.65;">'
                f'看点：{html.escape(mn["reason"])}</p>'
            )
        if mn.get("impact"):
            card += (
                f'<p style="margin:6px 0 0;font-size:15px;color:#0e7490;line-height:1.65;">'
                f'影响解读：{html.escape(mn["impact"])}</p>'
            )
        card += "</section>"
        cards.append(card)
    return (
        '<section style="background:#fffbeb;border-left:4px solid #f59e0b;border-radius:10px;'
        'padding:18px 15px;margin:0 0 24px;">'
        '<p style="margin:0 0 8px;font-size:17px;font-weight:800;color:#b45309;">今日三大焦点</p>'
        + "".join(cards)
        + "</section>"
    )


def _render_section_header(title_text: str, count_num: int, accent: str = "#0284c7") -> str:
    return (
        f'<p style="margin:30px 0 14px;padding:6px 0 6px 12px;border-left:4px solid {accent};'
        'font-size:19px;font-weight:800;color:#0f172a;line-height:1.4;">'
        f'{html.escape(to_simplified(title_text))} '
        f'<span style="font-size:14.5px;font-weight:500;color:#64748b;margin-left:8px;">'
        f'{count_num} 篇</span></p>'
    )


def _render_article_item(
    idx: int,
    it: dict[str, Any],
    *,
    is_highlight: bool = False,
    pick_reason: str = "",
    show_en: bool = True,
    summary_limit: int = 120,
    compact: bool = False,
    excluded_sources: set[str] | None = None,
) -> str:
    """Airy magazine item separated by a subtle hairline (zero nested boxes, zero tables)."""
    raw_title = _sanitize_wechat_text(str(it.get("title") or "无标题").strip())
    title_zh = _sanitize_wechat_text(str(it.get("title_zh") or "").strip())
    display_title = title_zh if title_zh else raw_title
    show_en_line = bool(show_en and title_zh and title_zh != raw_title)

    raw_summary = _sanitize_wechat_text(str(it.get("summary") or "").strip())
    summary_zh = _sanitize_wechat_text(str(it.get("summary_zh") or "").strip())
    display_summary = summary_zh if summary_zh else raw_summary
    if summary_limit == 0:
        display_summary = ""
    elif summary_limit > 0:
        display_summary = smart_truncate(display_summary, summary_limit)

    source = str(it.get("source") or "").strip()
    pub_time = str(it.get("published_display") or it.get("source_date") or "").strip()
    editor_note = _sanitize_wechat_text(str(it.get("editor_note") or "").strip())
    clean_pick_reason = _sanitize_wechat_text(pick_reason)
    is_editor_pick = bool(it.get("is_editor_pick"))
    exc_src_lower = excluded_sources or set()
    raw_related = list(it.get("related_sources") or [])
    related_sources = [
        r for r in raw_related
        if isinstance(r, dict)
        and str(r.get("source") or "").strip().lower() not in exc_src_lower
    ]
    is_hot_topic = bool(related_sources)

    tag_bits: list[str] = []
    if is_editor_pick:
        tag_bits.append("📌 推荐")
    elif is_highlight:
        tag_bits.append("★ 必读")
    if is_hot_topic:
        tag_bits.append(f"🔥 {len(related_sources) + 1}源热议")
    if source:
        tag_bits.append(source)
    if pub_time:
        tag_bits.append(pub_time)
    meta_str = " · ".join(tag_bits)

    if compact:
        title_style = (
            "margin:22px 0 8px;font-size:17.5px;line-height:1.5;color:#111"
            if display_summary
            else "margin:22px 0 8px;font-size:17.5px;line-height:1.5;color:#111;padding:0 0 16px;border-bottom:1px solid #eee"
        )
        out = (
            f'<p style="{title_style}">'
            f'<b>{idx:02d}. {html.escape(display_title)}</b>'
            + (
                f' <span style="font-size:14px;color:#666;white-space:nowrap;">· {html.escape(source)}</span>'
                if source
                else ""
            )
            + "</p>"
        )
        if display_summary:
            out += (
                '<p style="margin:0;padding:0 0 18px;border-bottom:1px solid #eee">'
                f'{html.escape(display_summary)}</p>'
            )
        return out

    title_color = "#0e7490" if is_editor_pick else "#0f172a"
    parts = [
        '<section style="padding:18px 0;border-bottom:1px solid #e5e7eb;">',
        f'<p style="margin:0;font-size:18px;font-weight:700;color:{title_color};line-height:1.5;">'
        f'<span style="color:#0284c7;margin-right:4px;">{idx:02d}.</span>{html.escape(display_title)}</p>',
    ]
    if show_en_line:
        parts.append(
            f'<p style="margin:5px 0 0;font-size:13.5px;color:#94a3b8;line-height:1.5;">'
            f'{html.escape(raw_title)}</p>'
        )
    if meta_str:
        parts.append(
            f'<p style="margin:6px 0 0;font-size:14px;color:#64748b;">{html.escape(meta_str)}</p>'
        )
    if editor_note:
        parts.append(
            f'<p style="margin:8px 0 0;font-size:16px;color:#155e75;line-height:1.75;">'
            f'老张点评：{html.escape(editor_note)}</p>'
        )
    if clean_pick_reason:
        parts.append(
            f'<p style="margin:8px 0 0;font-size:15.5px;color:#92400e;line-height:1.72;">'
            f'推荐理由：{html.escape(clean_pick_reason)}</p>'
        )
    if display_summary and display_summary != editor_note:
        parts.append(
            f'<p style="margin:8px 0 0;font-size:16px;color:#334155;line-height:1.82;">'
            f'{html.escape(display_summary)}</p>'
        )
    if related_sources:
        rel_names = " · ".join(
            html.escape(str(r.get("source") or ""))
            for r in related_sources
            if isinstance(r, dict) and r.get("source")
        )
        if rel_names:
            parts.append(
                f'<p style="margin:6px 0 0;font-size:14px;color:#be123c;">同题：{rel_names}</p>'
            )
    parts.append("</section>")
    return "".join(parts)


def _render_footer_cta(
    *,
    cta_text: str,
    page_url: str,
    hidden_count: int = 0,
    compliance_notice: str = "",
) -> str:
    extra = f"另有 {hidden_count} 篇可在完整版查看。" if hidden_count > 0 else ""
    url_line = (
        '<p style="margin:10px 0 0;font-size:14.5px;color:#7dd3fc;">'
        '如需中英对照或检索近 30 天归档，可点击左下角「阅读原文」查看。</p>'
        if page_url
        else ""
    )
    extra_line = (
        f'<p style="margin:8px 0 0;font-size:14px;color:#94a3b8;">{html.escape(extra)}</p>'
        if extra
        else ""
    )
    notice_clean = _sanitize_wechat_text(compliance_notice)
    notice_line = (
        '<p style="margin:14px 0 0;padding-top:12px;border-top:1px solid #334155;'
        f'font-size:13px;color:#94a3b8;line-height:1.7;">{html.escape(notice_clean)}</p>'
        if notice_clean
        else ""
    )
    return (
        '<section style="margin:28px 0 0;padding:20px 16px;background:#0f172a;border-radius:10px;">'
        f'<p style="margin:0;font-size:15.5px;color:#f1f5f9;line-height:1.78;">'
        f'{html.escape(_sanitize_wechat_text(cta_text))}</p>'
        + url_line
        + extra_line
        + notice_line
        + "</section>"
    )


def _build_daily_html(
    *,
    site_title: str,
    subtitle: str,
    digest_date: str,
    issue_number: int,
    count: int,
    est_minutes: int,
    tldr_list: list[str],
    major_news: list[dict[str, str]],
    editor_picks: list[dict[str, Any]],
    ordered_cat_names: list[str],
    grouped: dict[str, list[dict[str, Any]]],
    highlight_ids: set[str],
    max_per_cat: int,
    max_total: int,
    cta_text: str,
    compliance_notice: str,
    page_url: str,
    failed_feeds_count: int,
    show_en: bool,
    summary_limit: int,
    compact: bool,
    show_tldr: bool = True,
    cross_insight: str = "",
    brief_image_url: str = "",
    excluded_sources: set[str] | None = None,
    hidden_count_override: int | None = None,
) -> str:
    meta_line = f"共 {count} 篇 · 约 {est_minutes} 分钟阅读 · AI 辅助整理"
    parts = [
        f'<section style="font-family:{SANS_STACK};font-size:16px;line-height:1.85;color:#334155;letter-spacing:0.3px;">',
        _render_masthead(
            site_title=site_title,
            subtitle=subtitle,
            badge_text=f"#{issue_number:03d} · {digest_date}",
            meta_line=meta_line,
        ),
    ]
    if brief_image_url:
        # Inline '今日速览卡' already displays 今日核心信号 + 跨界脉络 + 三大重磅焦点; avoid repeating text blocks
        parts.append(
            f'<p style="margin:0 0 20px;text-align:center;">'
            f'<img src="{html.escape(brief_image_url)}" style="width:100%;border-radius:10px;display:block;" alt="今日速览卡"></p>'
        )
    else:
        parts.append(_render_major_news_block(major_news))

        if (tldr_list or cross_insight) and show_tldr:
            tldr_html = "".join(
                f'<p style="margin:8px 0 0;font-size:16.5px;color:#064e3b;line-height:1.75;">'
                f'{i}. {html.escape(to_simplified(line))}</p>'
                for i, line in enumerate(tldr_list[:3], start=1)
            )
            cross_html = (
                f'<p style="margin:12px 0 0;padding-top:10px;border-top:1px dashed #6ee7b7;'
                f'font-size:15.5px;color:#065f46;line-height:1.72;">'
                f'<b>跨界脉络：</b>{html.escape(to_simplified(cross_insight))}</p>'
                if cross_insight
                else ""
            )
            parts.append(
                '<section style="background:#ecfdf5;border-left:4px solid #10b981;'
                'border-radius:10px;padding:16px 16px;margin:0 0 24px;">'
                '<p style="margin:0 0 8px;font-size:17px;font-weight:700;color:#047857;">今日核心信号</p>'
                + tldr_html
                + cross_html
                + "</section>"
            )

    shown = 0
    if editor_picks:
        parts.append(_render_section_header("📌 主理人特别推荐", len(editor_picks), accent="#06b6d4"))
        for idx, it in enumerate(editor_picks, start=1):
            parts.append(
                _render_article_item(
                    idx,
                    it,
                    show_en=show_en,
                    summary_limit=summary_limit,
                    compact=compact,
                    excluded_sources=excluded_sources,
                )
            )
            shown += 1

    cat_idx = 0
    for cat_name in ordered_cat_names:
        cat_items = grouped[cat_name]
        if shown >= max_total:
            break
        remaining = max_total - shown
        slice_items = cat_items[: min(max_per_cat, remaining)]
        if not slice_items:
            continue
        cat_idx += 1
        parts.append(_render_section_header(f"{cat_idx:02d} · {cat_name}", len(slice_items)))
        for idx, it in enumerate(slice_items, start=1):
            parts.append(
                _render_article_item(
                    idx,
                    it,
                    is_highlight=(str(it.get("id") or "") in highlight_ids),
                    show_en=show_en,
                    summary_limit=summary_limit,
                    compact=compact,
                    excluded_sources=excluded_sources,
                )
            )
            shown += 1

    if count == 0:
        parts.append('<p style="margin:18px 0;color:#64748b;text-align:center;">今日暂无新文章更新。</p>')

    total_items_available = len(editor_picks) + sum(len(v) for v in grouped.values())
    hidden_count = (
        hidden_count_override
        if hidden_count_override is not None
        else max(0, total_items_available - shown)
    )
    parts.append(
        _render_footer_cta(
            cta_text=cta_text,
            page_url=page_url,
            hidden_count=hidden_count,
            compliance_notice=compliance_notice,
        )
    )
    parts.append("</section>")
    return "".join(parts)


def compose_wechat_article(
    payload: dict[str, Any],
    site_cfg: dict[str, Any],
    *,
    site_url: str = "",
    author: str = "",
    thumb_media_id: str = "",
    brief_image_url: str = "",
    categories_cfg: list[dict[str, Any]] | None = None,
    compliance_exclude_keywords: list[str] | None = None,
    wechat_compliance_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose a clean table-free WeChat-compliant daily mpnews article guaranteed under 20,000 chars."""
    digest_date = str(payload.get("date") or "")
    raw_items = list(payload.get("new_items") or [])
    failed_feeds = list(payload.get("failed_feeds") or [])
    site_title = to_simplified(str(site_cfg.get("title") or "老张的每日书签"))
    subtitle = _resolve_wechat_subtitle(site_cfg)
    cta_text = _sanitize_wechat_text(
        str(site_cfg.get("wechat_footer_cta") or DEFAULT_SITE_CONFIG["wechat_footer_cta"])
    )
    compliance_notice = _sanitize_wechat_text(
        str(site_cfg.get("wechat_compliance_notice") or DEFAULT_SITE_CONFIG["wechat_compliance_notice"])
    )
    max_per_cat = int(site_cfg.get("wechat_max_per_category", 12))
    max_total = int(site_cfg.get("wechat_max_total", 30))

    editor_picks, grouped, ordered_cat_names, items, hidden_count = _select_wechat_daily_items(
        raw_items,
        payload_categories=list(payload.get("categories") or []),
        categories_cfg=categories_cfg,
        wechat_compliance_cfg=wechat_compliance_cfg,
        compliance_exclude_keywords=compliance_exclude_keywords,
        max_per_cat=max_per_cat,
        max_total=max_total,
    )
    if wechat_compliance_cfg or compliance_exclude_keywords or len(items) != len(raw_items):
        count = len(items)
    else:
        count = int(payload.get("new_count", len(items)))

    issue_number = int(payload.get("issue_number") or compute_issue_number(digest_date, site_cfg))
    ai_brief, _ = _select_compliant_daily_brief(
        payload,
        items,
        wechat_compliance_cfg=wechat_compliance_cfg,
        compliance_exclude_keywords=compliance_exclude_keywords,
    )
    tldr_list = list(ai_brief.get("tldr") or [])
    cross_insight = str(ai_brief.get("cross_insight") or "").strip()
    highlight_ids = {str(x) for x in (ai_brief.get("highlight_ids") or [])}

    resolved_author = _truncate(to_simplified(author or str(site_cfg.get("wechat_author") or "老张")), 8)
    short_date = digest_date[5:].replace("-", ".") if len(digest_date) >= 10 else digest_date
    title = _truncate(f"{site_title} #{issue_number:03d}｜{short_date}（{count}篇）", 30)

    base_url = site_url.strip().rstrip("/")
    page_url = f"{base_url}/archive/{digest_date}.html" if base_url and digest_date else base_url
    content_source_url = page_url[:1000]

    major_news = _resolve_major_news(items, ai_brief, ordered_cat_names, wechat_compliance_cfg)

    if tldr_list:
        digest = _truncate(f"#{issue_number:03d} 速览：{tldr_list[0]}", 120)
    elif major_news:
        digest = _truncate(f"#{issue_number:03d} 焦点：{major_news[0]['title']}", 120)
    else:
        digest = _truncate(f"#{issue_number:03d} {digest_date} 共 {count} 篇国际、财经、科技与文娱精选。", 120)

    est_minutes = max(1, math.ceil(max(1, count) / 5))

    # Default to pure Simplified Chinese with rich summaries; fit cleanly under 20,000 chars
    render_attempts = (
        {"show_en": False, "summary_limit": 135, "compact": False, "show_tldr": True},
        {"show_en": False, "summary_limit": 125, "compact": True, "show_tldr": True},
        {"show_en": False, "summary_limit": 100, "compact": True, "show_tldr": True},
        {"show_en": False, "summary_limit": 80, "compact": True, "show_tldr": False},
        {"show_en": False, "summary_limit": 55, "compact": True, "show_tldr": False},
        {"show_en": False, "summary_limit": 0, "compact": True, "show_tldr": False},
    )
    excluded_sources = (
        {
            str(s or "").strip().lower()
            for s in ((wechat_compliance_cfg or {}).get("exclude_sources") or [])
            if str(s or "").strip()
        }
        if (wechat_compliance_cfg or {}).get("enabled", True)
        else set()
    )

    content_html = ""
    for opts in render_attempts:
        content_html = _build_daily_html(
            site_title=site_title,
            subtitle=subtitle,
            digest_date=digest_date,
            issue_number=issue_number,
            count=count,
            est_minutes=est_minutes,
            tldr_list=tldr_list,
            major_news=major_news,
            editor_picks=editor_picks,
            ordered_cat_names=ordered_cat_names,
            grouped=grouped,
            highlight_ids=highlight_ids,
            max_per_cat=max_per_cat,
            max_total=max_total,
            cta_text=cta_text,
            compliance_notice=compliance_notice,
            page_url=content_source_url,
            failed_feeds_count=len(failed_feeds),
            cross_insight=cross_insight,
            brief_image_url=brief_image_url,
            excluded_sources=excluded_sources,
            hidden_count_override=hidden_count,
            **opts,
        )
        if len(content_html) <= WECHAT_MAX_HTML_LEN:
            break

    return {
        "title": title,
        "author": resolved_author,
        "digest": digest,
        "content": content_html,
        "content_source_url": content_source_url,
        "thumb_media_id": thumb_media_id,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
    }


def _build_weekly_html(
    *,
    site_title: str,
    theme_title: str,
    week_label: str,
    date_range: str,
    items: list[dict[str, Any]],
    days_covered: Any,
    intro: str,
    trends: list[str],
    timelines: list[dict[str, Any]],
    ordered_cats: list[str],
    grouped: dict[str, list[dict[str, Any]]],
    highlight_ids: set[str],
    pick_reasons: dict[str, str],
    cta_text: str,
    compliance_notice: str,
    page_url: str,
    summary_limit: int,
    compact: bool,
    show_timelines: bool,
    excluded_sources: set[str] | None = None,
) -> str:
    parts = [
        f'<section style="font-family:{SANS_STACK};font-size:16px;line-height:1.85;color:#334155;letter-spacing:0.3px;">',
        _render_masthead(
            site_title=f"{site_title} · 周刊",
            subtitle=theme_title,
            badge_text=f"周刊 {week_label} · {date_range}",
            meta_line=f"精选 {len(items)} 篇 · 覆盖 {days_covered} 天 · AI 辅助整理",
            accent_hex="#7c3aed",
        ),
    ]
    if intro or trends:
        trend_html = "".join(
            f'<p style="margin:8px 0 0;font-size:16.5px;color:#312e81;line-height:1.75;">'
            f'{i}. {html.escape(t)}</p>'
            for i, t in enumerate(trends[:4], start=1)
        )
        intro_html = (
            f'<p style="margin:6px 0 10px;font-size:16.5px;color:#1e1b4b;line-height:1.75;">'
            f'{html.escape(intro)}</p>'
            if intro
            else ""
        )
        parts.append(
            '<section style="background:#f5f3ff;border-left:4px solid #7c3aed;'
            'border-radius:10px;padding:16px 16px;margin:0 0 24px;">'
            '<p style="margin:0 0 8px;font-size:17px;font-weight:700;color:#6d28d9;">本周观察</p>'
            + intro_html
            + trend_html
            + "</section>"
        )

    if timelines and show_timelines:
        tl_blocks = []
        for tl in timelines[:4]:
            if not isinstance(tl, dict):
                continue
            topic = html.escape(to_simplified(str(tl.get("topic") or "")))
            tl_sum = html.escape(to_simplified(str(tl.get("summary") or "")))
            ev_html = "".join(
                f'<p style="margin:6px 0 0;font-size:15.5px;color:#334155;line-height:1.68;">'
                f'<span style="color:#6d28d9;font-weight:700;">{html.escape(str(ev.get("date") or "")[5:])}</span>'
                f' · {html.escape(to_simplified(str(ev.get("note") or ev.get("title") or "")))}</p>'
                for ev in (tl.get("events") or [])[:5]
                if isinstance(ev, dict)
            )
            tl_blocks.append(
                '<section style="margin:12px 0 0;padding:12px 14px;background:#fff;border-radius:8px;">'
                f'<p style="margin:0;font-size:17px;font-weight:700;color:#1e1b4b;">{topic}</p>'
                + (f'<p style="margin:4px 0 6px;font-size:15px;color:#64748b;">{tl_sum}</p>' if tl_sum else "")
                + ev_html
                + "</section>"
            )
        if tl_blocks:
            parts.append(
                '<section style="background:#f5f3ff;border-left:4px solid #8b5cf6;'
                'border-radius:10px;padding:16px 16px;margin:0 0 24px;">'
                '<p style="margin:0 0 6px;font-size:17px;font-weight:700;color:#6d28d9;">本周连续热点时间线</p>'
                + "".join(tl_blocks)
                + "</section>"
            )

    for cat_idx, cat_name in enumerate(ordered_cats, start=1):
        cat_items = grouped[cat_name]
        parts.append(_render_section_header(f"{cat_idx:02d} · {cat_name}", len(cat_items), accent="#7c3aed"))
        for idx, it in enumerate(cat_items, start=1):
            iid = str(it.get("id") or "")
            parts.append(
                _render_article_item(
                    idx,
                    it,
                    is_highlight=(iid in highlight_ids),
                    pick_reason=pick_reasons.get(iid, ""),
                    show_en=False,
                    summary_limit=summary_limit,
                    compact=compact,
                    excluded_sources=excluded_sources,
                )
            )

    parts.append(
        _render_footer_cta(
            cta_text=cta_text,
            page_url=page_url,
            compliance_notice=compliance_notice,
        )
    )
    parts.append("</section>")
    return "".join(parts)


def compose_weekly_wechat_article(
    payload: dict[str, Any],
    site_cfg: dict[str, Any],
    *,
    site_url: str = "",
    author: str = "",
    thumb_media_id: str = "",
    compliance_exclude_keywords: list[str] | None = None,
    wechat_compliance_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose a clean table-free WeChat-compliant weekly mpnews article under 20,000 chars."""
    week_label = str(payload.get("week") or "")
    date_range = str(payload.get("date_range") or "")
    raw_items = list(payload.get("items") or [])
    items = [
        it for it in raw_items
        if is_wechat_compliant_item(it, wechat_compliance_cfg, compliance_exclude_keywords)
    ]
    kws = _effective_compliance_keywords(wechat_compliance_cfg, compliance_exclude_keywords)
    valid_ids = {str(it.get("id") or "") for it in items if it.get("id")}

    wx_brief = payload.get("wechat_weekly_brief")
    brief = wx_brief if isinstance(wx_brief, dict) and wx_brief else (payload.get("weekly_brief") or {})
    raw_theme = _sanitize_wechat_text(str(brief.get("theme_title") or "").strip())
    theme_title = (
        raw_theme
        if (raw_theme and is_wechat_compliant_text(raw_theme, kws))
        else f"{week_label} 财经与科技精选"
    )
    raw_intro = _sanitize_wechat_text(str(brief.get("intro") or "").strip())
    intro = raw_intro if (raw_intro and is_wechat_compliant_text(raw_intro, kws)) else ""
    trends = [
        _sanitize_wechat_text(str(t).strip())
        for t in (brief.get("trends") or [])
        if str(t).strip() and is_wechat_compliant_text(str(t), kws)
    ]
    trends = [t for t in trends if t]
    top_picks = list(brief.get("top_picks") or [])
    pick_reasons = {
        str(p.get("id") or ""): _sanitize_wechat_text(str(p.get("reason") or ""))
        for p in top_picks
        if isinstance(p, dict)
        and str(p.get("id") or "") in valid_ids
        and is_wechat_compliant_text(str(p.get("reason") or ""), kws)
    }
    highlight_ids = (
        {str(x) for x in (payload.get("highlight_ids") or []) if str(x) in valid_ids}
        | set(pick_reasons.keys())
    )

    site_title = to_simplified(str(site_cfg.get("title") or "老张的每日书签"))
    cta_text = _sanitize_wechat_text(
        str(
            site_cfg.get("wechat_footer_cta")
            or "「老张的每日书签 · 周刊」每周日早 9:00 更新，为你回顾本周财经与科技核心脉络。"
        )
    )
    compliance_notice = _sanitize_wechat_text(
        str(site_cfg.get("wechat_compliance_notice") or DEFAULT_SITE_CONFIG["wechat_compliance_notice"])
    )
    resolved_author = _truncate(to_simplified(author or str(site_cfg.get("wechat_author") or "老张")), 8)
    short_week = week_label.split("-")[-1] if "-" in week_label else week_label
    title = _truncate(f"{site_title}周刊 {short_week}｜{theme_title}", 30)
    digest = _truncate(intro or f"{date_range} 本周精选 {len(items)} 篇财经与科技资讯。", 120)

    base_url = site_url.strip().rstrip("/")
    page_url = f"{base_url}/weekly/{week_label}.html" if base_url and week_label else base_url
    content_source_url = page_url[:1000]

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        display_cat = resolve_wechat_category(str(item.get("category") or "未分类"), wechat_compliance_cfg)
        grouped[display_cat].append(item)

    ordered_cats: list[str] = []
    for raw_c in payload.get("categories") or []:
        c = resolve_wechat_category(str(raw_c or ""), wechat_compliance_cfg)
        if c in grouped and c not in ordered_cats:
            ordered_cats.append(c)
    for c in grouped:
        if c not in ordered_cats:
            ordered_cats.append(c)

    raw_timelines = list(
        payload.get("wechat_timelines")
        if payload.get("wechat_timelines") is not None
        else (payload.get("timelines") or [])
    )
    exc_cats = {
        str(c or "").strip().lower()
        for c in ((wechat_compliance_cfg or {}).get("exclude_categories") or [])
        if str(c or "").strip()
    } if (wechat_compliance_cfg or {}).get("enabled", True) else set()
    exc_srcs = {
        str(s or "").strip().lower()
        for s in ((wechat_compliance_cfg or {}).get("exclude_sources") or [])
        if str(s or "").strip()
    } if (wechat_compliance_cfg or {}).get("enabled", True) else set()

    timelines: list[dict[str, Any]] = []
    for tl in raw_timelines:
        if not isinstance(tl, dict):
            continue
        tl_cat = str(tl.get("category") or "").strip().lower()
        if tl_cat and tl_cat in exc_cats:
            continue
        tl_blob = f"{tl.get('topic') or ''} {tl.get('summary') or ''}"
        if not is_wechat_compliant_text(tl_blob, kws):
            continue
        clean_events = []
        for ev in tl.get("events") or []:
            if not isinstance(ev, dict):
                continue
            ev_src = str(ev.get("source") or "").strip().lower()
            if ev_src and ev_src in exc_srcs:
                continue
            ev_blob = f"{ev.get('title') or ''} {ev.get('note') or ''}"
            if not is_wechat_compliant_text(ev_blob, kws):
                continue
            clean_events.append(
                {
                    **ev,
                    "title": _sanitize_wechat_text(str(ev.get("title") or "")),
                    "note": _sanitize_wechat_text(str(ev.get("note") or "")),
                }
            )
        if len(clean_events) >= 2:
            timelines.append(
                {
                    **tl,
                    "topic": _sanitize_wechat_text(str(tl.get("topic") or "")),
                    "summary": _sanitize_wechat_text(str(tl.get("summary") or "")),
                    "events": clean_events,
                }
            )
    render_attempts = (
        {"summary_limit": 100, "compact": False, "show_timelines": True},
        {"summary_limit": 95, "compact": True, "show_timelines": True},
        {"summary_limit": 65, "compact": True, "show_timelines": True},
        {"summary_limit": 40, "compact": True, "show_timelines": False},
        {"summary_limit": 0, "compact": True, "show_timelines": False},
    )
    content_html = ""
    for opts in render_attempts:
        content_html = _build_weekly_html(
            site_title=site_title,
            theme_title=theme_title,
            week_label=week_label,
            date_range=date_range,
            items=items,
            days_covered=payload.get("days_covered", 0),
            intro=intro,
            trends=trends,
            timelines=timelines,
            ordered_cats=ordered_cats,
            grouped=grouped,
            highlight_ids=highlight_ids,
            pick_reasons=pick_reasons,
            cta_text=cta_text,
            compliance_notice=compliance_notice,
            page_url=content_source_url,
            excluded_sources=exc_srcs,
            **opts,
        )
        if len(content_html) <= WECHAT_MAX_HTML_LEN:
            break

    return {
        "title": title,
        "author": resolved_author,
        "digest": digest,
        "content": content_html,
        "content_source_url": content_source_url,
        "thumb_media_id": thumb_media_id,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
    }


def _load_full_daily_payload(
    run_result_file: Path = RUN_RESULT_FILE,
    data_dir: Path = DATA_DIR,
    force: bool = False,
) -> dict[str, Any]:
    """Always load full today's data/YYYY-MM-DD.json so WeChat publishes ALL 40 items, not just delta."""
    run_meta: dict[str, Any] = {}
    if run_result_file.exists():
        try:
            run_meta = json.loads(run_result_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            run_meta = {}

    target_date = str(run_meta.get("date") or "").strip()
    archive_data: dict[str, Any] | None = None
    if target_date:
        candidate = data_dir / f"{target_date}.json"
        if candidate.exists():
            archive_data = json.loads(candidate.read_text(encoding="utf-8"))
    if archive_data is None and data_dir.exists():
        day_files = sorted(
            (p for p in data_dir.glob("*.json") if re.match(r"^\d{4}-\d{2}-\d{2}\.json$", p.name)),
            reverse=True,
        )
        if day_files:
            archive_data = json.loads(day_files[0].read_text(encoding="utf-8"))

    if archive_data is None:
        return {"date": "", "new_count": 0, "new_items": [], "failed_feeds": []}

    all_items = list(archive_data.get("items") or [])
    if run_meta and not force and int(run_meta.get("new_count", 0)) == 0:
        return {
            "date": str(archive_data.get("date") or ""),
            "issue_number": archive_data.get("issue_number"),
            "new_count": 0,
            "categories": archive_data.get("categories") or [],
            "ai_brief": archive_data.get("ai_brief") or {},
            "new_items": [],
            "failed_feeds": [],
        }

    return {
        "date": str(archive_data.get("date") or ""),
        "issue_number": archive_data.get("issue_number"),
        "new_count": len(all_items),
        "categories": archive_data.get("categories") or [],
        "ai_brief": archive_data.get("ai_brief") or {},
        "wechat_brief": archive_data.get("wechat_brief") or {},
        "new_items": all_items,
        "failed_feeds": [],
    }


def _load_weekly_payload(
    weekly_result_file: Path = WEEKLY_RESULT_FILE,
    weekly_dir: Path = WEEKLY_DIR,
    force: bool = False,
) -> dict[str, Any]:
    if weekly_result_file.exists():
        return json.loads(weekly_result_file.read_text(encoding="utf-8"))
    if force and weekly_dir.exists():
        files = sorted(
            (p for p in weekly_dir.glob("*.json") if WEEK_FILE_RE.match(p.name)),
            reverse=True,
        )
        if files:
            return json.loads(files[0].read_text(encoding="utf-8"))
    return {"week": "", "date_range": "", "items": [], "total_count": 0}


def _parse_tag_id(raw: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise ValueError(f"WECHAT_MP_TAG_ID 必须为整数，当前为: {cleaned!r}") from exc


def run_publish(
    *,
    kind: str = "daily",
    mode: str = "",
    force: bool = False,
    dry_run: bool = False,
    site_url: str = "",
    config_path: Path = FEEDS_FILE,
    run_result_file: Path = RUN_RESULT_FILE,
    data_dir: Path = DATA_DIR,
    weekly_result_file: Path = WEEKLY_RESULT_FILE,
    weekly_dir: Path = WEEKLY_DIR,
    cover_path: Path = DEFAULT_COVER_PATH,
) -> int:
    if kind not in VALID_KINDS:
        print(f"错误: 不支持的发布类型 {kind!r}，可选: {', '.join(VALID_KINDS)}", file=sys.stderr)
        return 1

    cfg = load_config(config_path)
    site_cfg = cfg["site"]

    if kind == "weekly":
        payload = _load_weekly_payload(
            weekly_result_file=weekly_result_file,
            weekly_dir=weekly_dir,
            force=force,
        )
        item_count = int(payload.get("total_count", len(payload.get("items") or [])))
    else:
        payload = _load_full_daily_payload(
            run_result_file=run_result_file,
            data_dir=data_dir,
            force=force,
        )
        item_count = int(payload.get("new_count", 0))

    resolved_mode = (mode or os.getenv("WECHAT_MP_MODE") or "draft").strip().lower()
    if resolved_mode not in VALID_MODES:
        print(
            f"错误: 不支持的微信公众号发布模式 {resolved_mode!r}，可选: {', '.join(VALID_MODES)}",
            file=sys.stderr,
        )
        return 1

    appid = (os.getenv("WECHAT_MP_APPID") or "").strip()
    appsecret = (os.getenv("WECHAT_MP_APPSECRET") or "").strip()
    proxy_url = (os.getenv("WECHAT_MP_PROXY") or "").strip()
    api_base = (os.getenv("WECHAT_MP_API_BASE") or DEFAULT_API_BASE).strip().rstrip("/") or DEFAULT_API_BASE
    api_key = (os.getenv("WECHAT_MP_API_KEY") or "").strip()
    thumb_media_id = (os.getenv("WECHAT_MP_THUMB_MEDIA_ID") or "").strip()
    dynamic_cover = _is_truthy(os.getenv("WECHAT_MP_DYNAMIC_COVER"), default=True)
    enable_brief_card = _is_truthy(os.getenv("WECHAT_MP_BRIEF_CARD"), default=True)
    author = (os.getenv("WECHAT_MP_AUTHOR") or "").strip()
    resolved_site_url = (site_url or os.getenv("SITE_URL") or "").strip()

    try:
        tag_id = _parse_tag_id(os.getenv("WECHAT_MP_TAG_ID", ""))
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    if item_count == 0 and not force:
        print(f"本期无新增文章（{kind}），跳过微信公众号发布（可使用 --force 强制执行）。")
        return 0

    wc_cfg = cfg.get("wechat_compliance") or DEFAULT_WECHAT_COMPLIANCE
    compliance_kws = get_wechat_compliance_keywords(cfg)
    raw_pool = list(payload.get("items") or []) if kind == "weekly" else list(payload.get("new_items") or [])
    if kind == "weekly":
        compliant_pool = [it for it in raw_pool if is_wechat_compliant_item(it, wc_cfg, compliance_kws)]
        filtered_out_count = max(0, len(raw_pool) - len(compliant_pool))
    else:
        raw_compliant = [it for it in raw_pool if is_wechat_compliant_item(it, wc_cfg, compliance_kws)]
        filtered_out_count = max(0, len(raw_pool) - len(raw_compliant))
        _, _, _, compliant_pool, _ = _select_wechat_daily_items(
            raw_pool,
            payload_categories=list(payload.get("categories") or []),
            categories_cfg=cfg["categories"],
            wechat_compliance_cfg=wc_cfg,
            compliance_exclude_keywords=compliance_kws,
            max_per_cat=int(site_cfg.get("wechat_max_per_category", 12)),
            max_total=int(site_cfg.get("wechat_max_total", 30)),
        )

    if kind == "weekly":
        article = compose_weekly_wechat_article(
            payload,
            site_cfg,
            site_url=resolved_site_url,
            author=author,
            thumb_media_id=thumb_media_id,
            compliance_exclude_keywords=compliance_kws,
            wechat_compliance_cfg=wc_cfg,
        )
    else:
        article = compose_wechat_article(
            payload,
            site_cfg,
            site_url=resolved_site_url,
            author=author,
            thumb_media_id=thumb_media_id,
            categories_cfg=cfg["categories"],
            compliance_exclude_keywords=compliance_kws,
            wechat_compliance_cfg=wc_cfg,
        )

    if dry_run:
        body_text_only = re.sub(r"<[^>]+>", " ", article["content"])
        has_inducement = bool(INDUCEMENT_RE.search(body_text_only))
        has_raw_url = bool(RAW_URL_CHECK_RE.search(body_text_only))
        has_ai_notice = "AI 辅助" in body_text_only or "AI辅助" in body_text_only
        has_invest_notice = "不构成任何投资建议" in body_text_only
        used_wx_brief = bool(payload.get("wechat_brief")) if kind == "daily" else bool(payload.get("wechat_weekly_brief"))
        print(f"[DRY-RUN] 类型: {kind} | 发布模式: {resolved_mode}")
        print(f"API Base: {api_base}")
        print(f"反代鉴权已配置: {'是' if bool(api_key) else '否'}")
        print(f"HTTP 代理已配置: {'是' if bool(proxy_url) else '否'}")
        print(f"公众号凭证已配置: {'是' if bool(appid and appsecret) else '否'}")
        print(f"动态日期封面: {'开启' if dynamic_cover else '关闭'}")
        print(f"正文速览信息图: {'开启' if enable_brief_card else '关闭'}")
        cat_dist_counts: dict[str, int] = defaultdict(int)
        for it in compliant_pool:
            cat_dist_counts[resolve_wechat_category(str(it.get("category") or "未分类"), wc_cfg)] += 1
        cat_dist_str = " · ".join(f"{k} {v} 篇" for k, v in cat_dist_counts.items())
        print(
            f"公众号合规分流: 原始 {len(raw_pool)} 篇 → 合规保留 {len(compliant_pool)} 篇"
            f"（自动拦截 {filtered_out_count} 篇）"
        )
        if cat_dist_str:
            print(f"公众号栏目分布: {cat_dist_str}")
        print(f"专属合规速览(wechat_brief): {'已启用' if used_wx_brief else '降级复审 ai_brief'}")
        print(f"诱导分享/在看话术: {'发现风险' if has_inducement else '无（合规）'}")
        print(f"正文裸外链(http/https): {'发现风险' if has_raw_url else '无（合规）'}")
        print(f"AI辅助与投资免责声明: {'齐全（合规）' if (has_ai_notice and has_invest_notice) else '缺失'}")
        print(f"标题 ({len(article['title'])} 字): {article['title']}")
        print(f"作者 ({len(article['author'])} 字): {article['author']}")
        print(f"摘要 ({len(article['digest'])} 字): {article['digest']}")
        print(f"阅读原文: {article['content_source_url'] or '（未设置 SITE_URL）'}")
        print(f"正文 HTML 长度: {len(article['content'])} 字符（限制 <= 20000）")
        print(f"包含 <table> 标签: {'是' if '<table' in article['content'].lower() else '否'}")
        return 0

    if not appid or not appsecret:
        print(
            "跳过微信公众号发布: 未配置 WECHAT_MP_APPID 或 WECHAT_MP_APPSECRET。\n"
            "如需启用，请在 GitHub Secrets 中添加 WECHAT_MP_APPID、WECHAT_MP_APPSECRET"
            "（以及代理配置 WECHAT_MP_PROXY 或变量 WECHAT_MP_API_BASE）。"
        )
        return 0

    proxies = _build_proxies(proxy_url)
    host_label = urlsplit(resolved_site_url).netloc or "news.lzhang.tech"

    try:
        access_token = get_stable_access_token(
            appid,
            appsecret,
            api_base=api_base,
            proxies=proxies,
            api_key=api_key,
        )

        need_upload_cover = dynamic_cover or not thumb_media_id
        if need_upload_cover:
            if dynamic_cover:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    dyn_path = Path(tmp_dir) / "cover.png"
                    if kind == "weekly":
                        wk = str(payload.get("week") or "")
                        dr = str(payload.get("date_range") or "")
                        wx_wk_brief = payload.get("wechat_weekly_brief") or payload.get("weekly_brief") or {}
                        raw_theme = _sanitize_wechat_text(str(wx_wk_brief.get("theme_title") or ""))
                        theme = (
                            raw_theme
                            if (raw_theme and is_wechat_compliant_text(raw_theme, compliance_kws))
                            else "财经与科技精选回顾"
                        )
                        generate_cover(
                            dyn_path,
                            title=f"{site_cfg.get('title') or '老张的每日书签'} · 周刊",
                            subtitle=theme,
                            badge_text=f"周刊 {wk} · {dr}",
                            stats_text=f"{len(compliant_pool)} picks  ·  {host_label}",
                            accent_hex="#A78BFA",
                            secondary_hex="#10B981",
                        )
                    else:
                        d_str = str(payload.get("date") or "")
                        issue_no = int(payload.get("issue_number") or compute_issue_number(d_str, site_cfg))
                        generate_cover(
                            dyn_path,
                            title=str(site_cfg.get("title") or "老张的每日书签"),
                            subtitle=_resolve_wechat_subtitle(site_cfg),
                            badge_text=f"#{issue_no:03d} · {d_str}",
                            stats_text=f"{len(compliant_pool)} articles  ·  {host_label}",
                        )
                    thumb_media_id = upload_permanent_image(
                        access_token,
                        dyn_path,
                        api_base=api_base,
                        proxies=proxies,
                        api_key=api_key,
                    )
                    print(f"[提示] 已生成并上传动态封面图，thumb_media_id={thumb_media_id}")
            else:
                thumb_media_id = upload_permanent_image(
                    access_token,
                    cover_path,
                    api_base=api_base,
                    proxies=proxies,
                    api_key=api_key,
                )
                print(
                    f"[提示] 已自动上传默认封面图，返回 thumb_media_id={thumb_media_id}\n"
                    "可将此值填入 GitHub Repository Variables 的 WECHAT_MP_THUMB_MEDIA_ID 以复用封面。"
                )

        # Inline '今日速览' infographic for daily articles (built strictly from compliant items & brief)
        brief_image_url = ""
        if kind == "daily" and enable_brief_card:
            try:
                d_str = str(payload.get("date") or "")
                issue_no = int(payload.get("issue_number") or compute_issue_number(d_str, site_cfg))
                p_items = list(compliant_pool)
                compliant_brief, _ = _select_compliant_daily_brief(
                    payload,
                    p_items,
                    wechat_compliance_cfg=wc_cfg,
                    compliance_exclude_keywords=compliance_kws,
                )
                ordered_cats = []
                for raw_c in payload.get("categories") or []:
                    disp_c = resolve_wechat_category(str(raw_c or ""), wc_cfg)
                    if any(resolve_wechat_category(str(it.get("category") or ""), wc_cfg) == disp_c for it in p_items):
                        if disp_c not in ordered_cats:
                            ordered_cats.append(disp_c)
                resolved_major = _resolve_major_news(p_items, compliant_brief, ordered_cats, wc_cfg)
                with tempfile.TemporaryDirectory() as tmp_dir:
                    brief_path = Path(tmp_dir) / "brief-card.png"
                    generate_brief_card(
                        brief_path,
                        site_title=str(site_cfg.get("title") or "老张的每日书签"),
                        issue_number=issue_no,
                        digest_date=d_str,
                        total_count=len(p_items),
                        tldr=list(compliant_brief.get("tldr") or []),
                        major_news=resolved_major,
                        cross_insight=str(compliant_brief.get("cross_insight") or ""),
                        footer_host=host_label,
                    )
                    brief_image_url = upload_article_image(
                        access_token,
                        brief_path,
                        api_base=api_base,
                        proxies=proxies,
                        api_key=api_key,
                    )
                    print(f"[提示] 已生成并上传今日速览信息图: {brief_image_url}")
            except Exception as exc:
                print(f"[警告] 今日速览信息图上传失败，已降级为纯文字版: {exc}", file=sys.stderr)

        if kind == "daily" and brief_image_url:
            article = compose_wechat_article(
                payload,
                site_cfg,
                site_url=resolved_site_url,
                author=author,
                thumb_media_id=thumb_media_id,
                brief_image_url=brief_image_url,
                categories_cfg=cfg["categories"],
                compliance_exclude_keywords=compliance_kws,
                wechat_compliance_cfg=wc_cfg,
            )
        else:
            article["thumb_media_id"] = thumb_media_id

        draft_media_id = create_draft(
            access_token,
            article,
            api_base=api_base,
            proxies=proxies,
            api_key=api_key,
        )
        print(
            f"[成功] 已写入公众号草稿箱 ({kind})，draft media_id={draft_media_id} "
            f"(HTML {len(article['content'])} 字符)"
        )

        if resolved_mode == "publish":
            publish_id = submit_freepublish(
                access_token,
                draft_media_id,
                api_base=api_base,
                proxies=proxies,
                api_key=api_key,
            )
            print(f"[成功] 已提交公众号静默发布，publish_id={publish_id}")
        elif resolved_mode == "sendall":
            msg_id = sendall_mass(
                access_token,
                draft_media_id,
                tag_id=tag_id,
                api_base=api_base,
                proxies=proxies,
                api_key=api_key,
            )
            target = f"标签 {tag_id}" if tag_id is not None else "全体粉丝"
            print(f"[成功] 已提交公众号群发（{target}），msg_id={msg_id}")
        return 0
    except Exception as exc:
        print(f"[失败] 微信公众号发布失败: {exc}", file=sys.stderr)
        return 1


def main() -> None:
    parser = argparse.ArgumentParser(description="将每日/每周 RSS 日报发布到已认证微信公众号")
    parser.add_argument(
        "--kind",
        type=str,
        choices=VALID_KINDS,
        default="daily",
        help="发布内容类型：daily（日报）或 weekly（周刊）",
    )
    parser.add_argument(
        "--mode",
        type=str,
        choices=VALID_MODES,
        default="",
        help="发布模式：draft（仅存草稿）、publish（静默发布）、sendall（正式群发）",
    )
    parser.add_argument("--force", action="store_true", help="即使无新增文章也强制执行")
    parser.add_argument("--dry-run", action="store_true", help="仅预览排版元数据，不调用微信接口")
    parser.add_argument("--site-url", type=str, default="", help="覆盖 SITE_URL 环境变量")
    args = parser.parse_args()

    sys.exit(
        run_publish(
            kind=args.kind,
            mode=args.mode,
            force=args.force,
            dry_run=args.dry_run,
            site_url=args.site_url,
        )
    )


if __name__ == "__main__":
    main()
