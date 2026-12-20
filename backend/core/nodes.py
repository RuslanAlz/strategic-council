"""
Узлы графа Совета Стратегов.

interrupt() вынесен в отдельные узлы без вызовов LLM. После паузы LangGraph выполняет
узел заново с первой строки, и модель в том же узле вызывалась бы (и оплачивалась) дважды.
"""

import json
import re
from datetime import datetime
from typing import Dict, Any, Optional, Tuple, List
from langgraph.types import interrupt

from backend.config import resolve_role_llm_config, normalize_preset
from backend.core.state import AgentCouncilState
from backend.core.gemini_client import call_gemini_async
from backend.core.storage import (
    save_artifact,
    get_artifact,
    save_meta,
    get_meta,
    get_session_token_usage,
    init_new_run,
    update_run_status,
    get_current_run,
    get_run_dir,
    save_calculation_artifact,
)
from backend.core.prompts import (
    DIRECTOR_CLARIFICATION_CHECK_PROMPT,
    DIRECTOR_DRAFT_PROMPT,
    CRITIC_PROMPT,
    REALIST_PROMPT,
    VALIDATOR_PROMPT,
    SYNTHESIZER_PROMPT,
    AUDIT_GATE_PROMPT,
    format_reference_dna_directive,
)


def get_system_temporal_context() -> str:
    now = datetime.now()
    return f"ТЕКУЩАЯ ДАТА СИСТЕМЫ: {now.strftime('%B %Y')} (Текущий год: {now.year}).\n"


def parse_verdict_header(text: str) -> Tuple[str, Optional[str], str]:
    """
    Достаёт VERDICT и REASON из первых строк ответа агента.
    Возвращает (verdict, reason, текст без этих строк). Без вердикта считаем, что PROCEED.
    """
    if not text:
        return ("PROCEED", None, "")

    head = text[:1000]
    verdict_match = re.search(
        r'VERDICT:\s*\**\s*(PROCEED|ARCHITECTURAL_ADAPTATION|FATAL_REJECT|CONSTRAINT_CONFLICT)\s*\**',
        head,
        re.IGNORECASE,
    )
    reason_match = re.search(r'REASON:\s*\**\s*([^\n\r]+)', head, re.IGNORECASE)

    verdict = verdict_match.group(1).upper() if verdict_match else "PROCEED"
    reason = reason_match.group(1).strip() if reason_match else None

    if reason and (reason in ["-", "—", "–"] or reason.lower() in ["прочерк", "нет", "none", "опущено"]):
        reason = None

    clean_lines = []
    lines = text.splitlines(keepends=True)
    header_stripped = False

    for idx, line in enumerate(lines):
        if idx < 6 and not header_stripped:
            stripped = line.strip()
            if re.match(r'^\**\s*VERDICT:', stripped, re.I) or re.match(r'^\**\s*REASON:', stripped, re.I):
                continue
            if stripped == "":
                continue
            header_stripped = True
            clean_lines.append(line)
        else:
            clean_lines.append(line)

    clean_text = "".join(clean_lines).strip()
    return (verdict, reason, clean_text if clean_text else text.strip())


def format_user_constraints(state: AgentCouncilState) -> str:
    """Диалог уточнения и правки пользователя одним блоком для промпта."""
    parts = []
    dialogue = state.get("clarification_dialogue") or []
    if dialogue:
        dialogue_lines = []
        for item in dialogue:
            role = item.get("role", "").upper()
            role_title = "ДИРЕКТОР" if role == "DIRECTOR" else "ПОЛЬЗОВАТЕЛЬ"
            content = item.get("content", "").strip()
            dialogue_lines.append(f"- {role_title}: {content}")
        parts.append("ДЕТАЛИ ИЗ ДИАЛОГА УТОЧНЕНИЯ:\n" + "\n".join(dialogue_lines))

    feedback = state.get("user_feedback")
    if feedback and str(feedback).strip():
        parts.append(f"АКТИВНЫЕ ПРАВКИ / ОБРАТНАЯ СВЯЗЬ ПОЛЬЗОВАТЕЛЯ:\n{str(feedback).strip()}")

    return "\n\n".join(parts).strip()


def _next_ledger_id(ledger: List[Dict[str, Any]], prefix: str) -> str:
    max_num = 0
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$", re.IGNORECASE)
    for entry in ledger:
        eid = str(entry.get("id", "")).strip()
        m = pattern.match(eid)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"{prefix}{max_num + 1}"


def _append_facts(
    ledger: List[Dict[str, Any]],
    new_texts: List[str],
    prefix: str,
    fact_type: str,
    source: str = "",
) -> List[Dict[str, Any]]:
    updated = [dict(item) for item in (ledger or []) if isinstance(item, dict)]
    existing_norm = {str(item.get("text", "")).strip().lower() for item in updated}
    for raw in new_texts:
        txt = str(raw or "").strip()
        if not txt or txt.lower() in existing_norm:
            continue
        existing_norm.add(txt.lower())
        entry: Dict[str, Any] = {
            "id": _next_ledger_id(updated, prefix),
            "type": fact_type,
            "text": txt,
        }
        if source:
            entry["source"] = source
        updated.append(entry)
    return updated


def _append_calc_facts(
    ledger: List[Dict[str, Any]],
    output: str,
    code_file: str,
    first_id: int,
) -> List[Dict[str, Any]]:
    """
    Записывает результаты одного запуска Python. Строки вида "A7: название = значение"
    получают свой номер, на него Валидатор ссылается в отчёте. Вывод без номеров
    записывается одним фактом.
    """
    numbered = re.findall(r'^\s*\[?A(\d+)\]?\s*:\s*(\S.*)$', output, re.MULTILINE)
    if not numbered:
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        summary = "; ".join(lines)[:500] or "расчёт выполнен, вывода нет"
        return _append_facts(ledger, [f"Python [{code_file}]: {summary}"], prefix="A", fact_type="algebraic")

    updated = [dict(item) for item in ledger]
    # Занятые номера идут последними, чтобы не отобрать номер у правильно пронумерованных
    for number, text in sorted(numbered, key=lambda pair: int(pair[0]) < first_id):
        entry = {"id": f"A{number}", "type": "algebraic", "text": f"Python [{code_file}]: {text.strip()[:200]}"}
        if int(number) < first_id:
            # Номер занят прошлым кругом, старый факт не перезаписываем
            entry["id"] = _next_ledger_id(updated, "A")
        # Повторный запуск после правки кода уточняет тот же результат
        updated = [item for item in updated if item.get("id") != entry["id"]]
        updated.append(entry)
    return updated


def format_facts_ledger(ledger: List[Dict[str, Any]]) -> str:
    if not ledger:
        return ""
    lines = []
    for item in ledger:
        fid = item.get("id", "?")
        ftext = item.get("text", "").strip()
        fsrc = item.get("source", "").strip()
        if fsrc:
            lines.append(f"- [{fid}] {ftext} (Источник: {fsrc})")
        else:
            lines.append(f"- [{fid}] {ftext}")
    return "\n".join(lines)


def _format_domain_context(state: AgentCouncilState) -> str:
    """Профиль задачи, факты и отклонённые гипотезы для промпта."""
    blocks = []
    clean_profile = _public_profile(state.get("task_profile") or {})
    if clean_profile:
        blocks.append(f"ПРОФИЛЬ ЗАДАЧИ (task_profile):\n{json.dumps(clean_profile, ensure_ascii=False)}")

    ledger_str = format_facts_ledger(state.get("facts_ledger") or [])
    if ledger_str:
        blocks.append(f"РЕЕСТР ВЕРИФИЦИРОВАННЫХ ФАКТОВ И РАСЧЁТОВ:\n{ledger_str}")

    invariants = state.get("confirmed_invariants") or []
    if invariants:
        inv_lines = "\n".join(f"- {item}" for item in invariants if str(item).strip())
        if inv_lines:
            blocks.append(f"ПОДТВЕРЖДЁННЫЕ ИНВАРИАНТЫ АРХИТЕКТУРЫ:\n{inv_lines}")

    failed = state.get("failed_hypotheses") or []
    if failed:
        fail_lines = "\n".join(f"- {item}" for item in failed if str(item).strip())
        if fail_lines:
            blocks.append(f"РЕЕСТР ОПРОВЕРГНУТЫХ ГИПОТЕЗ (ПОВТОРНЫЙ ПРЕДЛОГ ЗАПРЕЩЁН):\n{fail_lines}")

    return "\n\n".join(blocks).strip()


def _shared_context(state: AgentCouncilState) -> str:
    """Ограничения пользователя и факты, которые получает каждый агент после Директора."""
    context = ""
    user_constraints = format_user_constraints(state)
    if user_constraints:
        context += f"УТВЕРЖДЕННЫЕ ОГРАНИЧЕНИЯ И ПРАВКИ ПОЛЬЗОВАТЕЛЯ:\n{user_constraints}\n\n"
    domain_ctx = _format_domain_context(state)
    if domain_ctx:
        context += f"{domain_ctx}\n\n"
    return context


def _public_profile(task_profile: Dict[str, Any]) -> Dict[str, Any]:
    """Профиль без служебных ключей (_pending_clarification)."""
    return {k: v for k, v in task_profile.items() if not str(k).startswith("_")}


def _split_verdict(
    role: str, verdict: str, reason: Optional[str], report: str, default_conflict: str, default_reject: str
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Переводит вердикт в пару (rejection_reason, constraint_conflict), по которой выбирает путь граф."""
    if verdict == "CONSTRAINT_CONFLICT":
        conflict = {
            "source": role.lower(),
            "reason": reason or default_conflict,
            "options": _extract_conflict_options(report),
            "report": report,
        }
        print(f"[{role}] ВЕРДИКТ CONSTRAINT_CONFLICT: {conflict['reason']}")
        return None, conflict
    if verdict == "FATAL_REJECT":
        rejection = reason or default_reject
        print(f"[{role}] ВЕРДИКТ FATAL_REJECT: {rejection}")
        return rejection, None
    print(f"[{role}] ВЕРДИКТ: {verdict}" + (f" ({reason})" if reason else ""))
    return None, None


def _extract_conflict_options(report: str) -> List[str]:
    options: List[str] = []
    for line in (report or "").splitlines():
        stripped = line.strip()
        if re.match(r'^(?:[-*#>\s]*)?(?:\*\*)?(?:Вариант|Option)\s+[АБВABC123]\b', stripped, re.IGNORECASE):
            options.append(re.sub(r'^[-*#>\s]+', '', stripped))
    return options[:4]


def _extract_search_facts(report: str) -> List[Tuple[str, str]]:
    """Строки из блока SEARCH_FACTS в виде [(text, source), ...]."""
    if not report:
        return []
    match = re.search(r'SEARCH_FACTS:\s*(.*)$', report, re.IGNORECASE | re.DOTALL)
    if not match:
        return []
    block = match.group(1).strip()
    if not block or block.lower().startswith("none"):
        return []
    facts: List[Tuple[str, str]] = []
    for line in block.splitlines():
        s = line.strip()
        if not s:
            continue
        if not (s.startswith("-") or s.startswith("*") or re.match(r'^\[S\d+\]', s, re.I)):
            continue
        cleaned = re.sub(r'^[-*]\s*', '', s)
        cleaned = re.sub(r'^\[S\d+\]\s*', '', cleaned, flags=re.I).strip()
        src_match = re.search(r'\(Источник:\s*([^)]+)\)\s*$', cleaned, re.IGNORECASE)
        src = ""
        if src_match:
            src = src_match.group(1).strip()
            cleaned = cleaned[:src_match.start()].strip()
        if cleaned and cleaned.lower() != "none":
            facts.append((cleaned, src))
    return facts


def _parse_validation_header(text: str) -> Tuple[str, List[str]]:
    if not text:
        return ("PASS", [])
    status_match = re.search(r'VALIDATION_STATUS:\s*\**\s*(PASS|BLOCKING_ISSUES)\s*\**', text[:1000], re.IGNORECASE)
    status = status_match.group(1).upper() if status_match else "PASS"
    issues: List[str] = []
    block_match = re.search(r'BLOCKING_ISSUES:\s*(.*?)(?:\n\s*\n|\n#|\Z)', text, re.IGNORECASE | re.DOTALL)
    if block_match:
        raw_block = block_match.group(1).strip()
        if raw_block and not raw_block.lower().startswith("none"):
            for line in raw_block.splitlines():
                s = line.strip()
                if re.match(r'^(?:\d+\.|[-*])\s+', s):
                    item = re.sub(r'^(?:\d+\.|[-*])\s+', '', s).strip()
                    if item and item.lower() != "none":
                        issues.append(item)
    if issues and status == "PASS":
        status = "BLOCKING_ISSUES"
    return (status, issues)


def _extract_falsified_hypotheses(feedback: Optional[str], existing: List[str]) -> List[str]:
    result = [str(x).strip() for x in (existing or []) if str(x).strip()]
    if not feedback or not str(feedback).strip():
        return result
    fb = str(feedback)
    m = re.search(
        r'Опровергнутые гипотезы/факты:\**\s*(.*?)(?:\n\s*\*\s*\*\*|\n###|\Z)',
        fb,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        chunk = m.group(1).strip().strip("[]").strip()
        if chunk and chunk.lower() not in ("нет", "none", "-", "—", "отсутствуют"):
            for part in re.split(r'[;\n]+', chunk):
                clean = re.sub(r'^[-*]\s*', '', part).strip()
                if clean and clean not in result:
                    result.append(clean)
    return result


def _extract_blacklist_terms(state: AgentCouncilState) -> List[str]:
    """Запреты из задачи и реестра фактов, только короткие точные фразы."""
    terms: List[str] = []
    sources_text = [str(state.get("task", ""))]
    for entry in state.get("facts_ledger") or []:
        t = str(entry.get("text", ""))
        if any(kw in t.lower() for kw in ("blacklist", "запрещ", "нельзя", "исключить")):
            sources_text.append(t)
    for blob in sources_text:
        for m in re.finditer(r'(?:запрещено|blacklist|недоступны?)[:\s]+([^\n.;]+)', blob, re.IGNORECASE):
            raw = m.group(1).strip()
            for token in re.split(r'[,/]+', raw):
                tok = token.strip().strip('"').strip("'")
                if 3 <= len(tok) <= 32 and tok.lower() not in ("нет", "none", "и т.д.", "api"):
                    terms.append(tok)
    return list(dict.fromkeys(terms))


def _split_fact_refs(raw_ids: str) -> List[str]:
    """Разбирает ссылки из тега: "A1, A3–A5" -> ["A1", "A3", "A4", "A5"]."""
    def expand(match: re.Match) -> str:
        prefix, start, end = match.group(1), int(match.group(2)), int(match.group(3))
        if not start <= end <= start + 100:
            return match.group(0)
        return ", ".join(f"{prefix}{n}" for n in range(start, end + 1))

    expanded = re.sub(r'\b([USA])(\d+)\s*[-–—]\s*\1?(\d+)\b', expand, raw_ids.upper())
    return [ref for ref in re.split(r'[,;\s]+', expanded) if ref]


def sanitize_specification(spec_md: str, state: AgentCouncilState) -> Tuple[str, List[str]]:
    """
    Проверяет спецификацию без LLM: снимает отметки [x], сверяет ссылки на факты с реестром,
    ищет упоминания запрещённого. Возвращает (текст, список замечаний).
    """
    if not spec_md:
        return ("", [])

    flags: List[str] = []
    cleaned = spec_md

    # Модель любит отмечать пункты выполненными, хотя проект ещё не начат
    x_pattern = re.compile(r'^(\s*[-*]\s*)\[[xX]\]', re.MULTILINE)
    cleaned, x_count = x_pattern.subn(r'\1[ ]', cleaned)
    if x_count > 0:
        flags.append(f"Снято {x_count} неподтверждённых отметок [x] в чеклисте (заменены на [ ]).")

    ledger = state.get("facts_ledger") or []
    valid_ids = {str(item.get("id", "")).strip().upper() for item in ledger if item.get("id")}

    bare_tags = re.findall(r'\[VERIFIED_DATA\]', cleaned, re.IGNORECASE)
    if bare_tags:
        flags.append(f"Обнаружен тег [VERIFIED_DATA] без ID реестра (U#/S#): {len(bare_tags)} шт.")
        cleaned = re.sub(r'\[VERIFIED_DATA\]', '[UNVERIFIED_TAG_FLAGGED]', cleaned, flags=re.IGNORECASE)

    # Модель может смешать теги в одних скобках: [VERIFIED_DATA: S1, ALGEBRAIC_CHECK: A1]
    id_rules = {
        "VERIFIED_DATA": (r'[US]\d+', "отсутствует в реестре facts_ledger"),
        "ALGEBRAIC_CHECK": (r'A\d+', "отсутствует расчёт в facts_ledger"),
    }
    for match in re.finditer(r'\[((?:VERIFIED_DATA|ALGEBRAIC_CHECK):[^\]]+)\]', cleaned, re.IGNORECASE):
        pieces = re.split(r'(VERIFIED_DATA|ALGEBRAIC_CHECK):', match.group(1), flags=re.IGNORECASE)
        for tag, raw_ids in zip(pieces[1::2], pieces[2::2]):
            id_pattern, problem = id_rules[tag.upper()]
            refs = _split_fact_refs(raw_ids)
            invalid = [r for r in refs if not re.fullmatch(id_pattern, r) or r not in valid_ids]
            if not refs or invalid:
                flags.append(f"Неподтверждённый тег {match.group(0)}: {problem}.")

    blacklist_terms = _extract_blacklist_terms(state)
    if blacklist_terms:
        for line in cleaned.splitlines():
            low = line.lower()
            if any(neg in low for neg in ("blacklist", "запрещ", "исключ", "не использ", "недопустим", "out of scope")):
                continue
            for term in blacklist_terms:
                if re.search(rf'\b{re.escape(term.lower())}\b', low):
                    flags.append(f"Потенциальное нарушение HARD BLACKLIST: упоминание '{term}'.")
                    break

    return (cleaned, flags)


async def clarification_check_node(state: AgentCouncilState) -> dict:
    """
    Решает, хватает ли вводных, и заполняет профиль задачи и первые факты.
    При доработке вопросов не задаёт, а записывает правки пользователя в реестр фактов.
    """
    thread_id = state.get("thread_id", "default")
    task = state.get("task", "")
    dialogue = list(state.get("clarification_dialogue") or [])
    is_clarified = state.get("is_clarified", False)
    user_feedback = state.get("user_feedback")
    rejection_reason = state.get("rejection_reason")
    facts_ledger = list(state.get("facts_ledger") or [])
    task_profile = dict(state.get("task_profile") or {})

    if rejection_reason:
        return {
            "is_clarified": True,
            "status": "debating",
        }

    is_refine = bool(user_feedback and str(user_feedback).strip())

    if is_clarified and not is_refine:
        return {
            "is_clarified": True,
            "status": "debating",
        }

    llm_cfg = resolve_role_llm_config("clarifier", state.get("model_preset"))
    check_prompt = f"Задача пользователя:\n\"\"\"{task}\"\"\"\n"
    if dialogue:
        check_prompt += f"\nПредыдущий диалог: {json.dumps(dialogue, ensure_ascii=False)}"
    if is_refine:
        check_prompt += f"\nОбратная связь / правки пользователя (refine):\n\"\"\"{user_feedback}\"\"\"\n"

    check_res = await call_gemini_async(
        prompt=check_prompt,
        system_instruction=f"{get_system_temporal_context()}\n{DIRECTOR_CLARIFICATION_CHECK_PROMPT}",
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        temperature=0.2,
        thread_id=thread_id,
        call_type="clarification_check",
    )

    try:
        cleaned = check_res.text.replace("```json", "").replace("```", "").strip()
        check_data = json.loads(cleaned)
    except Exception:
        check_data = {"needs_clarification": False}

    raw_profile = check_data.get("task_profile")
    if isinstance(raw_profile, dict):
        task_profile.update(raw_profile)

    initial_facts = check_data.get("initial_facts") or []
    if isinstance(initial_facts, list) and initial_facts:
        facts_ledger = _append_facts(facts_ledger, initial_facts, prefix="U", fact_type="user")

    if is_refine:
        facts_ledger = _append_facts(facts_ledger, [str(user_feedback).strip()], prefix="U", fact_type="user")
        save_meta(thread_id, {
            "status": "debating",
            "task_profile": _public_profile(task_profile),
            "facts_ledger": facts_ledger,
        })
        return {
            "is_clarified": True,
            "task_profile": task_profile,
            "facts_ledger": facts_ledger,
            "status": "debating",
            "token_usage": get_session_token_usage(thread_id),
        }

    if check_data.get("needs_clarification"):
        question = check_data.get("question", "Пожалуйста, уточните ключевые требования к задаче.")
        reasoning = check_data.get("reasoning", "")
        task_profile["_pending_clarification"] = {"question": question, "reasoning": reasoning}
        save_meta(thread_id, {
            "status": "clarifying",
            "task_profile": _public_profile(task_profile),
            "facts_ledger": facts_ledger,
        })
        return {
            "is_clarified": False,
            "task_profile": task_profile,
            "facts_ledger": facts_ledger,
            "status": "clarifying",
            "token_usage": get_session_token_usage(thread_id),
        }

    save_meta(thread_id, {
        "status": "debating",
        "task_profile": _public_profile(task_profile),
        "facts_ledger": facts_ledger,
    })
    return {
        "is_clarified": True,
        "task_profile": task_profile,
        "facts_ledger": facts_ledger,
        "status": "debating",
        "token_usage": get_session_token_usage(thread_id),
    }


async def clarify_interrupt_node(state: AgentCouncilState) -> dict:
    """Пауза: задаёт пользователю уточняющий вопрос."""
    thread_id = state.get("thread_id", "default")
    dialogue = list(state.get("clarification_dialogue") or [])
    task_profile = dict(state.get("task_profile") or {})
    facts_ledger = list(state.get("facts_ledger") or [])

    pending = task_profile.pop("_pending_clarification", {}) or {}
    question = pending.get("question") or "Пожалуйста, уточните ключевые требования к задаче."
    reasoning = pending.get("reasoning", "")

    save_meta(thread_id, {"status": "clarifying"})

    user_response = interrupt({
        "type": "clarification_needed",
        "question": question,
        "reasoning": reasoning,
    })

    answer_text = str(user_response).strip()
    dialogue.append({"role": "director", "content": question})
    dialogue.append({"role": "user", "content": answer_text})
    if answer_text:
        facts_ledger = _append_facts(facts_ledger, [answer_text], prefix="U", fact_type="user")

    save_meta(thread_id, {"status": "debating", "facts_ledger": facts_ledger})
    effective_preset = normalize_preset((get_meta(thread_id) or {}).get("model_preset") or state.get("model_preset"))
    return {
        "clarification_dialogue": dialogue,
        "is_clarified": True,
        "task_profile": task_profile,
        "facts_ledger": facts_ledger,
        "model_preset": effective_preset,
        "status": "debating",
    }


async def conflict_interrupt_node(state: AgentCouncilState) -> dict:
    """Пауза: ограничения несовместимы, выбирает пользователь. Пивотом не считается."""
    thread_id = state.get("thread_id", "default")
    conflict = state.get("constraint_conflict") or {}
    dialogue = list(state.get("clarification_dialogue") or [])
    facts_ledger = list(state.get("facts_ledger") or [])
    pivot_count = state.get("pivot_count", 0)

    save_meta(thread_id, {"status": "clarifying"})

    user_choice = interrupt({
        "type": "constraint_conflict",
        "reason": conflict.get("reason", "Обнаружен конфликт ограничений."),
        "options": conflict.get("options", []),
        "report": conflict.get("report", ""),
        "source": conflict.get("source", "critic"),
        "message": "Совет обнаружил конфликт ограничений. Выберите вариант (А, Б, В) или укажите свой компромисс.",
    })

    choice_text = str(user_choice).strip()
    dialogue.append({
        "role": "director",
        "content": f"Конфликт ограничений: {conflict.get('reason', '')}",
    })
    dialogue.append({
        "role": "user",
        "content": f"Выбор по конфликту ограничений: {choice_text}",
    })
    if choice_text:
        facts_ledger = _append_facts(facts_ledger, [f"Решение конфликта: {choice_text}"], prefix="U", fact_type="user")

    save_meta(thread_id, {"status": "debating", "facts_ledger": facts_ledger})
    effective_preset = normalize_preset((get_meta(thread_id) or {}).get("model_preset") or state.get("model_preset"))
    return {
        "clarification_dialogue": dialogue,
        "facts_ledger": facts_ledger,
        "constraint_conflict": None,
        "rejection_reason": None,
        "pivot_count": pivot_count,
        "model_preset": effective_preset,
        "status": "debating",
    }


async def director_node(state: AgentCouncilState) -> dict:
    """Пишет концепт. После отказа Совета начинает новый прогон и увеличивает pivot_count."""
    thread_id = state.get("thread_id", "default")
    task = state.get("task", "")
    dialogue = list(state.get("clarification_dialogue") or [])
    user_feedback = state.get("user_feedback")
    rejection_reason = state.get("rejection_reason")
    pivot_count = state.get("pivot_count", 0)
    failed_hypotheses = list(state.get("failed_hypotheses") or [])

    current_run = get_current_run(thread_id)
    run_dir = get_run_dir(thread_id, current_run)
    if not (run_dir / "meta_run.json").exists():
        current_run = init_new_run(thread_id, run_type="initial")

    prompt_content = f"ИСХОДНАЯ ЗАДАЧА:\n{task}\n\n"

    domain_ctx = _format_domain_context(state)
    if domain_ctx:
        prompt_content += f"{domain_ctx}\n\n"

    reference_dna = state.get("reference_dna")
    if reference_dna and str(reference_dna).strip():
        prompt_content += format_reference_dna_directive(str(reference_dna).strip()) + "\n\n"

    is_pivoting = bool(rejection_reason)
    if is_pivoting:
        pivot_count += 1
        if rejection_reason not in failed_hypotheses:
            failed_hypotheses.append(rejection_reason)
        current_run = init_new_run(thread_id, run_type="pivot", reason=rejection_reason)
        print(f"[Director] Запуск Пивота #{pivot_count} (Прогон #{current_run}). Причина отклонения: {rejection_reason}")

        reason_upper = (rejection_reason or "").upper()
        if "ПИВОТ КАНАЛА" in reason_upper:
            prompt_content += (
                f"ВНИМАНИЕ: Сработал ПИВОТ КАНАЛА ДИСТРИБУЦИИ / МОНЕТИЗАЦИИ:\n{rejection_reason}\n\n"
                f"ЗАДАЧА \"{task}\" И ТЕХНИЧЕСКОЕ ЯДРО ПРОДУКТА НЕИЗМЕННЫ.\n"
                f"СОХРАНИ жизнеспособную архитектуру продукта, но ПОЛНОСТЬЮ перепроектируй канал дистрибуции, "
                f"способ привлечения клиентов и модель приема/вывода платежей под подтверждённые ограничения и бюджет.\n\n"
            )
        elif "ПИВОТ ПРОДУКТА" in reason_upper:
            prompt_content += (
                f"ВНИМАНИЕ: Сработал ПИВОТ ПРОДУКТА (неликвидность или отсутствие спроса):\n{rejection_reason}\n\n"
                f"ЗАДАЧА \"{task}\" И ПРЕДМЕТНАЯ ОБЛАСТЬ НЕИЗМЕННЫ. Запрещено менять нишу.\n"
                f"Кардинально переработай формат продукта под готовую ценность для клиента либо предложи альтернативную сильную гипотезу реализации.\n\n"
            )
        else:
            prompt_content += (
                f"ВНИМАНИЕ: Предыдущий концепт отклонен Советом по причине:\n{rejection_reason}\n\n"
                f"ЗАДАЧА \"{task}\" И ПРЕДМЕТНАЯ ОБЛАСТЬ НЕИЗМЕННЫ. Запрещено менять нишу.\n"
                f"Адаптируй архитектуру строго в соответствии с причиной отказа: устрани фатальные барьеры, сохранив жизнеспособные части концепта "
                f"(при необходимости переходи на локальную обработку, открытые источники данных или автономные скрипты).\n\n"
            )

    if dialogue:
        prompt_content += "ДЕТАЛИ ИЗ ДИАЛОГА УТОЧНЕНИЯ:\n"
        for item in dialogue:
            prompt_content += f"- {item['role'].upper()}: {item['content']}\n"
        prompt_content += "\n"

    if user_feedback and not is_pivoting:
        prompt_content += (
            f"ЗАМЕЧАНИЯ И ПАТЧ ДЛЯ ДОРАБОТКИ ОТ ПОЛЬЗОВАТЕЛЯ:\n{user_feedback}\n\n"
            f"ДИРЕКТИВА ДИРЕКТОРУ ПО ДОРАБОТКЕ:\n"
            f"Сохрани подтверждённые инварианты архитектуры, полностью исключи опровергнутые гипотезы "
            f"и фундаментально переработай концепт с учётом замечаний пользователя и реестра фактов.\n\n"
        )

    llm_cfg = resolve_role_llm_config("director", state.get("model_preset"))
    draft_res = await call_gemini_async(
        prompt=prompt_content,
        system_instruction=f"{get_system_temporal_context()}\n{DIRECTOR_DRAFT_PROMPT}",
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        temperature=0.6,
        thread_id=thread_id,
        call_type="director_draft",
    )
    draft = draft_res.text

    save_artifact(thread_id, "01_director_draft.md", draft)
    save_meta(thread_id, {
        "status": "debating",
        "pivot_count": pivot_count,
        "current_run": current_run,
        "sources": [],
        "failed_hypotheses": failed_hypotheses,
    })

    return {
        "director_draft": draft,
        "clarification_dialogue": dialogue,
        "is_clarified": True,
        "status": "debating",
        "critic_report": "",
        "realist_report": "",
        "sources": [],
        "calculations": [],
        "validation_report": "",
        "validation_status": "",
        "blocking_issues": [],
        "constraint_conflict": None,
        "audit_report": None,
        "rejection_reason": None,
        "pivot_count": pivot_count,
        "failed_hypotheses": failed_hypotheses,
        "current_run": current_run,
        "is_aborted": False,
        "token_usage": get_session_token_usage(thread_id),
    }


async def critic_node(state: AgentCouncilState) -> dict:
    """Ищет ошибки в предпосылках концепта и выносит вердикт."""
    thread_id = state.get("thread_id", "default")
    task = state.get("task", "")
    director_draft = state.get("director_draft", "")

    critique_input = (
        f"ЗАДАЧА ПОЛЬЗОВАТЕЛЯ:\n{task}\n\n"
        f"{_shared_context(state)}"
        f"КОНЦЕПТ И ФОКУСЫ ВНИМАНИЯ ДИРЕКТОРА:\n{director_draft}\n\n"
        f"Найди фундаментальные ошибки в предпосылках Директора и укажи на 'слона в комнате'."
    )

    llm_cfg = resolve_role_llm_config("critic", state.get("model_preset"))
    critic_res = await call_gemini_async(
        prompt=critique_input,
        system_instruction=f"{get_system_temporal_context()}\n{CRITIC_PROMPT}",
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        temperature=0.35,
        thread_id=thread_id,
        call_type="critic_attack",
    )
    verdict, reason, clean_report = parse_verdict_header(critic_res.text)

    save_artifact(thread_id, "02_critic.md", clean_report)
    save_meta(thread_id, {"status": "debating"})

    rejection_reason, constraint_conflict = _split_verdict(
        "Critic", verdict, reason, clean_report,
        default_conflict="Неустранимый конфликт пользовательских ограничений.",
        default_reject="Фундаментальная ошибка в архитектурных предпосылках концепта.",
    )

    return {
        "critic_report": clean_report,
        "rejection_reason": rejection_reason,
        "constraint_conflict": constraint_conflict,
        "pivot_count": state.get("pivot_count", 0),
        "status": "debating",
        "token_usage": get_session_token_usage(thread_id),
    }


async def realist_node(state: AgentCouncilState) -> dict:
    """Проверяет концепт через Google Search и записывает найденное в реестр фактов (S1, S2...)."""
    thread_id = state.get("thread_id", "default")
    task = state.get("task", "")
    director_draft = state.get("director_draft", "")
    critic_report = state.get("critic_report", "")

    realist_input = (
        f"ЗАДАЧА ПОЛЬЗОВАТЕЛЯ:\n{task}\n\n"
        f"{_shared_context(state)}"
        f"КОНЦЕПТ ДИРЕКТОРА:\n{director_draft}\n\n"
        f"КРИТИКА ЗАМА (DEVIL'S ADVOCATE):\n{critic_report}\n\n"
        f"Используй Google Search! Проверь факты, реальные цены, аналоги и законы. Опровергни иллюзии."
    )

    llm_cfg = resolve_role_llm_config("realist", state.get("model_preset"))
    realist_res = await call_gemini_async(
        prompt=realist_input,
        system_instruction=f"{get_system_temporal_context()}\n{REALIST_PROMPT}",
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        use_google_search=True,
        temperature=0.4,
        thread_id=thread_id,
        call_type="realist_search",
    )
    verdict, reason, clean_report = parse_verdict_header(realist_res.text)
    sources = realist_res.sources

    facts_ledger = list(state.get("facts_ledger") or [])
    for fact_text, fact_src in _extract_search_facts(clean_report):
        facts_ledger = _append_facts(facts_ledger, [fact_text], prefix="S", fact_type="search", source=fact_src)

    save_artifact(thread_id, "03_realist.md", clean_report)
    save_meta(thread_id, {"status": "debating", "sources": sources, "facts_ledger": facts_ledger})

    rejection_reason, constraint_conflict = _split_verdict(
        "Realist", verdict, reason, clean_report,
        default_conflict="Неустранимый конфликт внешних ограничений.",
        default_reject="Фактическая недостижимость критических технологий или запретительные финансовые барьеры.",
    )

    return {
        "realist_report": clean_report,
        "sources": sources,
        "facts_ledger": facts_ledger,
        "rejection_reason": rejection_reason,
        "constraint_conflict": constraint_conflict,
        "pivot_count": state.get("pivot_count", 0),
        "status": "debating",
        "token_usage": get_session_token_usage(thread_id),
    }


async def validator_node(state: AgentCouncilState) -> dict:
    """Проверяет расчёты: Gemini сам пишет и запускает Python (code execution)."""
    thread_id = state.get("thread_id", "default")
    task = state.get("task", "")
    director_draft = state.get("director_draft", "")
    critic_report = state.get("critic_report", "")
    realist_report = state.get("realist_report", "")
    facts_ledger = list(state.get("facts_ledger") or [])
    first_calc_id = int(_next_ledger_id(facts_ledger, "A")[1:])

    validation_input = (
        f"ИСХОДНАЯ ЗАДАЧА:\n{task}\n\n"
        f"{_shared_context(state)}"
        f"АРХИТЕКТУРНЫЙ ЧЕРТЕЖ ДИРЕКТОРА:\n{director_draft}\n\n"
        f"ОТЧЕТ ЗАМА (DEVIL'S ADVOCATE):\n{critic_report}\n\n"
        f"ДАННЫЕ РЕАЛИСТА ИЗ ПОИСКА:\n{realist_report}\n\n"
        f"Проведи жесткий стресс-тест архитектурной хрупкости, краевых случаев и вычислений через Python code_execution.\n"
        f"Новые расчёты нумеруй начиная с A{first_calc_id}."
    )

    llm_cfg = resolve_role_llm_config("validator", state.get("model_preset"))
    val_res = await call_gemini_async(
        prompt=validation_input,
        system_instruction=f"{get_system_temporal_context()}\n{VALIDATOR_PROMPT}",
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        use_google_search=False,
        use_code_execution=True,
        temperature=0.4,
        thread_id=thread_id,
        call_type="validator_test",
    )
    val_report = val_res.text

    validation_status, blocking_issues = _parse_validation_header(val_report)
    raw_calcs = getattr(val_res, "calculations", None) or []
    curr_run = state.get("current_run") or get_current_run(thread_id)
    saved_calcs: List[Dict[str, Any]] = []

    for idx, calc in enumerate(raw_calcs, start=1):
        code_txt = calc.get("code", "")
        outcome_txt = calc.get("outcome", "")
        output_txt = calc.get("output", "")
        label_txt = calc.get("label", "check")
        saved = save_calculation_artifact(
            thread_id=thread_id,
            run_number=curr_run,
            index=idx,
            code=code_txt,
            outcome=outcome_txt,
            output=output_txt,
            label=label_txt,
        )
        saved_calcs.append(saved)
        # Упавший расчёт остаётся в файлах прогона, но ничего не доказывает
        if not outcome_txt.endswith("OUTCOME_OK"):
            continue
        facts_ledger = _append_calc_facts(
            facts_ledger, output_txt or "", saved.get("code_file", "calc"), first_calc_id
        )

    save_artifact(thread_id, "04_validator.md", val_report)
    save_meta(thread_id, {"status": "debating", "facts_ledger": facts_ledger})

    return {
        "validation_report": val_report,
        "calculations": saved_calcs,
        "validation_status": validation_status,
        "blocking_issues": blocking_issues,
        "facts_ledger": facts_ledger,
        "status": "debating",
        "token_usage": get_session_token_usage(thread_id),
    }


async def synthesizer_node(state: AgentCouncilState) -> dict:
    """Собирает итоговую спецификацию. После второго отказа пишет короткий отчёт без вызова LLM."""
    thread_id = state.get("thread_id", "default")
    task = state.get("task", "")
    director_draft = state.get("director_draft", "")
    critic_report = state.get("critic_report", "")
    realist_report = state.get("realist_report", "")
    validation_report = state.get("validation_report", "")
    blocking_issues = state.get("blocking_issues") or []
    rejection_reason = state.get("rejection_reason")
    pivot_count = state.get("pivot_count", 0)
    is_aborted = state.get("is_aborted", False)

    if (rejection_reason and pivot_count >= 1) or is_aborted:
        print(f"[Synthesizer] Double Death (Пивот #{pivot_count}), отчёт без вызова LLM")
        reason_text = rejection_reason or "Повторное отклонение технической гипотезы Советом Стратегов."
        static_report = (
            "# 🛑 Проект приостановлен: Архитектурный тупик\n\n"
            "Совет Стратегов отклонил обе предложенные технические гипотезы реализации.\n\n"
            f"**Причина финального отклонения**: {reason_text}\n\n"
            "### Рекомендация:\n"
            "Перейдите в Кабинет Главного советника для ручной корректировки вводных или выбора альтернативной бизнес-модели.\n"
        )
        save_artifact(thread_id, "05_specification.md", static_report)
        curr_run = get_current_run(thread_id)
        update_run_status(thread_id, curr_run, status="aborted", extra={"reason": reason_text})
        save_meta(thread_id, {
            "status": "aborted",
            "is_aborted": True,
            "pivot_count": pivot_count,
        })

        return {
            "final_specification": static_report,
            "status": "aborted",
            "is_aborted": True,
            "current_run": curr_run,
            "user_feedback": None,
            "token_usage": get_session_token_usage(thread_id),
        }

    blocking_block = ""
    if blocking_issues:
        blocking_block = "BLOCKING_ISSUES ВАЛИДАТОРА (ОБЯЗАТЕЛЬНО ЗАКРЫТЬ В СПЕЦИФИКАЦИИ):\n" + "\n".join(
            f"- {b}" for b in blocking_issues
        ) + "\n\n"

    synth_input = (
        f"ИСХОДНАЯ ЗАДАЧА:\n{task}\n\n"
        f"{_shared_context(state)}"
        f"{blocking_block}"
        f"ДРАФТ ДИРЕКТОРА:\n{director_draft}\n\n"
        f"КРИТИКА ЗАМА ДИРЕКТОРА:\n{critic_report}\n\n"
        f"ФАКТЫ ИЗ GOOGLE SEARCH (РЕАЛИСТ):\n{realist_report}\n\n"
        f"СТРЕСС-ТЕСТ И РАСЧЁТЫ (ВАЛИДАТОР):\n{validation_report}\n\n"
        f"Синтезируй финальную адаптивную производственную спецификацию."
    )

    llm_cfg = resolve_role_llm_config("synthesizer", state.get("model_preset"))
    synth_res = await call_gemini_async(
        prompt=synth_input,
        system_instruction=f"{get_system_temporal_context()}\n{SYNTHESIZER_PROMPT}",
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        temperature=0.45,
        thread_id=thread_id,
        call_type="synthesizer_spec",
    )
    spec = synth_res.text

    save_meta(thread_id, {"status": "debating", "pivot_count": pivot_count})
    return {
        "final_specification": spec,
        "status": "debating",
        "token_usage": get_session_token_usage(thread_id),
    }


async def audit_gate_node(state: AgentCouncilState) -> dict:
    """Проверяет спецификацию кодом и отдельным вызовом LLM, замечания дописывает в конец."""
    thread_id = state.get("thread_id", "default")
    spec = state.get("final_specification", "")
    pivot_count = state.get("pivot_count", 0)
    blocking_issues = state.get("blocking_issues") or []
    facts_ledger = state.get("facts_ledger") or []
    user_feedback = state.get("user_feedback") or ""
    failed_hypotheses = state.get("failed_hypotheses") or []

    cleaned_spec, det_flags = sanitize_specification(spec, state)

    audit_prompt = (
        f"СПЕЦИФИКАЦИЯ:\n\"\"\"\n{cleaned_spec}\n\"\"\"\n\n"
        f"BLOCKING_ISSUES ВАЛИДАТОРА:\n{json.dumps(blocking_issues, ensure_ascii=False)}\n\n"
        f"РЕЕСТР ФАКТОВ (facts_ledger):\n{format_facts_ledger(facts_ledger) or 'Пусто'}\n\n"
        f"ОПРОВЕРГНУТЫЕ ГИПОТЕЗЫ:\n{json.dumps(failed_hypotheses, ensure_ascii=False)}\n\n"
        f"ПРАВКИ ПОЛЬЗОВАТЕЛЯ (user_feedback):\n{user_feedback or 'Нет'}\n"
    )
    llm_cfg = resolve_role_llm_config("audit_gate", state.get("model_preset"))
    audit_res = await call_gemini_async(
        prompt=audit_prompt,
        system_instruction=f"{get_system_temporal_context()}\n{AUDIT_GATE_PROMPT}",
        model=llm_cfg["model"],
        thinking_level=llm_cfg["thinking_level"],
        temperature=0.2,
        thread_id=thread_id,
        call_type="audit_gate",
    )
    audit_text = (audit_res.text or "").strip()

    llm_flags: List[str] = []
    if re.search(r'AUDIT_STATUS:\s*FLAGS_FOUND', audit_text, re.IGNORECASE):
        rf_match = re.search(r'Red Flags:\s*(.*)$', audit_text, re.IGNORECASE | re.DOTALL)
        if rf_match:
            for line in rf_match.group(1).splitlines():
                s = line.strip()
                if re.match(r'^[-*\d.]+\s+', s):
                    item = re.sub(r'^[-*\d.]+\s+', '', s).strip()
                    if item and item.lower() != "none":
                        llm_flags.append(item)

    all_flags = det_flags + llm_flags
    final_spec = cleaned_spec

    if all_flags:
        # При открытых замечаниях оценка по Оси А не может быть выше 7.5
        def _cap_axis_a(m: re.Match) -> str:
            try:
                val = float(m.group(2))
                if val > 7.5:
                    return f"{m.group(1)}7.5 / 10 (снижено Audit Gate из-за открытых Red Flags)"
            except Exception:
                pass
            return m.group(0)

        final_spec = re.sub(
            r'(\*\*Ось А[^:]*:\*\*\s*)(\d+(?:\.\d+)?)\s*/\s*10[^\n]*',
            _cap_axis_a,
            final_spec,
            count=1,
            flags=re.IGNORECASE,
        )
        flags_md = "\n".join(f"- {f}" for f in all_flags)
        if "## ⚠️ Независимый аудит (Red Flags)" not in final_spec:
            final_spec = final_spec.rstrip() + f"\n\n## ⚠️ Независимый аудит (Red Flags)\n{flags_md}\n"

    save_artifact(thread_id, "05_specification.md", final_spec)
    curr_run = get_current_run(thread_id)
    update_run_status(thread_id, curr_run, status="review")
    save_meta(thread_id, {
        "status": "review",
        "pivot_count": pivot_count,
        "facts_ledger": facts_ledger,
        "task_profile": _public_profile(state.get("task_profile") or {}),
        "failed_hypotheses": failed_hypotheses,
    })

    return {
        "final_specification": final_spec,
        "audit_report": audit_text,
        "status": "review",
        "token_usage": get_session_token_usage(thread_id),
    }


async def review_node(state: AgentCouncilState) -> dict:
    """Пауза: пользователь утверждает спецификацию или возвращает её с правками."""
    thread_id = state.get("thread_id", "default")
    spec = state.get("final_specification", "")
    pivot_count = state.get("pivot_count", 0)
    curr_run = get_current_run(thread_id)
    failed_hypotheses = list(state.get("failed_hypotheses") or [])

    user_decision = interrupt({
        "type": "review_specification",
        "specification": spec,
        "message": "Спецификация готова. Вы можете утвердить ее, обсудить в Кабинете или отправить на доработку.",
    })

    action = "approve"
    feedback: Optional[str] = None
    if isinstance(user_decision, dict):
        action = str(user_decision.get("action", "approve")).strip().lower()
        raw_fb = user_decision.get("feedback")
        feedback = str(raw_fb).strip() if raw_fb is not None else None
    elif isinstance(user_decision, str):
        stripped = user_decision.strip()
        if stripped.lower() in ["approve", "ok", "принять"]:
            action = "approve"
        else:
            action = "refine"
            feedback = stripped

    if action == "refine":
        # Пустая правка не должна превратиться в утверждение, остаёмся на паузе
        if not feedback:
            save_meta(thread_id, {"status": "review", "pivot_count": pivot_count})
            return {
                "final_specification": spec,
                "status": "review",
                "user_feedback": None,
                "rejection_reason": None,
                "pivot_count": pivot_count,
                "token_usage": get_session_token_usage(thread_id),
            }

        failed_hypotheses = _extract_falsified_hypotheses(feedback, failed_hypotheses)
        update_run_status(thread_id, curr_run, status="refined")
        new_run = init_new_run(thread_id, run_type="refine", user_feedback=feedback)
        req_preset = user_decision.get("model_preset") if isinstance(user_decision, dict) else None
        effective_preset = normalize_preset(req_preset or (get_meta(thread_id) or {}).get("model_preset") or state.get("model_preset"))
        save_meta(thread_id, {
            "status": "refining",
            "pivot_count": 0,
            "current_run": new_run,
            "model_preset": effective_preset,
            "failed_hypotheses": failed_hypotheses,
        })
        return {
            "final_specification": spec,
            "user_feedback": feedback,
            "current_run": new_run,
            "model_preset": effective_preset,
            "pivot_count": 0,
            "rejection_reason": None,
            "failed_hypotheses": failed_hypotheses,
            "status": "refining",
            "token_usage": get_session_token_usage(thread_id),
        }

    # Пользователь мог поправить файл вручную, поэтому берём версию с диска
    disk_spec = get_artifact(thread_id, "05_specification.md")
    latest_spec = disk_spec if (disk_spec and disk_spec.strip()) else spec

    update_run_status(thread_id, curr_run, status="completed")
    save_meta(thread_id, {"status": "completed", "pivot_count": pivot_count})
    return {
        "final_specification": latest_spec,
        "status": "completed",
        "current_run": curr_run,
        "user_feedback": None,
        "token_usage": get_session_token_usage(thread_id),
    }
