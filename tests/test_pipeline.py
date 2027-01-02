"""Offline unit tests for daily-rss pipeline (fetch, ai, cover, weekly, alert, build, notify, wechat_mp)."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts import ai, alert, audio, build, config, cover, fetch, health, notify, picks, text_utils, trending, wechat_mp, weekly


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

    def test_matches_filters_include_and_exclude(self) -> None:
        self.assertTrue(fetch.matches_filters("Python 3.14 发布", "新特性总结", [], ["广告"]))
        self.assertFalse(fetch.matches_filters("【推广】买课程", "限时优惠", [], ["推广"]))
        self.assertTrue(fetch.matches_filters("LLM Inference", "Fast decoding", ["llm"], ["ad"]))
        self.assertFalse(fetch.matches_filters("CSS Grid", "Layout guide", ["llm"], []))

    def test_prune_old_archives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            for name in (
                "2026-11-28.json",
                "2026-11-29.json",
                "2026-11-30.json",
                "2026-12-29.json",
                "notes.json",
            ):
                (data_dir / name).write_text("{}", encoding="utf-8")

            removed = fetch.prune_old_archives(data_dir, date(2026, 12, 29), retention_days=30)
            self.assertEqual(removed, ["2026-11-28.json", "2026-11-29.json"])
            remaining = sorted(p.name for p in data_dir.glob("*.json"))
            self.assertEqual(remaining, ["2026-11-30.json", "2026-12-29.json", "notes.json"])

    def test_run_fetch_cross_day_dedup_merge_and_filter_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            data_dir = root / "data"
            result_path = root / ".tmp_run_result.json"
            data_dir.mkdir()

            cfg_path.write_text(
                """
site:
  title: 老张的每日书签
  timezone: Asia/Shanghai
  retention_days: 30
  lookback_hours: 24
  issue_start_date: "2026-12-29"
filters:
  exclude_keywords: ["广告"]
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
                        "ai_brief": {"tldr": ["保留导读"], "highlight_ids": [today_existing_id]},
                        "items": [
                            {
                                "id": today_existing_id,
                                "title": "Existing",
                                "title_zh": "已有译文",
                                "link": "https://example.com/existing",
                                "summary": "",
                                "source": "DemoFeed",
                                "category": "科技",
                                "published_at": "2026-12-29T07:00:00+08:00",
                                "published_display": "07:00",
                            }
                        ],
                    },
                    ensure_ascii=False,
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
    <title>\xe8\xbf\x99\xe6\x98\xaf\xe5\xb9\xbf\xe5\x91\x8a\xe6\x8e\xa8\xe5\xb9\xbf</title>
    <link>https://example.com/ad</link>
    <pubDate>Mon, 28 Dec 2026 23:45:00 GMT</pubDate>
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
            self.assertEqual(result["issue_number"], 1)
            self.assertEqual(result["new_count"], 1)
            self.assertEqual(result["total_today_count"], 2)
            self.assertEqual(result["filtered_count"], 1)
            self.assertEqual(result["ai_brief"]["tldr"], ["保留导读"])


class TestAIEnrichment(unittest.TestCase):
    def test_is_mostly_english_and_provider_detection(self) -> None:
        self.assertTrue(ai.is_mostly_english("Publishing Git repos with static site generators"))
        self.assertFalse(ai.is_mostly_english("阮一峰：本周科技爱好者周刊汇总"))
        self.assertFalse(ai.is_mostly_english("用 Python 3.14 打造更快的 RSS 工具"))

        self.assertIsNone(ai.detect_ai_provider({}))
        self.assertEqual(
            ai.detect_ai_provider({"DEEPSEEK_API_KEY": "sk-ds"})["provider"], "openai_compat"
        )
        self.assertEqual(
            ai.detect_ai_provider({"GEMINI_API_KEY": "gk-1"})["provider"], "gemini"
        )
        self.assertEqual(
            ai.detect_ai_provider({"GROQ_API_KEY": "gsk-1"})["base_url"],
            "https://api.groq.com/openai/v1",
        )
        self.assertEqual(
            ai.detect_ai_provider({"SILICONFLOW_API_KEY": "sf-1"})["base_url"],
            "https://api.siliconflow.cn/v1",
        )
        gh_cfg = ai.detect_ai_provider({"GITHUB_TOKEN": "ghs_test"})
        self.assertIsNotNone(gh_cfg)
        self.assertEqual(gh_cfg["base_url"], "https://models.github.ai/inference")
        self.assertEqual(gh_cfg["model"], "openai/gpt-4o-mini")

    def test_enrich_daily_openai_compat_and_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_path = root / "2026-12-29.json"
            run_result = root / ".tmp_run_result.json"
            payload = {
                "date": "2026-12-29",
                "items": [
                    {
                        "id": "id1",
                        "title": "New Open Source Model Released Today",
                        "summary": "Fast local inference benchmark results.",
                        "source": "HF",
                        "category": "AI 与前沿",
                    }
                ],
            }
            archive_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            run_result.write_text(
                json.dumps({"date": "2026-12-29", "new_items": payload["items"]}, ensure_ascii=False),
                encoding="utf-8",
            )

            # No key -> uses free translate fallback (mocked) gracefully
            with patch.dict(os.environ, {}, clear=True), patch(
                "scripts.ai.translate_text_to_zh",
                side_effect=lambda txt, **kw: "模拟中文译文",
            ):
                rc = ai.enrich_daily(data_dir=root, run_result_file=run_result)
            self.assertEqual(rc, 0)
            fb_saved = json.loads(archive_path.read_text(encoding="utf-8"))
            self.assertEqual(fb_saved["items"][0]["title_zh"], "模拟中文译文")
            self.assertEqual(fb_saved["items"][0]["summary_zh"], "模拟中文译文")

            # Reset for OpenAI-compat test
            archive_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            # OpenAI-compat batched summary + brief synthesis calls
            batch_resp = MagicMock()
            batch_resp.status_code = 200
            batch_resp.raise_for_status.return_value = None
            batch_resp.json.return_value = {
                "choices": [
                    {
                        "message": {
                            "content": '```json\n{"items":{"id1":{"title_zh":"新开源模型今日发布","summary_zh":"本地推理基准表现出色，显著降低端侧部署门槛。"}}}\n```'
                        }
                    }
                ]
            }
            brief_resp = MagicMock()
            brief_resp.status_code = 200
            brief_resp.raise_for_status.return_value = None
            brief_resp.json.return_value = {
                "choices": [
                    {
                        "message": {
                            "content": '{"tldr":["开源模型迎来新突破"],"highlight_ids":["id1"]}'
                        }
                    }
                ]
            }
            with patch.dict(
                os.environ,
                {"AI_API_KEY": "sk-test", "AI_BASE_URL": "https://api.deepseek.com/v1"},
                clear=True,
            ), patch("scripts.ai.requests.post", side_effect=[batch_resp, brief_resp]):
                rc = ai.enrich_daily(data_dir=root, run_result_file=run_result)
            self.assertEqual(rc, 0)
            saved = json.loads(archive_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["items"][0]["title_zh"], "新开源模型今日发布")
            self.assertEqual(
                saved["items"][0]["summary_zh"], "本地推理基准表现出色，显著降低端侧部署门槛。"
            )
            self.assertEqual(saved["ai_brief"]["highlight_ids"], ["id1"])

            # HTTP error -> degrade gracefully with exit 0
            with patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "gk-test"},
                clear=True,
            ), patch("scripts.ai.requests.post", side_effect=RuntimeError("boom")), patch(
                "scripts.ai.translate_text_to_zh", return_value=""
            ):
                rc = ai.enrich_daily(data_dir=root, run_result_file=run_result, force=True)
            self.assertEqual(rc, 0)


class TestCoverGenerator(unittest.TestCase):
    def test_generate_cover_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cover.png"
            cover.generate_cover(
                out,
                title="老张的每日书签",
                subtitle="TECH DISPATCH · 科技 / AI / 独立思考",
                badge_text="ISSUE #001 // 2026-12-29",
                stats_text="[ 27 ARTICLES ]  ·  news.lzhang.tech",
            )
            data = out.read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            w, h = struct.unpack(">II", data[16:24])
            self.assertEqual((w, h), (900, 383))


class TestWeeklyAndAlert(unittest.TestCase):
    def test_weekly_aggregation_prioritizes_highlights(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            data_dir = root / "data"
            weekly_dir = data_dir / "weekly"
            res_file = root / ".tmp_weekly_result.json"
            data_dir.mkdir()
            cfg_path.write_text(
                """
site:
  title: 老张的每日书签
  timezone: Asia/Shanghai
  weekly_max_items: 2
  weekly_retention_weeks: 2
categories:
  - name: 科技与开发
    feeds: []
  - name: AI 与前沿
    feeds: []
""",
                encoding="utf-8",
            )
            (data_dir / "2026-12-28.json").write_text(
                json.dumps(
                    {
                        "date": "2026-12-28",
                        "ai_brief": {"highlight_ids": ["h1"]},
                        "items": [
                            {"id": "h1", "title": "Must Read", "category": "AI 与前沿", "source": "HF", "published_at": "2026-12-28T07:00:00+08:00"},
                            {"id": "n1", "title": "Normal 1", "category": "科技与开发", "source": "SSPAI", "published_at": "2026-12-28T08:00:00+08:00"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "2026-12-29.json").write_text(
                json.dumps(
                    {
                        "date": "2026-12-29",
                        "items": [
                            {"id": "h1", "title": "Must Read", "category": "AI 与前沿", "source": "HF", "published_at": "2026-12-28T07:00:00+08:00"},
                            {"id": "n2", "title": "Normal 2", "category": "AI 与前沿", "source": "SW", "published_at": "2026-12-29T06:00:00+08:00"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                digest = weekly.build_weekly_digest(
                    days=7,
                    end_date_str="2026-12-29",
                    config_path=cfg_path,
                    data_dir=data_dir,
                    weekly_dir=weekly_dir,
                    result_file=res_file,
                )
            self.assertEqual(digest["days_covered"], 2)
            self.assertEqual(digest["source_total_count"], 3)
            self.assertEqual(digest["total_count"], 2)
            self.assertEqual(digest["items"][0]["id"], "h1")
            self.assertTrue((weekly_dir / f"{digest['week']}.json").exists())

    def test_failure_alert_routing_and_skip(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch("scripts.alert.send_serverchan") as sc:
            self.assertEqual(alert.send_failure_alert("Daily RSS"), 0)
            sc.assert_not_called()

        with patch.dict(os.environ, {"SERVERCHAN_SENDKEY": "SCT999"}, clear=True), patch(
            "scripts.alert.send_serverchan"
        ) as sc:
            self.assertEqual(
                alert.send_failure_alert("Daily RSS", run_url="https://github.com/a/b/actions/runs/1"),
                0,
            )
            sc.assert_called_once()
            self.assertIn("失败告警", sc.call_args.args[0]["title"])


class TestBuildSite(unittest.TestCase):
    def test_build_daily_and_weekly_with_xss_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            data_dir = root / "data"
            weekly_dir = data_dir / "weekly"
            dist_dir = root / "dist"
            weekly_dir.mkdir(parents=True)

            cfg_path.write_text(
                """
site:
  title: 老张的每日书签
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
                        "issue_number": 1,
                        "generated_at": "2026-12-29T08:00:00+08:00",
                        "total_count": 1,
                        "filtered_count": 2,
                        "categories": ["科技"],
                        "failed_feeds": [],
                        "ai_brief": {"tldr": ["今日信号一"], "highlight_ids": ["abc123"], "model": "test-model"},
                        "items": [
                            {
                                "id": "abc123",
                                "title": "<script>alert('xss')</script>",
                                "title_zh": "中文安全标题",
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
            (weekly_dir / "2026-W53.json").write_text(
                json.dumps(
                    {
                        "week": "2026-W53",
                        "date_range": "12.23 – 12.29",
                        "days_covered": 1,
                        "source_total_count": 1,
                        "total_count": 1,
                        "categories": ["科技"],
                        "highlight_ids": ["abc123"],
                        "weekly_brief": {
                            "theme_title": "年末技术盘点",
                            "intro": "本周导读",
                            "trends": ["趋势 A"],
                            "top_picks": [{"id": "abc123", "reason": "值得精读"}],
                        },
                        "items": [
                            {
                                "id": "abc123",
                                "title": "Weekly Item",
                                "title_zh": "周刊条目",
                                "link": "https://example.com/safe",
                                "summary": "摘要",
                                "source": "TestSrc",
                                "category": "科技",
                                "source_date": "2026-12-29",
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
                weekly_dir=weekly_dir,
                dist_dir=dist_dir,
            )
            self.assertEqual(stats["days_built"], 1)
            self.assertEqual(stats["weeklies_built"], 1)
            self.assertTrue((dist_dir / "index.html").exists())
            self.assertTrue((dist_dir / "archive" / "2026-12-29.html").exists())
            self.assertTrue((dist_dir / "weekly" / "index.html").exists())
            self.assertTrue((dist_dir / "weekly" / "2026-W53.html").exists())
            self.assertTrue((dist_dir / "assets" / "og-cover.png").exists())
            self.assertTrue((dist_dir / "search-index.json").exists())
            self.assertTrue((dist_dir / "rss.xml").exists())

            search_idx = json.loads((dist_dir / "search-index.json").read_text(encoding="utf-8"))
            self.assertEqual(len(search_idx), 1)
            self.assertEqual(search_idx[0]["t"], "中文安全标题")

            rss_root = ET.fromstring((dist_dir / "rss.xml").read_text(encoding="utf-8"))
            self.assertEqual(rss_root.tag, "rss")
            rss_items = rss_root.findall("./channel/item")
            self.assertEqual(len(rss_items), 1)
            self.assertEqual(rss_items[0].findtext("title"), "中文安全标题")

            index_html = (dist_dir / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("<script>alert('xss')</script>", index_html)
            self.assertIn("&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;", index_html)
            self.assertIn("今日核心信号", index_html)
            self.assertIn("今日三条重大新闻推荐", index_html)
            self.assertIn("translate-toggle", index_html)
            self.assertIn("bilingual-box", index_html)
            self.assertIn("中文安全标题", index_html)
            self.assertIn("★ 今日必读", index_html)
            self.assertIn("card-summary-text", index_html)
            self.assertNotIn('<details class="card-summary">', index_html)


class TestNotify(unittest.TestCase):
    def setUp(self) -> None:
        self.site_cfg = {
            "title": "老张的每日书签",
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
        msg = notify.compose_digest(self.payload, self.site_cfg, site_url="https://news.lzhang.tech/")
        self.assertIn("2026-12-29", msg["title"])
        self.assertIn("更新 4 篇", msg["title"])
        self.assertEqual(msg["page_url"], "https://news.lzhang.tech/archive/2026-12-29.html")
        self.assertIn("A1 ［tag］", msg["content"])
        self.assertNotIn("A3", msg["content"])
        self.assertIn("B1", msg["content"])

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
        msg = notify.compose_digest(self.payload, self.site_cfg, site_url="https://news.lzhang.tech")

        wx_resp = MagicMock()
        wx_resp.json.return_value = {"code": 1000, "msg": "处理成功"}
        wx_resp.raise_for_status.return_value = None
        with patch("scripts.notify.requests.post", return_value=wx_resp) as post:
            notify.send_wxpusher(msg, app_token="AT_x", uids=["UID_1"], topic_ids=[12])
            self.assertEqual(post.call_args.args[0], "https://wxpusher.zjiecode.com/api/send/message")

        sc_resp = MagicMock()
        sc_resp.json.return_value = {"code": 0, "message": "success"}
        sc_resp.raise_for_status.return_value = None
        with patch("scripts.notify.requests.post", return_value=sc_resp) as post:
            notify.send_serverchan(msg, sendkey="SCT123abc")
            self.assertEqual(post.call_args.args[0], "https://sctapi.ftqq.com/SCT123abc.send")

        with patch("scripts.notify.requests.post", return_value=sc_resp) as post:
            notify.send_serverchan(msg, sendkey="sctp9876tTOKEN")
            self.assertEqual(post.call_args.args[0], "https://9876.push.ft07.com/send/sctp9876tTOKEN.send")

        pp_resp = MagicMock()
        pp_resp.json.return_value = {"code": 200, "msg": "请求成功"}
        pp_resp.raise_for_status.return_value = None
        with patch("scripts.notify.requests.post", return_value=pp_resp) as post:
            notify.send_pushplus(msg, token="PP_tok", topic="grp1")
            self.assertEqual(post.call_args.args[0], "https://www.pushplus.plus/send")


class TestWeChatMP(unittest.TestCase):
    def setUp(self) -> None:
        self.site_cfg = {
            "title": "老张的每日书签",
            "subtitle": "TECH DISPATCH · 科技 / AI / 独立思考",
            "wechat_author": "老张",
            "wechat_max_per_category": 2,
            "wechat_max_total": 3,
            "issue_start_date": "2026-12-29",
        }
        self.payload = {
            "date": "2026-12-29",
            "issue_number": 1,
            "new_count": 4,
            "filtered_count": 3,
            "failed_feeds": [],
            "ai_brief": {
                "tldr": ["核心信号一", "核心信号二"],
                "highlight_ids": ["a1"],
            },
            "new_items": [
                {
                    "id": "a1",
                    "title": "<script>alert(1)</script> Open Source",
                    "title_zh": "开源项目新突破",
                    "link": "https://a.example/1",
                    "summary": "English summary",
                    "summary_zh": "中文摘要内容",
                    "source": "Src1",
                    "category": "CatA",
                    "published_display": "08:00",
                },
                {
                    "id": "a2",
                    "title": "A2",
                    "link": "https://a.example/2",
                    "summary": "S2",
                    "source": "Src1",
                    "category": "CatA",
                    "published_display": "07:30",
                },
                {
                    "id": "a3",
                    "title": "A3",
                    "link": "https://a.example/3",
                    "summary": "S3",
                    "source": "Src1",
                    "category": "CatA",
                    "published_display": "07:00",
                },
                {
                    "id": "b1",
                    "title": "B1",
                    "link": "https://b.example/1",
                    "summary": "S4",
                    "source": "Src2",
                    "category": "CatB",
                    "published_display": "06:30",
                },
            ],
        }

    def test_tech_dispatch_template_and_escaping(self) -> None:
        article = wechat_mp.compose_wechat_article(
            self.payload,
            self.site_cfg,
            site_url="https://news.lzhang.tech/",
            thumb_media_id="THUMB_1",
        )
        self.assertLessEqual(len(article["title"]), 30)
        self.assertLessEqual(len(article["author"]), 8)
        self.assertLessEqual(len(article["digest"]), 120)
        self.assertIn("#001 · 2026-12-29", article["content"])
        self.assertIn("今日核心信号", article["content"])
        self.assertIn("今日三大焦点", article["content"])
        self.assertIn("★ 必读", article["content"])
        self.assertIn("开源项目新突破", article["content"])
        self.assertNotIn("<table", article["content"].lower())
        self.assertNotIn("25%", article["content"])
        self.assertNotIn("50%", article["content"])
        self.assertNotIn("dispatch", article["content"])
        self.assertNotIn("$ open", article["content"])
        self.assertNotIn("<script>", article["content"])
        self.assertIn("另有 1 篇可在完整版查看", article["content"])
        self.assertIn("AI 辅助整理", article["content"])
        self.assertIn("不构成任何投资建议", article["content"])
        self.assertNotIn("点个「在看」", article["content"])
        self.assertNotIn("A3", article["content"])

    def test_token_error_hints_and_utf8_json(self) -> None:
        resp_40164 = MagicMock()
        resp_40164.json.return_value = {"errcode": 40164, "errmsg": "invalid ip 1.2.3.4"}
        resp_40164.raise_for_status.return_value = None
        with patch("scripts.wechat_mp.requests.post", return_value=resp_40164):
            with self.assertRaises(RuntimeError) as ctx:
                wechat_mp.get_stable_access_token("id", "sec")
            self.assertIn("IP 白名单", str(ctx.exception))

        draft_resp = MagicMock()
        draft_resp.json.return_value = {"media_id": "DRAFT_ID"}
        draft_resp.raise_for_status.return_value = None
        with patch("scripts.wechat_mp.requests.post", return_value=draft_resp) as post:
            article = wechat_mp.compose_wechat_article(
                self.payload, self.site_cfg, site_url="https://news.lzhang.tech"
            )
            wechat_mp.create_draft("TOKEN_X", article)
            decoded = post.call_args.kwargs["data"].decode("utf-8")
            self.assertIn("老张的每日书签", decoded)

    def test_dynamic_cover_and_weekly_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            weekly_res = root / ".tmp_weekly_result.json"
            cfg_path.write_text("site:\n  title: 老张的每日书签\ncategories: []\n", encoding="utf-8")
            weekly_res.write_text(
                json.dumps(
                    {
                        "week": "2026-W53",
                        "date_range": "12.23 – 12.29",
                        "days_covered": 7,
                        "source_total_count": 30,
                        "total_count": 1,
                        "weekly_brief": {
                            "theme_title": "年末盘点",
                            "intro": "本周汇总",
                            "trends": ["趋势 1"],
                            "top_picks": [{"id": "w1", "reason": "精选理由"}],
                        },
                        "items": [
                            {
                                "id": "w1",
                                "title": "Weekly Best",
                                "link": "https://w.example/1",
                                "summary": "Good read",
                                "source": "HF",
                                "category": "AI 与前沿",
                                "source_date": "2026-12-28",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            def make_resp(data: dict) -> MagicMock:
                m = MagicMock()
                m.json.return_value = data
                m.raise_for_status.return_value = None
                return m

            env = {
                "WECHAT_MP_APPID": "wx1",
                "WECHAT_MP_APPSECRET": "sec1",
                "WECHAT_MP_API_BASE": "https://wx-api.lzhang.tech:8443",
                "WECHAT_MP_DYNAMIC_COVER": "true",
                "SITE_URL": "https://news.lzhang.tech",
            }
            with patch.dict(os.environ, env, clear=True), patch(
                "scripts.wechat_mp.requests.post",
                side_effect=[
                    make_resp({"access_token": "TOK"}),
                    make_resp({"media_id": "DYN_COVER"}),
                    make_resp({"media_id": "WEEKLY_DRAFT"}),
                ],
            ) as post:
                rc = wechat_mp.run_publish(
                    kind="weekly",
                    mode="draft",
                    config_path=cfg_path,
                    weekly_result_file=weekly_res,
                    weekly_dir=root,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(post.call_count, 3)
            self.assertIn("/cgi-bin/material/add_material", post.call_args_list[1].args[0])
            sent = json.loads(post.call_args_list[2].kwargs["data"].decode("utf-8"))
            self.assertIn("周刊 2026-W53", sent["articles"][0]["content"])
            self.assertIn("精选理由", sent["articles"][0]["content"])


class TestTop3Upgrades(unittest.TestCase):
    def test_editor_picks_parse_form_plain_and_skip_pr(self) -> None:
        self.assertEqual(picks.parse_repo_slug("https://github.com/lzhang1007/daily-rss"), "lzhang1007/daily-rss")
        now = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)

        # Skip PR
        self.assertIsNone(picks.parse_issue_pick({"number": 1, "pull_request": {}, "body": "https://a.com"}))

        # Parse GitHub Issue Form
        form_issue = {
            "number": 7,
            "title": "[Pick] 超棒的架构文章",
            "body": "### 文章链接\nhttps://example.com/arch?utm_source=x\n\n### 老张点评\n讲透了缓存失效。\n\n### 推荐分类\n科技与开发",
        }
        parsed = picks.parse_issue_pick(form_issue, now_utc=now)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["is_editor_pick"])
        self.assertEqual(parsed["title"], "超棒的架构文章")
        self.assertEqual(parsed["editor_note"], "讲透了缓存失效。")
        self.assertEqual(parsed["category"], "科技与开发")
        self.assertEqual(parsed["issue_number_ref"], 7)

        # Close consumed picks calls comment + patch
        ok_resp = MagicMock()
        ok_resp.raise_for_status.return_value = None
        with patch("scripts.picks.requests.post", return_value=ok_resp) as post, patch(
            "scripts.picks.requests.patch", return_value=ok_resp
        ) as patch_req:
            closed = picks.close_consumed_picks("lzhang1007/daily-rss", [7], 1, "2026-12-29", "tok")
        self.assertEqual(closed, [7])
        post.assert_called_once()
        patch_req.assert_called_once()

    def test_github_trending_html_parser(self) -> None:
        sample_html = """
        <article class="Box-row">
          <h2 class="h3 lh-condensed">
            <a href="/coolorg/awesome-ai">coolorg / awesome-ai</a>
          </h2>
          <p class="col-9 color-fg-muted my-1 pr-4">Fast local LLM runtime in Rust.</p>
          <span itemprop="programmingLanguage">Rust</span>
          <span class="d-inline-block float-sm-right">1,234 stars today</span>
        </article>
        """
        repos = trending.parse_trending_html(sample_html, max_items=5)
        self.assertEqual(len(repos), 1)
        self.assertEqual(repos[0]["repo"], "coolorg/awesome-ai")
        self.assertEqual(repos[0]["language"], "Rust")
        self.assertEqual(repos[0]["stars_today"], "1,234")

    def test_hot_topic_clustering_preserves_editor_picks(self) -> None:
        items = [
            {
                "id": "ep1",
                "title": "coolorg/awesome-ai review",
                "link": "https://github.com/coolorg/awesome-ai",
                "summary": "My personal pick",
                "source": "主理人推荐",
                "is_editor_pick": True,
                "published_at": "2026-12-29T07:00:00+08:00",
            },
            {
                "id": "hn1",
                "title": "coolorg/awesome-ai — Fast Rust LLM",
                "link": "https://github.com/coolorg/awesome-ai",
                "summary": "Very detailed benchmark summary from HN discussion.",
                "source": "Hacker News Best",
                "published_at": "2026-12-29T06:00:00+08:00",
            },
            {
                "id": "gt1",
                "title": "coolorg/awesome-ai",
                "link": "https://github.com/coolorg/awesome-ai",
                "summary": "Short",
                "source": "GitHub Trending",
                "published_at": "2026-12-29T07:30:00+08:00",
            },
        ]
        clustered, merged = fetch.cluster_hot_topics(items)
        self.assertEqual(merged, 1)
        self.assertEqual(len(clustered), 2)
        self.assertTrue(clustered[0]["is_editor_pick"])
        self.assertTrue(clustered[1]["is_hot_topic"])
        self.assertEqual(clustered[1]["related_sources"][0]["source"], "GitHub Trending")

    def test_wechat_renders_editor_pick_and_hot_topic(self) -> None:
        site_cfg = {"title": "老张的每日书签", "wechat_author": "老张", "issue_start_date": "2026-12-29"}
        payload = {
            "date": "2026-12-29",
            "issue_number": 1,
            "new_count": 2,
            "clustered_count": 1,
            "new_items": [
                {
                    "id": "ep1",
                    "title": "主理人精选 <script>x</script>",
                    "link": "https://example.com/pick",
                    "editor_note": "今天最值得读的一篇",
                    "source": "主理人推荐",
                    "category": "主理人私藏",
                    "is_editor_pick": True,
                },
                {
                    "id": "ht1",
                    "title": "Hot Release",
                    "link": "https://example.com/hot",
                    "summary": "Big news",
                    "source": "Hacker News Best",
                    "category": "开源热榜",
                    "is_hot_topic": True,
                    "related_sources": [{"source": "GitHub Trending", "title": "Hot", "link": "https://github.com/a/b"}],
                },
            ],
        }
        art = wechat_mp.compose_wechat_article(payload, site_cfg, site_url="https://news.lzhang.tech")
        self.assertIn("📌 主理人特别推荐", art["content"])
        self.assertIn("老张点评：今天最值得读的一篇", art["content"])
        self.assertIn("2源热议", art["content"])
        self.assertNotIn("<table", art["content"].lower())
        self.assertNotIn("<script>x</script>", art["content"])

    def test_simplified_conversion_and_40_item_wechat_budget(self) -> None:
        self.assertEqual(text_utils.to_simplified("台灣與國際經濟觀察"), "台湾与国际经济观察")
        self.assertEqual(text_utils.to_simplified("Pure ASCII Title"), "Pure ASCII Title")

        items_40 = []
        for i in range(10):
            items_40.append({
                "id": f"p{i}",
                "title": f"Global Policy Update {i}",
                "title_zh": f"国际时政重大动态第 {i} 条",
                "summary_zh": "这是关于国际关系与地缘局势的重要进展，各方正在评估后续政策走向与经济影响。" * 2,
                "source": "BBC 中文",
                "category": "时政要闻",
            })
        for i in range(10):
            items_40.append({
                "id": f"f{i}",
                "title": f"Market Analysis {i}",
                "title_zh": f"全球财经市场解读第 {i} 条",
                "summary_zh": "受央行利率预期与通胀数据影响，主要股指与债市出现明显波动，机构建议关注流动性变化。" * 2,
                "source": "CNBC Finance",
                "category": "财经洞察",
            })
        for i in range(20):
            items_40.append({
                "id": f"t{i}",
                "title": f"AI Engineering Breakthrough {i}",
                "title_zh": f"科技前沿与开源突破第 {i} 条",
                "summary_zh": "新一代开源模型与工具链显著提升了推理效率，降低了中小团队本地部署成本。" * 2,
                "source": "OpenAI News",
                "category": "科技与前沿",
            })
        payload = {
            "date": "2026-12-30",
            "issue_number": 2,
            "new_count": 40,
            "categories": ["时政要闻", "财经洞察", "科技与前沿"],
            "ai_brief": {
                "tldr": ["国际局势升温", "利率预期分化", "开源推理提速"],
                "highlight_ids": ["p0", "f0", "t0"],
                "major_news": [
                    {"id": "p0", "title": "重磅时政一", "summary": "概要一", "reason": "影响全局"},
                    {"id": "f0", "title": "重磅财经二", "summary": "概要二", "reason": "市场焦点"},
                    {"id": "t0", "title": "重磅科技三", "summary": "概要三", "reason": "技术拐点"},
                ],
            },
            "new_items": items_40,
        }
        art = wechat_mp.compose_wechat_article(
            payload,
            {"title": "老张的每日书签", "wechat_author": "老张", "wechat_max_per_category": 20, "wechat_max_total": 40},
            site_url="https://news.lzhang.tech",
        )
        self.assertNotIn("<table", art["content"].lower())
        self.assertLessEqual(len(art["content"]), 19500)
        self.assertIn("今日三大焦点", art["content"])
        self.assertIn("重磅时政一", art["content"])
        self.assertIn("重磅财经二", art["content"])
        self.assertIn("重磅科技三", art["content"])
        self.assertNotIn("25%", art["content"])
        self.assertNotIn("50%", art["content"])
        self.assertNotIn("未响应", art["content"])
        self.assertNotIn("抓取失败", art["content"])

    def test_wechat_loads_full_archive_even_on_small_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "2026-12-30.json"
            run_res = root / ".tmp_run_result.json"
            archive.write_text(
                json.dumps(
                    {
                        "date": "2026-12-30",
                        "issue_number": 2,
                        "categories": ["时政要闻"],
                        "items": [
                            {"id": f"i{i}", "title": f"条目 {i}", "summary": "中文内容说明", "source": "BBC", "category": "时政要闻"}
                            for i in range(10)
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            run_res.write_text(
                json.dumps({"date": "2026-12-30", "new_count": 1, "new_items": [{"id": "i0"}]}),
                encoding="utf-8",
            )
            loaded = wechat_mp._load_full_daily_payload(run_result_file=run_res, data_dir=root, force=False)
            self.assertEqual(loaded["new_count"], 10)
            self.assertEqual(len(loaded["new_items"]), 10)

    def test_quota_hydration_and_strict_category_order(self) -> None:
        self.assertTrue(fetch.is_weak_summary(""))
        self.assertTrue(fetch.is_weak_summary("Article URL: https://x.com Comments URL: https://news.ycombinator.com Points: 120"))
        self.assertEqual(
            fetch.sanitize_summary("Article URL: https://x.com Comments URL: https://news.ycombinator.com"),
            "",
        )
        html_doc = (
            '<html><head><meta property="og:description" content="OpenAI announced a new efficient model."></head>'
            '<body><p>This is a detailed paragraph explaining the architecture, benchmark gains, and pricing cuts.</p></body></html>'
        )
        excerpt = fetch.extract_page_excerpt(html_doc)
        self.assertIn("OpenAI announced", excerpt)
        self.assertIn("benchmark gains", excerpt)

        cfg_cats = [
            {"name": "时政要闻", "quota": 2},
            {"name": "财经洞察", "quota": 2},
            {"name": "科技与前沿", "quota": 3},
        ]
        raw_items = [
            {"id": "p1", "category": "时政要闻", "source": "BBC", "summary": "ok" * 30, "published_at": "2026-12-30T07:00:00+08:00"},
            {"id": "p2", "category": "时政要闻", "source": "BBC", "summary": "ok" * 30, "published_at": "2026-12-30T06:00:00+08:00"},
            {"id": "p3", "category": "时政要闻", "source": "NPR", "summary": "ok" * 30, "published_at": "2026-12-30T05:00:00+08:00"},
            {"id": "f1", "category": "财经洞察", "source": "CNBC", "summary": "ok" * 30, "published_at": "2026-12-30T07:00:00+08:00"},
            {"id": "f2", "category": "财经洞察", "source": "FT", "summary": "ok" * 30, "published_at": "2026-12-30T06:00:00+08:00"},
            {"id": "f3", "category": "财经洞察", "source": "FT", "summary": "ok" * 30, "published_at": "2026-12-30T05:00:00+08:00"},
            {"id": "t1", "category": "科技与前沿", "source": "Google", "summary": "ok" * 30, "published_at": "2026-12-30T07:00:00+08:00"},
            {"id": "t2", "category": "科技与前沿", "source": "OpenAI", "summary": "ok" * 30, "published_at": "2026-12-30T06:00:00+08:00"},
            {"id": "t3", "category": "科技与前沿", "source": "NVIDIA", "summary": "ok" * 30, "published_at": "2026-12-30T05:00:00+08:00"},
            {"id": "t4", "category": "科技与前沿", "source": "TechCrunch", "summary": "ok" * 30, "published_at": "2026-12-30T04:00:00+08:00"},
        ]
        selected = fetch.select_by_category_quota(raw_items, cfg_cats)
        self.assertEqual(len(selected), 7)
        # Source diversity picked 1 BBC + 1 NPR for 时政要闻
        pol_sources = {x["source"] for x in selected if x["category"] == "时政要闻"}
        self.assertEqual(pol_sources, {"BBC", "NPR"})

        # WeChat preserves strict 时政要闻 → 财经洞察 → 科技与前沿 order
        wechat_payload = {
            "date": "2026-12-30",
            "issue_number": 2,
            "new_count": 3,
            "categories": ["时政要闻", "财经洞察", "科技与前沿"],
            "new_items": [
                {"id": "t1", "title": "Tech News", "category": "科技与前沿", "source": "OpenAI", "summary_zh": "科技摘要"},
                {"id": "f1", "title": "Finance News", "category": "财经洞察", "source": "CNBC", "summary_zh": "财经摘要"},
                {"id": "p1", "title": "World News", "category": "时政要闻", "source": "BBC", "summary_zh": "时政摘要"},
            ],
        }
        art = wechat_mp.compose_wechat_article(wechat_payload, {"title": "老张的每日书签", "wechat_author": "老张"})
        pos_pol = art["content"].find("01 · 时政要闻")
        pos_fin = art["content"].find("02 · 财经洞察")
        pos_tech = art["content"].find("03 · 科技与前沿")
        self.assertTrue(0 < pos_pol < pos_fin < pos_tech)

    def test_smart_truncate_and_clean_summary_noise(self) -> None:
        nyt = (
            "分析认为，超级大国应将世界划分为各自控制区域的想法或为北京加大对台施压提供更多空间。"
            " The New York Times 周一，哈瓦那一处古巴海军基地遭到美国打击后冒起滚滚浓烟。"
        )
        self.assertEqual(
            text_utils.clean_summary_noise(nyt),
            "分析认为，超级大国应将世界划分为各自控制区域的想法或为北京加大对台施压提供更多空间。",
        )

        reuters = (
            "特朗普的言论也与习近平推动的议程一致。"
            " Ann Wang/Reuters 台北的天际线。"
        )
        self.assertEqual(
            text_utils.clean_summary_noise(reuters),
            "特朗普的言论也与习近平推动的议程一致。",
        )

        wp = "When DNS failed, root cause was unclear. The post Re-architecting GitHub's DNS appeared first on The GitHub Blog."
        self.assertEqual(
            text_utils.clean_summary_noise(wp),
            "When DNS failed, root cause was unclear.",
        )

        zh_long = "这是一条非常完整的新闻陈述句，说明了核心事件与影响。紧接着是第二句补充说明，包含很多额外的背景细节与后续展望。"
        trunc_zh = text_utils.smart_truncate(zh_long, 35)
        self.assertTrue(trunc_zh.endswith("。"))
        self.assertLessEqual(len(trunc_zh), 35)

        en_long = "UN Secretary General accused the US of breaching international law with the strike in Havana today."
        trunc_en = text_utils.smart_truncate(en_long, 68)
        self.assertTrue(trunc_en.endswith("…"))
        self.assertNotIn("strik…", trunc_en)
        self.assertNotIn("breachin…", trunc_en)
        self.assertLessEqual(len(trunc_en), 68)

    def test_ai_deepseek_upgrades_fallback_and_edge_batch_mock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "2026-12-30.json"
            run_res = root / ".tmp_run_result.json"
            archive.write_text(
                json.dumps(
                    {
                        "date": "2026-12-30",
                        "issue_number": 2,
                        "categories": ["时政要闻"],
                        "items": [
                            {
                                "id": "it1",
                                "title": "US defends attack on Cuba at UN",
                                "title_zh": "机器翻译旧标题",
                                "summary": "UN accused US of breaching law.",
                                "summary_zh": "机器翻译旧摘要",
                                "ai_source": "translate_fallback",
                                "source": "BBC World",
                                "category": "时政要闻",
                            }
                        ],
                        "ai_brief": {"tldr": [], "highlight_ids": [], "major_news": [], "model": "edge-translate"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            run_res.write_text(
                json.dumps(
                    {
                        "date": "2026-12-30",
                        "new_count": 1,
                        "new_items": [{"id": "it1"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            mock_batch_resp = MagicMock(status_code=200)
            mock_batch_resp.json.return_value = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "items": {
                                        "it1": {
                                            "title_zh": "美国在联合国为打击古巴行动辩护",
                                            "summary_zh": "联合国秘书长指责美国打击古巴违反国际法，中俄在紧急会议上提出严厉批评。",
                                        }
                                    }
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            }
            mock_brief_resp = MagicMock(status_code=200)
            mock_brief_resp.json.return_value = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "tldr": ["联合国紧急会议聚焦美古冲突。"],
                                    "highlight_ids": ["it1"],
                                    "major_news": [
                                        {
                                            "id": "it1",
                                            "title": "美国在联合国为打击古巴行动辩护",
                                            "summary": "中俄在紧急会议上提出严厉批评，联合国秘书长指其违反国际法。",
                                            "reason": "影响西半球局势",
                                        }
                                    ],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            }

            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test-key"}, clear=True):
                with patch(
                    "scripts.ai.requests.post",
                    side_effect=[mock_batch_resp, mock_brief_resp, mock_brief_resp],
                ) as mock_post:
                    rc = ai.enrich_daily(
                        target_date="2026-12-30",
                        data_dir=root,
                        run_result_file=run_res,
                    )
            self.assertEqual(rc, 0)
            self.assertEqual(mock_post.call_count, 3)
            updated = json.loads(archive.read_text(encoding="utf-8"))
            self.assertEqual(updated["items"][0]["title_zh"], "美国在联合国为打击古巴行动辩护")
            self.assertEqual(updated["items"][0]["ai_source"], "deepseek-chat")
            self.assertEqual(updated["ai_brief"]["model"], "deepseek-chat")
            self.assertEqual(len(updated["ai_brief"]["major_news"]), 1)

            updated_run = json.loads(run_res.read_text(encoding="utf-8"))
            self.assertEqual(updated_run["new_items"][0]["ai_source"], "deepseek-chat")

        # Edge batch translation mock
        mock_auth = MagicMock(status_code=200, text="jwt-token")
        mock_auth.raise_for_status.return_value = None
        mock_edge = MagicMock(status_code=200)
        mock_edge.raise_for_status.return_value = None
        mock_edge.json.return_value = [
            {"translations": [{"text": "全球市场动态"}]},
            {"translations": [{"text": "开源模型性能提升"}]},
        ]
        with patch("scripts.ai.requests.get", return_value=mock_auth), patch(
            "scripts.ai.requests.post", return_value=mock_edge
        ):
            out = ai._translate_batch_edge(["Global market update", "Open model speeds up"])
        self.assertEqual(out, ["全球市场动态", "开源模型性能提升"])

    def test_wechat_layout_details_and_tldr_in_compact_40(self) -> None:
        long_top_title = "美国在联合国紧急会议上为打击古巴行动进行辩护并遭多方强烈谴责，局势持续升温引关注"
        self.assertLessEqual(len(long_top_title), 85)
        items_40 = [
            {
                "id": f"i{i}",
                "title": f"Headline {i}",
                "title_zh": long_top_title if i == 0 else f"新闻标题第 {i} 条关注国际财经与前沿科技动态",
                "summary_zh": "这是一段完整的新闻摘要说明，清晰阐述核心事实与潜在市场影响。" * 2,
                "source": "Netflix TechBlog" if i == 1 else "BBC 中文",
                "category": "时政要闻" if i < 10 else ("财经洞察" if i < 20 else "科技与前沿"),
            }
            for i in range(40)
        ]
        payload = {
            "date": "2026-12-30",
            "issue_number": 2,
            "new_count": 40,
            "categories": ["时政要闻", "财经洞察", "科技与前沿"],
            "ai_brief": {
                "tldr": ["信号一", "信号二", "信号三"],
                "highlight_ids": ["i0"],
                "major_news": [
                    {"id": "i0", "title": long_top_title, "summary": "核心摘要", "reason": "影响全球"},
                ],
            },
            "new_items": items_40,
        }
        art = wechat_mp.compose_wechat_article(
            payload,
            {"title": "老张的每日书签", "wechat_author": "老张", "wechat_max_per_category": 20, "wechat_max_total": 40},
            site_url="https://news.lzhang.tech",
        )
        content = art["content"]
        self.assertNotIn("<table", content.lower())
        self.assertLessEqual(len(content), 19200)
        self.assertIn("今日核心信号", content)
        self.assertIn(long_top_title, content)
        self.assertIn("white-space:nowrap;", content)
        self.assertIn("01 · 时政要闻 <span", content)
        self.assertIn("font-size:17.5px", content)
        self.assertIn("font-size:16px", content)
        self.assertIn("border-bottom:1px solid #eee", content)

    def test_fetch_normalizes_cached_traditional_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            data_dir = root / "data"
            res_file = root / ".tmp_run_result.json"
            data_dir.mkdir()
            cfg_path.write_text(
                "\n".join(
                    [
                        "site:",
                        "  title: 测试日报",
                        "  timezone: Asia/Shanghai",
                        "  lookback_hours: 24",
                        "  retention_days: 30",
                        "github_trending:",
                        "  enabled: false",
                        "editor_picks:",
                        "  enabled: false",
                        "categories:",
                        "  - name: 时政要闻",
                        "    quota: 10",
                        "    feeds: []",
                    ]
                ),
                encoding="utf-8",
            )
            (data_dir / "2026-12-30.json").write_text(
                json.dumps(
                    {
                        "date": "2026-12-30",
                        "issue_number": 2,
                        "categories": ["时政要闻"],
                        "items": [
                            {
                                "id": "trad1",
                                "title": "國安案件判決、五年規劃——2026港澳年終回顧",
                                "summary": "2026年「國家安全」仍是主軸。 The New York Times 現場畫面。",
                                "source": "BBC 中文",
                                "category": "时政要闻",
                                "published_at": "2026-12-30T08:00:00+08:00",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fetch.run_fetch(
                config_path=cfg_path,
                data_dir=data_dir,
                result_file=res_file,
                target_date_str="2026-12-30",
                hydrate=False,
            )
            updated = json.loads((data_dir / "2026-12-30.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["items"][0]["title"], "国安案件判决、五年规划——2026港澳年终回顾")
            self.assertEqual(updated["items"][0]["summary"], "2026年“国家安全”仍是主轴。")

    def test_proxy_auth_uploadimg_brief_card_impact_and_budget(self) -> None:
        # 1. X-Proxy-Token header forwarding & HTTP 403 friendly error
        ok_resp = MagicMock(status_code=200)
        ok_resp.raise_for_status.return_value = None
        ok_resp.json.return_value = {"access_token": "tok123"}
        with patch("scripts.wechat_mp.requests.post", return_value=ok_resp) as mock_post:
            tok = wechat_mp.get_stable_access_token(
                "wx1", "sec1", api_base="https://wx-api.lzhang.tech:8443", api_key="secret-token"
            )
            self.assertEqual(tok, "tok123")
            sent_headers = mock_post.call_args.kwargs["headers"]
            self.assertEqual(sent_headers["X-Proxy-Token"], "secret-token")

        deny_resp = MagicMock(status_code=403)
        with patch("scripts.wechat_mp.requests.post", return_value=deny_resp):
            with self.assertRaises(RuntimeError) as ctx:
                wechat_mp.get_stable_access_token(
                    "wx1", "sec1", api_base="https://wx-api.lzhang.tech:8443", api_key="bad"
                )
            self.assertIn("WECHAT_MP_API_KEY", str(ctx.exception))

        # 2. upload_article_image upgrades http -> https and forwards X-Proxy-Token
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "brief.png"
            cover.generate_brief_card(
                img_path,
                site_title="老张的每日书签",
                issue_number=2,
                digest_date="2026-12-30",
                total_count=40,
                tldr=["信号一：地缘升温", "信号二：央行观望", "信号三：开源提速"],
                major_news=[
                    {
                        "category": "时政要闻",
                        "source": "BBC 中文",
                        "title": "重磅国际事件标题",
                        "impact": "短期推升能源与航运成本预期。",
                    }
                ],
                cross_insight="地缘风险通过能源价格传导至通胀预期与科技股估值。",
            )
            self.assertTrue(img_path.exists())
            self.assertGreater(img_path.stat().st_size, 5000)

            up_resp = MagicMock(status_code=200)
            up_resp.raise_for_status.return_value = None
            up_resp.json.return_value = {"url": "http://mmbiz.qpic.cn/test/0"}
            with patch("scripts.wechat_mp.requests.post", return_value=up_resp) as mock_up:
                out_url = wechat_mp.upload_article_image(
                    "tok123", img_path, api_base="https://wx-api.lzhang.tech:8443", api_key="secret-token"
                )
            self.assertEqual(out_url, "https://mmbiz.qpic.cn/test/0")
            self.assertEqual(mock_up.call_args.kwargs["headers"]["X-Proxy-Token"], "secret-token")

        # 3. 40-item WeChat article: with brief_image_url avoids duplicating text major_news/tldr;
        #    without brief_image_url (fallback) renders text major_news + impact + tldr + cross_insight
        items_40 = [
            {
                "id": f"k{i}",
                "title": f"Item {i}",
                "title_zh": f"测试中文新闻标题第 {i} 条关注宏观经济与科技前沿进展",
                "summary_zh": "这是一段信息量充足的中文摘要，准确说明核心事件与关键影响。",
                "source": "BBC 中文" if i < 10 else ("FT中文网每日" if i < 20 else "量子位"),
                "category": "时政要闻" if i < 10 else ("财经洞察" if i < 20 else "科技与前沿"),
            }
            for i in range(40)
        ]
        base_payload = {
            "date": "2026-12-30",
            "issue_number": 2,
            "new_count": 40,
            "categories": ["时政要闻", "财经洞察", "科技与前沿"],
            "ai_brief": {
                "tldr": ["信号一", "信号二", "信号三"],
                "cross_insight": "三条主线共同指向供应链重构与算力成本变化。",
                "highlight_ids": ["k0", "k10", "k20"],
                "major_news": [
                    {
                        "id": "k0",
                        "title": "重磅时政",
                        "summary": "概要一",
                        "reason": "焦点一",
                        "impact": "影响能源价格与航运保险。",
                    },
                    {
                        "id": "k10",
                        "title": "重磅财经",
                        "summary": "概要二",
                        "reason": "焦点二",
                        "impact": "影响利率预期与科技股估值。",
                    },
                    {
                        "id": "k20",
                        "title": "重磅科技",
                        "summary": "概要三",
                        "reason": "焦点三",
                        "impact": "降低中小团队本地推理成本。",
                    },
                ],
            },
            "new_items": items_40,
        }
        site_cfg_40 = {"title": "老张的每日书签", "wechat_author": "老张", "wechat_max_per_category": 20, "wechat_max_total": 40}

        art_img = wechat_mp.compose_wechat_article(
            base_payload,
            site_cfg_40,
            site_url="https://news.lzhang.tech",
            brief_image_url="https://mmbiz.qpic.cn/test/0",
        )
        c_img = art_img["content"]
        self.assertLessEqual(len(c_img), 19200)
        self.assertNotIn("<table", c_img.lower())
        self.assertIn("https://mmbiz.qpic.cn/test/0", c_img)
        self.assertNotIn("今日三大焦点", c_img)
        self.assertNotIn("今日核心信号", c_img)

        art_txt = wechat_mp.compose_wechat_article(
            base_payload,
            site_cfg_40,
            site_url="https://news.lzhang.tech",
            brief_image_url="",
        )
        c_txt = art_txt["content"]
        self.assertLessEqual(len(c_txt), 19200)
        self.assertNotIn("<table", c_txt.lower())
        self.assertIn("今日三大焦点", c_txt)
        self.assertIn("影响解读：", c_txt)
        self.assertIn("今日核心信号", c_txt)
        self.assertIn("跨界脉络：", c_txt)

    def test_audio_script_and_web_player_embedding(self) -> None:
        archive = {
            "date": "2026-12-30",
            "issue_number": 2,
            "items": [
                {"id": "a1", "title_zh": "全球能源航运风险上升", "summary_zh": "多条航线保费上涨。", "category": "时政要闻", "source": "BBC 中文"},
                {"id": "a2", "title_zh": "央行释放稳健信号", "summary_zh": "市场关注明年降息节奏。", "category": "财经洞察", "source": "FT中文网每日"},
                {"id": "a3", "title_zh": "开源推理框架再提速", "summary_zh": "单卡吞吐提升一倍。", "category": "科技与前沿", "source": "量子位"},
            ],
            "ai_brief": {
                "tldr": ["航运成本抬升", "利率预期分化", "开源推理提速"],
                "cross_insight": "宏观波动与技术降本并行。",
                "major_news": [
                    {"id": "a1", "title": "全球能源航运风险上升", "summary": "多条航线保费上涨。", "impact": "关注油价与通胀联动。"}
                ],
            },
        }
        script = audio.build_audio_script(archive, {"title": "老张的每日书签"})
        self.assertIn("第2期", script)
        self.assertIn("宏观波动与技术降本并行", script)
        self.assertIn("关注油价与通胀联动", script)
        self.assertNotIn("https://", script)
        self.assertIn(":", audio.estimate_duration_str(len(script)))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            audio_dir = root / "audio"
            dist_dir = root / "dist"
            data_dir.mkdir()
            audio_dir.mkdir()
            (data_dir / "2026-12-30.json").write_text(json.dumps(archive, ensure_ascii=False), encoding="utf-8")
            (audio_dir / "2026-12-30.mp3").write_bytes(b"ID3fake-mp3-data")
            (audio_dir / "2026-12-30.json").write_text(
                json.dumps({"date": "2026-12-30", "est_duration": "2:40", "voice": "zh-CN-YunxiNeural"}),
                encoding="utf-8",
            )
            build.build_site(data_dir=data_dir, audio_dir=audio_dir, dist_dir=dist_dir)
            index_html = (dist_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("3 分钟通勤早报", index_html)
            self.assertIn('src="audio/2026-12-30.mp3"', index_html)
            self.assertIn("跨界脉络：", index_html)
            self.assertIn("影响解读：", index_html)
            self.assertTrue((dist_dir / "audio" / "2026-12-30.mp3").exists())

    def test_health_check_and_weekly_timelines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "feeds.yaml"
            data_dir = root / "data"
            data_dir.mkdir()
            cfg_path.write_text(
                "\n".join(
                    [
                        "site:",
                        "  title: 测试日报",
                        "categories:",
                        "  - name: 时政要闻",
                        "    quota: 5",
                        "    feeds:",
                        "      - name: 正常源",
                        "        url: https://ok.example.com/rss",
                        "      - name: 异常源",
                        "        url: https://bad.example.com/rss",
                    ]
                ),
                encoding="utf-8",
            )
            for d in ("2026-12-28", "2026-12-29", "2026-12-30"):
                (data_dir / f"{d}.json").write_text(
                    json.dumps(
                        {
                            "date": d,
                            "items": [{"id": f"x-{d}", "source": "正常源", "title": "t"}],
                            "failed_feeds": [{"name": "异常源", "url": "https://bad.example.com/rss", "error": "timeout"}],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            report = health.check_feeds_health(config_path=cfg_path, data_dir=data_dir, days=7, live=False)
            self.assertEqual(report["summary"]["dead"], 1)
            self.assertEqual(report["summary"]["healthy"], 1)
            md = health.format_health_markdown(report)
            self.assertIn("异常源", md)
            self.assertIn("正常源", md)

            # Live check mock
            ok_resp = MagicMock(status_code=200, content=b"<rss><channel><item><title>A</title></item></channel></rss>")
            err_resp = MagicMock(status_code=404, content=b"")
            def fake_get(url, **_kwargs):
                return ok_resp if "ok.example" in url else err_resp
            with patch("scripts.health.requests.get", side_effect=fake_get):
                live_report = health.check_feeds_health(config_path=cfg_path, data_dir=data_dir, days=7, live=True)
            self.assertEqual(live_report["summary"]["dead"], 1)
            self.assertEqual(live_report["summary"]["healthy"], 1)

        # Weekly multi-day timelines + web & WeChat rendering
        multi_day_items = [
            {
                "id": "tl1",
                "source_date": "2026-12-28",
                "published_at": "2026-12-28T09:00:00+08:00",
                "category": "时政要闻",
                "source": "BBC 中文",
                "title_zh": "美国打击古巴海军基地引发国际关注",
                "summary_zh": "多国呼吁克制并召开紧急磋商。",
                "link": "https://example.com/1",
            },
            {
                "id": "tl2",
                "source_date": "2026-12-30",
                "published_at": "2026-12-30T09:00:00+08:00",
                "category": "时政要闻",
                "source": "DW 德国之声中文",
                "title_zh": "联合国紧急会议激辩美国打击古巴行动",
                "summary_zh": "各方就国际法边界激烈交锋。",
                "link": "https://example.com/2",
            },
        ]
        tls = weekly.build_weekly_timelines(multi_day_items, max_timelines=4)
        self.assertEqual(len(tls), 1)
        self.assertEqual(tls[0]["days_span"], 2)
        self.assertEqual(tls[0]["events"][0]["date"], "2026-12-28")
        self.assertEqual(tls[0]["events"][1]["date"], "2026-12-30")

        wk_art = wechat_mp.compose_weekly_wechat_article(
            {
                "week": "2026-W53",
                "date_range": "12.24 – 12.30",
                "days_covered": 2,
                "categories": ["时政要闻"],
                "weekly_brief": {"theme_title": "本周观察", "intro": "导语", "trends": ["趋势一"]},
                "timelines": tls,
                "items": multi_day_items,
            },
            {"title": "老张的每日书签", "wechat_author": "老张"},
        )
        self.assertIn("本周连续热点时间线", wk_art["content"])
        self.assertIn("12-28", wk_art["content"])
        self.assertIn("12-30", wk_art["content"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            wk_dir = data_dir / "weekly"
            dist_dir = root / "dist"
            wk_dir.mkdir(parents=True)
            (wk_dir / "2026-W53.json").write_text(
                json.dumps(
                    {
                        "week": "2026-W53",
                        "date_range": "12.24 – 12.30",
                        "days_covered": 2,
                        "source_total_count": 2,
                        "total_count": 2,
                        "categories": ["时政要闻"],
                        "weekly_brief": {"theme_title": "本周主题", "intro": "导语", "trends": ["趋势一"]},
                        "timelines": tls,
                        "items": multi_day_items,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            build.build_site(data_dir=data_dir, weekly_dir=wk_dir, dist_dir=dist_dir)
            wk_html = (dist_dir / "weekly" / "2026-W53.html").read_text(encoding="utf-8")
            self.assertIn("本周连续热点时间线", wk_html)
            self.assertIn("timeline-dot", wk_html)

    def test_tech_priority_android_google_kotlin(self) -> None:
        kws = ["android", "google", "kotlin", "谷歌", "安卓"]

        # 0 matches -> original order unchanged
        no_match = [
            {"id": "n1", "title": "Meta news", "source": "Meta", "summary": "AI"},
            {"id": "n2", "title": "Apple news", "source": "Apple", "summary": "Mac"},
        ]
        self.assertEqual([x["id"] for x in config.prioritize_category_items(no_match, kws, 3)], ["n1", "n2"])

        # 2 matches -> promoted to 1..2, slot 3 filled by other tech news
        two_match = [
            {"id": "o1", "title": "Cloudflare DNS", "source": "Cloudflare", "summary": "Edge"},
            {"id": "g1", "title": "Kotlin 2.2 released", "source": "JetBrains", "summary": "Fast"},
            {"id": "o2", "title": "AWS update", "source": "AWS", "summary": "EC2"},
            {"id": "g2", "title": "安卓新特性预览", "source": "少数派", "summary": "权限优化"},
        ]
        self.assertEqual(
            [x["id"] for x in config.prioritize_category_items(two_match, kws, 3)],
            ["g1", "g2", "o1", "o2"],
        )

        # 4+ matches mixing Tier 2 (title/source) and Tier 1 (summary) -> Tier 2 before Tier 1, 4th stays normal
        four_match = [
            {"id": "o1", "title": "Rust 1.90", "source": "Rust", "summary": "Compiler"},
            {"id": "s1", "title": "Security talk", "source": "GitHub Blog", "summary": "Mentions Google Safe Browsing"},
            {"id": "t1", "title": "Android 17 beta", "source": "The Verge", "summary": "UI"},
            {"id": "o2", "title": "Docker news", "source": "Docker", "summary": "Build"},
            {"id": "t2", "title": "谷歌发布新模型", "source": "量子位", "summary": "性能提升"},
            {"id": "t3", "title": "Kotlin coroutines tips", "source": "InfoQ 中文", "summary": "Async"},
        ]
        res4 = [x["id"] for x in config.prioritize_category_items(four_match, kws, 3)]
        self.assertEqual(res4[:3], ["t1", "t2", "t3"])
        self.assertEqual(res4[3:], ["o1", "s1", "o2"])

        # select_by_category_quota preserves priority item even when pool > quota
        cfg_cats = [
            {
                "name": "科技与前沿",
                "quota": 3,
                "priority_keywords": kws,
                "priority_slots": 3,
            }
        ]
        pool = [
            {"id": "a1", "category": "科技与前沿", "source": "S1", "title": "Other 1", "summary": "x" * 100, "published_at": "2026-12-30T10:00:00+08:00"},
            {"id": "a2", "category": "科技与前沿", "source": "S2", "title": "Other 2", "summary": "x" * 100, "published_at": "2026-12-30T09:00:00+08:00"},
            {"id": "a3", "category": "科技与前沿", "source": "S3", "title": "Other 3", "summary": "x" * 100, "published_at": "2026-12-30T08:00:00+08:00"},
            {"id": "a4", "category": "科技与前沿", "source": "S4", "title": "Kotlin Multiplatform guide", "summary": "x" * 100, "published_at": "2026-12-30T01:00:00+08:00"},
        ]
        picked = fetch.select_by_category_quota(pool, cfg_cats)
        self.assertEqual(len(picked), 3)
        self.assertEqual(picked[0]["id"], "a4")

        # WeChat and build.py reflect priority order
        wechat_art = wechat_mp.compose_wechat_article(
            {
                "date": "2026-12-30",
                "issue_number": 2,
                "new_count": 3,
                "categories": ["科技与前沿"],
                "new_items": [
                    {"id": "o1", "category": "科技与前沿", "source": "TechCrunch", "title_zh": "普通科技新闻", "summary_zh": "摘要"},
                    {"id": "g1", "category": "科技与前沿", "source": "Google AI Blog", "title_zh": "谷歌重大更新", "summary_zh": "摘要"},
                    {"id": "k1", "category": "科技与前沿", "source": "InfoQ 中文", "title_zh": "Kotlin 实践", "summary_zh": "摘要"},
                ],
            },
            {"title": "老张的每日书签", "wechat_author": "老张"},
            categories_cfg=cfg_cats,
        )
        tech_sec = wechat_art["content"][wechat_art["content"].find("01 · 科技与前沿"):]
        p_g = tech_sec.find("谷歌重大更新")
        p_k = tech_sec.find("Kotlin 实践")
        p_o = tech_sec.find("普通科技新闻")
        self.assertTrue(0 < p_g < p_k < p_o)

    def test_security_compliance_ssrf_picks_and_bilingual_fix(self) -> None:
        # 1. Compliance keyword filter + COMPLIANCE_EXTRA_KEYWORDS env var
        with patch.dict(os.environ, {"COMPLIANCE_EXTRA_KEYWORDS": "自定义敏感词,测试拦截"}, clear=False):
            cfg = config.load_config()
            kws = cfg["filters"]["compliance_exclude_keywords"]
            self.assertIn("党内清洗", kws)
            self.assertIn("自定义敏感词", kws)
            self.assertTrue(config.matches_compliance_exclude({"title": "某地党内清洗报道"}, kws))
            self.assertTrue(config.matches_compliance_exclude({"summary_zh": "含测试拦截内容"}, kws))
            self.assertFalse(config.matches_compliance_exclude({"title": "Google 发布 Android 17"}, kws))

        # WeChat drops compliance-matched items silently & updates count
        art = wechat_mp.compose_wechat_article(
            {
                "date": "2026-12-30",
                "issue_number": 2,
                "new_count": 2,
                "categories": ["时政要闻"],
                "new_items": [
                    {"id": "ok1", "category": "时政要闻", "source": "BBC 中文", "title_zh": "正常国际经贸动态", "summary_zh": "摘要"},
                    {"id": "bad1", "category": "时政要闻", "source": "纽约时报中文网", "title": "涉党内清洗敏感新闻", "summary": "内容"},
                ],
                "ai_brief": {
                    "major_news": [{"id": "bad1", "title": "涉党内清洗敏感新闻", "summary": "内容"}],
                },
            },
            {"title": "老张的每日书签", "wechat_author": "老张"},
            compliance_exclude_keywords=["党内清洗"],
        )
        self.assertIn("正常国际经贸动态", art["content"])
        self.assertNotIn("党内清洗", art["content"])
        self.assertIn("（1篇）", art["title"])

        # 2. Public repo Issue Pick author trust check
        fake_issues = [
            {"number": 10, "title": "Stranger spam", "body": "https://evil.example.com", "author_association": "NONE", "user": {"login": "stranger"}},
            {"number": 11, "title": "Owner pick", "body": "https://good.example.com", "author_association": "OWNER", "user": {"login": "lzhang1007"}},
        ]
        mock_resp = MagicMock(status_code=200)
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = fake_issues
        with patch("scripts.picks.requests.get", return_value=mock_resp), patch.dict(
            os.environ, {"GITHUB_REPOSITORY": "lzhang1007/daily-rss"}, clear=False
        ):
            picked, nums, err = picks.fetch_editor_picks(
                {"editor_picks": {"enabled": True, "label": "pick"}, "site": {"repo_url": "https://github.com/lzhang1007/daily-rss"}},
                datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc),
                None,
            )
        self.assertIsNone(err)
        self.assertEqual(nums, [11])
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["title"], "Owner pick")

        # 3. SSRF blocking in fetch.sanitize_url
        for bad_url in (
            "http://localhost/admin",
            "http://127.0.0.1:8080/rss",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/feed",
            "http://192.168.1.1/status",
            "javascript:alert(1)",
        ):
            self.assertEqual(fetch.sanitize_url(bad_url), "", f"Should block {bad_url}")
        self.assertEqual(fetch.sanitize_url("https://blog.google/rss/"), "https://blog.google/rss/")

        # 4. build.py strips javascript: links, outputs absolute og:image, and hides fake bilingual toggle on Chinese cards
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            dist_dir = root / "dist"
            data_dir.mkdir()
            (data_dir / "2026-12-30.json").write_text(
                json.dumps(
                    {
                        "date": "2026-12-30",
                        "issue_number": 2,
                        "categories": ["科技与前沿"],
                        "items": [
                            {
                                "id": "zh1",
                                "category": "科技与前沿",
                                "source": "量子位",
                                "title": "开源视频模型发布新权重",
                                "summary": "原始摘要内容比较长。",
                                "summary_zh": "精炼后的中文摘要说明。",
                                "link": "javascript:alert(1)",
                            },
                            {
                                "id": "en1",
                                "category": "科技与前沿",
                                "source": "Google AI Blog",
                                "title": "Android 17 developer preview released",
                                "title_zh": "Android 17 开发者预览版发布",
                                "summary": "New features for developers.",
                                "summary_zh": "带来多项开发者新特性。",
                                "link": "https://blog.google/android-17",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            build.build_site(data_dir=data_dir, dist_dir=dist_dir, site_url="https://news.lzhang.tech")
            html_out = (dist_dir / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("javascript:alert(1)", html_out)
            self.assertIn('property="og:image" content="https://news.lzhang.tech/assets/og-cover.png"', html_out)
            # Only the English article should have 查看英文原文 (count == 1)
            self.assertEqual(html_out.count("查看英文原文"), 1)

    def test_ai_binary_split_isolation_cluster_preserve_and_weekly_cap(self) -> None:
        # 1. cluster_hot_topics preserves already-enriched title_zh/summary_zh
        items_dup = [
            {
                "id": "d1",
                "source": "SourceA",
                "title": "Google releases Android 17 beta preview",
                "summary": "A" * 160,
                "published_at": "2026-12-30T10:00:00+08:00",
            },
            {
                "id": "d2",
                "source": "SourceB",
                "title": "Google releases Android 17 beta preview",
                "title_zh": "Google 发布 Android 17 测试版",
                "summary": "Short",
                "summary_zh": "已完成中文概括的新版本动态。",
                "published_at": "2026-12-30T08:00:00+08:00",
            },
        ]
        clustered, merged = fetch.cluster_hot_topics(items_dup)
        self.assertEqual(merged, 1)
        self.assertEqual(len(clustered), 1)
        self.assertEqual(clustered[0]["title_zh"], "Google 发布 Android 17 测试版")
        self.assertEqual(clustered[0]["summary_zh"], "已完成中文概括的新版本动态。")

        # 2. AI binary-split isolates 1 failing HTTP 400 item while the other 3 succeed & Step 2 retries safely
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "2026-12-30.json"
            run_res = root / ".tmp_run_result.json"
            test_items = [
                {"id": "ok1", "title": "Good news 1", "summary": "S1", "source": "BBC", "category": "财经洞察"},
                {"id": "bad", "title": "Sensitive news", "summary": "S2", "source": "NYT", "category": "时政要闻"},
                {"id": "ok2", "title": "Good news 2", "summary": "S3", "source": "CNBC", "category": "财经洞察"},
                {"id": "ok3", "title": "Good news 3", "summary": "S4", "source": "Google", "category": "科技与前沿"},
            ]
            archive.write_text(
                json.dumps({"date": "2026-12-30", "issue_number": 2, "items": test_items}, ensure_ascii=False),
                encoding="utf-8",
            )

            def fake_call_ai(prompt: str, **_kwargs):
                if "Sensitive news" in prompt:
                    raise RuntimeError("HTTP 400: Content Exists Risk")
                if '"major_news"' in prompt:
                    return (
                        {
                            "tldr": ["安全信号总结"],
                            "cross_insight": "跨界脉络总结",
                            "highlight_ids": ["ok1"],
                            "major_news": [{"id": "ok1", "title": "好消息一", "summary": "概要", "reason": "看点", "impact": "影响"}],
                        },
                        "deepseek-chat",
                    )
                out_items = {}
                for tid in ("ok1", "ok2", "ok3"):
                    if f'"{tid}"' in prompt:
                        out_items[tid] = {"title_zh": f"中文标题{tid}", "summary_zh": f"完整中文摘要{tid}。"}
                return {"items": out_items}, "deepseek-chat"

            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}, clear=True), patch(
                "scripts.ai.call_ai_json", side_effect=fake_call_ai
            ), patch("scripts.ai._run_fallback_translation", return_value=(0, 0, "")):
                rc = ai.enrich_daily(target_date="2026-12-30", data_dir=root, run_result_file=run_res)
            self.assertEqual(rc, 0)
            saved = json.loads(archive.read_text(encoding="utf-8"))
            by_id = {it["id"]: it for it in saved["items"]}
            self.assertEqual(by_id["ok1"]["ai_source"], "deepseek-chat")
            self.assertEqual(by_id["ok2"]["ai_source"], "deepseek-chat")
            self.assertEqual(by_id["ok3"]["ai_source"], "deepseek-chat")
            self.assertIsNone(by_id["bad"].get("ai_source"))
            self.assertEqual(saved["ai_brief"]["tldr"], ["安全信号总结"])
            self.assertEqual(saved["ai_brief"]["cross_insight"], "跨界脉络总结")

        # 3. Weekly WeChat HTML stays <= 19200 even under heavy 25-item + 4-timeline payload
        heavy_items = [
            {
                "id": f"w{i}",
                "category": "科技与前沿" if i % 2 == 0 else "财经洞察",
                "source": "TechCrunch",
                "title_zh": f"本周重磅精选文章标题第 {i} 篇深度剖析技术与市场变化",
                "summary_zh": "这是一段很长的中文摘要说明，覆盖技术演进、商业落地与行业影响分析，用来验证周刊长度保护机制。" * 2,
                "source_date": "2026-12-30",
            }
            for i in range(25)
        ]
        heavy_tls = [
            {
                "topic": f"连续热点脉络第{i}条深度复盘",
                "summary": "横跨多天持续发酵的重要事件脉络概述。",
                "events": [{"date": f"2026-12-2{j}", "note": "关键节点进展详细描述文字确保足够长。"} for j in range(4, 9)],
            }
            for i in range(4)
        ]
        wk_art = wechat_mp.compose_weekly_wechat_article(
            {
                "week": "2026-W53",
                "date_range": "12.24 – 12.30",
                "days_covered": 7,
                "categories": ["财经洞察", "科技与前沿"],
                "weekly_brief": {
                    "theme_title": "动荡年末与技术拐点",
                    "intro": "本周宏观与科技双重剧震。" * 4,
                    "trends": ["趋势说明文字内容" * 3] * 4,
                    "top_picks": [{"id": f"w{i}", "reason": "极具参考价值的深度文章推荐理由。" * 2} for i in range(3)],
                },
                "timelines": heavy_tls,
                "items": heavy_items,
            },
            {"title": "老张的每日书签", "wechat_author": "老张"},
            site_url="https://news.lzhang.tech",
        )
        self.assertLessEqual(len(wk_art["content"]), 19200)
        self.assertNotIn("<table", wk_art["content"].lower())


class TestWeChatComplianceSplit(unittest.TestCase):
    def test_wechat_compliance_keeps_safe_international_and_blocks_high_risk(self) -> None:
        cfg = config.load_config()
        wc_cfg = cfg["wechat_compliance"]
        kws = config.get_wechat_compliance_keywords(cfg)

        payload = {
            "date": "2027-01-02",
            "issue_number": 5,
            "categories": ["时政要闻", "财经洞察", "科技与前沿"],
            "ai_brief": {
                "tldr": [
                    "中国以反间谍条例纳入AI与无人机。",
                    "全球气候峰会达成清洁能源协作框架。",
                    "企业级AI落地转向工程稳定性与推理降本。",
                ],
                "cross_insight": "反间谍与对台局势重塑供应链。",
                "major_news": [
                    {"id": "pol1", "title": "习近平新年贺词对台表述", "summary": "涉政内容", "reason": "时政"},
                    {"id": "intl1", "title": "联合国发布2027全球气候与粮食安全展望", "summary": "多国推进新能源与防灾合作。", "reason": "国际协作"},
                    {"id": "fin1", "title": "全球铜价走强带动矿业盈利预期", "summary": "工业金属需求回升。", "reason": "大宗商品"},
                ],
                "highlight_ids": ["pol1", "intl1", "fin1", "tech1"],
            },
            "new_items": [
                {
                    "id": "pol1",
                    "category": "时政要闻",
                    "source": "DW 德国之声中文",
                    "title_zh": "前省级领导被罢免人大代表资格",
                    "summary_zh": "涉及中国国内高敏政治报道。",
                },
                {
                    "id": "pol2",
                    "category": "财经洞察",
                    "source": "纽约时报中文网",
                    "title_zh": "境外政媒跨分类报道",
                    "summary_zh": "即使挂在财经洞察，黑名单源也应被公众号过滤。",
                },
                {
                    "id": "intl1",
                    "category": "时政要闻",
                    "source": "中新网国际",
                    "title_zh": "联合国发布2027全球气候与粮食安全展望",
                    "summary_zh": "报告指出多国正加快清洁能源部署与跨境防灾预警协作。",
                    "wechat_safe": True,
                },
                {
                    "id": "intl2",
                    "category": "时政要闻",
                    "source": "BBC World",
                    "title_zh": "欧洲多国推进跨境高速铁路互联互通",
                    "summary_zh": "欧盟更新跨境铁路信号标准以提升跨国通勤效率。",
                    "wechat_safe": True,
                },
                {
                    "id": "unsafe1",
                    "category": "科技与前沿",
                    "source": "量子位",
                    "title_zh": "某创始人痛批行业现状",
                    "summary_zh": "这是一条被 AI 标记为不适合公众号发布的争议报道。",
                    "wechat_safe": False,
                },
                {
                    "id": "fin1",
                    "category": "财经洞察",
                    "source": "CNBC Top",
                    "title_zh": "全球铜价走强带动矿业盈利预期",
                    "summary_zh": "工业金属需求回升，详情见 https://example.com/report 与 www.demo.org/abc。",
                    "related_sources": [{"source": "RFI 华语", "title": "Blocked src", "link": "https://rfi.fr/1"}],
                    "is_hot_topic": True,
                    "wechat_safe": True,
                },
                {
                    "id": "tech1",
                    "category": "科技与前沿",
                    "source": "Android Developers Blog",
                    "title_zh": "Android 17 渲染管线性能再提升",
                    "summary_zh": "官方团队公布 Compose 新一轮内存与帧率优化数据。",
                    "wechat_safe": True,
                },
            ],
        }

        art = wechat_mp.compose_wechat_article(
            payload,
            cfg["site"],
            site_url=cfg["site"]["url"],
            categories_cfg=cfg["categories"],
            compliance_exclude_keywords=kws,
            wechat_compliance_cfg=wc_cfg,
        )
        html_out = art["content"]
        self.assertIn("4篇", art["title"])
        self.assertNotIn("时政要闻", html_out)
        self.assertIn("01 · 国际要闻", html_out)
        self.assertIn("02 · 财经洞察", html_out)
        self.assertIn("03 · 科技与前沿", html_out)
        self.assertIn("国际 · 财经 · 科技 · 文娱体育", html_out)
        self.assertIn("联合国发布2027全球气候与粮食安全展望", html_out)
        self.assertIn("欧洲多国推进跨境高速铁路互联互通", html_out)
        self.assertNotIn("DW 德国之声中文", html_out)
        self.assertNotIn("纽约时报中文网", html_out)
        self.assertNotIn("RFI 华语", html_out)
        self.assertNotIn("同题：", html_out)
        self.assertNotIn("某创始人痛批行业现状", html_out)
        self.assertNotIn("反间谍", html_out)
        self.assertNotIn("习近平", html_out)
        self.assertNotIn("https://example.com", html_out)
        self.assertNotIn("www.demo.org", html_out)
        self.assertNotIn("点个「在看」", html_out)
        self.assertNotIn("转发给", html_out)
        self.assertIn("Android 17 渲染管线性能再提升", html_out)
        self.assertIn("AI 辅助整理", html_out)
        self.assertIn("不构成任何投资建议", html_out)

    def test_ai_enrich_stores_wechat_safe_and_wechat_brief(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_path = root / "2027-01-02.json"
            archive_path.write_text(
                json.dumps(
                    {
                        "date": "2027-01-02",
                        "items": [
                            {
                                "id": "p1",
                                "category": "时政要闻",
                                "source": "DW 德国之声中文",
                                "title": "Sensitive politics item",
                                "summary": "Some sensitive summary.",
                            },
                            {
                                "id": "w1",
                                "category": "时政要闻",
                                "source": "中新网国际",
                                "title": "欧洲多国推进新能源电网互联",
                                "summary": "欧洲多国签署跨境绿电输送协议。",
                            },
                            {
                                "id": "t1",
                                "category": "科技与前沿",
                                "source": "Kotlin Blog",
                                "title": "Kotlin 2.3 released",
                                "summary": "Compiler speed improves by 30%.",
                            },
                            {
                                "id": "t2",
                                "category": "科技与前沿",
                                "source": "量子位",
                                "title": "争议粗俗发言报道",
                                "summary": "包含粗俗辱骂引述的争议文章。",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            calls: list[str] = []

            def fake_call_ai(prompt: str, **kwargs: Any) -> tuple[dict[str, Any], str]:
                calls.append(prompt)
                if "待处理列表" in prompt:
                    return (
                        {
                            "items": {
                                "p1": {"title_zh": "涉政新闻", "summary_zh": "涉政摘要。", "wechat_safe": False},
                                "w1": {"title_zh": "欧洲多国推进新能源电网互联", "summary_zh": "欧洲多国签署跨境绿电输送协议。", "wechat_safe": True},
                                "t1": {"title_zh": "Kotlin 2.3 正式发布", "summary_zh": "编译器速度提升 30%。", "wechat_safe": True},
                                "t2": {"title_zh": "争议粗俗发言报道", "summary_zh": "争议文章摘要。", "wechat_safe": False},
                            }
                        },
                        "deepseek-chat",
                    )
                if "经过微信公众号合规筛选后" in prompt:
                    self.assertNotIn("p1", prompt)
                    self.assertNotIn("t2", prompt)
                    self.assertIn("w1", prompt)
                    self.assertIn("国际要闻", prompt)
                    self.assertNotIn("时政要闻", prompt)
                    self.assertIn("t1", prompt)
                    return (
                        {
                            "tldr": ["欧洲能源基建与开发工具链同步升级。"],
                            "cross_insight": "绿色能源与软件编译优化共同降低基础设施成本。",
                            "highlight_ids": ["w1", "t1"],
                            "major_news": [
                                {
                                    "id": "w1",
                                    "title": "欧洲多国推进新能源电网互联",
                                    "summary": "欧洲多国签署跨境绿电输送协议。",
                                    "reason": "国际能源协作重要进展",
                                    "impact": "有助于平抑区域电价波动。",
                                },
                                {
                                    "id": "t1",
                                    "title": "Kotlin 2.3 正式发布",
                                    "summary": "编译器速度提升 30%。",
                                    "reason": "开发者核心工具升级",
                                    "impact": "显著缩短 Android 与多平台构建耗时。",
                                },
                            ],
                        },
                        "deepseek-chat",
                    )
                return (
                    {
                        "tldr": ["全量网页版核心信号。"],
                        "cross_insight": "全量跨界点评。",
                        "highlight_ids": ["p1", "t1"],
                        "major_news": [{"id": "t1", "title": "Kotlin 2.3", "summary": "提速。", "reason": "重要"}],
                    },
                    "deepseek-chat",
                )

            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}, clear=False), patch(
                "scripts.ai.call_ai_json", side_effect=fake_call_ai
            ):
                rc = ai.enrich_daily(
                    target_date="2027-01-02",
                    data_dir=root,
                    run_result_file=root / ".tmp_run_result.json",
                )
            self.assertEqual(rc, 0)
            saved = json.loads(archive_path.read_text(encoding="utf-8"))
            by_id = {it["id"]: it for it in saved["items"]}
            self.assertFalse(by_id["p1"]["wechat_safe"])
            self.assertTrue(by_id["w1"]["wechat_safe"])
            self.assertTrue(by_id["t1"]["wechat_safe"])
            self.assertFalse(by_id["t2"]["wechat_safe"])
            self.assertEqual(saved["wechat_brief"]["tldr"], ["欧洲能源基建与开发工具链同步升级。"])
            self.assertEqual(saved["wechat_brief"]["highlight_ids"], ["w1", "t1"])

    def test_weekly_wechat_compliance_filtering(self) -> None:
        cfg = config.load_config()
        wk_payload = {
            "week": "2027-W01",
            "date_range": "12.26 – 01.01",
            "days_covered": 7,
            "categories": ["时政要闻", "财经洞察", "科技与前沿"],
            "weekly_brief": {
                "theme_title": "反间谍与对台震荡",
                "intro": "涉敏开场白包含反间谍条例。",
                "trends": ["反间谍监管升级", "AI 编程工具进入工程化落地期"],
                "top_picks": [
                    {"id": "p1", "reason": "时政看点"},
                    {"id": "t1", "reason": "值得关注的 Kotlin 进展"},
                ],
            },
            "timelines": [
                {
                    "topic": "境外涉敏事件追踪",
                    "category": "时政要闻",
                    "summary": "涉敏事件",
                    "events": [
                        {"date": "2026-12-31", "source": "DW 德国之声中文", "note": "涉敏前夕"},
                        {"date": "2027-01-01", "source": "RFI 华语", "note": "涉敏后续"},
                    ],
                },
                {
                    "topic": "Android 与 Kotlin 生态演进",
                    "category": "科技与前沿",
                    "summary": "官方连续发布性能优化",
                    "events": [
                        {"date": "2026-12-31", "source": "Android Developers Blog", "note": "Compose 升级"},
                        {"date": "2027-01-01", "source": "Kotlin Blog", "note": "编译器提速 https://kotlinlang.org"},
                    ],
                },
            ],
            "items": [
                {"id": "p1", "category": "时政要闻", "source": "DW 德国之声中文", "title_zh": "涉政新闻", "summary_zh": "涉政摘要"},
                {"id": "w1", "category": "时政要闻", "source": "中新网国际", "title_zh": "全球气候协作新进展", "summary_zh": "多国推进清洁能源协议。", "wechat_safe": True},
                {"id": "t1", "category": "科技与前沿", "source": "Kotlin Blog", "title_zh": "Kotlin 2.3 发布", "summary_zh": "构建提速，详见 https://kotlinlang.org", "wechat_safe": True},
            ],
        }
        art = wechat_mp.compose_weekly_wechat_article(
            wk_payload,
            cfg["site"],
            site_url=cfg["site"]["url"],
            compliance_exclude_keywords=config.get_wechat_compliance_keywords(cfg),
            wechat_compliance_cfg=cfg["wechat_compliance"],
        )
        html_out = art["content"]
        self.assertNotIn("时政要闻", html_out)
        self.assertIn("01 · 国际要闻", html_out)
        self.assertIn("全球气候协作新进展", html_out)
        self.assertNotIn("反间谍", html_out)
        self.assertNotIn("DW 德国之声中文", html_out)
        self.assertNotIn("RFI 华语", html_out)
        self.assertNotIn("https://kotlinlang.org", html_out)
        self.assertIn("Android 与 Kotlin 生态演进", html_out)
        self.assertIn("AI 辅助整理", html_out)
        self.assertIn("不构成任何投资建议", html_out)

    def test_plan_a_exact_30_quotas_order_priority_and_diversity(self) -> None:
        cfg = config.load_config()
        wc_cfg = cfg["wechat_compliance"]
        kws = config.get_wechat_compliance_keywords(cfg)

        items_40: list[dict[str, Any]] = []
        # 10 时政要闻: 2 blocked overseas Chinese political + 8 compliant international
        items_40.append({"id": "pol_b1", "category": "时政要闻", "source": "DW 德国之声中文", "title_zh": "涉敏政治1", "summary_zh": "涉敏摘要。"})
        items_40.append({"id": "pol_b2", "category": "时政要闻", "source": "RFI 华语", "title_zh": "涉敏政治2", "summary_zh": "涉敏摘要。"})
        intl_srcs = ["中新网国际", "界面新闻国际", "UN News 中文", "Euronews World", "BBC World", "NPR World"]
        for i in range(8):
            items_40.append(
                {
                    "id": f"intl_{i}",
                    "category": "时政要闻",
                    "source": intl_srcs[i % len(intl_srcs)],
                    "title_zh": f"全球国际合作与经贸动态第{i}条",
                    "summary_zh": "多国推进绿色能源与跨境基础设施协作，带动区域贸易增长。",
                    "wechat_safe": True,
                }
            )
        # 8 财经洞察
        for i in range(8):
            items_40.append(
                {
                    "id": f"fin_{i}",
                    "category": "财经洞察",
                    "source": "CNBC Top" if i % 2 == 0 else "华尔街见闻",
                    "title_zh": f"全球商业与宏观市场观察第{i}条",
                    "summary_zh": "主要经济体公布制造业与消费数据，科技与能源板块分化明显。",
                    "wechat_safe": True,
                }
            )
        # 14 科技与前沿 (put Android / Kotlin / Google at the end to verify top-3 pinning before slicing to 12)
        for i in range(11):
            items_40.append(
                {
                    "id": f"tech_{i}",
                    "category": "科技与前沿",
                    "source": "OpenAI News" if i % 2 == 0 else "量子位",
                    "title_zh": f"人工智能与云计算工程进展第{i}条",
                    "summary_zh": "大模型推理优化与开源生态持续演进，企业部署成本进一步下降。",
                    "wechat_safe": True,
                }
            )
        items_40.extend(
            [
                {"id": "tech_and", "category": "科技与前沿", "source": "Android Developers Blog", "title_zh": "Android 17 渲染性能大幅优化", "summary_zh": "官方团队发布 Compose 渲染管线升级。", "wechat_safe": True},
                {"id": "tech_kt", "category": "科技与前沿", "source": "Kotlin Blog", "title_zh": "Kotlin 2.3 编译器提速实测", "summary_zh": "跨平台编译与增量构建耗时显著降低。", "wechat_safe": True},
                {"id": "tech_gg", "category": "科技与前沿", "source": "Google AI Blog", "title_zh": "Google 推出新一代端侧模型", "summary_zh": "端侧推理延迟降低并支持多模态输入。", "wechat_safe": True},
            ]
        )
        # 5 文娱星闻 (domestic + international + 1 gossip blocked)
        items_40.extend(
            [
                {"id": "ent_bad", "category": "文娱星闻", "source": "E! Online", "title_zh": "某明星被爆出轨绯闻", "summary_zh": "低俗狗仔偷拍内容。", "wechat_safe": False},
                {"id": "ent_cn1", "category": "文娱星闻", "source": "国内文娱精选", "title_zh": "2027元旦档电影票房破2亿元", "summary_zh": "多部国产新片上映，影院观影人次创近年同期新高。", "wechat_safe": True},
                {"id": "ent_cn2", "category": "文娱星闻", "source": "国内文娱精选", "title_zh": "热门国产剧集官宣定档", "summary_zh": "主演阵容公布，将在多平台同步上线。", "wechat_safe": True},
                {"id": "ent_gl1", "category": "文娱星闻", "source": "Variety", "title_zh": "好莱坞春季档大片预告片发布", "summary_zh": "多位知名演员亮相首映活动并分享幕后制作故事。", "wechat_safe": True},
                {"id": "ent_gl2", "category": "文娱星闻", "source": "Billboard", "title_zh": "多位欧美流行歌手公布2027巡演日程", "summary_zh": "新专辑发行与全球巡演门票将于本月底开售。", "wechat_safe": True},
            ]
        )
        # 3 体育与科学
        items_40.extend(
            [
                {"id": "sp_1", "category": "体育与科学", "source": "中新网体育", "title_zh": "斯诺克新年赛程揭幕中国选手晋级", "summary_zh": "多位年轻选手表现亮眼，顺利闯入正赛阶段。", "wechat_safe": True},
                {"id": "sp_2", "category": "体育与科学", "source": "ESPN NBA", "title_zh": "NBA常规赛太阳战胜尼克斯", "summary_zh": "核心球员高效发挥，帮助球队拿下客场连胜。", "wechat_safe": True},
                {"id": "sp_3", "category": "体育与科学", "source": "BBC Science", "title_zh": "2027年五大天文奇观观测指南", "summary_zh": "今年全球多地将迎来日食与流星雨等重要天象。", "wechat_safe": True},
            ]
        )

        payload = {
            "date": "2027-01-02",
            "issue_number": 5,
            "categories": ["时政要闻", "财经洞察", "科技与前沿", "文娱星闻", "体育与科学"],
            "new_items": items_40,
        }
        art = wechat_mp.compose_wechat_article(
            payload,
            cfg["site"],
            site_url=cfg["site"]["url"],
            categories_cfg=cfg["categories"],
            compliance_exclude_keywords=kws,
            wechat_compliance_cfg=wc_cfg,
        )
        html_out = art["content"]
        self.assertIn("（30篇）", art["title"])
        self.assertLessEqual(len(html_out), 19200)
        self.assertNotIn("<table", html_out.lower())

        # Strict reading-flow order & exact Plan A per-category counts (6 + 7 + 12 + 3 + 2 = 30)
        p1 = html_out.find("01 · 国际要闻")
        p2 = html_out.find("02 · 财经洞察")
        p3 = html_out.find("03 · 科技与前沿")
        p4 = html_out.find("04 · 文娱星闻")
        p5 = html_out.find("05 · 体育与科学")
        self.assertTrue(0 < p1 < p2 < p3 < p4 < p5)
        self.assertIn("01 · 国际要闻 <span", html_out)
        self.assertIn("6 篇</span>", html_out[p1:p2])
        self.assertIn("7 篇</span>", html_out[p2:p3])
        self.assertIn("12 篇</span>", html_out[p3:p4])
        self.assertIn("3 篇</span>", html_out[p4:p5])
        self.assertIn("2 篇</span>", html_out[p5:])

        # Android / Kotlin / Google pinned inside the 12 tech slots
        tech_sec = html_out[p3:p4]
        self.assertIn("Android 17 渲染性能大幅优化", tech_sec)
        self.assertIn("Kotlin 2.3 编译器提速实测", tech_sec)
        self.assertIn("Google 推出新一代端侧模型", tech_sec)

        # Entertainment section mixes domestic + international & blocks gossip
        ent_sec = html_out[p4:p5]
        self.assertIn("2027元旦档电影票房破2亿元", ent_sec)
        self.assertIn("好莱坞春季档大片预告片发布", ent_sec)
        self.assertNotIn("某明星被爆出轨绯闻", html_out)
        self.assertNotIn("DW 德国之声中文", html_out)
        self.assertNotIn("RFI 华语", html_out)

    def test_trusted_sources_and_stream_read_safety(self) -> None:
        cfg = config.load_config()
        wc_cfg = cfg["wechat_compliance"]
        kws = config.get_wechat_compliance_keywords(cfg)

        # Trusted domestic/UN source survives false-positive AI wechat_safe=False if free of red-line keywords
        ok_item = {
            "id": "un1",
            "category": "时政要闻",
            "source": "UN News 中文",
            "title_zh": "【世界进行时】联合国发布最新国际局势简报",
            "summary_zh": "联合国通报多地停火谈判与人道援助最新进展。",
            "wechat_safe": False,
        }
        self.assertTrue(config.is_wechat_compliant_item(ok_item, wc_cfg, kws))

        # Trusted source STILL blocked if it hits any red-line keyword
        red_item = {
            "id": "cn_red",
            "category": "时政要闻",
            "source": "中新网国际",
            "title_zh": "涉台海与反间谍敏感报道",
            "summary_zh": "命中硬红线词库必须拦截。",
            "wechat_safe": True,
        }
        self.assertFalse(config.is_wechat_compliant_item(red_item, wc_cfg, kws))

        # _read_limited_bytes does not raise if iter_content yields empty and .content raises RuntimeError
        class _ConsumedResp:
            def iter_content(self, chunk_size: int = 32768):
                return iter([])

            @property
            def content(self) -> bytes:
                raise RuntimeError("The content for this response was already consumed")

        self.assertEqual(fetch._read_limited_bytes(_ConsumedResp()), b"")


if __name__ == "__main__":
    unittest.main()
