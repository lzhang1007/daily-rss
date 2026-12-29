"""Publish daily RSS digests to a certified WeChat Official Account (draft / publish / sendall)."""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import requests

from scripts.config import DATA_DIR, FEEDS_FILE, RUN_RESULT_FILE, STATIC_DIR, load_config
from scripts.notify import _load_payload

DEFAULT_API_BASE = "https://api.weixin.qq.com"
DEFAULT_COVER_PATH = STATIC_DIR / "wechat-cover.png"
VALID_MODES = ("draft", "publish", "sendall")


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
        raise FileNotFoundError(f"默认封面图不存在: {image_path}")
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


def compose_wechat_article(
    payload: dict[str, Any],
    site_cfg: dict[str, Any],
    *,
    site_url: str = "",
    author: str = "",
    thumb_media_id: str = "",
) -> dict[str, Any]:
    """Compose a WeChat Official Account mpnews article using inline styles only."""
    digest_date = str(payload.get("date") or "")
    items = list(payload.get("new_items") or [])
    count = int(payload.get("new_count", len(items)))
    failed_feeds = list(payload.get("failed_feeds") or [])
    site_title = str(site_cfg.get("title") or "每日 RSS 日报")
    max_per_cat = int(site_cfg.get("wechat_max_per_category", 6))
    max_total = int(site_cfg.get("wechat_max_total", 30))

    resolved_author = _truncate(author or str(site_cfg.get("wechat_author") or "每日RSS"), 8)
    title = _truncate(f"{site_title}｜{digest_date}（{count}篇）", 30)

    base_url = site_url.strip().rstrip("/")
    page_url = f"{base_url}/archive/{digest_date}.html" if base_url and digest_date else base_url
    content_source_url = page_url[:1000]

    # Plain-text digest (top 3 headlines) <= 120 chars
    headline_preview = "；".join(
        str(it.get("title") or "").strip() for it in items[:3] if str(it.get("title") or "").strip()
    )
    if headline_preview:
        digest = _truncate(f"{digest_date} 共 {count} 篇：{headline_preview}", 120)
    else:
        digest = _truncate(f"{digest_date} 每日 RSS 精选日报，共 {count} 篇更新。", 120)

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        grouped[str(item.get("category") or "未分类")].append(item)

    sections: list[str] = [
        '<section style="font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\',\'Microsoft YaHei\',sans-serif;font-size:15px;line-height:1.75;color:#1f2937;">'
    ]
    sections.append(
        '<section style="background:#f0f6ff;border-left:4px solid #0f62fe;padding:12px 14px;border-radius:6px;margin:0 0 18px 0;">'
        f'<p style="margin:0;font-size:14px;color:#1e3a8a;font-weight:600;">{html.escape(digest_date)} · 共收录 {count} 篇更新</p>'
        '<p style="margin:4px 0 0 0;font-size:13px;color:#475569;">精选分类阅读，点击文末「阅读原文」可打开完整网页版并支持搜索与已读标记。</p>'
        "</section>"
    )

    shown = 0
    for cat_name, cat_items in grouped.items():
        if shown >= max_total:
            break
        remaining = max_total - shown
        slice_items = cat_items[: min(max_per_cat, remaining)]
        if not slice_items:
            continue

        sections.append(
            f'<h2 style="font-size:17px;font-weight:700;color:#0f172a;margin:22px 0 10px 0;padding-left:10px;border-left:4px solid #0f62fe;line-height:1.4;">{html.escape(cat_name)}</h2>'
        )
        for idx, it in enumerate(slice_items, start=1):
            item_title = html.escape(str(it.get("title") or "无标题").strip())
            source = html.escape(str(it.get("source") or "").strip())
            pub_time = html.escape(str(it.get("published_display") or "").strip())
            summary = html.escape(str(it.get("summary") or "").strip())
            raw_link = str(it.get("link") or "").strip()

            meta_parts = [p for p in (source, pub_time) if p]
            meta_html = " · ".join(meta_parts)

            card_parts = [
                '<section style="margin:0 0 14px 0;padding:12px 14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;">',
                f'<p style="margin:0;font-size:15px;font-weight:600;color:#0f172a;line-height:1.5;">{idx}. {item_title}</p>',
            ]
            if meta_html:
                card_parts.append(
                    f'<p style="margin:4px 0 0 0;font-size:12px;color:#64748b;">{meta_html}</p>'
                )
            if summary:
                card_parts.append(
                    f'<p style="margin:8px 0 0 0;font-size:14px;color:#334155;line-height:1.65;">{summary}</p>'
                )
            if raw_link:
                card_parts.append(
                    f'<p style="margin:6px 0 0 0;font-size:12px;color:#94a3b8;word-break:break-all;">原文：{html.escape(raw_link)}</p>'
                )
            card_parts.append("</section>")
            sections.append("".join(card_parts))
            shown += 1

    if count == 0:
        sections.append(
            '<p style="margin:16px 0;color:#64748b;text-align:center;">今日暂无新文章更新。</p>'
        )

    hidden_count = max(0, len(items) - shown)
    footer_lines: list[str] = []
    if hidden_count > 0:
        footer_lines.append(f"本文展示精选 {shown} 篇，另有 {hidden_count} 篇未展开。")
    if content_source_url:
        footer_lines.append(
            f'完整网页版请点击文末「阅读原文」，或复制访问：{html.escape(content_source_url)}'
        )
    if failed_feeds:
        footer_lines.append(f"注：本次抓取有 {len(failed_feeds)} 个订阅源暂时失败。")

    if footer_lines:
        sections.append(
            '<section style="margin:20px 0 0 0;padding:12px 14px;border-top:1px solid #e2e8f0;font-size:13px;color:#64748b;line-height:1.7;">'
            + "".join(f'<p style="margin:4px 0;">{line}</p>' for line in footer_lines)
            + "</section>"
        )

    sections.append("</section>")
    content_html = "\n".join(sections)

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
    mode: str = "",
    force: bool = False,
    dry_run: bool = False,
    site_url: str = "",
    config_path: Path = FEEDS_FILE,
    run_result_file: Path = RUN_RESULT_FILE,
    data_dir: Path = DATA_DIR,
    cover_path: Path = DEFAULT_COVER_PATH,
) -> int:
    cfg = load_config(config_path)
    payload = _load_payload(run_result_file=run_result_file, data_dir=data_dir, force=force)
    new_count = int(payload.get("new_count", 0))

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
    author = (os.getenv("WECHAT_MP_AUTHOR") or "").strip()
    resolved_site_url = (site_url or os.getenv("SITE_URL") or "").strip()

    try:
        tag_id = _parse_tag_id(os.getenv("WECHAT_MP_TAG_ID", ""))
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    if new_count == 0 and not force:
        print("今日无新增文章，跳过微信公众号发布（可使用 --force 强制执行）。")
        return 0

    article = compose_wechat_article(
        payload,
        cfg["site"],
        site_url=resolved_site_url,
        author=author,
        thumb_media_id=thumb_media_id,
    )

    if dry_run:
        print(f"[DRY-RUN] 发布模式: {resolved_mode}")
        print(f"API Base: {api_base}")
        print(f"HTTP 代理已配置: {'是' if bool(proxy_url) else '否'}")
        print(f"公众号凭证已配置: {'是' if bool(appid and appsecret) else '否'}")
        print(f"封面 media_id 已配置: {'是' if bool(thumb_media_id) else '否（实际运行将自动上传默认封面）'}")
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

    try:
        access_token = get_stable_access_token(
            appid,
            appsecret,
            api_base=api_base,
            proxies=proxies,
        )
        if not thumb_media_id:
            thumb_media_id = upload_permanent_image(
                access_token,
                cover_path,
                api_base=api_base,
                proxies=proxies,
            )
            print(
                f"[提示] 已自动上传默认封面图，返回 thumb_media_id={thumb_media_id}\n"
                "可将此值填入 GitHub Repository Variables 的 WECHAT_MP_THUMB_MEDIA_ID 以复用封面并加快速度。"
            )
        article["thumb_media_id"] = thumb_media_id

        draft_media_id = create_draft(
            access_token,
            article,
            api_base=api_base,
            proxies=proxies,
        )
        print(f"[成功] 已写入公众号草稿箱，draft media_id={draft_media_id}")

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
    parser = argparse.ArgumentParser(description="将每日 RSS 日报发布到已认证微信公众号")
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
            mode=args.mode,
            force=args.force,
            dry_run=args.dry_run,
            site_url=args.site_url,
        )
    )


if __name__ == "__main__":
    main()
