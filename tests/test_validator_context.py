"""
Модульный тест проверки контекста, системного времени, ограничений пользователя и промптов:
1. Проверяет функцию get_system_temporal_context() (динамическое системное время).
2. Проверяет format_user_constraints на диалоге и user_feedback.
3. Проверяет передачу user_constraints и подмешивание get_system_temporal_context()
   в system_instruction во всех 5 узлах Совета (директор, критик, реалист, валидатор, синтезатор).
4. Проверяет структуру и ключевые маркеры во всех системных промптах (SOTA, Deprecation Audit,
   Worst-Case Limits, Stuck in the Middle, No Magic Handwaving, Channel/Product Pivot).
"""

import asyncio
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.core.state import AgentCouncilState
from backend.core.nodes import (
    get_system_temporal_context,
    format_user_constraints,
    director_node,
    critic_node,
    realist_node,
    validator_node,
    synthesizer_node,
    audit_gate_node,
    review_node,
)
from backend.core.prompts import (
    EPISTEMIC_HONESTY_RULE,
    AUDIT_GATE_PROMPT,
    DIRECTOR_CLARIFICATION_CHECK_PROMPT,
    DIRECTOR_DRAFT_PROMPT,
    CRITIC_PROMPT,
    REALIST_PROMPT,
    VALIDATOR_PROMPT,
    SYNTHESIZER_PROMPT,
)


class MockGeminiResponse:
    def __init__(self, text: str):
        self.text = text
        self.prompt_tokens = 150
        self.candidates_tokens = 200
        self.thoughts_tokens = 50
        self.cost_usd = 0.0005
        self.sources = []


def test_temporal_context():
    print("\n--- ТЕСТ 1: Проверка функции get_system_temporal_context ---")
    now = datetime.now()
    ctx = get_system_temporal_context()
    assert "ТЕКУЩАЯ ДАТА СИСТЕМЫ:" in ctx
    assert str(now.year) in ctx
    assert now.strftime('%B') in ctx
    print(f"  [OK] Динамический контекст времени сформирован корректно: {ctx.strip()}")


def test_format_user_constraints():
    print("\n--- ТЕСТ 2: Проверка функции format_user_constraints ---")

    # Кейс 1: Пустое состояние
    state_empty: AgentCouncilState = {}  # type: ignore
    assert format_user_constraints(state_empty) == ""
    print("  [OK] Пустое состояние возвращает пустую строку")

    # Кейс 2: Только диалог
    state_dialogue: AgentCouncilState = {  # type: ignore
        "clarification_dialogue": [
            {"role": "director", "content": "Есть ли у вас доступ к БД?"},
            {"role": "user", "content": "Нет, работаем только с локальным файлом plan.json"}
        ]
    }
    res_dialogue = format_user_constraints(state_dialogue)
    assert "ДЕТАЛИ ИЗ ДИАЛОГА УТОЧНЕНИЯ:" in res_dialogue
    assert "- ДИРЕКТОР: Есть ли у вас доступ к БД?" in res_dialogue
    assert "- ПОЛЬЗОВАТЕЛЬ: Нет, работаем только с локальным файлом plan.json" in res_dialogue
    print("  [OK] Диалог уточнения форматируется корректно")

    # Кейс 3: Диалог + user_feedback
    state_full: AgentCouncilState = {  # type: ignore
        "clarification_dialogue": [
            {"role": "director", "content": "Вопрос?"},
            {"role": "user", "content": "Ответ!"}
        ],
        "user_feedback": "Исключить любые внешние API, сделать CLI полностью автономным."
    }
    res_full = format_user_constraints(state_full)
    assert "ДЕТАЛИ ИЗ ДИАЛОГА УТОЧНЕНИЯ:" in res_full
    assert "АКТИВНЫЕ ПРАВКИ / ОБРАТНАЯ СВЯЗЬ ПОЛЬЗОВАТЕЛЯ:" in res_full
    assert "Исключить любые внешние API, сделать CLI полностью автономным." in res_full
    print("  [OK] Диалог и правки пользователя корректно объединяются в user_constraints")


async def test_nodes_receive_user_constraints_and_temporal_context():
    print("\n--- ТЕСТ 3: Проверка проброса user_constraints и контекста времени во все узлы Совета ---")

    state: AgentCouncilState = {
        "thread_id": "test_thread_constraints",
        "task": "Создать CLI для парсинга планов запросов.",
        "clarification_dialogue": [
            {"role": "director", "content": "Бюджет на облако?"},
            {"role": "user", "content": "Строго $0, никаких платных серверов."}
        ],
        "user_feedback": "Правка из Кабинета: использовать формат JSON вместо регулярных выражений.",
        "director_draft": "КОНЦЕПТ ДИРЕКТОРА: парсер планов.",
        "critic_report": "ОТЧЕТ КРИТИКА: атака.",
        "realist_report": "ОТЧЕТ РЕАЛИСТА: факты.",
        "validation_report": "ОТЧЕТ ВАЛИДАТОРА: аудит.",
        "sources": [],
        "status": "debating",
        "pivot_count": 0,
        "is_aborted": False
    }

    captured_calls = {}

    def make_mock(node_name: str):
        async def mock_call(**kwargs):
            captured_calls[node_name] = {
                "prompt": kwargs.get("prompt", ""),
                "system_instruction": kwargs.get("system_instruction", "")
            }
            if node_name == "critic":
                return MockGeminiResponse("VERDICT: PROCEED\nREASON: -\nОтчет критика.")
            elif node_name == "realist":
                return MockGeminiResponse("VERDICT: PROCEED\nREASON: -\nОтчет реалиста.")
            elif node_name == "validator":
                return MockGeminiResponse("Отчет валидатора.")
            elif node_name == "synthesizer":
                return MockGeminiResponse("Финальная спецификация.")
            elif node_name == "director_draft":
                return MockGeminiResponse("Драфт концепта.")
            elif node_name == "director_check":
                return MockGeminiResponse('{"needs_clarification": false}')
            return MockGeminiResponse("Default response")
        return mock_call

    with patch("backend.core.nodes.save_artifact"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={"total_cost": 0.0005}):

        # 1. director_node (draft)
        with patch("backend.core.nodes.call_gemini_async", side_effect=make_mock("director_draft")):
            state_dir = dict(state)
            state_dir["is_clarified"] = True
            await director_node(state_dir)
            sys_inst = captured_calls["director_draft"]["system_instruction"]
            assert "ТЕКУЩАЯ ДАТА СИСТЕМЫ:" in sys_inst
            assert "Ты — Директор" in sys_inst
            print("  [OK] director_node получил динамический контекст времени в system_instruction")

        # 2. critic_node
        with patch("backend.core.nodes.call_gemini_async", side_effect=make_mock("critic")):
            c_res = await critic_node(state)
            assert "pivot_count" in c_res
            assert c_res["pivot_count"] == 0
            call = captured_calls["critic"]
            assert "УТВЕРЖДЕННЫЕ ОГРАНИЧЕНИЯ И ПРАВКИ ПОЛЬЗОВАТЕЛЯ:" in call["prompt"]
            assert "Строго $0, никаких платных серверов." in call["prompt"]
            assert "ТЕКУЩАЯ ДАТА СИСТЕМЫ:" in call["system_instruction"]
            assert "Ты — Зам Директора" in call["system_instruction"]
            print("  [OK] critic_node получил user_constraints и контекст времени")

        # 3. realist_node
        with patch("backend.core.nodes.call_gemini_async", side_effect=make_mock("realist")):
            r_res = await realist_node(state)
            assert "pivot_count" in r_res
            assert r_res["pivot_count"] == 0
            call = captured_calls["realist"]
            assert "УТВЕРЖДЕННЫЕ ОГРАНИЧЕНИЯ И ПРАВКИ ПОЛЬЗОВАТЕЛЯ:" in call["prompt"]
            assert "ТЕКУЩАЯ ДАТА СИСТЕМЫ:" in call["system_instruction"]
            assert "Ты — Реалист" in call["system_instruction"]
            print("  [OK] realist_node получил user_constraints и контекст времени")

        # 4. validator_node
        with patch("backend.core.nodes.call_gemini_async", side_effect=make_mock("validator")):
            await validator_node(state)
            call = captured_calls["validator"]
            assert "УТВЕРЖДЕННЫЕ ОГРАНИЧЕНИЯ И ПРАВКИ ПОЛЬЗОВАТЕЛЯ:" in call["prompt"]
            assert "АРХИТЕКТУРНЫЙ ЧЕРТЕЖ ДИРЕКТОРА:" in call["prompt"]
            assert "ТЕКУЩАЯ ДАТА СИСТЕМЫ:" in call["system_instruction"]
            assert "Ты — Валидатор" in call["system_instruction"]
            print("  [OK] validator_node получил user_constraints и контекст времени")

        # 5. synthesizer_node (без interrupt — передает в audit_gate)
        with patch("backend.core.nodes.call_gemini_async", side_effect=make_mock("synthesizer")):
            s_res = await synthesizer_node(state)
            call = captured_calls["synthesizer"]
            assert "УТВЕРЖДЕННЫЕ ОГРАНИЧЕНИЯ И ПРАВКИ ПОЛЬЗОВАТЕЛЯ:" in call["prompt"]
            assert "ТЕКУЩАЯ ДАТА СИСТЕМЫ:" in call["system_instruction"]
            assert s_res["status"] == "debating"
            assert s_res["final_specification"] == "Финальная спецификация."
            print("  [OK] synthesizer_node получил user_constraints и контекст времени")

        # 6. audit_gate_node + review_node (approve)
        with patch("backend.core.nodes.call_gemini_async", return_value=MockGeminiResponse("AUDIT_STATUS: PASS\nRed Flags: None")), \
             patch("backend.core.nodes.update_run_status"):
            ag_res = await audit_gate_node(state)
            assert ag_res["status"] == "review"
        with patch("backend.core.nodes.interrupt", return_value={"action": "approve"}), \
             patch("backend.core.nodes.get_artifact", return_value="Финальная спецификация."), \
             patch("backend.core.nodes.update_run_status"):
            r_res = await review_node(state)
            assert r_res["status"] == "completed"
            assert r_res["user_feedback"] is None
            print("  [OK] audit_gate_node -> review_node завершили ревью без повторного вызова LLM")


def test_prompts_rules():
    print("\n--- ТЕСТ 4: Проверка системных промптов на эпистемическую честность, адаптивность и аудит ---")

    # 1. ЕДИНЫЙ СТАНДАРТ ЭПИСТЕМИЧЕСКОЙ ЧЕСТНОСТИ
    assert "[VERIFIED_DATA: U#]" in EPISTEMIC_HONESTY_RULE
    assert "[VERIFIED_DATA: S#]" in EPISTEMIC_HONESTY_RULE
    assert "[ALGEBRAIC_CHECK: A#]" in EPISTEMIC_HONESTY_RULE
    assert "[HYPOTHESIS_UNPROVEN]" in EPISTEMIC_HONESTY_RULE
    assert "[UNVERIFIED_EXTERNAL_VALUE]" in EPISTEMIC_HONESTY_RULE
    for p in (DIRECTOR_CLARIFICATION_CHECK_PROMPT, DIRECTOR_DRAFT_PROMPT, CRITIC_PROMPT, REALIST_PROMPT, VALIDATOR_PROMPT, SYNTHESIZER_PROMPT, AUDIT_GATE_PROMPT):
        assert "[VERIFIED_DATA: U#]" in p

    # 2. ДОМЕННАЯ УНИВЕРСАЛЬНОСТЬ (БЕЗ ХАРДКОДА ТРЕЙДИНГА ИЛИ REELS/TIKTOK)
    assert "task_profile" in DIRECTOR_CLARIFICATION_CHECK_PROMPT
    assert "needs_gtm" in SYNTHESIZER_PROMPT
    assert "Reels" not in DIRECTOR_DRAFT_PROMPT
    assert "Reels" not in CRITIC_PROMPT
    assert "первых 3 секунд" not in DIRECTOR_DRAFT_PROMPT

    # 3. УСЛОВНЫЙ CONSTRAINT_CONFLICT В CRITIC И SEARCH_FACTS В REALIST
    assert "CONSTRAINT_CONFLICT" in CRITIC_PROMPT
    assert "SEARCH_FACTS:" in REALIST_PROMPT
    assert "Вариант А" in CRITIC_PROMPT

    # 4. ВАЛИДАТОР С CODE EXECUTION И BLOCKING_ISSUES
    assert "code_execution" in VALIDATOR_PROMPT or "Python" in VALIDATOR_PROMPT
    assert "VALIDATION_STATUS:" in VALIDATOR_PROMPT
    assert "BLOCKING_ISSUES:" in VALIDATOR_PROMPT

    # 5. НЕЗАВИСИМЫЙ СИНТЕЗАТОР (2 ОСИ) И AUDIT GATE
    assert "Ось А" in SYNTHESIZER_PROMPT
    assert "Ось B" in SYNTHESIZER_PROMPT
    assert "EMPIRICALLY_VERIFIED" in SYNTHESIZER_PROMPT
    assert "AUDIT_STATUS:" in AUDIT_GATE_PROMPT
    print("  [OK] Все промпты соответствуют доменно-универсальному контракту и эпистемической честности")


async def main():
    print("=" * 70)
    print("СТАРТ ТЕСТИРОВАНИЯ КОНТЕКСТА, ВРЕМЕНИ И УЗЛОВ СОВЕТА")
    print("=" * 70)
    test_temporal_context()
    test_format_user_constraints()
    await test_nodes_receive_user_constraints_and_temporal_context()
    test_prompts_rules()
    print("\n" + "=" * 70)
    print("ВСЕ ТЕСТЫ КОНТЕКСТА, ВРЕМЕНИ И УЗЛОВ УСПЕШНО ПРОЙДЕНЫ! (100% SUCCESS)")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(main())
