"""Weekly RSS source health checker with historical failure stats and live HTTP probing."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import feedparser
import requests

from scripts import alert
from scripts.config import DATA_DIR, FEED_HEALTH_FILE, FEEDS_FILE, get_timezone, load_config

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
USER_AGENT = "Mozilla/5.0 (compatible; daily-rss-health/1.0; +https://github.com/lzhang1007/daily-rss)"


def _probe_feed(feed: dict[str, Any], category: str, timeout: int = 10) -> dict[str, Any]:
    url = str(feed.get("url") or "")
    name = str(feed.get("name") or "")
    t0 = time.monotonic()
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
            },
            timeout=timeout,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        status = getattr(resp, "status_code", 200)
        if isinstance(status, int) and status >= 400:
            return {
                "name": name,
                "category": category,
                "url": url,
                "live_ok": False,
                "http_status": status,
                "entries": 0,
                "latency_ms": latency_ms,
                "error": f"HTTP {status}",
            }
        parsed = feedparser.parse(getattr(resp, "content", b""))
        entries_count = len(parsed.get("entries") or [])
        if entries_count == 0 and parsed.get("bozo"):
            return {
                "name": name,
                "category": category,
                "url": url,
                "live_ok": False,
                "http_status": status if isinstance(status, int) else 200,
                "entries": 0,
                "latency_ms": latency_ms,
                "error": str(parsed.get("bozo_exception") or "RSS 解析失败")[:160],
            }
        return {
            "name": name,
            "category": category,
            "url": url,
            "live_ok": True,
            "http_status": status if isinstance(status, int) else 200,
            "entries": entries_count,
            "latency_ms": latency_ms,
            "error": "",
        }
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "name": name,
            "category": category,
            "url": url,
            "live_ok": False,
            "http_status": 0,
            "entries": 0,
            "latency_ms": latency_ms,
            "error": str(exc)[:180],
        }


def check_feeds_health(
    *,
    config_path: Path = FEEDS_FILE,
    data_dir: Path = DATA_DIR,
    days: int = 7,
    live: bool = True,
    timeout: int = 10,
) -> dict[str, Any]:
    """Check historical failure counts and optionally probe every feed live."""
    cfg = load_config(config_path)
    local_tz = get_timezone(cfg)
    checked_at = datetime.now(timezone.utc).astimezone(local_tz).isoformat()

    fail_days: Counter[str] = Counter()
    published_counts: Counter[str] = Counter()
    scanned_days = 0

    if data_dir.exists():
        day_files = sorted(
            (p for p in data_dir.glob("*.json") if DATE_FILE_RE.match(p.name)),
            reverse=True,
        )[: max(1, days)]
        for fp in day_files:
            try:
                payload = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            scanned_days += 1
            seen_fail_today: set[str] = set()
            for ff in payload.get("failed_feeds") or []:
                if isinstance(ff, dict) and ff.get("name"):
                    fname = str(ff["name"])
                    if fname not in seen_fail_today:
                        fail_days[fname] += 1
                        seen_fail_today.add(fname)
            for it in payload.get("items") or []:
                if isinstance(it, dict) and it.get("source"):
                    published_counts[str(it["source"])] += 1

    all_feeds: list[tuple[str, dict[str, Any]]] = []
    for cat in cfg.get("categories") or []:
        cat_name = str(cat.get("name") or "")
        for feed in cat.get("feeds") or []:
            all_feeds.append((cat_name, feed))

    live_results: dict[str, dict[str, Any]] = {}
    if live and all_feeds:
        max_workers = min(8, len(all_feeds))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_probe_feed, feed, cat_name, timeout): str(feed.get("name") or "")
                for cat_name, feed in all_feeds
            }
            for fut in as_completed(futures):
                fname = futures[fut]
                try:
                    live_results[fname] = fut.result()
                except Exception as exc:
                    live_results[fname] = {
                        "name": fname,
                        "live_ok": False,
                        "http_status": 0,
                        "entries": 0,
                        "latency_ms": 0,
                        "error": str(exc)[:180],
                    }

    entries_out: list[dict[str, Any]] = []
    summary = {"healthy": 0, "warn": 0, "dead": 0}
    for cat_name, feed in all_feeds:
        name = str(feed.get("name") or "")
        url = str(feed.get("url") or "")
        r_fail = int(fail_days.get(name, 0))
        r_pub = int(published_counts.get(name, 0))
        lr = live_results.get(name)

        if lr is not None:
            live_ok = bool(lr.get("live_ok"))
            http_status = int(lr.get("http_status") or 0)
            entry_count = int(lr.get("entries") or 0)
            latency_ms = int(lr.get("latency_ms") or 0)
            err = str(lr.get("error") or "")
        else:
            live_ok = None
            http_status = 0
            entry_count = 0
            latency_ms = 0
            err = ""

        if (live_ok is False) or (r_fail >= 3):
            status = "dead"
        elif (live_ok is True and (entry_count == 0 or latency_ms > 6000)) or (r_fail >= 1):
            status = "warn"
        else:
            status = "healthy"

        summary[status] += 1
        entries_out.append(
            {
                "name": name,
                "category": cat_name,
                "url": url,
                "status": status,
                "live_ok": live_ok,
                "http_status": http_status,
                "entries": entry_count,
                "latency_ms": latency_ms,
                "recent_fail_days": r_fail,
                "recent_published": r_pub,
                "error": err,
            }
        )

    rank = {"dead": 0, "warn": 1, "healthy": 2}
    entries_out.sort(key=lambda e: (rank.get(e["status"], 9), -e["recent_fail_days"], e["name"]))

    return {
        "checked_at": checked_at,
        "days_scanned": scanned_days,
        "live_checked": live,
        "total_feeds": len(entries_out),
        "summary": summary,
        "feeds": entries_out,
    }


def format_health_markdown(report: dict[str, Any]) -> str:
    """Format health report into a compact Markdown summary table."""
    s = report.get("summary") or {}
    lines = [
        f"### RSS 订阅源健康巡检（近 {report.get('days_scanned', 0)} 天）",
        "",
        f"- 总数：{report.get('total_feeds', 0)} ｜ 正常：{s.get('healthy', 0)} ｜ 预警：{s.get('warn', 0)} ｜ 异常：{s.get('dead', 0)}",
        "",
        "| 状态 | 订阅源 | 分类 | HTTP | 条目 | 耗时(ms) | 近7天失败 | 近7天收录 | 说明 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    icon_map = {"dead": "❌ 异常", "warn": "⚠️ 预警", "healthy": "✅ 正常"}
    for f in report.get("feeds") or []:
        st = icon_map.get(str(f.get("status")), str(f.get("status")))
        http_s = str(f["http_status"]) if f.get("http_status") else "-"
        ent_s = str(f["entries"]) if f.get("live_ok") is not None else "-"
        lat_s = str(f["latency_ms"]) if f.get("live_ok") is not None else "-"
        note = str(f.get("error") or "").replace("|", "/").replace("\n", " ")[:60]
        if not note and f.get("status") == "warn":
            if f.get("live_ok") is True and f.get("entries", 0) == 0:
                note = "当前无条目"
            elif f.get("latency_ms", 0) > 6000:
                note = "响应偏慢"
            elif f.get("recent_fail_days", 0) >= 1:
                note = f"近7天失败{f['recent_fail_days']}次"
        lines.append(
            f"| {st} | {f.get('name', '')} | {f.get('category', '')} | "
            f"{http_s} | {ent_s} | {lat_s} | {f.get('recent_fail_days', 0)} | "
            f"{f.get('recent_published', 0)} | {note} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="检查 RSS 订阅源健康状态并输出周检报告")
    parser.add_argument("--days", type=int, default=7, help="统计最近 N 天历史归档（默认 7）")
    parser.add_argument("--offline", action="store_true", help="跳过实时 HTTP 探测，仅分析历史归档")
    parser.add_argument("--dry-run", action="store_true", help="仅打印报告，不写入 data/feed-health.json")
    parser.add_argument("--alert-on-dead", action="store_true", help="存在异常源时尝试发送告警通知")
    args = parser.parse_args()

    report = check_feeds_health(days=args.days, live=not args.offline)
    md = format_health_markdown(report)
    print(md)

    if not args.dry_run:
        FEED_HEALTH_FILE.parent.mkdir(parents=True, exist_ok=True)
        FEED_HEALTH_FILE.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"[成功] 已写入健康报告: {FEED_HEALTH_FILE}")

    step_summary = (os.getenv("GITHUB_STEP_SUMMARY") or "").strip()
    if step_summary:
        try:
            with Path(step_summary).open("a", encoding="utf-8") as fh:
                fh.write(md + "\n")
        except OSError:
            pass

    dead_feeds = [f for f in report.get("feeds") or [] if f.get("status") == "dead"]
    if args.alert_on_dead and dead_feeds:
        names = "、".join(str(f.get("name") or "") for f in dead_feeds[:6])
        extra = f" 等 {len(dead_feeds)} 个源" if len(dead_feeds) > 6 else ""
        try:
            alert.send_failure_alert(
                workflow="RSS 源健康周检",
                reason=f"检测到异常订阅源：{names}{extra}",
            )
        except Exception as exc:
            print(f"[警告] 健康告警发送失败: {exc}", file=sys.stderr)

    sys.exit(0)


if __name__ == "__main__":
    main()
