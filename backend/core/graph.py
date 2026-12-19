"""
Граф Совета Стратегов.

START -> clarification_check -> director -> critic -> realist -> validator
      -> synthesizer -> audit_gate -> review -> END

Отклонения от прямого пути:
  clarification_check -> clarify_interrupt -> director    не хватает вводных
  critic / realist -> conflict_interrupt -> director      ограничения противоречат друг другу
  critic / realist -> director                            концепт отклонён, первый раз
  critic / realist -> synthesizer -> END                  концепт отклонён повторно
  review -> clarification_check                           пользователь прислал правки
  review -> review                                        правки пустые, ждём дальше
"""

from langgraph.graph import StateGraph, START, END
from backend.core.state import AgentCouncilState
from backend.core.nodes import (
    clarification_check_node,
    clarify_interrupt_node,
    conflict_interrupt_node,
    director_node,
    critic_node,
    realist_node,
    validator_node,
    synthesizer_node,
    audit_gate_node,
    review_node,
)


def route_after_clarification_check(state: AgentCouncilState) -> str:
    """
    Условный переход после clarification_check:
    - Если требуется уточнение у пользователя (is_clarified is False) -> clarify_interrupt
    - Иначе -> director
    """
    if state.get("is_clarified") is False:
        return "clarify_interrupt"
    return "director"


def _route_after_check(state: AgentCouncilState, role: str, next_node: str) -> str:
    """Общий переход после Критика и Реалиста. next_node: куда идти, если замечаний нет."""
    if state.get("constraint_conflict"):
        print(f"[Graph Router] {role} зафиксировал CONSTRAINT_CONFLICT -> Переход к conflict_interrupt")
        return "conflict_interrupt"

    rejection_reason = state.get("rejection_reason")
    if not rejection_reason:
        return next_node

    # Один пивот разрешён, второй отказ останавливает проект, иначе цикл мог бы не закончиться
    pivot_count = state.get("pivot_count", 0)
    if pivot_count < 1:
        print(f"[Graph Router] {role} отклонил концепт (Пивот #1) -> Возврат к Директору: {rejection_reason}")
        return "director"
    print(f"[Graph Router] {role}: Double Death (Пивот #{pivot_count}) -> Экстренный останов к Синтезатору")
    return "synthesizer"


def route_after_critic(state: AgentCouncilState) -> str:
    return _route_after_check(state, "Критик", next_node="realist")


def route_after_realist(state: AgentCouncilState) -> str:
    return _route_after_check(state, "Реалист", next_node="validator")


def route_after_synthesizer(state: AgentCouncilState) -> str:
    """
    Условный переход после Синтезатора:
    - При Double Death / status='aborted' -> END
    - При штатной генерации -> audit_gate
    """
    if state.get("is_aborted") or state.get("status") == "aborted":
        print("[Graph Router] Проект остановлен (Double Death) -> Завершение графа")
        return END
    return "audit_gate"


def route_after_review(state: AgentCouncilState) -> str:
    """
    Условный переход после review_node (чистый interrupt()):
    - При aborted -> END
    - При пустом feedback на refine (status == 'review') -> повторная пауза review
    - При refining / user_feedback -> clarification_check (обновление профиля и фактов перед Директором)
    - При утверждении -> END
    """
    if state.get("is_aborted") or state.get("status") == "aborted":
        print("[Graph Router] Проект остановлен -> Завершение графа")
        return END

    if state.get("status") == "review":
        print("[Graph Router] Пустой feedback на refine -> Повторное ожидание в review")
        return "review"

    if state.get("status") == "refining" or state.get("user_feedback"):
        print("[Graph Router] Зафиксированы правки пользователя -> Переход к clarification_check")
        return "clarification_check"

    print("[Graph Router] Спецификация утверждена -> Завершение графа")
    return END


def get_workflow() -> StateGraph:
    """
    Формирует StateGraph Совета Стратегов с раздельными interrupt-узлами и Audit Gate.
    """
    workflow = StateGraph(AgentCouncilState)

    workflow.add_node("clarification_check", clarification_check_node)
    workflow.add_node("clarify_interrupt", clarify_interrupt_node)
    workflow.add_node("conflict_interrupt", conflict_interrupt_node)
    workflow.add_node("director", director_node)
    workflow.add_node("critic", critic_node)
    workflow.add_node("realist", realist_node)
    workflow.add_node("validator", validator_node)
    workflow.add_node("synthesizer", synthesizer_node)
    workflow.add_node("audit_gate", audit_gate_node)
    workflow.add_node("review", review_node)

    workflow.add_edge(START, "clarification_check")

    workflow.add_conditional_edges(
        "clarification_check",
        route_after_clarification_check,
        {
            "clarify_interrupt": "clarify_interrupt",
            "director": "director",
        },
    )
    workflow.add_edge("clarify_interrupt", "director")
    workflow.add_edge("director", "critic")

    workflow.add_conditional_edges(
        "critic",
        route_after_critic,
        {
            "director": "director",
            "conflict_interrupt": "conflict_interrupt",
            "realist": "realist",
            "synthesizer": "synthesizer",
        },
    )

    workflow.add_conditional_edges(
        "realist",
        route_after_realist,
        {
            "director": "director",
            "conflict_interrupt": "conflict_interrupt",
            "validator": "validator",
            "synthesizer": "synthesizer",
        },
    )

    workflow.add_edge("conflict_interrupt", "director")
    workflow.add_edge("validator", "synthesizer")

    workflow.add_conditional_edges(
        "synthesizer",
        route_after_synthesizer,
        {
            "audit_gate": "audit_gate",
            END: END,
        },
    )
    workflow.add_edge("audit_gate", "review")

    workflow.add_conditional_edges(
        "review",
        route_after_review,
        {
            "clarification_check": "clarification_check",
            "review": "review",
            END: END,
        },
    )

    return workflow
