"""Offline unit tests for daily-rss pipeline (fetch, ai, cover, weekly, alert, build, notify, wechat_mp)."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts import ai, alert, build, cover, fetch, notify, wechat_mp, weekly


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

            # No key -> skip gracefully
            with patch.dict(os.environ, {}, clear=True):
                rc = ai.enrich_daily(data_dir=root, run_result_file=run_result)
            self.assertEqual(rc, 0)

            # OpenAI-compat fenced JSON response
            mock_resp = MagicMock()
            mock_resp.raise_for_status.return_value = None
            mock_resp.json.return_value = {
                "choices": [
                    {
                        "message": {
                            "content": '```json\n{"tldr":["开源模型迎来新突破"],"highlight_ids":["id1"],"translations":{"id1":{"title_zh":"新开源模型今日发布","summary_zh":"本地推理基准表现出色。"}}}\n```'
                        }
                    }
                ]
            }
            with patch.dict(
                os.environ,
                {"AI_API_KEY": "sk-test", "AI_BASE_URL": "https://api.deepseek.com/v1"},
                clear=True,
            ), patch("scripts.ai.requests.post", return_value=mock_resp):
                rc = ai.enrich_daily(data_dir=root, run_result_file=run_result)
            self.assertEqual(rc, 0)
            saved = json.loads(archive_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["items"][0]["title_zh"], "新开源模型今日发布")
            self.assertEqual(saved["ai_brief"]["highlight_ids"], ["id1"])

            # HTTP error -> degrade gracefully with exit 0
            with patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "gk-test"},
                clear=True,
            ), patch("scripts.ai.requests.post", side_effect=RuntimeError("boom")):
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

            index_html = (dist_dir / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("<script>alert('xss')</script>", index_html)
            self.assertIn("&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;", index_html)
            self.assertIn("今日核心信号", index_html)
            self.assertIn("中文安全标题", index_html)
            self.assertIn("★ 今日必读", index_html)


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
        self.assertIn("ISSUE #001 // 2026-12-29", article["content"])
        self.assertIn("TL;DR // 今日核心信号", article["content"])
        self.assertIn("★ 今日必读", article["content"])
        self.assertIn("开源项目新突破", article["content"])
        self.assertIn("NOISE -3", article["content"])
        self.assertNotIn("<script>", article["content"])
        self.assertIn("另有 1 篇可在网页版查看", article["content"])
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
            self.assertIn("WEEKLY 2026-W53", sent["articles"][0]["content"])
            self.assertIn("精选理由", sent["articles"][0]["content"])


if __name__ == "__main__":
    unittest.main()
