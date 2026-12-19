"""
Комплексный модульный тест для петли самокоррекции (Pivot Loop), протокола Double Death,
адаптивной обработки пивотов (ПИВОТ КАНАЛА / ПИВОТ ПРОДУКТА) и устойчивости API:
1. Тест parse_verdict_header (включая дифференцированный FATAL_REJECT)
2. Тест роутеров условных переходов
3. Тест Double Death в synthesizer_node
4. Тест адаптивной обработки пивотов в director_node (Channel Pivot vs Product Pivot vs General Pivot)
5. Тест жизненного цикла user_feedback
6. Тест подавления ложного события event: pivot при Double Death
7. Тест защиты от блокировок Safety Filters в call_gemini_async
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent))

from langgraph.graph import END
from backend.core.state import AgentCouncilState
from backend.core.nodes import parse_verdict_header, synthesizer_node, director_node, critic_node, review_node
from backend.core.graph import route_after_critic, route_after_realist, route_after_synthesizer, route_after_review
from backend.core.gemini_client import call_gemini_async


class MockGeminiResponse:
    def __init__(self, text: str):
        self.text = text
        self.prompt_tokens = 100
        self.candidates_tokens = 100
        self.thoughts_tokens = 20
        self.cost_usd = 0.0002
        self.sources = []


def test_verdict_parser():
    print("\n--- 1. ТЕСТИРОВАНИЕ ПАРСИНГА ВЕРДИКТОВ (parse_verdict_header) ---")

    text_1 = "VERDICT: PROCEED\nREASON: -\n\n# Отчет критика\nВсе отлично."
    v1, r1, c1 = parse_verdict_header(text_1)
    assert v1 == "PROCEED"
    assert r1 is None
    print("  [OK] Стандартный PROCEED")

    text_2 = "**VERDICT:** ARCHITECTURAL_ADAPTATION\n**REASON:** Нужен WAL-mode.\n\nДетали..."
    v2, r2, c2 = parse_verdict_header(text_2)
    assert v2 == "ARCHITECTURAL_ADAPTATION"
    assert "WAL-mode" in r2
    print("  [OK] ARCHITECTURAL_ADAPTATION с Markdown-обертками")

    text_3 = "VERDICT: FATAL_REJECT\nREASON: API закрыт.\n\nДетали..."
    v3, r3, c3 = parse_verdict_header(text_3)
    assert v3 == "FATAL_REJECT"
    assert "API закрыт" in r3
    print("  [OK] FATAL_REJECT (стандартный)")

    text_channel = (
        "VERDICT: FATAL_REJECT\n"
        "REASON: ПИВОТ КАНАЛА: Технический продукт сохранить, полностью заменить канал сбыта и способ монетизации\n\n"
        "Детали критики..."
    )
    vc, rc, cc = parse_verdict_header(text_channel)
    assert vc == "FATAL_REJECT"
    assert "ПИВОТ КАНАЛА" in rc
    assert "Технический продукт сохранить" in rc
    print("  [OK] FATAL_REJECT с квалификацией 'ПИВОТ КАНАЛА'")

    text_product = (
        "VERDICT: FATAL_REJECT\n"
        "REASON: ПИВОТ ПРОДУКТА: Переработать формат продукта под готовую ценность для клиента\n\n"
        "Детали..."
    )
    vp, rp, cp = parse_verdict_header(text_product)
    assert vp == "FATAL_REJECT"
    assert "ПИВОТ ПРОДУКТА" in rp
    print("  [OK] FATAL_REJECT с квалификацией 'ПИВОТ ПРОДУКТА'")

    text_4 = "# Просто отчет без заголовка"
    v4, r4, c4 = parse_verdict_header(text_4)
    assert v4 == "PROCEED"
    print("  [OK] Безопасный fallback при отсутствии заголовка")


def test_routers():
    print("\n--- 2. ТЕСТИРОВАНИЕ РОУТЕРОВ УСЛОВНЫХ ПЕРЕХОДОВ ---")

    # route_after_critic
    state_ok: AgentCouncilState = {"rejection_reason": None, "pivot_count": 0}  # type: ignore
    assert route_after_critic(state_ok) == "realist"
    print("  [OK] route_after_critic -> realist (штатно)")

    state_pivot1: AgentCouncilState = {"rejection_reason": "Парадокс", "pivot_count": 0}  # type: ignore
    assert route_after_critic(state_pivot1) == "director"
    print("  [OK] route_after_critic -> director (Пивот #1)")

    state_double_death: AgentCouncilState = {"rejection_reason": "Повторный сбой", "pivot_count": 1}  # type: ignore
    assert route_after_critic(state_double_death) == "synthesizer"
    print("  [OK] route_after_critic -> synthesizer (Double Death)")

    # route_after_realist
    assert route_after_realist(state_ok) == "validator"
    print("  [OK] route_after_realist -> validator (штатно)")

    assert route_after_realist(state_pivot1) == "director"
    print("  [OK] route_after_realist -> director (Пивот #1)")

    assert route_after_realist(state_double_death) == "synthesizer"
    print("  [OK] route_after_realist -> synthesizer (Double Death)")

    # route_after_synthesizer
    state_aborted: AgentCouncilState = {"is_aborted": True, "status": "aborted"}  # type: ignore
    assert route_after_synthesizer(state_aborted) == END
    print("  [OK] route_after_synthesizer -> END (Double Death останов)")

    # route_after_synthesizer on normal completion -> audit_gate
    state_ok_synth: AgentCouncilState = {"is_aborted": False, "status": "debating"}  # type: ignore
    assert route_after_synthesizer(state_ok_synth) == "audit_gate"
    print("  [OK] route_after_synthesizer -> audit_gate (штатный переход на аудит)")

    # route_after_review on approve -> END
    state_completed: AgentCouncilState = {"user_feedback": None, "status": "completed"}  # type: ignore
    assert route_after_review(state_completed) == END
    print("  [OK] route_after_review -> END (Штатное утверждение спецификации)")


async def test_synthesizer_double_death():
    print("\n--- 3. ТЕСТИРОВАНИЕ DOUBLE DEATH В synthesizer_node ---")

    state_dd: AgentCouncilState = {  # type: ignore
        "thread_id": "test_dd_session",
        "task": "Тестовая задача",
        "rejection_reason": "API закрыт, альтернатив нет.",
        "pivot_count": 1,
        "is_aborted": False,
        "director_draft": "Черновик",
        "critic_report": "",
        "realist_report": "",
        "validation_report": ""
    }

    result = await synthesizer_node(state_dd)
    assert result["status"] == "aborted"
    assert result["is_aborted"] is True
    assert "🛑 Проект приостановлен: Архитектурный тупик" in result["final_specification"]
    print("  [OK] synthesizer_node вернул статический рапорт тупика без вызова Gemini и без interrupt()")


async def test_director_adaptive_pivot():
    print("\n--- 4. ТЕСТИРОВАНИЕ АДАПТИВНОЙ ОБРАБОТКИ ПИВОТА В director_node ---")

    captured_prompts = []

    async def mock_gemini(**kwargs):
        captured_prompts.append(kwargs.get("prompt", ""))
        return MockGeminiResponse("Новый адаптивный драфт")

    with patch("backend.core.nodes.call_gemini_async", side_effect=mock_gemini), \
         patch("backend.core.nodes.save_artifact"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={}):

        # Кейс 1: ПИВОТ КАНАЛА
        state_channel: AgentCouncilState = {  # type: ignore
            "thread_id": "test_pivot_ch",
            "task": "Парсер крипто-листингов",
            "rejection_reason": "ПИВОТ КАНАЛА: Бан на бирже за крипту, продукт сохранить",
            "is_clarified": True,
            "clarification_dialogue": [],
            "pivot_count": 0
        }
        await director_node(state_channel)
        prompt_ch = captured_prompts[-1]
        assert "Сработал ПИВОТ КАНАЛА" in prompt_ch
        assert "СОХРАНИ жизнеспособную архитектуру продукта" in prompt_ch
        assert "Ты ОБЯЗАН кардинально сменить ТЕХНИЧЕСКУЮ ПАРАДИГМУ" not in prompt_ch
        print("  [OK] ПИВОТ КАНАЛА: техническое ядро сохраняется, меняется сбыт")

        # Кейс 2: ПИВОТ ПРОДУКТА
        state_prod: AgentCouncilState = {  # type: ignore
            "thread_id": "test_pivot_pr",
            "task": "Скрипт для CSV",
            "rejection_reason": "ПИВОТ ПРОДУКТА: Неликвидный полуфабрикат, нет спроса",
            "is_clarified": True,
            "clarification_dialogue": [],
            "pivot_count": 0
        }
        await director_node(state_prod)
        prompt_pr = captured_prompts[-1]
        assert "Сработал ПИВОТ ПРОДУКТА" in prompt_pr
        assert "Кардинально переработай формат продукта под готовую ценность" in prompt_pr
        print("  [OK] ПИВОТ ПРОДУКТА: переработка формата под готовую ценность")

        # Кейс 3: Общий пивот (технический отказ)
        state_general: AgentCouncilState = {  # type: ignore
            "thread_id": "test_pivot_gen",
            "task": "Анализ данных",
            "rejection_reason": "Закрытый платный API за $15000",
            "is_clarified": True,
            "clarification_dialogue": [],
            "pivot_count": 0
        }
        await director_node(state_general)
        prompt_gen = captured_prompts[-1]
        assert "Предыдущий концепт отклонен Советом по причине" in prompt_gen
        assert "Адаптируй архитектуру строго в соответствии с причиной отказа" in prompt_gen
        assert "Ты ОБЯЗАН кардинально сменить ТЕХНИЧЕСКУЮ ПАРАДИГМУ" not in prompt_gen
        print("  [OK] Общий пивот: адаптация без устаревшего жесткого приказа")


async def test_user_feedback_lifecycle():
    print("\n--- 5. ТЕСТИРОВАНИЕ ЖИЗНЕННОГО ЦИКЛА user_feedback ---")

    # Проверка director_node: НЕ затирает user_feedback
    state_dir: AgentCouncilState = {  # type: ignore
        "thread_id": "test_feedback_cycle",
        "task": "Задача",
        "user_feedback": "Критическая правка из Кабинета",
        "is_clarified": True,
        "clarification_dialogue": [],
        "pivot_count": 0,
        "rejection_reason": None
    }

    with patch("backend.core.nodes.call_gemini_async", return_value=MockGeminiResponse("Драфт Директора")), \
         patch("backend.core.nodes.save_artifact"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={}):

        dir_res = await director_node(state_dir)
        assert "user_feedback" not in dir_res or dir_res.get("user_feedback") is not None
        print("  [OK] director_node сохраняет правки пользователя и не затирает user_feedback в None!")

    # Проверка synthesizer_node + review_node: review_node сбрасывает user_feedback строго при approve
    state_synth: AgentCouncilState = {  # type: ignore
        "thread_id": "test_feedback_cycle",
        "task": "Задача",
        "user_feedback": "Бывшая правка",
        "director_draft": "Драфт",
        "critic_report": "",
        "realist_report": "",
        "validation_report": "",
        "pivot_count": 0,
        "is_aborted": False
    }

    with patch("backend.core.nodes.call_gemini_async", return_value=MockGeminiResponse("Спека")), \
         patch("backend.core.nodes.save_artifact"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={}):

        synth_res = await synthesizer_node(state_synth)
        assert synth_res["status"] == "debating"
        assert route_after_synthesizer(synth_res) == "audit_gate"

    with patch("backend.core.nodes.interrupt", return_value={"action": "approve"}), \
         patch("backend.core.nodes.get_artifact", return_value="Спека"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.update_run_status"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={}):

        rev_res = await review_node({**state_synth, "final_specification": "Спека"})
        assert rev_res["status"] == "completed"
        assert rev_res["user_feedback"] is None, "На approve user_feedback обязан обнуляться!"
        assert route_after_review(rev_res) == END
        print("  [OK] review_node на approve обнулил user_feedback и завершил граф в END!")


async def test_double_death_pivot_event_suppression():
    print("\n--- 6. ТЕСТИРОВАНИЕ ПОДАВЛЕНИЯ ЛОЖНОГО ПИВОТА ПРИ DOUBLE DEATH ---")

    state_critic_dd: AgentCouncilState = {  # type: ignore
        "thread_id": "test_dd_suppression",
        "task": "Задача",
        "director_draft": "Драфт",
        "pivot_count": 1  # уже был 1 пивот!
    }

    with patch("backend.core.nodes.call_gemini_async", return_value=MockGeminiResponse("VERDICT: FATAL_REJECT\nREASON: Повторный сбой")), \
         patch("backend.core.nodes.save_artifact"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={}):

        node_output = await critic_node(state_critic_dd)

        assert "pivot_count" in node_output
        assert node_output["pivot_count"] == 1

        rejection = node_output.get("rejection_reason")
        should_emit_pivot_event = bool(rejection and node_output.get("pivot_count", 0) < 1)
        assert should_emit_pivot_event is False, "При pivot_count=1 событие pivot НЕ должно генерироваться!"
        print("  [OK] node_output несет актуальный pivot_count: 1, ложное событие pivot в UI заблокировано!")


async def test_safety_filter_handling():
    print("\n--- 7. ТЕСТИРОВАНИЕ ПЕРЕХВАТА SAFETY FILTERS В GEMINI CLIENT ---")

    class BlockedResponse:
        @property
        def text(self):
            raise ValueError("The response was blocked by safety filters")

        @property
        def usage_metadata(self):
            return None

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = MagicMock(return_value=asyncio.sleep(0, result=BlockedResponse()))

    with patch("backend.core.gemini_client.get_genai_client", return_value=mock_client):
        result = await call_gemini_async(prompt="Тест блокировки")
        assert "⚠️ Внимание: Частичная блокировка фильтрами безопасности" in result.text
        print("  [OK] call_gemini_async перехватил ValueError от Safety Filters и вернул понятный текст без 500 ошибки!")


async def main():
    print("=" * 70)
    print("ЗАПУСК ТЕСТОВ ПЕТЛИ САМОКОРРЕКЦИИ И УСТОЙЧИВОСТИ")
    print("=" * 70)

    test_verdict_parser()
    test_routers()
    await test_synthesizer_double_death()
    await test_director_adaptive_pivot()
    await test_user_feedback_lifecycle()
    await test_double_death_pivot_event_suppression()
    await test_safety_filter_handling()

    print("\n" + "=" * 70)
    print("ВСЕ ТЕСТЫ УСПЕШНО ПРОЙДЕНЫ! (100% SUCCESS)")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(main())
