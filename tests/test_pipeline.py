"""Offline unit tests for daily-rss fetch, build, and notify pipeline."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts import build, fetch, notify


class TestFetchHelpers(unittest.TestCase):
    def test_strip_html_and_truncate(self) -> None:
        raw = "<p>Hello <b>World</b>!<script>alert(1)</script></p><style>.x{}</style><p>Second &amp; third.</p>"
        self.assertEqual(fetch.strip_html(raw), "Hello World! Second & third.")

        long_html = "<p>" + ("字" * 220) + "</p>"
        cleaned = fetch.strip_html(long_html, max_length=50)
        self.assertEqual(len(cleaned), 50)
        self.assertTrue(cleaned.endswith("…"))

    def test_sanitize_url_blocks_unsafe_schemes(self) -> None:
        self.assertEqual(fetch.sanitize_url("https://example.com/a"), "https://example.com/a")
        self.assertEqual(fetch.sanitize_url("http://example.com/b"), "http://example.com/b")
        self.assertEqual(fetch.sanitize_url("javascript:alert(1)"), "")
        self.assertEqual(fetch.sanitize_url("data:text/html,<script>"), "")
        self.assertEqual(fetch.sanitize_url("not-a-url"), "")

    def test_normalize_url_and_item_id_dedup(self) -> None:
        u1 = "https://Example.com/post/?utm_source=rss&utm_medium=feed&id=42"
        u2 = "https://example.com/post?id=42&spm=123"
        self.assertEqual(fetch.normalize_url(u1), fetch.normalize_url(u2))
        self.assertEqual(
            fetch.make_item_id("https://f.test/rss", "Title", u1),
            fetch.make_item_id("https://f.test/rss", "Different Title", u2),
        )

    def test_prune_old_archives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            for name in (
                "2026-11-28.json",  # older than 30 days from 2026-12-29
                "2026-11-29.json",  # older than 30 days (cutoff 2026-11-30)
                "2026-11-30.json",  # keep (day 30)
                "2026-12-29.json",  # keep (day 1)
                "notes.json",       # ignore non-date filename
            ):
                (data_dir / name).write_text("{}", encoding="utf-8")

            removed = fetch.prune_old_archives(data_dir, date(2026, 12, 29), retention_days=30)
            self.assertEqual(removed, ["2026-11-28.json", "2026-11-29.json"])
            remaining = sorted(p.name for p in data_dir.glob("*.json"))
            self.assertEqual(remaining, ["2026-11-30.json", "2026-12-29.json", "notes.json"])

    def test_run_fetch_cross_day_dedup_and_same_day_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            data_dir = root / "data"
            result_path = root / ".tmp_run_result.json"
            data_dir.mkdir()

            cfg_path.write_text(
                """
site:
  title: 测试日报
  timezone: Asia/Shanghai
  retention_days: 30
  lookback_hours: 24
categories:
  - name: 科技
    feeds:
      - name: DemoFeed
        url: https://example.com/rss.xml
        max_items: 10
""",
                encoding="utf-8",
            )

            now_utc = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)
            prior_id = fetch.make_item_id("https://example.com/rss.xml", "Old", "https://example.com/old")
            (data_dir / "2026-12-28.json").write_text(
                json.dumps(
                    {
                        "date": "2026-12-28",
                        "items": [{"id": prior_id, "title": "Old", "link": "https://example.com/old"}],
                    }
                ),
                encoding="utf-8",
            )

            today_existing_id = fetch.make_item_id(
                "https://example.com/rss.xml", "Existing", "https://example.com/existing"
            )
            (data_dir / "2026-12-29.json").write_text(
                json.dumps(
                    {
                        "date": "2026-12-29",
                        "items": [
                            {
                                "id": today_existing_id,
                                "title": "Existing",
                                "link": "https://example.com/existing",
                                "summary": "",
                                "source": "DemoFeed",
                                "category": "科技",
                                "published_at": "2026-12-29T07:00:00+08:00",
                                "published_display": "07:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Demo</title>
  <item>
    <title>Old</title>
    <link>https://example.com/old?utm_source=test</link>
    <pubDate>Tue, 29 Dec 2026 00:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Existing</title>
    <link>https://example.com/existing</link>
    <pubDate>Mon, 28 Dec 2026 23:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Brand New &amp; Shiny</title>
    <link>https://example.com/new</link>
    <description><![CDATA[<p>Fresh <b>summary</b></p>]]></description>
    <pubDate>Mon, 28 Dec 2026 23:30:00 GMT</pubDate>
  </item>
</channel></rss>"""

            mock_resp = MagicMock()
            mock_resp.content = rss_xml
            mock_resp.raise_for_status.return_value = None

            with patch("scripts.fetch.requests.get", return_value=mock_resp):
                result = fetch.run_fetch(
                    config_path=cfg_path,
                    data_dir=data_dir,
                    result_file=result_path,
                    now_utc=now_utc,
                )

            self.assertEqual(result["date"], "2026-12-29")
            self.assertEqual(result["new_count"], 1)
            self.assertEqual(result["total_today_count"], 2)
            self.assertEqual(result["new_items"][0]["title"], "Brand New & Shiny")
            self.assertEqual(result["new_items"][0]["summary"], "Fresh summary")


class TestBuildSite(unittest.TestCase):
    def test_build_outputs_and_xss_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            data_dir = root / "data"
            dist_dir = root / "dist"
            data_dir.mkdir()

            cfg_path.write_text(
                """
site:
  title: 安全测试日报
  timezone: Asia/Shanghai
categories:
  - name: 科技
    feeds: []
""",
                encoding="utf-8",
            )

            (data_dir / "2026-12-29.json").write_text(
                json.dumps(
                    {
                        "date": "2026-12-29",
                        "generated_at": "2026-12-29T08:00:00+08:00",
                        "total_count": 1,
                        "categories": ["科技"],
                        "failed_feeds": [],
                        "items": [
                            {
                                "id": "abc123",
                                "title": "<script>alert('xss')</script>",
                                "link": "https://example.com/safe",
                                "summary": "<img src=x onerror=alert(1)>",
                                "source": "TestSrc",
                                "category": "科技",
                                "published_at": "2026-12-29T07:30:00+08:00",
                                "published_display": "07:30",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            stats = build.build_site(
                config_path=cfg_path,
                data_dir=data_dir,
                dist_dir=dist_dir,
            )
            self.assertEqual(stats["days_built"], 1)
            self.assertTrue((dist_dir / "index.html").exists())
            self.assertTrue((dist_dir / "archive" / "2026-12-29.html").exists())
            self.assertTrue((dist_dir / "assets" / "style.css").exists())
            self.assertTrue((dist_dir / "assets" / "app.js").exists())
            self.assertTrue((dist_dir / "archive.json").exists())

            index_html = (dist_dir / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("<script>alert('xss')</script>", index_html)
            self.assertIn("&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;", index_html)
            self.assertNotIn("<img src=x onerror=alert(1)>", index_html)
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", index_html)

            archive_html = (dist_dir / "archive" / "2026-12-29.html").read_text(encoding="utf-8")
            self.assertIn("../assets/style.css", archive_html)
            self.assertIn("../assets/app.js", archive_html)


class TestNotify(unittest.TestCase):
    def setUp(self) -> None:
        self.site_cfg = {
            "title": "每日 RSS 日报",
            "notify_max_per_category": 2,
            "notify_max_total": 3,
        }
        self.payload = {
            "date": "2026-12-29",
            "new_count": 4,
            "failed_feeds": [{"name": "Broken", "error": "timeout"}],
            "new_items": [
                {"title": "A1 [tag]", "link": "https://a/1", "source": "S1", "category": "CatA"},
                {"title": "A2", "link": "https://a/2", "source": "S1", "category": "CatA"},
                {"title": "A3", "link": "https://a/3", "source": "S1", "category": "CatA"},
                {"title": "B1", "link": "https://b/1", "source": "S2", "category": "CatB"},
            ],
        }

    def test_compose_digest_respects_caps_and_links(self) -> None:
        msg = notify.compose_digest(self.payload, self.site_cfg, site_url="https://rss.example.com/")
        self.assertIn("2026-12-29", msg["title"])
        self.assertIn("更新 4 篇", msg["title"])
        self.assertEqual(msg["page_url"], "https://rss.example.com/archive/2026-12-29.html")
        self.assertIn("A1 ［tag］", msg["content"])
        self.assertIn("A2", msg["content"])
        self.assertNotIn("A3", msg["content"])  # per-category cap = 2
        self.assertIn("B1", msg["content"])     # total cap = 3
        self.assertIn("还有 1 篇", msg["content"])
        self.assertIn("1 个订阅源抓取失败", msg["content"])

    def test_skip_when_no_new_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            result_path = root / ".tmp_run_result.json"
            cfg_path.write_text("site:\n  title: Demo\ncategories: []\n", encoding="utf-8")
            result_path.write_text(
                json.dumps({"date": "2026-12-29", "new_count": 0, "new_items": []}),
                encoding="utf-8",
            )
            with patch("scripts.notify.requests.post") as mock_post:
                rc = notify.run_notify(
                    config_path=cfg_path,
                    run_result_file=result_path,
                    data_dir=root,
                )
            self.assertEqual(rc, 0)
            mock_post.assert_not_called()

    def test_adapters_endpoints_and_payloads(self) -> None:
        msg = notify.compose_digest(self.payload, self.site_cfg, site_url="https://rss.example.com")

        # WxPusher
        wx_resp = MagicMock()
        wx_resp.json.return_value = {"code": 1000, "msg": "处理成功"}
        wx_resp.raise_for_status.return_value = None
        with patch("scripts.notify.requests.post", return_value=wx_resp) as post:
            notify.send_wxpusher(msg, app_token="AT_x", uids=["UID_1"], topic_ids=[12])
            self.assertEqual(post.call_args.args[0], "https://wxpusher.zjiecode.com/api/send/message")
            self.assertEqual(post.call_args.kwargs["json"]["contentType"], 3)
            self.assertEqual(post.call_args.kwargs["json"]["uids"], ["UID_1"])
            self.assertEqual(post.call_args.kwargs["json"]["topicIds"], [12])

        # ServerChan Turbo
        sc_resp = MagicMock()
        sc_resp.json.return_value = {"code": 0, "message": "success"}
        sc_resp.raise_for_status.return_value = None
        with patch("scripts.notify.requests.post", return_value=sc_resp) as post:
            notify.send_serverchan(msg, sendkey="SCT123abc")
            self.assertEqual(post.call_args.args[0], "https://sctapi.ftqq.com/SCT123abc.send")

        # ServerChan 3 (SC3)
        with patch("scripts.notify.requests.post", return_value=sc_resp) as post:
            notify.send_serverchan(msg, sendkey="sctp9876tTOKEN")
            self.assertEqual(post.call_args.args[0], "https://9876.push.ft07.com/send/sctp9876tTOKEN.send")

        # PushPlus
        pp_resp = MagicMock()
        pp_resp.json.return_value = {"code": 200, "msg": "请求成功"}
        pp_resp.raise_for_status.return_value = None
        with patch("scripts.notify.requests.post", return_value=pp_resp) as post:
            notify.send_pushplus(msg, token="PP_tok", topic="grp1")
            self.assertEqual(post.call_args.args[0], "https://www.pushplus.plus/send")
            self.assertEqual(post.call_args.kwargs["json"]["template"], "markdown")
            self.assertEqual(post.call_args.kwargs["json"]["topic"], "grp1")

    def test_detect_configured_channels(self) -> None:
        self.assertEqual(notify.detect_configured_channels({}), [])
        self.assertEqual(
            notify.detect_configured_channels(
                {
                    "WXPUSHER_APP_TOKEN": "AT_1",
                    "WXPUSHER_UIDS": "UID_1",
                    "SERVERCHAN_SENDKEY": "SCT1",
                    "PUSHPLUS_TOKEN": "PP1",
                }
            ),
            ["wxpusher", "serverchan", "pushplus"],
        )


if __name__ == "__main__":
    unittest.main()
