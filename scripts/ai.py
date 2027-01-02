"""Free & configurable AI enrichment: Chinese titles, concise summaries, TL;DR, highlights, and weekly synthesis."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import requests

from scripts.config import (
    DATA_DIR,
    FEEDS_FILE,
    RUN_RESULT_FILE,
    filter_wechat_compliant_items,
    get_wechat_compliance_keywords,
    is_wechat_compliant_text,
    load_config,
    resolve_wechat_category,
)
from scripts.text_utils import clean_summary_noise, to_simplified

DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
LATIN_RE = re.compile(r"[A-Za-z]")
CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
BATCH_SIZE = 10
GH_MODELS_BATCH_SIZE = 5
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0"
)
_gtx_warn_count = 0
_GTX_MAX_WARNS = 3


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
    """Auto-detect AI provider (custom OpenAI-compat, DeepSeek, Gemini, Groq, SiliconFlow, or free GitHub Models)."""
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
            "label": model,
        }

    deepseek_key = (src.get("DEEPSEEK_API_KEY") or "").strip()
    if deepseek_key:
        model = (src.get("DEEPSEEK_MODEL") or "deepseek-chat").strip()
        return {
            "provider": "openai_compat",
            "api_key": deepseek_key,
            "base_url": "https://api.deepseek.com/v1",
            "model": model,
            "label": model,
        }

    gemini_key = (src.get("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        model = (src.get("GEMINI_MODEL") or "gemini-2.5-flash").strip()
        return {
            "provider": "gemini",
            "api_key": gemini_key,
            "base_url": "https://generativelanguage.googleapis.com/v1beta",
            "model": model,
            "label": model,
        }

    groq_key = (src.get("GROQ_API_KEY") or "").strip()
    if groq_key:
        model = (src.get("GROQ_MODEL") or "llama-3.3-70b-versatile").strip()
        return {
            "provider": "openai_compat",
            "api_key": groq_key,
            "base_url": "https://api.groq.com/openai/v1",
            "model": model,
            "label": f"groq/{model}",
        }

    sf_key = (src.get("SILICONFLOW_API_KEY") or "").strip()
    if sf_key:
        model = (src.get("SILICONFLOW_MODEL") or "Qwen/Qwen2.5-7B-Instruct").strip()
        return {
            "provider": "openai_compat",
            "api_key": sf_key,
            "base_url": "https://api.siliconflow.cn/v1",
            "model": model,
            "label": f"siliconflow/{model}",
        }

    # Zero-config free tier inside GitHub Actions using built-in GITHUB_TOKEN + models: read
    enable_gh_models = (src.get("ENABLE_GITHUB_MODELS") or "true").strip().lower()
    gh_token = (src.get("GITHUB_TOKEN") or "").strip()
    if gh_token and enable_gh_models not in ("0", "false", "no", "off"):
        model = (src.get("GITHUB_MODELS_MODEL") or "openai/gpt-4o-mini").strip()
        return {
            "provider": "openai_compat",
            "api_key": gh_token,
            "base_url": "https://models.github.ai/inference",
            "model": model,
            "label": f"github-models/{model}",
        }

    return None


def _parse_json_response(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    cleaned = CODE_FENCE_RE.sub("", cleaned).strip()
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
    system_prompt: str = (
        "你是资深中文科技、财经与国际新闻编辑。请用信息密度高、克制客观的简体中文"
        "提炼新闻核心事实、关键数据与影响，绝不空泛套话。严格只返回合法 JSON。"
    ),
    provider_cfg: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[dict[str, Any], str]:
    """Call configured AI provider and return (parsed_json, model_label)."""
    cfg = provider_cfg or detect_ai_provider()
    if not cfg:
        raise RuntimeError("未配置 AI API Key")

    provider = cfg["provider"]
    model = cfg["model"]
    label = cfg.get("label") or model

    if provider == "openai_compat":
        is_gh_models = "models.github.ai" in cfg["base_url"].lower()
        url = f"{cfg['base_url'].rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
        }
        if is_gh_models:
            headers["Accept"] = "application/vnd.github+json"
            headers["X-GitHub-Api-Version"] = "2022-11-28"

        models_to_try = [model]
        if is_gh_models and model == "openai/gpt-4o-mini":
            models_to_try.append("openai/gpt-4.1-mini")

        last_err: Exception | None = None
        for idx, attempt_model in enumerate(models_to_try):
            body: dict[str, Any] = {
                "model": attempt_model,
                "temperature": 0.25,
                "max_tokens": 2400,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
            }
            if not is_gh_models:
                body["response_format"] = {"type": "json_object"}

            for retry in range(2):
                try:
                    resp = requests.post(url, headers=headers, json=body, timeout=timeout)
                    raw_status = getattr(resp, "status_code", 200)
                    status_code = raw_status if isinstance(raw_status, int) else 200
                    if status_code >= 400:
                        err_snippet = str(getattr(resp, "text", ""))[:240].replace("\n", " ")
                        err = RuntimeError(f"HTTP {status_code} ({attempt_model}): {err_snippet}")
                        if status_code in (429, 500, 502, 503, 504) and retry == 0:
                            last_err = err
                            time.sleep(2.0)
                            continue
                        if is_gh_models and status_code in (400, 404) and idx + 1 < len(models_to_try):
                            last_err = err
                            break
                        raise err
                    data = resp.json()
                    choices = data.get("choices") or []
                    if not choices:
                        raise RuntimeError("OpenAI 兼容接口未返回 choices")
                    content = str((choices[0].get("message") or {}).get("content") or "")
                    used_label = f"github-models/{attempt_model}" if is_gh_models else label
                    return _parse_json_response(content), used_label
                except requests.exceptions.Timeout as exc:
                    last_err = exc
                    if retry == 0:
                        time.sleep(2.0)
                        continue
                    break
                except Exception as exc:
                    last_err = exc
                    break
            else:
                continue
            if not (is_gh_models and idx + 1 < len(models_to_try)):
                break
        assert last_err is not None
        raise last_err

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
                "temperature": 0.25,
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
        return _parse_json_response(content), label

    raise ValueError(f"不支持的 AI provider: {provider!r}")


def _translate_batch_edge(texts: list[str], timeout: int = 10) -> list[str]:
    """Free batch translation from English to Simplified Chinese via Edge Translator."""
    if not texts:
        return []
    try:
        auth_resp = requests.get(
            "https://edge.microsoft.com/translate/auth",
            headers={"User-Agent": BROWSER_UA},
            timeout=timeout,
        )
        auth_resp.raise_for_status()
        token = auth_resp.text.strip()
        if not token:
            print("[警告] Edge 翻译未返回有效令牌", file=sys.stderr)
            return []

        results: list[str] = []
        chunk_size = 12
        for start in range(0, len(texts), chunk_size):
            chunk = texts[start : start + chunk_size]
            body = [{"Text": (t or "").strip()[:480]} for t in chunk]
            resp = requests.post(
                "https://api-edge.cognitive.microsofttranslator.com/translate",
                params={"api-version": "3.0", "to": "zh-Hans"},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "User-Agent": BROWSER_UA,
                },
                json=body,
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list) or len(data) != len(chunk):
                print("[警告] Edge 翻译返回条数不匹配", file=sys.stderr)
                return []
            for entry in data:
                trans_list = entry.get("translations") if isinstance(entry, dict) else None
                if trans_list and isinstance(trans_list[0], dict):
                    raw_out = str(trans_list[0].get("text") or "").strip()
                    results.append(clean_summary_noise(to_simplified(raw_out)))
                else:
                    results.append("")
        return results
    except Exception as exc:
        print(f"[警告] Edge 批量翻译失败，将尝试备用翻译: {exc}", file=sys.stderr)
        return []


def translate_text_to_zh(text: str, timeout: int = 8) -> str:
    """Zero-key free fallback translation from English to Simplified Chinese via Google Translate gtx."""
    global _gtx_warn_count
    cleaned = (text or "").strip()
    if not cleaned or not is_mostly_english(cleaned):
        return ""
    try:
        resp = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": "zh-CN",
                "dt": "t",
                "q": cleaned[:480],
            },
            headers={"User-Agent": BROWSER_UA},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list) or not data or not isinstance(data[0], list):
            return ""
        translated = "".join(str(seg[0]) for seg in data[0] if isinstance(seg, list) and seg and seg[0])
        return clean_summary_noise(to_simplified(translated.strip()))
    except Exception as exc:
        if _gtx_warn_count < _GTX_MAX_WARNS:
            _gtx_warn_count += 1
            print(f"[警告] gtx 翻译失败 ({_gtx_warn_count}/{_GTX_MAX_WARNS}): {exc}", file=sys.stderr)
        return ""


def _run_fallback_translation(items: list[dict[str, Any]], max_workers: int = 3) -> tuple[int, int, str]:
    """Translate remaining English titles/summaries via Edge batch translator, then gtx fallback."""
    tasks: list[tuple[dict[str, Any], str, str]] = []
    for it in items:
        raw_title = str(it.get("title") or "").strip()
        if raw_title and is_mostly_english(raw_title) and not str(it.get("title_zh") or "").strip():
            tasks.append((it, "title_zh", raw_title))
        raw_summary = str(it.get("summary") or it.get("excerpt") or "").strip()
        if raw_summary and is_mostly_english(raw_summary) and not str(it.get("summary_zh") or "").strip():
            tasks.append((it, "summary_zh", raw_summary))

    if not tasks:
        return 0, 0, ""

    t_count = 0
    s_count = 0
    used_edge = False
    used_gtx = False
    remaining: list[tuple[dict[str, Any], str, str]] = []

    edge_outputs = _translate_batch_edge([text for _, _, text in tasks])
    if len(edge_outputs) == len(tasks):
        for (it, field, text), translated in zip(tasks, edge_outputs):
            if translated:
                it[field] = translated
                if it.get("ai_source") in (None, "", "translate_fallback"):
                    it["ai_source"] = "translate_fallback"
                used_edge = True
                if field == "title_zh":
                    t_count += 1
                else:
                    s_count += 1
            else:
                remaining.append((it, field, text))
    else:
        remaining = tasks

    if remaining:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(remaining))) as executor:
            futures = {
                executor.submit(translate_text_to_zh, text): (it, field)
                for it, field, text in remaining
            }
            for future in as_completed(futures):
                it, field = futures[future]
                try:
                    translated = future.result()
                except Exception:
                    translated = ""
                if translated:
                    it[field] = translated
                    if it.get("ai_source") in (None, "", "translate_fallback"):
                        it["ai_source"] = "translate_fallback"
                    used_gtx = True
                    if field == "title_zh":
                        t_count += 1
                    else:
                        s_count += 1

    backend = "edge-translate" if (used_edge and not used_gtx) else (
        "edge+gtx-fallback" if (used_edge and used_gtx) else ("gtx-fallback" if used_gtx else "")
    )
    return t_count, s_count, backend


def _fallback_translate_items(items: list[dict[str, Any]], max_workers: int = 3) -> tuple[int, int]:
    """Translate any remaining English title/summary lacking Chinese fields."""
    t_count, s_count, _ = _run_fallback_translation(items, max_workers=max_workers)
    return t_count, s_count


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


def _build_item_batch_prompt(batch: list[dict[str, Any]]) -> str:
    compact = []
    for it in batch:
        iid = str(it.get("id") or "")
        title = str(it.get("title") or "")
        context = clean_summary_noise(str(it.get("excerpt") or it.get("summary") or ""))[:480]
        need_title_zh = is_mostly_english(title)
        compact.append(
            {
                "id": iid,
                "category": it.get("category", ""),
                "source": it.get("source", ""),
                "title": title[:160],
                "context": context,
                "need_title_zh": need_title_zh,
            }
        )
    return (
        "请为以下新闻/技术文章逐条生成**让读者读完标题和简介就能立刻明白核心意思**的简体中文结果，并同时完成微信公众号合规初审。\n"
        "要求：\n"
        "- 如果 need_title_zh=true，提供自然、准确、简洁的中文标题 title_zh（建议 14–32 个汉字）；否则可省略 title_zh 或留空。\n"
        "- 无论中英文文章，都必须提供 summary_zh：55–90 个汉字的完整陈述句（必须以中文句号「。」结尾），直接说清「发生了什么 + 关键细节/结论或影响」。"
        "严禁出现摄影署名或来源图注（如 Reuters、Getty Images、The New York Times 等），禁止写「本文介绍了」「点击查看」等空话，严禁使用「震惊」「刚刚出大事」「必看」等标题党词汇；"
        "如果 context 较少，请结合 title 与 source 给出客观克制的要点说明，不要编造未提及的数字。\n"
        "- 必须为每条输出布尔值 wechat_safe（true 或 false），精准对照《微信公众平台运营规范》判定是否适合个人公众号发布（严禁过度误杀正常国际/财经新闻）：\n"
        "  • 仅在命中以下 4 类明确红线时设为 false：①中国国内政治红线（中国党政领导人/官员任免、政府政策敏感批评、境外涉华政治攻击、港澳台/台海/两岸敏感言论、涉藏涉疆/民族宗教、国安反间谍、人权团体涉华指责）；"
        "②宣扬/美化恐怖组织或极端主义、渲染血腥残忍细节、教唆违法犯罪；③色情低俗、粗俗脏话辱骂、明星偷拍/出轨/婚外情绯闻、饭圈互撕、无证八卦谣言；"
        "④个股荐股、承诺收益、虚拟货币交易推广或非法集资。\n"
        "  • 以下内容**必须设为 true**：客观陈述事实的国际要闻与海外地区局势播报（如联合国新闻、中新网/界面新闻/BBC World/NPR/Euronews 报道的国际外交声明、地区冲突进展与停火谈判、自然灾害、国际经贸政策）、"
        "财经商业与市场早报（含地缘因素对油价/股市影响的客观分析）、科技工程、体面公开的国内外影视/音乐/游戏/大众明星动态、体育赛果与航天科学。涉及海外冲突时请用克制中性的事实播报口吻，不渲染血腥细节。\n"
        "严格只返回 JSON：\n"
        '{"items":{"id":{"title_zh":"...","summary_zh":"...","wechat_safe":true}}}\n\n'
        "待处理列表：\n"
        + json.dumps(compact, ensure_ascii=False)
    )


def _enrich_batch_with_split(
    batch: list[dict[str, Any]],
    provider_cfg: dict[str, str],
    batch_label: str,
) -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    """Call AI for a batch; on failure with len > 1, binary-split to isolate sensitive/bad items."""
    if not batch:
        return []
    prompt = _build_item_batch_prompt(batch)
    try:
        result, used_model = call_ai_json(prompt, provider_cfg=provider_cfg)
    except Exception as exc:
        if len(batch) > 1:
            mid = len(batch) // 2
            print(
                f"[警告] AI 批次 {batch_label}（{len(batch)} 条）失败，自动二分拆批重试: {exc}",
                file=sys.stderr,
            )
            left = _enrich_batch_with_split(batch[:mid], provider_cfg, f"{batch_label}a")
            right = _enrich_batch_with_split(batch[mid:], provider_cfg, f"{batch_label}b")
            return left + right
        iid = str(batch[0].get("id") or "")
        print(f"[警告] 单条 AI 处理跳过 ({iid}): {exc}", file=sys.stderr)
        return []

    mapping = result.get("items") or result.get("translations") or {}
    out: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    if isinstance(mapping, dict):
        for it in batch:
            iid = str(it.get("id") or "")
            upd = mapping.get(iid)
            if isinstance(upd, dict):
                out.append((it, upd, used_model))
    return out


def _build_brief_prompt(brief_date: str, brief_input: list[dict[str, Any]]) -> str:
    return (
        f"以下是 {brief_date} 精选的 {len(brief_input)} 条新闻（涵盖时政要闻、财经洞察、科技与前沿）。\n"
        "请全部使用简体中文，严格返回 JSON：\n"
        '{"tldr":["要点1","要点2","要点3"],'
        '"cross_insight":"45-80字跨界关联点评",'
        '"highlight_ids":["id1","id2","id3"],'
        '"major_news":[{"id":"id1","title":"精炼中文标题","summary":"45-70字核心概要","reason":"15-30字重磅看点","impact":"30-55字对普通人/市场/技术人的具体影响"}]}\n'
        "要求：\n"
        "- tldr（今日核心信号）提炼 3 条**跨多篇新闻的宏观/行业趋势研判**（每条 20–42 字），概括“今天时政/财经/科技大盘在发生什么变化”，**禁止简单复述 major_news 里单篇新闻的标题或事件**。\n"
        "- cross_insight 用一句克制犀利的点评（45–80 字），串联今天时政、财经、科技三条线之间的深层联动。\n"
        "- highlight_ids 挑选 3 篇最值得精读的 id（必须是列表中真实存在的 id，尽量分布在不同分类）。\n"
        "- major_news（三大重磅焦点）精选 3 篇**具体单篇必读报道**（尽量时政、财经、科技各 1 条），id 必须真实存在，给出具体事件概要、看点与影响解读，与 tldr 形成“宏观趋势 + 单篇焦点”互补而不重复。\n\n"
        + json.dumps(brief_input, ensure_ascii=False)
    )


def _build_wechat_brief_prompt(brief_date: str, brief_input: list[dict[str, Any]]) -> str:
    return (
        f"以下是 {brief_date} 经过微信公众号合规筛选后的 {len(brief_input)} 条精选资讯（涵盖国际要闻、财经洞察、科技与前沿、文娱星闻与体育科学）。\n"
        "请全部使用客观克制的简体中文，严格符合《微信公众平台运营规范》，严格返回 JSON：\n"
        '{"tldr":["要点1","要点2","要点3"],'
        '"cross_insight":"45-80字跨界关联点评",'
        '"highlight_ids":["id1","id2","id3"],'
        '"major_news":[{"id":"id1","title":"精炼中文标题","summary":"45-70字核心概要","reason":"15-30字关注点","impact":"30-55字对行业/技术人/普通人的客观影响"}]}\n'
        "合规与内容要求：\n"
        "- 严禁涉及国内时政、党政领导人、港澳台/民族宗教/领土/国安反间谍或境外涉华政治评论；国际动态仅作客观事实陈述，不带煽动性或血腥表述。\n"
        "- 严禁荐股、承诺收益、引导买卖股票或虚拟币，涉及市场数据保持中性客观；严禁标题党、低俗绯闻、饭圈引战或粗俗表述。\n"
        "- tldr（今日核心信号）提炼 3 条**跨多篇资讯的国际/财经/科技宏观趋势**（每条 20–42 字），**禁止简单复述 major_news 里单篇标题或事件**。\n"
        "- cross_insight 用一句克制有洞察力的点评（45–80 字），串联今天国际动态、财经商业与科技前沿之间的深层联动。\n"
        "- highlight_ids 挑选 3 篇最值得精读的 id（必须是列表中真实存在的 id，尽量覆盖不同栏目）。\n"
        "- major_news（今日三大焦点）精选 3 篇**具体单篇必读报道**（优先国际要闻、财经洞察、科技与前沿各 1 篇），id 必须真实存在，与 tldr 形成“宏观趋势 + 单篇焦点”互补而不重复。\n\n"
        + json.dumps(brief_input, ensure_ascii=False)
    )


def _parse_brief_payload(
    brief_res: dict[str, Any],
    valid_ids: set[str],
    compliance_keywords: list[str] | None = None,
) -> tuple[list[str], str, list[str], list[dict[str, str]]]:
    kws = compliance_keywords or []
    new_tldr = [
        to_simplified(str(x).strip())
        for x in (brief_res.get("tldr") or [])
        if str(x).strip() and is_wechat_compliant_text(str(x), kws)
    ][:4]
    raw_cross = to_simplified(str(brief_res.get("cross_insight") or "").strip())
    new_cross = raw_cross if (raw_cross and is_wechat_compliant_text(raw_cross, kws)) else ""
    new_hl = [
        str(hid).strip()
        for hid in (brief_res.get("highlight_ids") or [])
        if str(hid).strip() in valid_ids
    ][:3]
    new_major: list[dict[str, str]] = []
    for entry in brief_res.get("major_news") or []:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if mid not in valid_ids:
            continue
        m_title = to_simplified(str(entry.get("title") or "").strip())
        m_summary = to_simplified(str(entry.get("summary") or "").strip())
        m_reason = to_simplified(str(entry.get("reason") or "").strip())
        m_impact = to_simplified(str(entry.get("impact") or "").strip())
        if kws and not is_wechat_compliant_text(f"{m_title} {m_summary} {m_reason} {m_impact}", kws):
            continue
        major_item: dict[str, str] = {
            "id": mid,
            "title": m_title,
            "summary": m_summary,
            "reason": m_reason,
        }
        if m_impact:
            major_item["impact"] = m_impact
        new_major.append(major_item)
    return new_tldr, new_cross, new_hl, new_major[:3]


def _format_brief_input(
    candidates: list[dict[str, Any]],
    wechat_compliance_cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    return [
        {
            "id": str(it.get("id") or ""),
            "category": (
                resolve_wechat_category(str(it.get("category") or ""), wechat_compliance_cfg)
                if wechat_compliance_cfg is not None
                else it.get("category", "")
            ),
            "source": it.get("source", ""),
            "title": str(it.get("title_zh") or it.get("title") or "")[:120],
            "summary": str(it.get("summary_zh") or it.get("summary") or "")[:140],
        }
        for it in candidates
    ]


def enrich_daily(
    *,
    target_date: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    data_dir: Path = DATA_DIR,
    run_result_file: Path = RUN_RESULT_FILE,
    config_path: Path = FEEDS_FILE,
    max_items: int = 45,
) -> int:
    """Enrich daily items in safe batches with Chinese headlines, 45-85 char summaries, TL;DR & highlights."""
    archive_path = _find_target_archive(data_dir, target_date)
    if not archive_path:
        print("跳过 AI 增强: 未找到每日归档 JSON。")
        return 0

    try:
        cfg = load_config(config_path)
    except Exception:
        cfg = {"filters": {"compliance_exclude_keywords": []}, "wechat_compliance": {"enabled": True}}

    archive = json.loads(archive_path.read_text(encoding="utf-8"))
    items: list[dict[str, Any]] = list(archive.get("items") or [])
    if not items:
        print(f"[{archive.get('date')}] 今日无文章，跳过 AI 增强。")
        return 0

    # Normalize all items first (Traditional -> Simplified + strip photo/wire noise)
    for it in items:
        for field in ("title", "summary", "excerpt", "title_zh", "summary_zh"):
            if isinstance(it.get(field), str) and it[field]:
                val = to_simplified(it[field])
                if field in ("summary", "excerpt", "summary_zh"):
                    val = clean_summary_noise(val)
                it[field] = val

    provider_cfg = detect_ai_provider()
    pending_items = [
        it for it in items[:max_items]
        if force
        or not str(it.get("summary_zh") or "").strip()
        or (provider_cfg is not None and it.get("ai_source") == "translate_fallback")
        or (is_mostly_english(str(it.get("title") or "")) and not str(it.get("title_zh") or "").strip())
    ]

    if dry_run:
        print(
            f"[DRY-RUN] 日期: {archive.get('date')} | 文章数: {len(items)} | "
            f"待概括/翻译: {len(pending_items)} | "
            f"AI 提供商: {provider_cfg['label'] if provider_cfg else '（未配置，将使用免费机器翻译兜底）'}"
        )
        return 0

    item_updates: dict[str, dict[str, Any]] = {}
    model_name = provider_cfg.get("label") or provider_cfg["model"] if provider_cfg else "edge-translate"
    enriched_count = 0
    translated_count = 0
    llm_success_count = 0

    # Step 1: Process items in small batches via AI (binary-split on failure + 2x concurrency for non-GH-Models)
    if provider_cfg:
        is_gh_models = "models.github.ai" in provider_cfg.get("base_url", "").lower()
        effective_batch_size = GH_MODELS_BATCH_SIZE if is_gh_models else BATCH_SIZE
        batches = [
            (batch_idx + 1, pending_items[start : start + effective_batch_size])
            for batch_idx, start in enumerate(range(0, len(pending_items), effective_batch_size))
        ]
        batch_outputs: dict[int, list[tuple[dict[str, Any], dict[str, Any], str]]] = {}
        if is_gh_models or len(batches) <= 1:
            for idx, (label_num, batch) in enumerate(batches):
                if idx > 0 and is_gh_models:
                    time.sleep(1.2)
                batch_outputs[label_num] = _enrich_batch_with_split(batch, provider_cfg, str(label_num))
        else:
            with ThreadPoolExecutor(max_workers=min(2, len(batches))) as executor:
                futures = {
                    executor.submit(_enrich_batch_with_split, batch, provider_cfg, str(label_num)): label_num
                    for label_num, batch in batches
                }
                for fut in as_completed(futures):
                    label_num = futures[fut]
                    try:
                        batch_outputs[label_num] = fut.result()
                    except Exception as exc:
                        print(f"[警告] AI 批次 {label_num} 并发异常: {exc}", file=sys.stderr)
                        batch_outputs[label_num] = []

        for label_num, _ in batches:
            for it, upd, used_model in batch_outputs.get(label_num) or []:
                model_name = used_model
                iid = str(it.get("id") or "")
                t_zh = to_simplified(str(upd.get("title_zh") or "").strip())
                s_zh = clean_summary_noise(to_simplified(str(upd.get("summary_zh") or "").strip()))
                updated_by_llm = False
                if t_zh and is_mostly_english(str(it.get("title") or "")):
                    it["title_zh"] = t_zh
                    item_updates.setdefault(iid, {})["title_zh"] = t_zh
                    translated_count += 1
                    updated_by_llm = True
                if s_zh:
                    it["summary_zh"] = s_zh
                    item_updates.setdefault(iid, {})["summary_zh"] = s_zh
                    enriched_count += 1
                    updated_by_llm = True
                if isinstance(upd.get("wechat_safe"), bool):
                    it["wechat_safe"] = upd["wechat_safe"]
                    item_updates.setdefault(iid, {})["wechat_safe"] = upd["wechat_safe"]
                if updated_by_llm:
                    it["ai_source"] = used_model
                    item_updates.setdefault(iid, {})["ai_source"] = used_model
                    llm_success_count += 1
    else:
        print(
            "提示: 未检测到 AI API Key，将跳过 TL;DR 并启用免费翻译兜底将英文标题与摘要转为简体中文。"
        )

    # Step 1.5: Guarantee NO English title or summary stays untranslated (free zero-key fallback)
    fb_t, fb_s, fb_backend = _run_fallback_translation(items[:max_items])
    if fb_t or fb_s:
        print(f"[兜底翻译:{fb_backend}] 已免费补充翻译标题 {fb_t} 篇、摘要 {fb_s} 篇")
        translated_count += fb_t
        enriched_count += fb_s
        if llm_success_count == 0 and fb_backend:
            model_name = fb_backend
        for it in items[:max_items]:
            iid = str(it.get("id") or "")
            if it.get("title_zh"):
                item_updates.setdefault(iid, {})["title_zh"] = str(it["title_zh"])
            if it.get("summary_zh"):
                item_updates.setdefault(iid, {})["summary_zh"] = str(it["summary_zh"])
            if it.get("ai_source"):
                item_updates.setdefault(iid, {})["ai_source"] = str(it["ai_source"])

    # Step 2: Generate concise cross-category TL;DR + cross_insight + 3 highlight IDs + 3 major news recommendations
    existing_brief = archive.get("ai_brief") or {}
    tldr = [to_simplified(str(x)) for x in (existing_brief.get("tldr") or []) if str(x).strip()]
    cross_insight = to_simplified(str(existing_brief.get("cross_insight") or "").strip())
    highlight_ids = list(existing_brief.get("highlight_ids") or [])
    major_news: list[dict[str, str]] = list(existing_brief.get("major_news") or [])
    existing_model = str(existing_brief.get("model") or "")
    if provider_cfg and (
        force
        or not tldr
        or not major_news
        or not cross_insight
        or pending_items
        or existing_model in ("", "gtx-fallback", "edge-fallback", "edge-translate", "edge+gtx-fallback")
    ):
        brief_date = str(archive.get("date") or "")
        all_candidates = items[:max_items]
        brief_res: dict[str, Any] | None = None
        try:
            brief_res, model_name = call_ai_json(
                _build_brief_prompt(brief_date, _format_brief_input(all_candidates)),
                provider_cfg=provider_cfg,
            )
        except Exception as exc:
            safe_candidates = [
                it for it in all_candidates
                if it.get("ai_source") and it.get("ai_source") != "translate_fallback"
            ]
            if 0 < len(safe_candidates) < len(all_candidates):
                print(
                    f"[警告] AI 今日核心信号首次生成失败，剔除 {len(all_candidates) - len(safe_candidates)} 条未通过项后重试: {exc}",
                    file=sys.stderr,
                )
                try:
                    brief_res, model_name = call_ai_json(
                        _build_brief_prompt(brief_date, _format_brief_input(safe_candidates)),
                        provider_cfg=provider_cfg,
                    )
                except Exception as exc2:
                    print(f"[警告] AI 今日核心信号重试仍失败，保留旧值: {exc2}", file=sys.stderr)
            else:
                print(f"[警告] AI 今日核心信号生成失败，保留旧值: {exc}", file=sys.stderr)

        if brief_res is not None:
            valid_ids = {str(it.get("id") or "") for it in items}
            new_tldr, new_cross, new_hl, new_major = _parse_brief_payload(brief_res, valid_ids)
            if new_tldr:
                tldr = new_tldr
            if new_cross:
                cross_insight = new_cross
            if new_hl:
                highlight_ids = new_hl
            if new_major:
                major_news = new_major

    ai_brief: dict[str, Any] = {
        "tldr": tldr,
        "highlight_ids": highlight_ids,
        "major_news": major_news,
        "model": model_name,
    }
    if cross_insight:
        ai_brief["cross_insight"] = cross_insight

    # Step 2.5: Generate a dedicated WeChat-compliant brief strictly from compliant finance+tech items
    existing_wx_brief = archive.get("wechat_brief") or {}
    wx_tldr = [to_simplified(str(x)) for x in (existing_wx_brief.get("tldr") or []) if str(x).strip()]
    wx_cross = to_simplified(str(existing_wx_brief.get("cross_insight") or "").strip())
    wx_hl = list(existing_wx_brief.get("highlight_ids") or [])
    wx_major: list[dict[str, str]] = list(existing_wx_brief.get("major_news") or [])
    wx_model = str(existing_wx_brief.get("model") or "")
    wx_candidates = filter_wechat_compliant_items(items[:max_items], cfg)
    wx_kws = get_wechat_compliance_keywords(cfg)
    wc_cfg = cfg.get("wechat_compliance") or {}
    if provider_cfg and wx_candidates and (
        force
        or not wx_tldr
        or not wx_major
        or not wx_cross
        or pending_items
        or wx_model in ("", "gtx-fallback", "edge-fallback", "edge-translate", "edge+gtx-fallback")
    ):
        brief_date = str(archive.get("date") or "")
        wx_res: dict[str, Any] | None = None
        try:
            wx_res, wx_model = call_ai_json(
                _build_wechat_brief_prompt(brief_date, _format_brief_input(wx_candidates, wc_cfg)),
                provider_cfg=provider_cfg,
            )
        except Exception as exc:
            safe_wx = [
                it for it in wx_candidates
                if it.get("ai_source") and it.get("ai_source") != "translate_fallback"
            ]
            if 0 < len(safe_wx) < len(wx_candidates):
                try:
                    wx_res, wx_model = call_ai_json(
                        _build_wechat_brief_prompt(brief_date, _format_brief_input(safe_wx, wc_cfg)),
                        provider_cfg=provider_cfg,
                    )
                except Exception as exc2:
                    print(f"[警告] 公众号合规速览重试失败: {exc2}", file=sys.stderr)
            else:
                print(f"[警告] 公众号合规速览生成失败: {exc}", file=sys.stderr)

        if wx_res is not None:
            valid_wx_ids = {str(it.get("id") or "") for it in wx_candidates}
            n_tldr, n_cross, n_hl, n_major = _parse_brief_payload(wx_res, valid_wx_ids, wx_kws)
            if n_tldr:
                wx_tldr = n_tldr
            if n_cross:
                wx_cross = n_cross
            if n_hl:
                wx_hl = n_hl
            if n_major:
                wx_major = n_major

    wechat_brief: dict[str, Any] = {
        "tldr": wx_tldr,
        "highlight_ids": wx_hl,
        "major_news": wx_major,
        "model": wx_model or model_name,
    }
    if wx_cross:
        wechat_brief["cross_insight"] = wx_cross

    archive["ai_brief"] = ai_brief
    if wx_tldr or wx_major or wx_cross:
        archive["wechat_brief"] = wechat_brief
    archive["items"] = items
    archive_path.write_text(
        json.dumps(archive, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if run_result_file.exists():
        try:
            run_data = json.loads(run_result_file.read_text(encoding="utf-8"))
            if run_data.get("date") == archive.get("date"):
                run_data["ai_brief"] = ai_brief
                if wx_tldr or wx_major or wx_cross:
                    run_data["wechat_brief"] = wechat_brief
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

    wx_blocked = sum(1 for it in items if it.get("wechat_safe") is False)
    print(
        f"[成功] AI 增强完成 ({model_name}): 概括 {enriched_count} 篇、"
        f"翻译标题 {translated_count} 篇、TL;DR {len(tldr)} 条、必读 {len(highlight_ids)} 篇、"
        f"公众号合规候选 {len(wx_candidates)} 篇（AI 标记拦截 {wx_blocked} 篇）"
    )
    return 0


def synthesize_weekly(
    items: list[dict[str, Any]],
    week_label: str,
    date_range: str,
    *,
    candidate_timelines: list[dict[str, Any]] | None = None,
    wechat_compliant: bool = False,
) -> dict[str, Any] | None:
    """Generate weekly theme, intro, trends, top picks, and multi-day timelines using AI if configured."""
    provider_cfg = detect_ai_provider()
    if not provider_cfg or not items:
        return None

    compact = [
        {
            "id": str(it.get("id") or ""),
            "date": str(it.get("source_date") or ""),
            "category": it.get("category", ""),
            "source": it.get("source", ""),
            "title": str(it.get("title_zh") or it.get("title") or "")[:140],
            "summary": str(it.get("summary_zh") or it.get("summary") or "")[:160],
        }
        for it in items[:30]
    ]
    tl_hint = ""
    if candidate_timelines:
        tl_hint = (
            "\n算法初步识别的跨日热点线索（仅供参考，请提炼更清晰的时间线）：\n"
            + json.dumps(
                [{"topic": t.get("topic"), "days_span": t.get("days_span")} for t in candidate_timelines[:4]],
                ensure_ascii=False,
            )
            + "\n"
        )
    domain_desc = "国际、财经、科技与文娱体育" if wechat_compliant else "时政/财经/科技/文娱体育"
    compliance_rules = (
        "- 严格遵守《微信公众平台运营规范》：严禁涉及国内时政、党政领导人、港澳台/民族宗教/国安反间谍或境外涉华政治评论；"
        "国际事件仅作客观中立陈述；严禁荐股、承诺收益或引导买卖；严禁低俗绯闻、饭圈互撕、标题党或粗俗词汇。\n"
        if wechat_compliant
        else ""
    )
    prompt = (
        f"以下是 {week_label}（{date_range}）精选的 {len(compact)} 条{domain_desc}周刊候选文章。\n"
        "请作为主编，严格返回如下 JSON：\n"
        '{"theme_title":"本周主题短标题(8-16字)","intro":"一段克制有洞察力的周刊开场白(40-90字)",'
        '"trends":["本周趋势1(18-40字)","本周趋势2","本周趋势3"],'
        '"top_picks":[{"id":"真实存在的id","reason":"推荐理由(15-35字)"}],'
        '"timelines":[{"topic":"事件短标题(6-18字)","summary":"一句话脉络总结(25-55字)",'
        '"events":[{"date":"YYYY-MM-DD","id":"真实存在的id","note":"节点进展(12-28字)"}]}]}\n'
        "要求：\n"
        + compliance_rules
        + "- top_picks 精选 3 篇。\n"
        "- timelines 挑选 2–4 条贯穿本周多天、或同主题持续演进的热点脉络（每条 2–4 个事件节点，id 必须真实存在，按时间正序排列）。\n"
        + tl_hint
        + "\n文章列表：\n"
        + json.dumps(compact, ensure_ascii=False)
    )
    try:
        result, model_name = call_ai_json(prompt, provider_cfg=provider_cfg)
    except Exception as exc:
        print(f"[警告] 周刊 AI 总结失败，已降级为规则汇总: {exc}", file=sys.stderr)
        return None

    item_map = {str(it.get("id") or ""): it for it in items if it.get("id")}
    top_picks = []
    for p in result.get("top_picks") or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()
        reason = str(p.get("reason") or "").strip()
        if pid in item_map and reason:
            top_picks.append({"id": pid, "reason": to_simplified(reason)})

    timelines_out: list[dict[str, Any]] = []
    for tl in result.get("timelines") or []:
        if not isinstance(tl, dict):
            continue
        topic = to_simplified(str(tl.get("topic") or "").strip())
        summary = to_simplified(str(tl.get("summary") or "").strip())
        raw_events = tl.get("events") or []
        events: list[dict[str, str]] = []
        seen_ev: set[str] = set()
        for ev in raw_events:
            if not isinstance(ev, dict):
                continue
            eid = str(ev.get("id") or "").strip()
            src_it = item_map.get(eid)
            if not src_it or eid in seen_ev:
                continue
            seen_ev.add(eid)
            ev_date = str(ev.get("date") or src_it.get("source_date") or "").strip()
            events.append(
                {
                    "date": ev_date,
                    "title": to_simplified(str(src_it.get("title_zh") or src_it.get("title") or "")),
                    "source": str(src_it.get("source") or ""),
                    "link": str(src_it.get("link") or ""),
                    "note": to_simplified(str(ev.get("note") or "").strip()),
                }
            )
        events.sort(key=lambda e: e["date"])
        if topic and len(events) >= 2:
            distinct_dates = {e["date"] for e in events if e["date"]}
            timelines_out.append(
                {
                    "topic": topic,
                    "summary": summary,
                    "days_span": max(1, len(distinct_dates)),
                    "events": events[:5],
                }
            )

    out: dict[str, Any] = {
        "theme_title": to_simplified(str(result.get("theme_title") or "").strip()),
        "intro": to_simplified(str(result.get("intro") or "").strip()),
        "trends": [to_simplified(str(t).strip()) for t in (result.get("trends") or []) if str(t).strip()][:4],
        "top_picks": top_picks[:3],
        "model": model_name,
    }
    if timelines_out:
        out["timelines"] = timelines_out[:4]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="为每日 RSS 归档生成中文翻译、核心概括与 TL;DR")
    parser.add_argument("--date", type=str, default=None, help="指定日期 YYYY-MM-DD")
    parser.add_argument("--force", action="store_true", help="强制重新生成全部摘要与译文")
    parser.add_argument("--dry-run", action="store_true", help="仅检查待处理数量，不调用 API")
    args = parser.parse_args()

    sys.exit(enrich_daily(target_date=args.date, force=args.force, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
