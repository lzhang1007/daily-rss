"""Optional AI enrichment: English->Chinese translation, daily TL;DR, highlights, and weekly synthesis."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import requests

from scripts.config import DATA_DIR, RUN_RESULT_FILE

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
LATIN_RE = re.compile(r"[A-Za-z]")
CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def is_mostly_english(text: str) -> bool:
    """Return True if text contains Latin letters and fewer than 15% CJK characters."""
    if not text:
        return False
    latin = len(LATIN_RE.findall(text))
    if latin < 3:
        return False
    cjk = len(CJK_RE.findall(text))
    total = latin + cjk
    return total > 0 and (cjk / total) < 0.15


def detect_ai_provider(env: dict[str, str] | None = None) -> dict[str, str] | None:
    """Auto-detect OpenAI-compatible or native Gemini credentials from environment."""
    src = env if env is not None else os.environ

    ai_key = (src.get("AI_API_KEY") or "").strip()
    if ai_key:
        base_url = (src.get("AI_BASE_URL") or "https://api.deepseek.com/v1").strip().rstrip("/")
        default_model = "deepseek-chat" if "deepseek" in base_url.lower() else "gpt-4o-mini"
        model = (src.get("AI_MODEL") or default_model).strip()
        return {
            "provider": "openai_compat",
            "api_key": ai_key,
            "base_url": base_url,
            "model": model,
        }

    deepseek_key = (src.get("DEEPSEEK_API_KEY") or "").strip()
    if deepseek_key:
        model = (src.get("DEEPSEEK_MODEL") or "deepseek-chat").strip()
        return {
            "provider": "openai_compat",
            "api_key": deepseek_key,
            "base_url": "https://api.deepseek.com/v1",
            "model": model,
        }

    gemini_key = (src.get("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        model = (src.get("GEMINI_MODEL") or "gemini-2.5-flash").strip()
        return {
            "provider": "gemini",
            "api_key": gemini_key,
            "base_url": "https://generativelanguage.googleapis.com/v1beta",
            "model": model,
        }

    return None


def _parse_json_response(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    cleaned = CODE_FENCE_RE.sub("", cleaned).strip()
    # If model wrapped JSON with stray text, extract outermost {...}
    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("AI 返回结果不是 JSON 对象")
    return parsed


def call_ai_json(
    prompt: str,
    *,
    system_prompt: str = "你是资深科技编辑，精通中英文技术内容翻译与信息提炼。请严格只返回合法 JSON。",
    provider_cfg: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[dict[str, Any], str]:
    """Call configured AI provider and return (parsed_json, model_name)."""
    cfg = provider_cfg or detect_ai_provider()
    if not cfg:
        raise RuntimeError("未配置 AI API Key")

    provider = cfg["provider"]
    model = cfg["model"]

    if provider == "openai_compat":
        url = f"{cfg['base_url'].rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
        }
        body: dict[str, Any] = {
            "model": model,
            "temperature": 0.3,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
        }
        resp = requests.post(url, headers=headers, json=body, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI 兼容接口未返回 choices")
        content = str((choices[0].get("message") or {}).get("content") or "")
        return _parse_json_response(content), model

    if provider == "gemini":
        url = f"{cfg['base_url'].rstrip('/')}/models/{model}:generateContent"
        headers = {
            "x-goog-api-key": cfg["api_key"],
            "Content-Type": "application/json",
        }
        body = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.3,
                "responseMimeType": "application/json",
            },
        }
        resp = requests.post(url, headers=headers, json=body, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError("Gemini 接口未返回 candidates")
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        content = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
        return _parse_json_response(content), model

    raise ValueError(f"不支持的 AI provider: {provider!r}")


def _find_target_archive(data_dir: Path, target_date: str | None) -> Path | None:
    if target_date:
        path = data_dir / f"{target_date}.json"
        return path if path.exists() else None
    if not data_dir.exists():
        return None
    files = sorted(
        (p for p in data_dir.glob("*.json") if DATE_FILE_RE.match(p.name)),
        reverse=True,
    )
    return files[0] if files else None


def enrich_daily(
    *,
    target_date: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    data_dir: Path = DATA_DIR,
    run_result_file: Path = RUN_RESULT_FILE,
    max_items: int = 35,
) -> int:
    """Enrich a daily archive with Chinese translations, TL;DR points, and highlight IDs."""
    archive_path = _find_target_archive(data_dir, target_date)
    if not archive_path:
        print("跳过 AI 增强: 未找到每日归档 JSON。")
        return 0

    archive = json.loads(archive_path.read_text(encoding="utf-8"))
    items: list[dict[str, Any]] = list(archive.get("items") or [])
    if not items:
        print(f"[{archive.get('date')}] 今日无文章，跳过 AI 增强。")
        return 0

    provider_cfg = detect_ai_provider()
    sample = items[:max_items]
    translate_ids: list[str] = []
    compact_entries: list[dict[str, Any]] = []
    for it in sample:
        item_id = str(it.get("id") or "")
        title = str(it.get("title") or "")
        summary = str(it.get("summary") or "")
        need_trans = (
            (is_mostly_english(title) or is_mostly_english(summary))
            and (force or not it.get("title_zh"))
        )
        if need_trans and item_id:
            translate_ids.append(item_id)
        compact_entries.append(
            {
                "id": item_id,
                "category": it.get("category", ""),
                "source": it.get("source", ""),
                "title": title[:160],
                "summary": summary[:180],
                "translate": need_trans,
            }
        )

    if dry_run:
        print(
            f"[DRY-RUN] 日期: {archive.get('date')} | 文章数: {len(items)} | "
            f"待翻译英文: {len(translate_ids)} | "
            f"AI 提供商: {provider_cfg['provider'] + '/' + provider_cfg['model'] if provider_cfg else '（未配置）'}"
        )
        return 0

    if not provider_cfg:
        print(
            "跳过 AI 增强: 未检测到 AI_API_KEY / DEEPSEEK_API_KEY / GEMINI_API_KEY，"
            "将直接使用原始 RSS 内容。"
        )
        return 0

    prompt = (
        f"以下是 {archive.get('date')} 抓取的 {len(compact_entries)} 条科技/AI/思考类 RSS 文章。\n"
        "请完成三件事并严格按 JSON 格式输出：\n"
        "1. tldr: 提炼 3 条最值得关注的今日核心信号（每条简体中文 18–42 字，信息密度高、不喊口号）。\n"
        "2. highlight_ids: 从文章列表中挑选 3 篇最值得精读的 id（尽量分布在不同主题，必须是列表里真实存在的 id）。\n"
        "3. translations: 仅针对 translate=true 的文章，返回 {\"id\": {\"title_zh\": \"自然顺滑的中文标题\", \"summary_zh\": \"1-2句中文摘要（原文无摘要则留空）\"}}。\n\n"
        "输出 JSON Schema：\n"
        '{"tldr":["...","...","..."],"highlight_ids":["..."],"translations":{"id":{"title_zh":"...","summary_zh":"..."}}}\n\n'
        "文章列表：\n"
        + json.dumps(compact_entries, ensure_ascii=False)
    )

    try:
        result, model_name = call_ai_json(prompt, provider_cfg=provider_cfg)
    except Exception as exc:
        print(f"[警告] AI 增强失败，已自动降级保留原始内容: {exc}", file=sys.stderr)
        return 0

    valid_ids = {str(it.get("id") or "") for it in items}
    tldr_raw = result.get("tldr") or []
    tldr = [str(x).strip() for x in tldr_raw if str(x).strip()][:4]

    highlights_raw = result.get("highlight_ids") or []
    highlight_ids = [
        str(hid).strip()
        for hid in highlights_raw
        if str(hid).strip() in valid_ids
    ][:3]

    translations = result.get("translations") or {}
    translated_count = 0
    item_updates: dict[str, dict[str, str]] = {}
    if isinstance(translations, dict):
        for it in items:
            iid = str(it.get("id") or "")
            trans = translations.get(iid)
            if not isinstance(trans, dict):
                continue
            title_zh = str(trans.get("title_zh") or "").strip()
            summary_zh = str(trans.get("summary_zh") or "").strip()
            if title_zh:
                it["title_zh"] = title_zh
                item_updates.setdefault(iid, {})["title_zh"] = title_zh
            if summary_zh:
                it["summary_zh"] = summary_zh
                item_updates.setdefault(iid, {})["summary_zh"] = summary_zh
            if title_zh or summary_zh:
                translated_count += 1

    ai_brief = {
        "tldr": tldr,
        "highlight_ids": highlight_ids,
        "model": model_name,
    }
    archive["ai_brief"] = ai_brief
    archive["items"] = items
    archive_path.write_text(
        json.dumps(archive, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Sync enrichment into .tmp_run_result.json if matching date
    if run_result_file.exists():
        try:
            run_data = json.loads(run_result_file.read_text(encoding="utf-8"))
            if run_data.get("date") == archive.get("date"):
                run_data["ai_brief"] = ai_brief
                for it in run_data.get("new_items") or []:
                    upd = item_updates.get(str(it.get("id") or ""))
                    if upd:
                        it.update(upd)
                run_result_file.write_text(
                    json.dumps(run_data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
        except (OSError, json.JSONDecodeError):
            pass

    print(
        f"[成功] AI 增强完成 ({model_name}): 生成 {len(tldr)} 条 TL;DR、"
        f"标记 {len(highlight_ids)} 篇必读、翻译 {translated_count} 篇英文文章"
    )
    return 0


def synthesize_weekly(
    items: list[dict[str, Any]],
    week_label: str,
    date_range: str,
) -> dict[str, Any] | None:
    """Generate weekly theme, intro, trends, and top picks using AI if configured."""
    provider_cfg = detect_ai_provider()
    if not provider_cfg or not items:
        return None

    compact = [
        {
            "id": str(it.get("id") or ""),
            "category": it.get("category", ""),
            "source": it.get("source", ""),
            "title": str(it.get("title_zh") or it.get("title") or "")[:140],
            "summary": str(it.get("summary_zh") or it.get("summary") or "")[:160],
        }
        for it in items[:30]
    ]
    prompt = (
        f"以下是 {week_label}（{date_range}）精选的 {len(compact)} 条科技/AI/独立思考周刊候选文章。\n"
        "请作为极客周刊主编，严格返回如下 JSON：\n"
        '{"theme_title":"本周主题短标题(8-16字)","intro":"一段克制有洞察力的周刊开场白(40-90字)",'
        '"trends":["本周趋势1(18-40字)","本周趋势2","本周趋势3"],'
        '"top_picks":[{"id":"真实存在的id","reason":"推荐理由(15-35字)"}]}\n'
        "其中 top_picks 精选 3 篇。\n\n"
        "文章列表：\n"
        + json.dumps(compact, ensure_ascii=False)
    )
    try:
        result, model_name = call_ai_json(prompt, provider_cfg=provider_cfg)
    except Exception as exc:
        print(f"[警告] 周刊 AI 总结失败，已降级为规则汇总: {exc}", file=sys.stderr)
        return None

    valid_ids = {str(it.get("id") or "") for it in items}
    top_picks = []
    for p in result.get("top_picks") or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()
        reason = str(p.get("reason") or "").strip()
        if pid in valid_ids and reason:
            top_picks.append({"id": pid, "reason": reason})

    return {
        "theme_title": str(result.get("theme_title") or "").strip(),
        "intro": str(result.get("intro") or "").strip(),
        "trends": [str(t).strip() for t in (result.get("trends") or []) if str(t).strip()][:4],
        "top_picks": top_picks[:3],
        "model": model_name,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="为每日 RSS 归档生成 AI 导读与英文翻译")
    parser.add_argument("--date", type=str, default=None, help="指定日期 YYYY-MM-DD")
    parser.add_argument("--force", action="store_true", help="强制重新翻译已有译文的文章")
    parser.add_argument("--dry-run", action="store_true", help="仅检查待处理数量，不调用 API")
    args = parser.parse_args()

    sys.exit(enrich_daily(target_date=args.date, force=args.force, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
