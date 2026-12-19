"""Кабинет: чат с советником по готовой спецификации и сборка правок из этого чата."""

from typing import Dict, Any
from backend.config import resolve_role_llm_config
from backend.core.gemini_client import call_gemini_async, GeminiResult
from backend.core.storage import (
    get_cabinet_chat,
    get_cabinet_chat_since_run,
    save_cabinet_chat,
    save_meta,
    get_full_session,
    get_current_run,
    get_session_token_usage,
)
from backend.core.prompts import CABINET_SYSTEM_PROMPT, CABINET_PATCH_PROMPT


async def ask_cabinet(thread_id: str, user_message: str) -> Dict[str, Any]:
    """В промпт идёт только диалог текущего прогона, чтобы старые версии не мешали."""
    full_session = get_full_session(thread_id)
    if not full_session:
        raise ValueError(f"Сессия {thread_id} не найдена")

    meta = full_session.get("meta", {})
    task = meta.get("task", "")
    spec = full_session.get("final_specification") or full_session.get("director_draft", "")
    current_run = meta.get("current_run") or get_current_run(thread_id)

    full_chat_history = get_cabinet_chat(thread_id)
    run_chat_history = get_cabinet_chat_since_run(thread_id, current_run)

    prompt = (
        f"ИСХОДНАЯ ЗАДАЧА:\n{task}\n\n"
        f"ТЕКУЩАЯ СПЕЦИФИКАЦИЯ / КОНЦЕПТ:\n{spec}\n\n"
    )

    if run_chat_history:
        prompt += "ПРЕДЫДУЩИЙ ДИАЛОГ В КАБИНЕТЕ (текущий прогон, последние реплики):\n"
        for item in run_chat_history[-4:]:
            u = item.get("user", "").strip()
            a = item.get("advisor") or item.get("director") or ""
            if u:
                prompt += f"- Пользователь: {u}\n"
            if a:
                prompt += f"- Главный советник: {a}\n"
        prompt += "\n"

    prompt += f"НОВЫЙ ВОПРОС ПОЛЬЗОВАТЕЛЯ:\n\"\"\"{user_message}\"\"\"\n"
    prompt += "Дай конструктивный, взвешенный и прагматичный ответ Главного советника в чистом Markdown."

    llm_cfg = resolve_role_llm_config("cabinet", meta.get("model_preset"))
    res: GeminiResult = await call_gemini_async(
        prompt=prompt,
        system_instruction=CABINET_SYSTEM_PROMPT,
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        temperature=0.6,
        thread_id=thread_id,
        call_type="cabinet_dialogue",
    )

    advisor_reply = res.text.strip()

    new_entry = {
        "user": user_message,
        "advisor": advisor_reply,
        "tokens": res.total_tokens,
        "cost_usd": res.cost_usd,
        "run_number": current_run,
    }
    full_chat_history.append(new_entry)
    save_cabinet_chat(thread_id, full_chat_history, run_number=current_run)

    save_meta(thread_id, {})
    current_usage = get_session_token_usage(thread_id)

    return {
        "reply": advisor_reply,
        "director_reply": advisor_reply,
        "critic_reply": "",
        "cost_usd": res.cost_usd,
        "total_cost_usd": current_usage.get("total_cost_usd", 0.0),
        "total_tokens": current_usage.get("total_tokens", 0),
        "history": full_chat_history,
    }


async def generate_cabinet_patch(thread_id: str) -> str:
    full_session = get_full_session(thread_id)
    if not full_session:
        raise ValueError(f"Сессия {thread_id} не найдена")

    meta = full_session.get("meta", {})
    current_run = meta.get("current_run") or get_current_run(thread_id)
    chat_history = get_cabinet_chat_since_run(thread_id, current_run)
    if not chat_history:
        raise ValueError("Диалог в Кабинете пуст. Сначала задайте вопрос Советнику и согласуйте изменения.")

    task = meta.get("task", "")
    spec = full_session.get("final_specification") or full_session.get("director_draft", "")

    prompt = (
        f"ИСХОДНАЯ ЗАДАЧА:\n{task}\n\n"
        f"ТЕКУЩИЙ КОНЦЕПТ / СПЕЦИФИКАЦИЯ:\n{spec}\n\n"
        "ИСТОРИЯ СОГЛАСОВАННЫХ ИЗМЕНЕНИЙ В КАБИНЕТЕ:\n"
    )

    for item in chat_history:
        u = item.get("user", "").strip()
        a = item.get("advisor") or item.get("director") or ""
        if u:
            prompt += f"- Пользователь: {u}\n"
        if a:
            prompt += f"- Советник: {a}\n"

    prompt += "\nСформируй структурированный патч требований по шаблону: Опровергнутые гипотезы/факты, Инварианты, Конкретные изменения."

    llm_cfg = resolve_role_llm_config("cabinet_patch", meta.get("model_preset"))
    res: GeminiResult = await call_gemini_async(
        prompt=prompt,
        system_instruction=CABINET_PATCH_PROMPT,
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        temperature=0.3,
        thread_id=thread_id,
        call_type="cabinet_patch",
    )

    save_meta(thread_id, {})
    return res.text.strip()
