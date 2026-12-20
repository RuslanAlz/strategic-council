"""
Unit & integration tests for v2 architecture contracts:
- MODEL_PRICING, calculate_cost (including cached_content_tokens), MODEL_PRESETS, resolve_role_llm_config
- ThinkingConfig on gemini-4-* (thinking_level only, never integer thinking_budget)
- code_execution part extraction & saving into runs/run_XX/calculations/
- Split interrupt nodes (clarify_interrupt, conflict_interrupt, review) with zero LLM replay
- review_node manual PUT edit preservation, empty-feedback guard, and pivot_count=0 reset on refine
- sanitize_specification stripping unbacked [x] and flagging unbacked [VERIFIED_DATA] / [ALGEBRAIC_CHECK]
- constraint_conflict preserving pivot_count
- app.py SSE 5-node mapping & model_preset propagation
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

from backend.config import MODEL_PRESETS, MODEL_PRICING, resolve_role_llm_config
from backend.core.gemini_client import (
    _build_thinking_config,
    calculate_cost,
    call_gemini_async,
    extract_code_executions,
)
from backend.core.graph import (
    route_after_clarification_check,
    route_after_critic,
    route_after_realist,
    route_after_review,
    route_after_synthesizer,
)
from backend.core.nodes import (
    conflict_interrupt_node,
    critic_node,
    review_node,
    sanitize_specification,
    validator_node,
)
from backend.core.storage import (
    STORAGE_DIR,
    delete_session,
    get_artifact,
    get_meta,
    init_new_run,
    list_calculation_artifacts,
    save_artifact,
    save_calculation_artifact,
    save_meta,
)
from backend.app import app, map_node_to_ui, normalize_preset, run_graph_worker, sessions


def test_model_pricing_and_calculate_cost_with_cached_tokens():
    assert "gemini-4-hydrogen" in MODEL_PRICING
    assert "gemini-4-argon" in MODEL_PRICING
    assert "gemini-3.8-flash" in MODEL_PRICING

    # gemini-4-hydrogen: input=1.50, cached=0.075, output=7.50 per 1M
    # 1M total prompt (400k uncached + 600k cached) + 100k candidates + 100k thoughts
    cost_h = calculate_cost(
        prompt_tokens=1_000_000,
        candidates_tokens=100_000,
        thoughts_tokens=100_000,
        model="gemini-4-hydrogen",
        cached_content_tokens=600_000,
    )
    expected_h = (400_000 * 1.50 + 600_000 * 0.075 + 200_000 * 7.50) / 1_000_000.0
    assert cost_h == pytest.approx(expected_h, rel=1e-7)

    # gemini-4-argon: input=2.00, cached=0.20, output=10.00 per 1M
    cost_a = calculate_cost(
        prompt_tokens=500_000,
        candidates_tokens=50_000,
        thoughts_tokens=0,
        model="gemini-4-argon",
        cached_content_tokens=200_000,
    )
    expected_a = (300_000 * 2.00 + 200_000 * 0.20 + 50_000 * 10.00) / 1_000_000.0
    assert cost_a == pytest.approx(expected_a, rel=1e-7)

    # gemini-3.8-flash: input=0.75, cached=0.075, output=3.75 per 1M
    cost_f = calculate_cost(
        prompt_tokens=200_000,
        candidates_tokens=100_000,
        thoughts_tokens=50_000,
        model="gemini-3.8-flash",
        cached_content_tokens=0,
    )
    expected_f = (200_000 * 0.75 + 150_000 * 3.75) / 1_000_000.0
    assert cost_f == pytest.approx(expected_f, rel=1e-7)


def test_resolve_role_llm_config_presets():
    assert set(MODEL_PRESETS.keys()) >= {"economy", "standard", "deep"}
    eco = resolve_role_llm_config("critic", "economy")
    assert eco["model"] == "gemini-3.8-flash"

    std = resolve_role_llm_config("critic", "standard")
    assert std["model"] == "gemini-4-hydrogen"
    assert std["thinking_level"] == "high"

    deep = resolve_role_llm_config("critic", "deep")
    assert deep["model"] == "gemini-4-argon"
    assert deep["thinking_level"] == "xhigh"


@pytest.mark.asyncio
async def test_thinking_config_gemini4_never_passes_thinking_budget():
    tc_xhigh = _build_thinking_config("gemini-4-argon", "xhigh")
    assert tc_xhigh is not None
    assert str(tc_xhigh.thinking_level).upper().endswith("HIGH")
    assert getattr(tc_xhigh, "thinking_budget", None) is None

    tc_low = _build_thinking_config("gemini-4-hydrogen", "low")
    assert tc_low is not None
    assert str(tc_low.thinking_level).upper().endswith("LOW")
    assert getattr(tc_low, "thinking_budget", None) is None

    # Non-gemini-4 should not force Gemini 4 ThinkingConfig
    assert _build_thinking_config("gemini-3.8-flash", "low") is None

    captured_configs = []

    async def fake_generate_content(**kwargs):
        captured_configs.append(kwargs.get("config"))
        return SimpleNamespace(
            text="ok",
            candidates=[SimpleNamespace(finish_reason="STOP", content=SimpleNamespace(parts=[]), grounding_metadata=None)],
            usage_metadata=SimpleNamespace(
                prompt_token_count=10,
                cached_content_token_count=0,
                candidates_token_count=5,
                thoughts_token_count=2,
            ),
        )

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = fake_generate_content

    with patch("backend.core.gemini_client.get_genai_client", return_value=mock_client):
        await call_gemini_async(
            prompt="hello",
            model="gemini-4-hydrogen",
            thinking_level="medium",
        )

    assert len(captured_configs) == 1
    cfg = captured_configs[0]
    assert cfg.thinking_config is not None
    assert str(cfg.thinking_config.thinking_level).upper().endswith("MEDIUM")
    assert getattr(cfg.thinking_config, "thinking_budget", None) is None


@pytest.mark.asyncio
async def test_code_execution_extraction_and_storage_calculations():
    thread_id = "test_calc_storage_001"
    delete_session(thread_id)
    try:
        run_num = init_new_run(thread_id, run_type="initial")

        parts = [
            SimpleNamespace(
                executable_code=SimpleNamespace(language="PYTHON", code="print(2 + 2)"),
                code_execution_result=None,
            ),
            SimpleNamespace(
                executable_code=None,
                code_execution_result=SimpleNamespace(outcome="OUTCOME_OK", output="4\n"),
            ),
        ]
        mock_response = SimpleNamespace(
            text="VALIDATION_STATUS: PASS\nBLOCKING_ISSUES: None",
            candidates=[SimpleNamespace(finish_reason="STOP", content=SimpleNamespace(parts=parts), grounding_metadata=None)],
            usage_metadata=SimpleNamespace(
                prompt_token_count=100,
                cached_content_token_count=0,
                candidates_token_count=50,
                thoughts_token_count=10,
            ),
        )

        extracted = extract_code_executions(mock_response)
        assert len(extracted) == 1
        assert extracted[0]["code"] == "print(2 + 2)"
        assert extracted[0]["outcome"] == "OUTCOME_OK"
        assert extracted[0]["output"] == "4\n"

        mock_client = MagicMock()
        mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)

        with patch("backend.core.gemini_client.get_genai_client", return_value=mock_client):
            res = await call_gemini_async(
                prompt="check math",
                model="gemini-4-hydrogen",
                use_code_execution=True,
            )
            assert len(res.calculations) == 1
            assert res.calculations[0]["output"] == "4\n"

        # Verify validator_node persists calculations into runs/run_XX/calculations/
        with patch("backend.core.nodes.call_gemini_async") as mock_call:
            mock_call.return_value = SimpleNamespace(
                text="VALIDATION_STATUS: PASS\nBLOCKING_ISSUES: None",
                calculations=extracted,
                sources=[],
            )
            state = {
                "thread_id": thread_id,
                "task": "Math check",
                "director_draft": "Draft",
                "critic_report": "OK",
                "realist_report": "OK",
                "facts_ledger": [],
                "current_run": run_num,
            }
            val_out = await validator_node(state)  # type: ignore
            assert val_out["validation_status"] == "PASS"
            assert len(val_out["calculations"]) == 1

        saved_calcs = list_calculation_artifacts(thread_id, run_num)
        assert len(saved_calcs) == 1
        assert saved_calcs[0]["code"] == "print(2 + 2)"
        assert saved_calcs[0]["output"] == "4\n"
        calc_dir = STORAGE_DIR / "sessions" / thread_id / "runs" / f"run_{run_num:02d}" / "calculations"
        assert calc_dir.exists()
        assert any(p.suffix == ".py" for p in calc_dir.iterdir())
        assert any(p.name.endswith("_output.txt") for p in calc_dir.iterdir())
    finally:
        delete_session(thread_id)


@pytest.mark.asyncio
async def test_review_node_zero_llm_replay_and_put_preservation():
    thread_id = "test_review_put_001"
    delete_session(thread_id)
    try:
        init_new_run(thread_id, run_type="initial")
        save_artifact(thread_id, "05_specification.md", "Original spec")

        # Simulate manual PUT edit via FastAPI endpoint
        with TestClient(app) as client:
            res = client.put(
                f"/api/council/specification/{thread_id}",
                json={"specification": "Manually edited spec via PUT"},
            )
            assert res.status_code == 200

        assert get_artifact(thread_id, "05_specification.md") == "Manually edited spec via PUT"

        state = {
            "thread_id": thread_id,
            "final_specification": "Original spec",
            "pivot_count": 1,
            "failed_hypotheses": [],
        }

        # Approve: must NOT call call_gemini_async and must preserve PUT edit
        with patch("backend.core.nodes.call_gemini_async") as mock_llm, \
             patch("backend.core.nodes.interrupt", return_value={"action": "approve"}):
            out = await review_node(state)  # type: ignore
            mock_llm.assert_not_called()
            assert out["status"] == "completed"
            assert out["final_specification"] == "Manually edited spec via PUT"
            assert out["user_feedback"] is None
            assert route_after_review(out) == "__end__"

        # Empty-feedback guard on refine: must stay in review, NOT approve
        with patch("backend.core.nodes.call_gemini_async") as mock_llm, \
             patch("backend.core.nodes.interrupt", return_value={"action": "refine", "feedback": "   "}):
            out_empty = await review_node(state)  # type: ignore
            mock_llm.assert_not_called()
            assert out_empty["status"] == "review"
            assert out_empty["pivot_count"] == 1
            assert route_after_review(out_empty) == "review"

        # Valid refine: zero LLM calls, resets pivot_count=0 and rejection_reason=None
        with patch("backend.core.nodes.call_gemini_async") as mock_llm, \
             patch("backend.core.nodes.interrupt", return_value={"action": "refine", "feedback": "Switch DB to SQLite"}):
            out_refine = await review_node(state)  # type: ignore
            mock_llm.assert_not_called()
            assert out_refine["status"] == "refining"
            assert out_refine["pivot_count"] == 0
            assert out_refine["rejection_reason"] is None
            assert out_refine["user_feedback"] == "Switch DB to SQLite"
            assert route_after_review(out_refine) == "clarification_check"
    finally:
        delete_session(thread_id)


def test_sanitize_specification_strips_x_and_flags_unbacked_tags():
    spec = (
        "## План\n"
        "- [x] Сделать релиз\n"
        "- [X] Настроить prod\n"
        "- [ ] Проверить локально\n"
        "Факт: [VERIFIED_DATA] и [VERIFIED_DATA: S1] и [ALGEBRAIC_CHECK: A1] и [VERIFIED_DATA: U1]\n"
    )
    # 1. With U1 in ledger, S1 and A1 are unbacked + bare [VERIFIED_DATA]
    state_with_u1 = {"task": "Test", "facts_ledger": [{"id": "U1", "text": "Local only", "source": "user"}]}
    cleaned, flags = sanitize_specification(spec, state_with_u1)  # type: ignore
    assert "- [x]" not in cleaned
    assert "- [X]" not in cleaned
    assert cleaned.count("- [ ]") == 3
    assert "[VERIFIED_DATA]" not in cleaned
    assert "[UNVERIFIED_TAG_FLAGGED]" in cleaned
    assert any("S1" in f for f in flags)
    assert any("A1" in f for f in flags)
    assert not any("U1" in f for f in flags)

    # 2. Even with empty facts_ledger, [VERIFIED_DATA: U1] and [ALGEBRAIC_CHECK: A1] must be flagged
    _, flags_empty = sanitize_specification("Тест [VERIFIED_DATA: U1] [ALGEBRAIC_CHECK: A1]", {"task": "Test", "facts_ledger": []})  # type: ignore
    assert len(flags_empty) == 2


def test_sanitize_specification_reads_mixed_tags():
    state = {"task": "Test", "facts_ledger": [{"id": "S1", "text": "s"}, {"id": "A1", "text": "a"}]}

    _, flags = sanitize_specification("[VERIFIED_DATA: S1, ALGEBRAIC_CHECK: A1]", state)  # type: ignore
    assert flags == []

    _, flags = sanitize_specification("[VERIFIED_DATA: S1, ALGEBRAIC_CHECK: A2]", state)  # type: ignore
    assert len(flags) == 1

    # A# не может подтверждать VERIFIED_DATA, даже если такой расчёт есть
    _, flags = sanitize_specification("[VERIFIED_DATA: A1]", state)  # type: ignore
    assert len(flags) == 1


@pytest.mark.asyncio
async def test_failed_calculation_is_saved_but_not_a_fact():
    thread_id = "test_failed_calc_001"
    delete_session(thread_id)
    try:
        run_num = init_new_run(thread_id, run_type="initial")
        with patch("backend.core.nodes.call_gemini_async") as mock_call:
            mock_call.return_value = SimpleNamespace(
                text="VALIDATION_STATUS: PASS\nBLOCKING_ISSUES: None",
                calculations=[
                    {"code": "cur", "outcome": "Outcome.OUTCOME_FAILED", "output": "Traceback (most recent call last):"},
                    {"code": "print(4)", "outcome": "Outcome.OUTCOME_OK", "output": "4"},
                ],
                sources=[],
            )
            out = await validator_node({"thread_id": thread_id, "task": "Math", "facts_ledger": [], "current_run": run_num})  # type: ignore

        assert len(list_calculation_artifacts(thread_id, run_num)) == 2
        assert [f["id"] for f in out["facts_ledger"]] == ["A1"]
        assert out["facts_ledger"][0]["text"].endswith(": 4")
    finally:
        delete_session(thread_id)


def test_sanitize_specification_expands_id_ranges():
    state = {"task": "Test", "facts_ledger": [{"id": f"A{n}", "text": "a"} for n in (1, 2, 3)]}

    for tag in ("A1–A3", "A1-3", "A1, A2 — A3"):
        _, flags = sanitize_specification(f"[ALGEBRAIC_CHECK: {tag}]", state)  # type: ignore
        assert flags == [], tag

    _, flags = sanitize_specification("[ALGEBRAIC_CHECK: A1–A4]", state)  # type: ignore
    assert len(flags) == 1


@pytest.mark.asyncio
async def test_each_numbered_result_becomes_its_own_fact():
    ledger = [{"id": "U1", "type": "user", "text": "100 мест"}, {"id": "A1", "type": "algebraic", "text": "old"}]
    with patch("backend.core.nodes.call_gemini_async") as mock_call, \
         patch("backend.core.nodes.save_calculation_artifact", return_value={"code_file": "calc_01.py"}), \
         patch("backend.core.nodes.save_artifact"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={}):
        mock_call.return_value = SimpleNamespace(
            text="VALIDATION_STATUS: PASS\nBLOCKING_ISSUES: None",
            calculations=[
                {"code": "c", "outcome": "Outcome.OUTCOME_OK", "output": "A1: taken = 9\nA2: margin = 10\nA3: seats = 94"},
                {"code": "c", "outcome": "Outcome.OUTCOME_OK", "output": "A2: margin = 12"},
            ],
            sources=[],
        )
        out = await validator_node({"thread_id": "t", "task": "Math", "facts_ledger": ledger, "current_run": 1})  # type: ignore
        assert "начиная с A2" in mock_call.call_args.kwargs["prompt"]

    facts = {f["id"]: f["text"] for f in out["facts_ledger"]}
    assert facts["A1"] == "old"
    assert facts["A2"].endswith("margin = 12")
    assert facts["A3"].endswith("seats = 94")
    assert facts["A4"].endswith("taken = 9")


@pytest.mark.asyncio
async def test_constraint_conflict_preserves_pivot_count():
    state = {
        "thread_id": "test_conflict_001",
        "task": "Build app",
        "director_draft": "Draft",
        "pivot_count": 1,
    }
    critic_text = (
        "VERDICT: CONSTRAINT_CONFLICT\n"
        "REASON: Взаимоисключающие требования: $0 бюджет и платный API\n"
        "Вариант А: Использовать локальную модель\n"
        "Вариант Б: Выделить $20/мес\n"
    )
    with patch("backend.core.nodes.call_gemini_async", return_value=SimpleNamespace(text=critic_text)), \
         patch("backend.core.nodes.save_artifact"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={}):
        c_out = await critic_node(state)  # type: ignore
        assert c_out["pivot_count"] == 1
        assert c_out["constraint_conflict"] is not None
        assert route_after_critic({**state, **c_out}) == "conflict_interrupt"  # type: ignore

    with patch("backend.core.nodes.interrupt", return_value="Выбираю Вариант А"), \
         patch("backend.core.nodes.save_meta"), \
         patch("backend.core.nodes.get_session_token_usage", return_value={}):
        ci_out = await conflict_interrupt_node({**state, **c_out})  # type: ignore
        assert ci_out["pivot_count"] == 1
        assert ci_out["constraint_conflict"] is None
        assert ci_out["rejection_reason"] is None
        assert any("Выбираю Вариант А" in d.get("content", "") for d in ci_out["clarification_dialogue"])
        assert any("Выбираю Вариант А" in f.get("text", "") for f in ci_out["facts_ledger"])


@pytest.mark.asyncio
async def test_app_sse_node_mapping_and_model_preset_propagation():
    assert map_node_to_ui("clarification_check") == "director"
    assert map_node_to_ui("clarify_interrupt") == "director"
    assert map_node_to_ui("conflict_interrupt") == "director"
    assert map_node_to_ui("audit_gate") == "synthesizer"
    assert map_node_to_ui("review") == "synthesizer"
    assert map_node_to_ui("validator") == "validator"
    assert normalize_preset("DEEP") == "deep"
    assert normalize_preset("unknown") == "standard"

    thread_id = "test_sse_v2_mapping"
    delete_session(thread_id)
    try:
        queue = asyncio.Queue()
        sessions[thread_id] = {
            "queue": queue,
            "task": "Test task",
            "model_preset": "deep",
            "is_active": True,
            "task_handle": None,
        }

        async def mock_astream(*args, **kwargs):
            yield {"clarification_check": {"is_clarified": True, "task_profile": {"needs_gtm": False}}}
            yield {"audit_gate": {"final_specification": "Spec", "status": "review"}}

        mock_graph = MagicMock()
        mock_graph.astream = mock_astream
        mock_state = MagicMock()
        mock_state.tasks = []
        mock_state.next = []
        mock_state.values = {"status": "completed", "final_specification": "Spec"}
        mock_graph.aget_state = AsyncMock(return_value=mock_state)

        with patch("backend.app.council_graph", mock_graph), \
             patch("backend.app.get_session_token_usage", return_value={"total_cost_usd": 0.0}):
            await run_graph_worker(thread_id)

        meta = get_meta(thread_id)
        assert meta.get("model_preset") == "deep"

        events = []
        while not queue.empty():
            events.append(await queue.get())

        updates = [e for e in events if e.get("event") == "node_update"]
        assert any(u["raw_node"] == "clarification_check" and u["node"] == "director" for u in updates)
        assert any(u["raw_node"] == "audit_gate" and u["node"] == "synthesizer" for u in updates)
    finally:
        sessions.pop(thread_id, None)
        delete_session(thread_id)


def test_intake_architect_prompt_profiles_and_epistemic_hygiene():
    from backend.core.prompts import INTAKE_ARCHITECT_PROMPT

    assert "Ты — Главный Архитектор-Интервьюер" in INTAKE_ARCHITECT_PROMPT
    for marker in (
        "gemini-3.8-flash",
        "gemini-4-hydrogen",
        "gemini-4-argon",
        "needs_gtm",
        "has_empirical_claims",
        "has_external_apis_or_data",
        "code_execution",
        "[ЖЁСТКИЙ КРИТЕРИЙ]",
        "[ОРИЕНТИР — МОЖНО ОСЛАБИТЬ ПРИ КОНФЛИКТЕ]",
        "Опровергнутые гипотезы",
    ):
        assert marker in INTAKE_ARCHITECT_PROMPT


@pytest.mark.asyncio
async def test_resume_council_restarts_legacy_synthesizer_checkpoint_and_updates_preset():
    from backend.app import resume_council, ResumeRequest

    thread_id = "test_legacy_ckpt_001"
    delete_session(thread_id)
    try:
        init_new_run(thread_id, run_type="initial")
        save_meta(thread_id, {"task": "Legacy bot task", "status": "review", "model_preset": "economy"})

        legacy_task = MagicMock()
        legacy_task.name = "synthesizer"
        legacy_task.interrupts = [SimpleNamespace(value={"type": "review_specification"})]

        mock_state = MagicMock()
        mock_state.tasks = [legacy_task]
        mock_state.values = {"task": "Legacy bot task", "model_preset": "economy"}

        mock_graph = MagicMock()
        mock_graph.aget_state = AsyncMock(return_value=mock_state)

        mock_ckpt = MagicMock()
        mock_ckpt.adelete_thread = AsyncMock()

        captured = {}

        async def fake_worker(tid, resume_input=None, from_checkpoint=False, restart_input=None):
            captured["tid"] = tid
            captured["resume_input"] = resume_input
            captured["restart_input"] = restart_input

        # 1. Approve on legacy synthesizer interrupt must NOT call worker/LLM
        with patch("backend.app.council_graph", mock_graph), \
             patch("backend.app.council_checkpointer", mock_ckpt), \
             patch("backend.app.run_graph_worker", side_effect=fake_worker):
            res_app = await resume_council(thread_id, ResumeRequest(response={"action": "approve"}))
            assert res_app["status"] == "approved"
            assert captured == {}

        # 2. Refine on legacy synthesizer interrupt must delete legacy checkpoint and restart from run_02 with deep preset
        with patch("backend.app.council_graph", mock_graph), \
             patch("backend.app.council_checkpointer", mock_ckpt), \
             patch("backend.app.run_graph_worker", side_effect=fake_worker):
            res_ref = await resume_council(
                thread_id,
                ResumeRequest(
                    response={"action": "refine", "feedback": "Нужны реальные расчеты"},
                    model_preset="deep",
                ),
            )
            await asyncio.sleep(0)
            assert res_ref["status"] == "resumed_refining"
            assert res_ref["model_preset"] == "deep"
            mock_ckpt.adelete_thread.assert_awaited_once_with(thread_id)
            assert captured.get("resume_input") is None
            ri = captured.get("restart_input")
            assert ri is not None
            assert ri["model_preset"] == "deep"
            assert ri["user_feedback"] == "Нужны реальные расчеты"
            assert ri["current_run"] == 2
            assert ri["is_clarified"] is True
    finally:
        sessions.pop(thread_id, None)
        delete_session(thread_id)
