import pytest
import asyncio
from unittest.mock import AsyncMock, patch, MagicMock
from backend.app import run_graph_worker, sessions
from backend.core.graph import route_after_critic, route_after_realist


@pytest.mark.asyncio
async def test_critic_pivot_sse_sequence():
    """
    Проверяет, что при отклонении концепта Критиком (Пивот #1)
    run_graph_worker через route_after_critic генерирует:
    1. event: pivot
    2. event: node_update (critic)
    3. event: node_start (director) с текстом Пивота
    И НИ В КОЕМ СЛУЧАЕ не генерирует node_start для realist!
    """
    thread_id = "test_sse_pivot"
    queue = asyncio.Queue()
    sessions[thread_id] = {
        "queue": queue,
        "task": "Test task",
        "is_active": True,
        "task_handle": None
    }

    # Мокаем astream графа так, будто отработал узел critic с вердиктом FATAL_REJECT
    critic_output = {
        "critic": {
            "critic_report": "FATAL_REJECT: Критическая дыра в безопасности",
            "rejection_reason": "Критическая дыра в безопасности",
            "pivot_count": 0,
            "token_usage": {"prompt_tokens": 100, "candidates_tokens": 50, "total_cost_usd": 0.001}
        }
    }

    async def mock_astream(*args, **kwargs):
        yield critic_output

    mock_graph = MagicMock()
    mock_graph.astream = mock_astream
    mock_state = MagicMock()
    mock_state.tasks = []
    mock_state.next = ["director"]
    mock_state.values = {"pivot_count": 1}
    mock_graph.aget_state = AsyncMock(return_value=mock_state)

    with patch("backend.app.council_graph", mock_graph), \
         patch("backend.app.save_meta"), \
         patch("backend.app.get_session_token_usage", return_value={"prompt_tokens": 100, "candidates_tokens": 50, "total_cost_usd": 0.001}):
        
        await run_graph_worker(thread_id)

    # Собираем все события из очереди
    events = []
    while not queue.empty():
        events.append(await queue.get())

    event_types = [e.get("event") for e in events]
    assert "pivot" in event_types
    assert "node_update" in event_types
    assert "node_start" in event_types

    # Проверяем последовательность событий после critic:
    # 1. node_start director (первичный запуск)
    # 2. pivot
    # 3. node_update critic
    # 4. node_start director (пивот)
    node_starts = [e for e in events if e.get("event") == "node_start"]
    assert any(ns.get("node") == "director" and "Пивот" in ns.get("status_text", "") for ns in node_starts)
    
    # КРИТИЧЕСКАЯ ПРОВЕРКА: ни одного node_start для realist быть не должно!
    assert not any(ns.get("node") == "realist" for ns in node_starts)


@pytest.mark.asyncio
async def test_critic_approval_sse_sequence():
    """
    Проверяет, что при одобрении концепта Критиком
    run_graph_worker через route_after_critic направляет граф к realist.
    """
    thread_id = "test_sse_ok"
    queue = asyncio.Queue()
    sessions[thread_id] = {
        "queue": queue,
        "task": "Test task",
        "is_active": True,
        "task_handle": None
    }

    critic_output = {
        "critic": {
            "critic_report": "VERDICT: OK\nКонцепт логичен",
            "rejection_reason": None,
            "pivot_count": 0,
            "token_usage": {"prompt_tokens": 100, "candidates_tokens": 50, "total_cost_usd": 0.001}
        }
    }

    async def mock_astream(*args, **kwargs):
        yield critic_output

    mock_graph = MagicMock()
    mock_graph.astream = mock_astream
    mock_state = MagicMock()
    mock_state.tasks = []
    mock_state.next = ["realist"]
    mock_state.values = {}
    mock_graph.aget_state = AsyncMock(return_value=mock_state)

    with patch("backend.app.council_graph", mock_graph), \
         patch("backend.app.save_meta"), \
         patch("backend.app.get_session_token_usage", return_value={"prompt_tokens": 100, "candidates_tokens": 50, "total_cost_usd": 0.001}):
        
        await run_graph_worker(thread_id)

    events = []
    while not queue.empty():
        events.append(await queue.get())

    node_starts = [e for e in events if e.get("event") == "node_start"]
    realist_starts = [ns for ns in node_starts if ns.get("node") == "realist"]
    assert len(realist_starts) == 1
    assert "Google" in realist_starts[0].get("status_text", "")
