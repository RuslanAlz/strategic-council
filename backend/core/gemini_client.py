"""Вызовы Gemini через google-genai: повторы при 429/503, источники, расчёты и стоимость."""

import asyncio
from typing import List, Dict, Any, Optional
from pydantic import BaseModel
from google import genai
from google.genai import types

from backend.config import (
    DEFAULT_MODEL,
    MODEL_PRICING,
    GOOGLE_CLOUD_PROJECT,
    GOOGLE_CLOUD_LOCATION,
    GEMINI_API_KEY,
    USE_VERTEX_AI,
)

_THINKING_LEVEL_MAP = {
    "minimal": "MINIMAL",
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "HIGH",
}


class GeminiResult(BaseModel):
    text: str
    prompt_tokens: int = 0
    cached_tokens: int = 0
    candidates_tokens: int = 0
    thoughts_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    sources: List[Dict[str, str]] = []
    calculations: List[Dict[str, Any]] = []
    model: str = ""
    finish_reason: Optional[str] = None


_client = None


def get_genai_client() -> genai.Client:
    global _client
    if _client is not None:
        return _client

    if USE_VERTEX_AI:
        print(f"[GeminiClient] Инициализация через Vertex AI (Проект: {GOOGLE_CLOUD_PROJECT}, Локация: {GOOGLE_CLOUD_LOCATION})")
        _client = genai.Client(
            vertexai=True,
            project=GOOGLE_CLOUD_PROJECT,
            location=GOOGLE_CLOUD_LOCATION or "global"
        )
    elif GEMINI_API_KEY:
        print("[GeminiClient] Инициализация через Gemini Developer API Key")
        _client = genai.Client(api_key=GEMINI_API_KEY)
    else:
        print("[GeminiClient] Авторизация через Vertex AI ADC (локация: global)")
        _client = genai.Client(vertexai=True, location="global")

    return _client


def _resolve_model_pricing(model: Optional[str]) -> Dict[str, float]:
    """Тариф по точному имени модели или по префиксу, иначе как у модели по умолчанию."""
    if model:
        if model in MODEL_PRICING:
            return MODEL_PRICING[model]
        lowered = model.lower()
        for key, pricing in MODEL_PRICING.items():
            if lowered.startswith(key.lower()):
                return pricing
    return MODEL_PRICING.get(DEFAULT_MODEL, {"input": 1.50, "cached_input": 0.075, "output": 7.50})


def calculate_cost(
    prompt_tokens: int,
    candidates_tokens: int,
    thoughts_tokens: int = 0,
    model: str = DEFAULT_MODEL,
    cached_content_tokens: int = 0,
) -> float:
    """Стоимость запроса в USD. Токены размышлений считаются по цене выходных."""
    pricing = _resolve_model_pricing(model)
    total_in = max(0, int(prompt_tokens or 0))
    cached_in = min(max(0, int(cached_content_tokens or 0)), total_in)
    uncached_in = total_in - cached_in

    cost_in = (
        uncached_in * pricing["input"] + cached_in * pricing["cached_input"]
    ) / 1_000_000.0
    total_billed_output = max(0, int(candidates_tokens or 0)) + max(0, int(thoughts_tokens or 0))
    cost_out = (total_billed_output * pricing["output"]) / 1_000_000.0
    return round(cost_in + cost_out, 8)


def extract_grounding_sources(response: Any) -> List[Dict[str, str]]:
    """Ссылки, которые вернул Google Search."""
    sources = []
    candidates = getattr(response, "candidates", None)
    if not candidates or len(candidates) == 0:
        return sources

    first_cand = candidates[0]
    grounding_meta = getattr(first_cand, "grounding_metadata", None)
    if not grounding_meta:
        return sources

    chunks = getattr(grounding_meta, "grounding_chunks", None)
    if not chunks:
        return sources

    seen_urls = set()
    for chunk in chunks:
        web_obj = getattr(chunk, "web", None)
        if not web_obj:
            continue

        uri = getattr(web_obj, "uri", None)
        title = getattr(web_obj, "title", None) or getattr(web_obj, "domain", "Источник")
        domain = getattr(web_obj, "domain", "")

        if uri and uri not in seen_urls:
            seen_urls.add(uri)
            sources.append({
                "title": title.strip(),
                "url": uri.strip(),
                "domain": domain.strip()
            })

    return sources


def extract_code_executions(response: Any) -> List[Dict[str, Any]]:
    """Код, который модель запустила, и его вывод. В response.text этого нет."""
    calculations: List[Dict[str, Any]] = []
    candidates = getattr(response, "candidates", None)
    if not candidates or len(candidates) == 0:
        return calculations

    content = getattr(candidates[0], "content", None)
    parts = getattr(content, "parts", None) if content else None
    if not parts:
        return calculations

    for part in parts:
        exec_code = getattr(part, "executable_code", None)
        if exec_code is not None:
            code_str = getattr(exec_code, "code", "") or ""
            lang = str(getattr(exec_code, "language", "PYTHON") or "PYTHON")
            calculations.append({
                "index": len(calculations) + 1,
                "language": lang,
                "code": code_str,
                "outcome": "",
                "output": "",
            })
            continue

        exec_res = getattr(part, "code_execution_result", None)
        if exec_res is not None:
            outcome = str(getattr(exec_res, "outcome", "") or "")
            output = getattr(exec_res, "output", "") or ""
            if calculations and not calculations[-1]["outcome"] and not calculations[-1]["output"]:
                calculations[-1]["outcome"] = outcome
                calculations[-1]["output"] = output
            else:
                calculations.append({
                    "index": len(calculations) + 1,
                    "language": "PYTHON",
                    "code": "",
                    "outcome": outcome,
                    "output": output,
                })

    return calculations


def _extract_finish_reason(response: Any) -> Optional[str]:
    candidates = getattr(response, "candidates", None)
    if not candidates or len(candidates) == 0:
        return None
    raw_reason = getattr(candidates[0], "finish_reason", None)
    if raw_reason is None:
        return None
    return str(getattr(raw_reason, "name", raw_reason))


def _extract_safe_text(response: Any, calculations: List[Dict[str, Any]]) -> tuple[str, Optional[str]]:
    """Текст ответа и finish_reason. Если фильтры заблокировали ответ, вместо пустой строки вернёт предупреждение."""
    finish_reason = _extract_finish_reason(response)
    safety_msg = (
        "### ⚠️ Внимание: Частичная блокировка фильтрами безопасности\n"
        "Модель не смогла вернуть полный текст из-за срабатывания политик безопасности (Safety Ratings). "
        "Рекомендуется скорректировать формулировку задачи или исключить чувствительные термины."
    )

    try:
        raw_text = response.text
    except (ValueError, AttributeError):
        return safety_msg, finish_reason

    if raw_text and raw_text.strip():
        return raw_text, finish_reason

    if finish_reason:
        upper_reason = finish_reason.upper()
        is_stop = upper_reason == "STOP" or upper_reason.endswith(".STOP")
        if not is_stop and not calculations:
            return (
                f"### ⚠️ Внимание: Ответ модели остановлен ({finish_reason})\n"
                f"Модель вернула пустой ответ (finish_reason={finish_reason}). "
                "Рекомендуется скорректировать формулировку задачи или повторить запрос."
            ), finish_reason

    return raw_text or "", finish_reason


def _build_thinking_config(model: str, thinking_level: Optional[str]) -> Optional[types.ThinkingConfig]:
    """Параметр thinking_level есть только у Gemini 4."""
    if (model or "").lower().startswith("gemini-4"):
        raw = (thinking_level or "high").strip().lower()
        normalized = _THINKING_LEVEL_MAP.get(raw, "HIGH")
        return types.ThinkingConfig(thinking_level=normalized)
    return None


def _build_tools(use_google_search: bool, use_code_execution: bool) -> Optional[List[types.Tool]]:
    tools: List[types.Tool] = []
    if use_google_search:
        tools.append(types.Tool(google_search=types.GoogleSearch()))
    if use_code_execution:
        tools.append(types.Tool(code_execution=types.ToolCodeExecution()))
    return tools or None


async def call_gemini_async(
    prompt: str,
    system_instruction: str = None,
    use_google_search: bool = False,
    model: str = None,
    temperature: float = 0.7,
    thread_id: Optional[str] = None,
    call_type: str = "general",
    thinking_level: Optional[str] = None,
    use_code_execution: bool = False,
) -> GeminiResult:
    """Асинхронный, чтобы task.cancel() обрывал запрос сразу."""
    client = get_genai_client()
    target_model = model or DEFAULT_MODEL

    tools = _build_tools(use_google_search=use_google_search, use_code_execution=use_code_execution)
    thinking_config = _build_thinking_config(target_model, thinking_level)

    config = types.GenerateContentConfig(
        temperature=temperature,
        system_instruction=system_instruction,
        tools=tools,
        thinking_config=thinking_config,
    )

    max_retries = 4
    retry_delays = [5, 10, 20, 30]

    for attempt in range(max_retries + 1):
        try:
            response = await client.aio.models.generate_content(
                model=target_model,
                contents=prompt,
                config=config
            )

            calculations = extract_code_executions(response) if use_code_execution else []
            text, finish_reason = _extract_safe_text(response, calculations)

            prompt_tokens = 0
            cached_tokens = 0
            candidates_tokens = 0
            thoughts_tokens = 0
            total_tokens = 0
            usage = getattr(response, "usage_metadata", None)
            if usage:
                prompt_tokens = getattr(usage, "prompt_token_count", 0) or 0
                cached_tokens = getattr(usage, "cached_content_token_count", 0) or 0
                candidates_tokens = getattr(usage, "candidates_token_count", 0) or 0
                thoughts_tokens = getattr(usage, "thoughts_token_count", 0) or 0
                total_tokens = getattr(
                    usage,
                    "total_token_count",
                    prompt_tokens + candidates_tokens + thoughts_tokens
                ) or 0

            cost = calculate_cost(
                prompt_tokens,
                candidates_tokens,
                thoughts_tokens=thoughts_tokens,
                model=target_model,
                cached_content_tokens=cached_tokens,
            )
            sources = extract_grounding_sources(response) if use_google_search else []

            if thread_id:
                try:
                    from backend.core.storage import record_ledger_entry
                    record_ledger_entry(
                        thread_id=thread_id,
                        call_type=call_type,
                        model=target_model,
                        prompt_tokens=prompt_tokens,
                        candidates_tokens=candidates_tokens,
                        thoughts_tokens=thoughts_tokens,
                        total_tokens=total_tokens,
                        cost_usd=cost
                    )
                except Exception as le:
                    print(f"[GeminiClient] Предупреждение записи в ledger ({thread_id}): {le}")

            return GeminiResult(
                text=text,
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                candidates_tokens=candidates_tokens,
                thoughts_tokens=thoughts_tokens,
                total_tokens=total_tokens,
                cost_usd=cost,
                sources=sources,
                calculations=calculations,
                model=target_model,
                finish_reason=finish_reason,
            )

        except asyncio.CancelledError:
            raise

        except Exception as e:
            err_str = str(e)
            is_rate_limit = (
                "429" in err_str
                or "RESOURCE_EXHAUSTED" in err_str
                or getattr(e, "code", None) == 429
            )
            is_server_unavailable = (
                "503" in err_str
                or "UNAVAILABLE" in err_str
                or getattr(e, "code", None) == 503
            )

            if (is_rate_limit or is_server_unavailable) and attempt < max_retries:
                delay = retry_delays[attempt] if attempt < len(retry_delays) else retry_delays[-1]
                if is_rate_limit:
                    print(f"[GeminiClient] Рейт-лимит 429. Ожидание {delay} сек перед повтором... (Попытка {attempt + 1}/{max_retries})")
                else:
                    print(f"[GeminiClient] Сервер временно недоступен (503/UNAVAILABLE). Ожидание {delay} сек перед повтором... (Попытка {attempt + 1}/{max_retries})")
                await asyncio.sleep(delay)
                continue

            error_msg = f"Ошибка при асинхронном вызове Gemini ({target_model}): {err_str}"
            print(f"[GeminiClient Error] {error_msg}")
            raise RuntimeError(error_msg)
