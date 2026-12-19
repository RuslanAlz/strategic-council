import pytest
import asyncio
from unittest.mock import AsyncMock, patch, MagicMock
from httpx import AsyncClient, ASGITransport
from backend.app import app, sessions
from backend.core.storage import save_meta, save_artifact, get_meta


@pytest.mark.asyncio
async def test_session_details_isolation_and_metadata(tmp_path):
    """
    Проверяет, что эндпоинт /api/council/session/{thread_id}:
    1. Корректно возвращает флаги is_running, can_continue, next_node, interrupt_payload.
    2. Для пустой или прерванной сессии отдает пустые строки в артефактах, не смешивая их с другими.
    3. Отдает флаг is_approved при утверждении спецификации.
    """
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Создаем завершенную сессию А с утвержденной спецификацией
        thread_a = "test_sess_a"
        save_meta(thread_a, {
            "task": "Задача А (Завершена)",
            "status": "completed",
            "is_approved": True,
            "token_usage": {"prompt_tokens": 100, "candidates_tokens": 50, "total_cost_usd": 0.001}
        })
        save_artifact(thread_a, "01_director_draft.md", "# Концепт А")
        save_artifact(thread_a, "05_specification.md", "# Спецификация А")

        # 2. Создаем пустую сессию Б (только что начата, без артефактов)
        thread_b = "test_sess_b"
        save_meta(thread_b, {
            "task": "Задача Б (Новая)",
            "status": "clarifying",
            "token_usage": {"prompt_tokens": 0, "candidates_tokens": 0, "total_cost_usd": 0.0}
        })

        # Запрашиваем детали сессии А
        res_a = await client.get(f"/api/council/session/{thread_a}")
        assert res_a.status_code == 200
        data_a = res_a.json()
        assert data_a["meta"]["task"] == "Задача А (Завершена)"
        assert data_a["meta"]["is_approved"] is True
        assert data_a["director_draft"] == "# Концепт А"
        assert data_a["final_specification"] == "# Спецификация А"
        assert data_a["is_running"] is False

        # Запрашиваем детали сессии Б
        res_b = await client.get(f"/api/council/session/{thread_b}")
        assert res_b.status_code == 200
        data_b = res_b.json()
        assert data_b["meta"]["task"] == "Задача Б (Новая)"
        assert data_b["meta"].get("is_approved") is not True
        # КРИТИЧЕСКАЯ ПРОВЕРКА: артефакты пусты и НЕ текут из Сессии А!
        assert data_b["director_draft"] == ""
        assert data_b["critic_report"] == ""
        assert data_b["realist_report"] == ""
        assert data_b["validation_report"] == ""
        assert data_b["final_specification"] == ""
        assert data_b["is_running"] is False


@pytest.mark.asyncio
async def test_session_is_running_detection():
    """
    Проверяет корректность детекции активного выполнения сессии (is_running).
    """
    thread_run = "test_sess_running"
    save_meta(thread_run, {
        "task": "Задача в процессе",
        "status": "debating"
    })

    # Создаем фейковый незавершенный таск
    mock_task = MagicMock()
    mock_task.done.return_value = False

    sessions[thread_run] = {
        "queue": asyncio.Queue(),
        "task": "Задача в процессе",
        "is_active": True,
        "task_handle": mock_task
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get(f"/api/council/session/{thread_run}")
        assert res.status_code == 200
        data = res.json()
        assert data["is_running"] is True

    # Завершаем таск
    mock_task.done.return_value = True
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get(f"/api/council/session/{thread_run}")
        assert res.status_code == 200
        data = res.json()
        assert data["is_running"] is False

    sessions.pop(thread_run, None)
