"""
Интеграционные тесты для новых API эндпоинтов:
- GET /api/council/prompts/intake
- GET /api/council/session/{thread_id}/run/{run_number}
- POST /api/council/session/{thread_id}/dna
- POST /api/council/start (с reference_dna)
"""

import pytest
import shutil
from fastapi.testclient import TestClient
from backend.app import app
from backend.core.storage import (
    STORAGE_DIR,
    init_new_run,
    save_artifact,
    save_meta,
    update_run_status,
)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_get_intake_prompt(client):
    res = client.get("/api/council/prompts/intake")
    assert res.status_code == 200
    data = res.json()
    assert "prompt" in data
    assert "Ты — Главный Архитектор-Интервьюер" in data["prompt"]


def test_get_session_run_details(client):
    thread_id = "test_api_run_001"
    session_dir = STORAGE_DIR / "sessions" / thread_id
    if session_dir.exists():
        shutil.rmtree(session_dir)

    try:
        # Инициализируем 2 прогона
        run1 = init_new_run(thread_id, run_type="initial")
        save_artifact(thread_id, "01_director_draft.md", "Draft Run 1")
        update_run_status(thread_id, 1, "completed")

        run2 = init_new_run(thread_id, run_type="pivot", reason="Fatal reject in critic")
        save_artifact(thread_id, "01_director_draft.md", "Draft Run 2")
        update_run_status(thread_id, 2, "completed")

        # Запрашиваем run 1
        res1 = client.get(f"/api/council/session/{thread_id}/run/1")
        assert res1.status_code == 200
        d1 = res1.json()
        assert d1["viewing_run"] == 1
        assert d1["director_draft"] == "Draft Run 1"

        # Запрашиваем run 2
        res2 = client.get(f"/api/council/session/{thread_id}/run/2")
        assert res2.status_code == 200
        d2 = res2.json()
        assert d2["viewing_run"] == 2
        assert d2["director_draft"] == "Draft Run 2"

        # Запрашиваем несуществующую сессию
        res_none = client.get("/api/council/session/non_existent_123/run/1")
        assert res_none.status_code == 404
    finally:
        if session_dir.exists():
            shutil.rmtree(session_dir)


def test_rename_session_and_list_flow(client):  # main
    thread_id = "test_api_title_001"
    save_meta(thread_id, {"task": "Original long prompt text for this session that is quite lengthy"})

    try:
        res = client.patch(f"/api/council/session/{thread_id}/title", json={"title": "Custom Short Title"})
        assert res.status_code == 200
        d = res.json()
        assert d["status"] == "updated"
        assert d["custom_title"] == "Custom Short Title"
        assert d["title"] == "Custom Short Title"

        res_list = client.get("/api/council/sessions")
        assert res_list.status_code == 200
        sessions_data = res_list.json()["sessions"]
        matching = [s for s in sessions_data if s["thread_id"] == thread_id]
        assert len(matching) == 1
        assert matching[0]["custom_title"] == "Custom Short Title"
        assert matching[0]["title"] == "Custom Short Title"

        res_empty = client.patch(f"/api/council/session/{thread_id}/title", json={"title": "   "})
        assert res_empty.status_code == 400

        res_none = client.patch("/api/council/session/non_existent_9999/title", json={"title": "New Title"})
        assert res_none.status_code == 404
    finally:
        from backend.core.storage import delete_session
        delete_session(thread_id)


def test_cabinet_stop_endpoint_idle(client):
    res = client.post("/api/cabinet/stop/any_session_123")
    assert res.status_code == 200
    assert res.json()["status"] == "no_active_task"


def test_cabinet_rollback_endpoint(client):
    thread_id = "test_api_rollback_001"
    save_meta(thread_id, {"task": "Rollback test session"})
    from backend.core.storage import save_cabinet_chat, get_cabinet_chat, delete_session

    try:
        turns = [
            {"user": "Question 1", "advisor": "Answer 1"},
            {"user": "Question 2", "advisor": "Answer 2"},
            {"user": "Question 3", "advisor": "Answer 3"},
        ]
        save_cabinet_chat(thread_id, turns)
        assert len(get_cabinet_chat(thread_id)) == 3

        res = client.post(f"/api/cabinet/rollback/{thread_id}", json={"turn_index": 1})
        assert res.status_code == 200
        d = res.json()
        assert d["status"] == "rolled_back"
        assert len(d["history"]) == 1
        assert d["history"][0]["user"] == "Question 1"

        on_disk = get_cabinet_chat(thread_id)
        assert len(on_disk) == 1
        assert on_disk[0]["user"] == "Question 1"

        res0 = client.post(f"/api/cabinet/rollback/{thread_id}", json={"turn_index": 0})
        assert res0.status_code == 200
        assert len(res0.json()["history"]) == 0
        assert len(get_cabinet_chat(thread_id)) == 0
    finally:
        delete_session(thread_id)


def test_dna_endpoint_caching(client):
    thread_id = "test_api_dna_001"
    session_dir = STORAGE_DIR / "sessions" / thread_id
    if session_dir.exists():
        shutil.rmtree(session_dir)

    try:
        init_new_run(thread_id, run_type="initial")
        # Если спецификации еще нет -> 400
        res_no_spec = client.post(f"/api/council/session/{thread_id}/dna")
        assert res_no_spec.status_code == 400

        # Сохраняем готовую спецификацию и предзаполняем dna.md для проверки кэша
        save_artifact(thread_id, "05_specification.md", "# Ready Spec")
        from backend.core.storage import save_dna
        save_dna(thread_id, "### Cached DNA")

        res_cached = client.post(f"/api/council/session/{thread_id}/dna")
        assert res_cached.status_code == 200
        d = res_cached.json()
        assert d["cached"] is True
        assert d["dna"] == "### Cached DNA"
    finally:
        if session_dir.exists():
            shutil.rmtree(session_dir)


def test_rename_session_and_list_flow(client):  # main
    thread_id = "test_api_title_001"
    save_meta(thread_id, {"task": "Original long prompt text for this session that is quite lengthy"})

    try:
        res = client.patch(f"/api/council/session/{thread_id}/title", json={"title": "Custom Short Title"})
        assert res.status_code == 200
        d = res.json()
        assert d["status"] == "updated"
        assert d["custom_title"] == "Custom Short Title"
        assert d["title"] == "Custom Short Title"

        res_list = client.get("/api/council/sessions")
        assert res_list.status_code == 200
        sessions_data = res_list.json()["sessions"]
        matching = [s for s in sessions_data if s["thread_id"] == thread_id]
        assert len(matching) == 1
        assert matching[0]["custom_title"] == "Custom Short Title"
        assert matching[0]["title"] == "Custom Short Title"

        res_empty = client.patch(f"/api/council/session/{thread_id}/title", json={"title": "   "})
        assert res_empty.status_code == 400

        res_none = client.patch("/api/council/session/non_existent_9999/title", json={"title": "New Title"})
        assert res_none.status_code == 404
    finally:
        from backend.core.storage import delete_session
        delete_session(thread_id)


def test_cabinet_stop_endpoint_idle(client):
    res = client.post("/api/cabinet/stop/any_session_123")
    assert res.status_code == 200
    assert res.json()["status"] == "no_active_task"


def test_cabinet_rollback_endpoint(client):
    thread_id = "test_api_rollback_001"
    save_meta(thread_id, {"task": "Rollback test session"})
    from backend.core.storage import save_cabinet_chat, get_cabinet_chat, delete_session

    try:
        turns = [
            {"user": "Question 1", "advisor": "Answer 1"},
            {"user": "Question 2", "advisor": "Answer 2"},
            {"user": "Question 3", "advisor": "Answer 3"},
        ]
        save_cabinet_chat(thread_id, turns)
        assert len(get_cabinet_chat(thread_id)) == 3

        res = client.post(f"/api/cabinet/rollback/{thread_id}", json={"turn_index": 1})
        assert res.status_code == 200
        d = res.json()
        assert d["status"] == "rolled_back"
        assert len(d["history"]) == 1
        assert d["history"][0]["user"] == "Question 1"

        on_disk = get_cabinet_chat(thread_id)
        assert len(on_disk) == 1
        assert on_disk[0]["user"] == "Question 1"

        res0 = client.post(f"/api/cabinet/rollback/{thread_id}", json={"turn_index": 0})
        assert res0.status_code == 200
        assert len(res0.json()["history"]) == 0
        assert len(get_cabinet_chat(thread_id)) == 0
    finally:
        delete_session(thread_id)
