"""Publish daily or weekly Tech Dispatch digests to a certified WeChat Official Account."""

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
    FEEDS_FILE,
    RUN_RESULT_FILE,
    STATIC_DIR,
    WEEKLY_DIR,
    WEEKLY_RESULT_FILE,
    compute_issue_number,
    load_config,
)
from scripts.cover import generate_cover
from scripts.notify import _load_payload

DEFAULT_API_BASE = "https://api.weixin.qq.com"
DEFAULT_COVER_PATH = STATIC_DIR / "wechat-cover.png"
VALID_MODES = ("draft", "publish", "sendall")
VALID_KINDS = ("daily", "weekly")
WEEK_FILE_RE = re.compile(r"^(\d{4})-W(\d{2})\.json$")
MONO_STACK = "ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace"
SANS_STACK = "-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif"


def _truncate(text: str, max_len: int) -> str:
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def _format_api_error(endpoint: str, data: dict[str, Any]) -> str:
    errcode = data.get("errcode")
    errmsg = data.get("errmsg") or ""
    hint = ""
    if errcode == 40164:
        hint = "（提示：当前出口 IP 不在公众号后台 IP 白名单中，请检查代理配置或将出口 IP 加入白名单）"
    elif errcode == 48001:
        hint = "（提示：该公众号无此接口权限，请确认账号为已认证的企业/个体户主体）"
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


def _post_wechat_json(
    url: str,
    body: dict[str, Any],
    *,
    params: dict[str, Any] | None = None,
    proxies: dict[str, str] | None = None,
    timeout: int = 20,
    endpoint_label: str = "",
) -> dict[str, Any]:
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    resp = requests.post(
        url,
        data=encoded,
        params=params,
        headers=headers,
        proxies=proxies,
        timeout=timeout,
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
            proxies=proxies,
            timeout=timeout,
        )
    resp.raise_for_status()
    data = resp.json()
    errcode = data.get("errcode", 0)
    if errcode not in (0, None):
        raise RuntimeError(_format_api_error("/cgi-bin/material/add_material", data))
    media_id = str(data.get("media_id") or "").strip()
    if not media_id:
        raise RuntimeError("微信接口 /cgi-bin/material/add_material 未返回 media_id")
    return media_id


def create_draft(
    access_token: str,
    article: dict[str, Any],
    *,
    api_base: str = DEFAULT_API_BASE,
    proxies: dict[str, str] | None = None,
    timeout: int = 25,
) -> str:
    url = f"{api_base.rstrip('/')}/cgi-bin/draft/add"
    data = _post_wechat_json(
        url,
        {"articles": [article]},
        params={"access_token": access_token},
        proxies=proxies,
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
    timeout: int = 20,
) -> str:
    url = f"{api_base.rstrip('/')}/cgi-bin/freepublish/submit"
    data = _post_wechat_json(
        url,
        {"media_id": media_id},
        params={"access_token": access_token},
        proxies=proxies,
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
        timeout=timeout,
        endpoint_label="/cgi-bin/message/mass/sendall",
    )
    return str(data.get("msg_id") or "")


def _render_masthead(
    *,
    site_title: str,
    subtitle: str,
    badge_text: str,
    prompt_text: str,
    pills: list[str],
    accent_hex: str = "#38bdf8",
    emerald_hex: str = "#10b981",
) -> str:
    pill_html = " ".join(
        f'<span style="display:inline-block;margin:0 6px 6px 0;padding:3px 9px;'
        f'background:rgba(56,189,248,0.14);border:1px solid rgba(56,189,248,0.35);'
        f'border-radius:999px;font-family:{MONO_STACK};font-size:11px;color:#e0f2fe;">'
        f'{html.escape(p)}</span>'
        for p in pills
    )
    return (
        '<section style="background:#0b1120;border:1px solid #1e293b;border-radius:14px;'
        'padding:16px 18px 14px 18px;margin:0 0 18px 0;color:#f8fafc;">'
        '<table style="width:100%;border-collapse:collapse;margin:0 0 12px 0;"><tr>'
        '<td style="padding:0;vertical-align:middle;">'
        f'<span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:{emerald_hex};margin-right:6px;"></span>'
        '<span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:#f59e0b;margin-right:6px;"></span>'
        f'<span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:{accent_hex};"></span>'
        '</td>'
        '<td style="padding:0;text-align:right;vertical-align:middle;">'
        f'<span style="display:inline-block;padding:2px 9px;border-radius:999px;'
        f'background:rgba(56,189,248,0.16);border:1px solid rgba(56,189,248,0.45);'
        f'font-family:{MONO_STACK};font-size:11px;color:#bae6fd;letter-spacing:0.3px;">'
        f'{html.escape(badge_text)}</span>'
        '</td></tr></table>'
        f'<p style="margin:0 0 4px 0;font-family:{MONO_STACK};font-size:12px;color:{emerald_hex};">'
        f'{html.escape(prompt_text)}</p>'
        f'<p style="margin:0;font-size:21px;font-weight:800;color:#f8fafc;letter-spacing:0.2px;line-height:1.3;">'
        f'{html.escape(site_title)}</p>'
        f'<p style="margin:5px 0 12px 0;font-size:12px;color:#94a3b8;font-family:{MONO_STACK};">'
        f'{html.escape(subtitle)}</p>'
        f'<section style="margin:0;line-height:1.5;">{pill_html}</section>'
        '</section>'
    )


def _render_article_card(
    idx: int,
    it: dict[str, Any],
    *,
    is_highlight: bool = False,
    pick_reason: str = "",
) -> str:
    raw_title = str(it.get("title") or "无标题").strip()
    title_zh = str(it.get("title_zh") or "").strip()
    display_title = title_zh if title_zh else raw_title
    show_en_subtitle = bool(title_zh and title_zh != raw_title)

    raw_summary = str(it.get("summary") or "").strip()
    summary_zh = str(it.get("summary_zh") or "").strip()
    display_summary = summary_zh if summary_zh else raw_summary

    source = str(it.get("source") or "").strip()
    pub_time = str(it.get("published_display") or it.get("source_date") or "").strip()
    raw_link = str(it.get("link") or "").strip()
    editor_note = str(it.get("editor_note") or "").strip()
    is_editor_pick = bool(it.get("is_editor_pick"))
    related_sources = list(it.get("related_sources") or [])
    is_hot_topic = bool(it.get("is_hot_topic") or related_sources)

    if is_editor_pick:
        border_color = "#06b6d4"
        bg_color = "#ecfeff"
        left_bar = "border-left:4px solid #06b6d4;"
    elif is_highlight:
        border_color = "#f59e0b"
        bg_color = "#fffbeb"
        left_bar = "border-left:4px solid #f59e0b;"
    else:
        border_color = "#e2e8f0"
        bg_color = "#f8fafc"
        left_bar = ""

    parts = [
        f'<section style="margin:0 0 14px 0;padding:13px 14px;background:{bg_color};'
        f'border:1px solid {border_color};{left_bar}border-radius:10px;">'
    ]

    meta_badges: list[str] = []
    if is_editor_pick:
        meta_badges.append(
            '<span style="display:inline-block;padding:1px 7px;margin-right:6px;'
            'background:#cffafe;border:1px solid #06b6d4;border-radius:4px;'
            'font-size:11px;font-weight:700;color:#0e7490;">📌 主理人推荐</span>'
        )
    elif is_highlight:
        meta_badges.append(
            '<span style="display:inline-block;padding:1px 7px;margin-right:6px;'
            'background:#fef3c7;border:1px solid #f59e0b;border-radius:4px;'
            'font-size:11px;font-weight:700;color:#b45309;">★ 今日必读</span>'
        )
    if is_hot_topic:
        n_src = len(related_sources) + 1
        meta_badges.append(
            '<span style="display:inline-block;padding:1px 7px;margin-right:6px;'
            'background:#ffe4e6;border:1px solid #fb7185;border-radius:4px;'
            f'font-size:11px;font-weight:700;color:#be123c;">🔥 多源热议 · {n_src}源</span>'
        )
    if source:
        meta_badges.append(
            f'<span style="display:inline-block;padding:1px 7px;margin-right:6px;'
            f'background:#e0f2fe;border-radius:4px;font-size:11px;font-weight:600;color:#0369a1;">'
            f'{html.escape(source)}</span>'
        )
    if pub_time:
        meta_badges.append(
            f'<span style="font-family:{MONO_STACK};font-size:11px;color:#64748b;">'
            f'{html.escape(pub_time)}</span>'
        )
    if meta_badges:
        parts.append(f'<p style="margin:0 0 6px 0;line-height:1.5;">{"".join(meta_badges)}</p>')

    parts.append(
        f'<p style="margin:0;font-size:15px;font-weight:700;color:#0f172a;line-height:1.5;">'
        f'<span style="font-family:{MONO_STACK};color:#0284c7;margin-right:4px;">{idx:02d}.</span>'
        f'{html.escape(display_title)}</p>'
    )
    if show_en_subtitle:
        parts.append(
            f'<p style="margin:3px 0 0 0;font-size:12px;color:#64748b;line-height:1.45;">'
            f'EN: {html.escape(raw_title)}</p>'
        )
    if editor_note:
        parts.append(
            f'<p style="margin:7px 0 0 0;padding:7px 10px;background:#cffafe;border-radius:6px;'
            f'font-size:13px;color:#155e75;line-height:1.6;">💬 老张点评：{html.escape(editor_note)}</p>'
        )
    if pick_reason:
        parts.append(
            f'<p style="margin:7px 0 0 0;padding:6px 9px;background:#fef3c7;border-radius:6px;'
            f'font-size:12.5px;color:#92400e;line-height:1.55;">💡 推荐理由：{html.escape(pick_reason)}</p>'
        )
    if display_summary and display_summary != editor_note:
        parts.append(
            f'<p style="margin:8px 0 0 0;font-size:13.5px;color:#334155;line-height:1.68;">'
            f'{html.escape(display_summary)}</p>'
        )
    if related_sources:
        rel_names = " · ".join(
            html.escape(str(r.get("source") or "")) for r in related_sources if isinstance(r, dict) and r.get("source")
        )
        if rel_names:
            parts.append(
                f'<p style="margin:6px 0 0 0;font-size:11.5px;color:#9f1239;">'
                f'相关报道：{rel_names}</p>'
            )
    if raw_link:
        parts.append(
            f'<p style="margin:8px 0 0 0;font-family:{MONO_STACK};font-size:11px;color:#64748b;'
            f'word-break:break-all;background:#f1f5f9;padding:4px 8px;border-radius:5px;">'
            f'$ open {html.escape(raw_link)}</p>'
        )
    parts.append("</section>")
    return "".join(parts)


def _render_footer_cta(
    *,
    cta_text: str,
    page_url: str,
    hidden_count: int = 0,
    failed_feeds_count: int = 0,
) -> str:
    notes: list[str] = []
    if hidden_count > 0:
        notes.append(f"本文展示精选内容，另有 {hidden_count} 篇可在网页版查看。")
    if failed_feeds_count > 0:
        notes.append(f"注：本次有 {failed_feeds_count} 个订阅源暂时未响应。")

    parts = [
        '<section style="margin:22px 0 0 0;padding:15px 16px;background:#0f172a;'
        'border-radius:12px;color:#e2e8f0;line-height:1.7;">',
        f'<p style="margin:0 0 6px 0;font-family:{MONO_STACK};font-size:11px;color:#38bdf8;">'
        '// END OF DISPATCH</p>',
        f'<p style="margin:0;font-size:13.5px;color:#f1f5f9;">{html.escape(cta_text)}</p>',
    ]
    if page_url:
        parts.append(
            f'<p style="margin:10px 0 0 0;padding:8px 10px;background:rgba(16,185,129,0.12);'
            f'border:1px solid rgba(16,185,129,0.35);border-radius:8px;font-size:12px;'
            f'color:#a7f3d0;word-break:break-all;">'
            f'点击左下角「阅读原文」打开网页版（支持搜索与已读标记）：{html.escape(page_url)}</p>'
        )
    for note in notes:
        parts.append(
            f'<p style="margin:8px 0 0 0;font-size:11.5px;color:#94a3b8;">{html.escape(note)}</p>'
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
) -> dict[str, Any]:
    """Compose a daily Tech Dispatch mpnews article using inline styles only."""
    digest_date = str(payload.get("date") or "")
    items = list(payload.get("new_items") or [])
    count = int(payload.get("new_count", len(items)))
    filtered_count = int(payload.get("filtered_count", 0))
    failed_feeds = list(payload.get("failed_feeds") or [])
    site_title = str(site_cfg.get("title") or "老张的每日书签")
    subtitle = str(site_cfg.get("subtitle") or "TECH DISPATCH · 科技 / AI / 独立思考")
    cta_text = str(
        site_cfg.get("wechat_footer_cta")
        or "觉得有启发？点个「在看」或转发给同频的朋友，明天早 8 点继续为你降噪。"
    )
    max_per_cat = int(site_cfg.get("wechat_max_per_category", 6))
    max_total = int(site_cfg.get("wechat_max_total", 30))

    issue_number = int(payload.get("issue_number") or compute_issue_number(digest_date, site_cfg))
    ai_brief = payload.get("ai_brief") or {}
    tldr_list = [str(x).strip() for x in (ai_brief.get("tldr") or []) if str(x).strip()]
    highlight_ids = {str(x) for x in (ai_brief.get("highlight_ids") or [])}

    resolved_author = _truncate(author or str(site_cfg.get("wechat_author") or "老张"), 8)
    short_date = digest_date[5:].replace("-", ".") if len(digest_date) >= 10 else digest_date
    title = _truncate(f"{site_title} #{issue_number:03d}｜{short_date}（{count}篇）", 30)

    base_url = site_url.strip().rstrip("/")
    page_url = f"{base_url}/archive/{digest_date}.html" if base_url and digest_date else base_url
    content_source_url = page_url[:1000]

    # Plain-text digest <= 120 chars
    if tldr_list:
        digest = _truncate(f"#{issue_number:03d} 速览：{tldr_list[0]}", 120)
    else:
        headline_preview = "；".join(
            str(it.get("title_zh") or it.get("title") or "").strip()
            for it in items[:3]
            if str(it.get("title_zh") or it.get("title") or "").strip()
        )
        if headline_preview:
            digest = _truncate(f"#{issue_number:03d} 共 {count} 篇：{headline_preview}", 120)
        else:
            digest = _truncate(f"#{issue_number:03d} {digest_date} 共 {count} 篇更新。", 120)

    est_minutes = max(1, math.ceil(max(1, count) / 5))
    clustered_count = int(payload.get("clustered_count", 0))
    pills = [f"{count} ARTICLES", f"~{est_minutes} MIN READ"]
    if clustered_count > 0:
        pills.append(f"MERGED {clustered_count}")
    if filtered_count > 0:
        pills.append(f"NOISE -{filtered_count}")

    sections: list[str] = [
        f'<section style="font-family:{SANS_STACK};font-size:15px;line-height:1.72;color:#1f2937;">'
    ]
    sections.append(
        _render_masthead(
            site_title=site_title,
            subtitle=subtitle,
            badge_text=f"ISSUE #{issue_number:03d} // {digest_date}",
            prompt_text="> ./dispatch --daily --denoised",
            pills=pills,
        )
    )

    if tldr_list:
        tldr_items_html = "".join(
            f'<p style="margin:6px 0 0 0;font-size:13.5px;color:#064e3b;line-height:1.65;">'
            f'<span style="font-family:{MONO_STACK};color:#10b981;font-weight:700;margin-right:6px;">0{i}.</span>'
            f'{html.escape(line)}</p>'
            for i, line in enumerate(tldr_list[:4], start=1)
        )
        sections.append(
            '<section style="background:#ecfdf5;border:1px solid #a7f3d0;'
            'border-left:4px solid #10b981;border-radius:10px;padding:13px 15px;margin:0 0 20px 0;">'
            f'<p style="margin:0 0 4px 0;font-family:{MONO_STACK};font-size:12px;'
            'font-weight:700;color:#047857;">&gt; TL;DR // 今日核心信号</p>'
            + tldr_items_html
            + "</section>"
        )

    editor_picks = [it for it in items if it.get("is_editor_pick")]
    regular_items = [it for it in items if not it.get("is_editor_pick")]

    shown = 0
    if editor_picks:
        sections.append(
            '<section style="margin:22px 0 11px 0;padding-bottom:6px;border-bottom:2px solid #06b6d4;">'
            '<table style="width:100%;border-collapse:collapse;"><tr>'
            f'<td style="padding:0;font-size:16px;font-weight:800;color:#0e7490;">'
            f'<span style="font-family:{MONO_STACK};color:#06b6d4;margin-right:6px;">// 00</span>'
            '· 📌 主理人特别推荐</td>'
            f'<td style="padding:0;text-align:right;">'
            f'<span style="display:inline-block;padding:1px 7px;background:#cffafe;border-radius:999px;'
            f'font-family:{MONO_STACK};font-size:11px;font-weight:700;color:#0e7490;">'
            f'{len(editor_picks):02d}</span></td>'
            '</tr></table></section>'
        )
        for idx, it in enumerate(editor_picks, start=1):
            sections.append(_render_article_card(idx, it))
            shown += 1

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in regular_items:
        grouped[str(item.get("category") or "未分类")].append(item)

    cat_index = 0
    for cat_name, cat_items in grouped.items():
        if shown >= max_total:
            break
        remaining = max_total - shown
        slice_items = cat_items[: min(max_per_cat, remaining)]
        if not slice_items:
            continue
        cat_index += 1
        sections.append(
            '<section style="margin:24px 0 11px 0;padding-bottom:6px;border-bottom:2px solid #0f172a;">'
            '<table style="width:100%;border-collapse:collapse;"><tr>'
            f'<td style="padding:0;font-size:16px;font-weight:800;color:#0f172a;">'
            f'<span style="font-family:{MONO_STACK};color:#0284c7;margin-right:6px;">// {cat_index:02d}</span>'
            f'· {html.escape(cat_name)}</td>'
            f'<td style="padding:0;text-align:right;">'
            f'<span style="display:inline-block;padding:1px 7px;background:#e2e8f0;border-radius:999px;'
            f'font-family:{MONO_STACK};font-size:11px;font-weight:700;color:#334155;">'
            f'{len(slice_items):02d}</span></td>'
            '</tr></table></section>'
        )
        for idx, it in enumerate(slice_items, start=1):
            is_hl = str(it.get("id") or "") in highlight_ids
            sections.append(_render_article_card(idx, it, is_highlight=is_hl))
            shown += 1

    if count == 0:
        sections.append(
            '<p style="margin:18px 0;color:#64748b;text-align:center;">今日暂无新文章更新。</p>'
        )

    hidden_count = max(0, len(items) - shown)
    sections.append(
        _render_footer_cta(
            cta_text=cta_text,
            page_url=content_source_url,
            hidden_count=hidden_count,
            failed_feeds_count=len(failed_feeds),
        )
    )
    sections.append("</section>")

    return {
        "title": title,
        "author": resolved_author,
        "digest": digest,
        "content": "\n".join(sections),
        "content_source_url": content_source_url,
        "thumb_media_id": thumb_media_id,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
    }


def compose_weekly_wechat_article(
    payload: dict[str, Any],
    site_cfg: dict[str, Any],
    *,
    site_url: str = "",
    author: str = "",
    thumb_media_id: str = "",
) -> dict[str, Any]:
    """Compose a weekly Tech Dispatch mpnews article using inline styles only."""
    week_label = str(payload.get("week") or "")
    date_range = str(payload.get("date_range") or "")
    items = list(payload.get("items") or [])
    brief = payload.get("weekly_brief") or {}
    theme_title = str(brief.get("theme_title") or f"{week_label} 精选回顾").strip()
    intro = str(brief.get("intro") or "").strip()
    trends = [str(t).strip() for t in (brief.get("trends") or []) if str(t).strip()]
    top_picks = list(brief.get("top_picks") or [])
    pick_reasons = {
        str(p.get("id") or ""): str(p.get("reason") or "")
        for p in top_picks
        if isinstance(p, dict)
    }
    highlight_ids = {str(x) for x in (payload.get("highlight_ids") or [])} | set(pick_reasons.keys())

    site_title = str(site_cfg.get("title") or "老张的每日书签")
    cta_text = str(
        site_cfg.get("wechat_footer_cta")
        or "觉得有启发？点个「在看」或转发给同频的朋友，每周日早 9 点继续为你总结。"
    )
    resolved_author = _truncate(author or str(site_cfg.get("wechat_author") or "老张"), 8)
    short_week = week_label.split("-")[-1] if "-" in week_label else week_label
    title = _truncate(f"{site_title}周刊 {short_week}｜{theme_title}", 30)
    digest = _truncate(intro or f"{date_range} 本周精选 {len(items)} 篇文章。", 120)

    base_url = site_url.strip().rstrip("/")
    page_url = f"{base_url}/weekly/{week_label}.html" if base_url and week_label else base_url
    content_source_url = page_url[:1000]

    pills = [
        f"{len(items)} PICKS",
        f"{payload.get('days_covered', 0)} DAYS",
        f"POOL {payload.get('source_total_count', len(items))}",
    ]
    sections: list[str] = [
        f'<section style="font-family:{SANS_STACK};font-size:15px;line-height:1.72;color:#1f2937;">'
    ]
    sections.append(
        _render_masthead(
            site_title=f"{site_title} · 周刊",
            subtitle=theme_title,
            badge_text=f"WEEKLY {week_label} // {date_range}",
            prompt_text="> ./dispatch --weekly --summary",
            pills=pills,
            accent_hex="#a78bfa",
            emerald_hex="#10b981",
        )
    )

    if intro or trends:
        trend_html = "".join(
            f'<p style="margin:6px 0 0 0;font-size:13.5px;color:#312e81;line-height:1.65;">'
            f'<span style="font-family:{MONO_STACK};color:#7c3aed;font-weight:700;margin-right:6px;">0{i}.</span>'
            f'{html.escape(t)}</p>'
            for i, t in enumerate(trends[:4], start=1)
        )
        intro_html = (
            f'<p style="margin:4px 0 8px 0;font-size:14px;color:#1e1b4b;line-height:1.7;">'
            f'{html.escape(intro)}</p>'
            if intro
            else ""
        )
        sections.append(
            '<section style="background:#f5f3ff;border:1px solid #ddd6fe;'
            'border-left:4px solid #7c3aed;border-radius:10px;padding:13px 15px;margin:0 0 20px 0;">'
            f'<p style="margin:0 0 4px 0;font-family:{MONO_STACK};font-size:12px;'
            'font-weight:700;color:#6d28d9;">&gt; WEEKLY SIGNALS // 本周观察</p>'
            + intro_html
            + trend_html
            + "</section>"
        )

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        grouped[str(item.get("category") or "未分类")].append(item)

    cat_index = 0
    for cat_name, cat_items in grouped.items():
        cat_index += 1
        sections.append(
            '<section style="margin:24px 0 11px 0;padding-bottom:6px;border-bottom:2px solid #0f172a;">'
            '<table style="width:100%;border-collapse:collapse;"><tr>'
            f'<td style="padding:0;font-size:16px;font-weight:800;color:#0f172a;">'
            f'<span style="font-family:{MONO_STACK};color:#7c3aed;margin-right:6px;">// {cat_index:02d}</span>'
            f'· {html.escape(cat_name)}</td>'
            f'<td style="padding:0;text-align:right;">'
            f'<span style="display:inline-block;padding:1px 7px;background:#e2e8f0;border-radius:999px;'
            f'font-family:{MONO_STACK};font-size:11px;font-weight:700;color:#334155;">'
            f'{len(cat_items):02d}</span></td>'
            '</tr></table></section>'
        )
        for idx, it in enumerate(cat_items, start=1):
            iid = str(it.get("id") or "")
            sections.append(
                _render_article_card(
                    idx,
                    it,
                    is_highlight=(iid in highlight_ids),
                    pick_reason=pick_reasons.get(iid, ""),
                )
            )

    sections.append(_render_footer_cta(cta_text=cta_text, page_url=content_source_url))
    sections.append("</section>")

    return {
        "title": title,
        "author": resolved_author,
        "digest": digest,
        "content": "\n".join(sections),
        "content_source_url": content_source_url,
        "thumb_media_id": thumb_media_id,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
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
        payload = _load_payload(run_result_file=run_result_file, data_dir=data_dir, force=force)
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
    thumb_media_id = (os.getenv("WECHAT_MP_THUMB_MEDIA_ID") or "").strip()
    dynamic_cover = _is_truthy(os.getenv("WECHAT_MP_DYNAMIC_COVER"), default=True)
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

    if kind == "weekly":
        article = compose_weekly_wechat_article(
            payload,
            site_cfg,
            site_url=resolved_site_url,
            author=author,
            thumb_media_id=thumb_media_id,
        )
    else:
        article = compose_wechat_article(
            payload,
            site_cfg,
            site_url=resolved_site_url,
            author=author,
            thumb_media_id=thumb_media_id,
        )

    if dry_run:
        print(f"[DRY-RUN] 类型: {kind} | 发布模式: {resolved_mode}")
        print(f"API Base: {api_base}")
        print(f"HTTP 代理已配置: {'是' if bool(proxy_url) else '否'}")
        print(f"公众号凭证已配置: {'是' if bool(appid and appsecret) else '否'}")
        print(f"动态日期封面: {'开启' if dynamic_cover else '关闭'}")
        print(f"封面 media_id 已配置: {'是' if bool(thumb_media_id) else '否（将自动生成并上传）'}")
        print(f"标题 ({len(article['title'])} 字): {article['title']}")
        print(f"作者 ({len(article['author'])} 字): {article['author']}")
        print(f"摘要 ({len(article['digest'])} 字): {article['digest']}")
        print(f"阅读原文: {article['content_source_url'] or '（未设置 SITE_URL）'}")
        print(f"正文 HTML 长度: {len(article['content'])} 字符")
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
        )

        need_upload_cover = dynamic_cover or not thumb_media_id
        if need_upload_cover:
            if dynamic_cover:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    dyn_path = Path(tmp_dir) / "cover.png"
                    if kind == "weekly":
                        wk = str(payload.get("week") or "")
                        dr = str(payload.get("date_range") or "")
                        theme = str((payload.get("weekly_brief") or {}).get("theme_title") or "每周精选汇总")
                        generate_cover(
                            dyn_path,
                            title=f"{site_cfg.get('title') or '老张的每日书签'} · 周刊",
                            subtitle=theme,
                            badge_text=f"WEEKLY {wk} // {dr}",
                            stats_text=f"[ {item_count} PICKS ]  ·  {host_label}",
                            accent_hex="#A78BFA",
                            secondary_hex="#10B981",
                        )
                    else:
                        d_str = str(payload.get("date") or "")
                        issue_no = int(payload.get("issue_number") or compute_issue_number(d_str, site_cfg))
                        generate_cover(
                            dyn_path,
                            title=str(site_cfg.get("title") or "老张的每日书签"),
                            subtitle=str(site_cfg.get("subtitle") or "TECH DISPATCH · 科技 / AI / 独立思考"),
                            badge_text=f"ISSUE #{issue_no:03d} // {d_str}",
                            stats_text=f"[ {item_count} ARTICLES ]  ·  {host_label}",
                        )
                    thumb_media_id = upload_permanent_image(
                        access_token,
                        dyn_path,
                        api_base=api_base,
                        proxies=proxies,
                    )
                    print(f"[提示] 已生成并上传动态封面图，thumb_media_id={thumb_media_id}")
            else:
                thumb_media_id = upload_permanent_image(
                    access_token,
                    cover_path,
                    api_base=api_base,
                    proxies=proxies,
                )
                print(
                    f"[提示] 已自动上传默认封面图，返回 thumb_media_id={thumb_media_id}\n"
                    "可将此值填入 GitHub Repository Variables 的 WECHAT_MP_THUMB_MEDIA_ID 以复用封面。"
                )
        article["thumb_media_id"] = thumb_media_id

        draft_media_id = create_draft(
            access_token,
            article,
            api_base=api_base,
            proxies=proxies,
        )
        print(f"[成功] 已写入公众号草稿箱 ({kind})，draft media_id={draft_media_id}")

        if resolved_mode == "publish":
            publish_id = submit_freepublish(
                access_token,
                draft_media_id,
                api_base=api_base,
                proxies=proxies,
            )
            print(f"[成功] 已提交公众号静默发布，publish_id={publish_id}")
        elif resolved_mode == "sendall":
            msg_id = sendall_mass(
                access_token,
                draft_media_id,
                tag_id=tag_id,
                api_base=api_base,
                proxies=proxies,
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
