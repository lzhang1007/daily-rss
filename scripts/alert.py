"""Send failure alerts to personal WeChat when a GitHub Actions workflow fails."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

from scripts.config import FEEDS_FILE, get_timezone, load_config
from scripts.notify import (
    _parse_csv,
    _parse_int_csv,
    detect_configured_channels,
    send_pushplus,
    send_serverchan,
    send_wxpusher,
)


def send_failure_alert(
    workflow: str,
    run_url: str = "",
    reason: str = "",
    *,
    dry_run: bool = False,
) -> int:
    try:
        cfg = load_config(FEEDS_FILE)
        local_tz = get_timezone(cfg)
        now_str = datetime.now(timezone.utc).astimezone(local_tz).strftime("%Y-%m-%d %H:%M")
    except Exception:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    title = f"🚨 [失败告警] {workflow} 运行异常"
    summary = f"{now_str} 工作流执行失败，请及时检查日志"[:100]
    lines = [
        f"- **工作流**：{workflow}",
        f"- **时间**：{now_str}",
    ]
    if reason:
        lines.append(f"- **原因**：{reason}")
    if run_url:
        lines.append(f"- **查看日志**：[点击打开 GitHub Actions 运行记录]({run_url})")
    message = {
        "title": title,
        "summary": summary,
        "content": "\n".join(lines),
        "page_url": run_url,
    }

    channels = detect_configured_channels()
    if dry_run:
        print(f"[DRY-RUN] 告警通道: {', '.join(channels) if channels else '（未配置）'}")
        print(f"标题: {title}")
        print(message["content"])
        return 0

    if not channels:
        print("跳过失败告警: 未配置 SERVERCHAN_SENDKEY / PUSHPLUS_TOKEN / WXPUSHER_*。")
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
            print(f"[成功] 已通过 {channel} 发送失败告警")
        except Exception as exc:
            err = f"[失败] 告警通道 {channel} 发送失败: {exc}"
            print(err, file=sys.stderr)
            errors.append(err)

    return 1 if errors else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="发送 GitHub Actions 失败告警到个人微信")
    parser.add_argument("--workflow", type=str, required=True, help="工作流名称")
    parser.add_argument("--run-url", type=str, default="", help="GitHub Actions 运行详情链接")
    parser.add_argument("--reason", type=str, default="", help="失败原因摘要")
    parser.add_argument("--dry-run", action="store_true", help="仅预览告警内容")
    args = parser.parse_args()

    sys.exit(
        send_failure_alert(
            workflow=args.workflow,
            run_url=args.run_url,
            reason=args.reason,
            dry_run=args.dry_run,
        )
    )


if __name__ == "__main__":
    main()
