"""Send concise RSS digest notifications to WeChat via WxPusher, ServerChan, or PushPlus."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import requests

from scripts.config import DATA_DIR, FEEDS_FILE, RUN_RESULT_FILE, load_config

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
SC3_KEY_RE = re.compile(r"^sctp(\d+)t")


def _parse_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_int_csv(raw: str) -> list[int]:
    result: list[int] = []
    for part in _parse_csv(raw):
        try:
            result.append(int(part))
        except ValueError:
            continue
    return result


def _load_payload(
    run_result_file: Path = RUN_RESULT_FILE,
    data_dir: Path = DATA_DIR,
    force: bool = False,
) -> dict[str, Any]:
    if run_result_file.exists():
        data = json.loads(run_result_file.read_text(encoding="utf-8"))
        # On forced push when this run found 0 new items, fall back to today's full archive
        if force and not data.get("new_items") and data.get("date"):
            archive_path = data_dir / f"{data['date']}.json"
            if archive_path.exists():
                archive = json.loads(archive_path.read_text(encoding="utf-8"))
                return {
                    "date": archive.get("date", data["date"]),
                    "new_count": int(archive.get("total_count", len(archive.get("items") or []))),
                    "total_today_count": int(
                        archive.get("total_count", len(archive.get("items") or []))
                    ),
                    "failed_feeds": archive.get("failed_feeds") or [],
                    "new_items": archive.get("items") or [],
                }
        return data

    if force and data_dir.exists():
        archive_files = sorted(
            (p for p in data_dir.glob("*.json") if DATE_FILE_RE.match(p.name)),
            reverse=True,
        )
        if archive_files:
            archive = json.loads(archive_files[0].read_text(encoding="utf-8"))
            items = archive.get("items") or []
            return {
                "date": archive.get("date", archive_files[0].stem),
                "new_count": len(items),
                "total_today_count": len(items),
                "failed_feeds": archive.get("failed_feeds") or [],
                "new_items": items,
            }

    return {
        "date": "",
        "new_count": 0,
        "total_today_count": 0,
        "failed_feeds": [],
        "new_items": [],
    }


def _escape_md_title(text: str) -> str:
    return text.replace("[", "［").replace("]", "］").replace("\n", " ").strip()


def compose_digest(
    payload: dict[str, Any],
    site_cfg: dict[str, Any],
    site_url: str = "",
) -> dict[str, str]:
    """Compose title, short summary, page_url, and concise Markdown body."""
    digest_date = str(payload.get("date") or "")
    items = list(payload.get("new_items") or [])
    count = int(payload.get("new_count", len(items)))
    failed_feeds = list(payload.get("failed_feeds") or [])
    site_title = str(site_cfg.get("title") or "每日 RSS 日报")
    max_per_cat = int(site_cfg.get("notify_max_per_category", 3))
    max_total = int(site_cfg.get("notify_max_total", 12))

    base_url = site_url.strip().rstrip("/")
    page_url = f"{base_url}/archive/{digest_date}.html" if base_url and digest_date else base_url

    title = f"📰 {site_title} | {digest_date}（更新 {count} 篇）"
    summary = f"{digest_date} 新增 {count} 篇 RSS 更新，点击查看完整日报"[:100]

    lines: list[str] = []
    if page_url:
        lines.append(f"> 🔗 [点击查看完整网页版日报]({page_url})")
        lines.append("")

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        grouped[str(item.get("category") or "未分类")].append(item)

    shown = 0
    for cat_name, cat_items in grouped.items():
        if shown >= max_total:
            break
        remaining = max_total - shown
        slice_items = cat_items[: min(max_per_cat, remaining)]
        if not slice_items:
            continue
        lines.append(f"### {cat_name}")
        for it in slice_items:
            item_title = _escape_md_title(str(it.get("title") or "无标题"))
            link = str(it.get("link") or "").strip()
            source = str(it.get("source") or "").strip()
            if link:
                entry_line = f"- [{item_title}]({link})"
            else:
                entry_line = f"- {item_title}"
            if source:
                entry_line += f" · {source}"
            lines.append(entry_line)
            shown += 1
        lines.append("")

    if count == 0:
        lines.append("今日暂无新文章更新。")
        lines.append("")

    hidden_count = max(0, len(items) - shown)
    footer_notes: list[str] = []
    if hidden_count > 0:
        if page_url:
            footer_notes.append(f"还有 {hidden_count} 篇，[点击查看完整网页版]({page_url})")
        else:
            footer_notes.append(f"还有 {hidden_count} 篇，请前往网页版查看")
    if failed_feeds:
        footer_notes.append(f"⚠️ 本次有 {len(failed_feeds)} 个订阅源抓取失败")
    if footer_notes:
        lines.append("---")
        lines.extend(footer_notes)

    content = "\n".join(lines).strip()
    return {
        "title": title,
        "summary": summary,
        "content": content,
        "page_url": page_url,
    }


def detect_configured_channels(env: dict[str, str] | None = None) -> list[str]:
    """Return names of WeChat notification channels enabled by environment variables."""
    source = env if env is not None else os.environ
    channels: list[str] = []
    if source.get("WXPUSHER_APP_TOKEN") and (
        source.get("WXPUSHER_UIDS") or source.get("WXPUSHER_TOPIC_IDS")
    ):
        channels.append("wxpusher")
    if source.get("SERVERCHAN_SENDKEY"):
        channels.append("serverchan")
    if source.get("PUSHPLUS_TOKEN"):
        channels.append("pushplus")
    return channels


def send_wxpusher(
    message: dict[str, str],
    app_token: str,
    uids: list[str],
    topic_ids: list[int],
    timeout: int = 15,
) -> None:
    url = "https://wxpusher.zjiecode.com/api/send/message"
    body: dict[str, Any] = {
        "appToken": app_token,
        "content": message["content"],
        "summary": message["summary"],
        "contentType": 3,  # Markdown
    }
    if uids:
        body["uids"] = uids
    if topic_ids:
        body["topicIds"] = topic_ids
    if message["page_url"]:
        body["url"] = message["page_url"]

    resp = requests.post(url, json=body, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 1000:
        raise RuntimeError(f"WxPusher 返回错误: code={data.get('code')} msg={data.get('msg')}")


def send_serverchan(
    message: dict[str, str],
    sendkey: str,
    timeout: int = 15,
) -> None:
    match = SC3_KEY_RE.match(sendkey)
    if match:
        uid = match.group(1)
        url = f"https://{uid}.push.ft07.com/send/{sendkey}.send"
    else:
        url = f"https://sctapi.ftqq.com/{sendkey}.send"

    body = {
        "title": message["title"],
        "desp": message["content"],
        "short": message["summary"],
    }
    resp = requests.post(url, json=body, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(
            f"Server酱返回错误: code={data.get('code')} message={data.get('message')}"
        )


def send_pushplus(
    message: dict[str, str],
    token: str,
    topic: str = "",
    timeout: int = 15,
) -> None:
    url = "https://www.pushplus.plus/send"
    body: dict[str, Any] = {
        "token": token,
        "title": message["title"],
        "content": message["content"],
        "template": "markdown",
    }
    if topic:
        body["topic"] = topic

    resp = requests.post(url, json=body, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 200:
        raise RuntimeError(f"PushPlus 返回错误: code={data.get('code')} msg={data.get('msg')}")


def run_notify(
    *,
    force: bool = False,
    dry_run: bool = False,
    site_url: str = "",
    config_path: Path = FEEDS_FILE,
    run_result_file: Path = RUN_RESULT_FILE,
    data_dir: Path = DATA_DIR,
) -> int:
    cfg = load_config(config_path)
    payload = _load_payload(run_result_file=run_result_file, data_dir=data_dir, force=force)
    new_count = int(payload.get("new_count", 0))

    if new_count == 0 and not force:
        print("今日无新增文章，跳过微信推送（可使用 --force 强制推送）。")
        return 0

    resolved_site_url = (site_url or os.getenv("SITE_URL") or "").strip()
    message = compose_digest(payload, cfg["site"], site_url=resolved_site_url)
    channels = detect_configured_channels()

    if dry_run:
        print(f"[DRY-RUN] 已配置通道: {', '.join(channels) if channels else '（未配置）'}")
        print(f"标题: {message['title']}")
        print(f"摘要: {message['summary']}")
        print(f"页面链接: {message['page_url'] or '（未设置 SITE_URL）'}")
        print("--- 正文 Markdown ---")
        print(message["content"])
        return 0

    if not channels:
        print(
            "警告: 未检测到任何微信推送配置，已跳过发送。\n"
            "请在 GitHub Secrets 中至少配置以下一组：\n"
            "  - WxPusher: WXPUSHER_APP_TOKEN + WXPUSHER_UIDS（或 WXPUSHER_TOPIC_IDS）\n"
            "  - Server酱: SERVERCHAN_SENDKEY\n"
            "  - PushPlus: PUSHPLUS_TOKEN"
        )
        return 0

    errors: list[str] = []
    for channel in channels:
        try:
            if channel == "wxpusher":
                send_wxpusher(
                    message,
                    app_token=os.environ["WXPUSHER_APP_TOKEN"].strip(),
                    uids=_parse_csv(os.getenv("WXPUSHER_UIDS", "")),
                    topic_ids=_parse_int_csv(os.getenv("WXPUSHER_TOPIC_IDS", "")),
                )
            elif channel == "serverchan":
                send_serverchan(
                    message,
                    sendkey=os.environ["SERVERCHAN_SENDKEY"].strip(),
                )
            elif channel == "pushplus":
                send_pushplus(
                    message,
                    token=os.environ["PUSHPLUS_TOKEN"].strip(),
                    topic=os.getenv("PUSHPLUS_TOPIC", "").strip(),
                )
            print(f"[成功] 已通过 {channel} 推送微信消息")
        except Exception as exc:
            err_msg = f"[失败] {channel}: {exc}"
            print(err_msg, file=sys.stderr)
            errors.append(err_msg)

    return 1 if errors else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="推送每日 RSS 精简导读到手机微信")
    parser.add_argument("--force", action="store_true", help="即使无新增文章也强制发送")
    parser.add_argument("--dry-run", action="store_true", help="仅打印消息内容，不实际调用接口")
    parser.add_argument("--site-url", type=str, default="", help="覆盖 SITE_URL 环境变量")
    args = parser.parse_args()

    sys.exit(run_notify(force=args.force, dry_run=args.dry_run, site_url=args.site_url))


if __name__ == "__main__":
    main()
