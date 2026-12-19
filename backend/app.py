"""
FastAPI сервер Совета Стратегов: запуск и возобновление графа, SSE, история сессий, Кабинет.
"""

import asyncio
import json
import uuid
import sys
from typing import Dict, Any, Optional
from pathlib import Path
from contextlib import asynccontextmanager

# Без этого случайный клик в окне cmd.exe останавливает сервер (QuickEdit)
if sys.platform == "win32":
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        ENABLE_QUICK_EDIT_MODE = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080
        h_stdin = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)):
            kernel32.SetConsoleMode(h_stdin, (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS)
    except Exception:
        pass

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from langgraph.types import Command
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from backend.config import (
    DEFAULT_MODEL,
    DEFAULT_PRESET,
    MODEL_PRESETS,
    MODEL_PRICING,
    normalize_preset,
)
from backend.core.graph import (
    get_workflow,
    route_after_clarification_check,
    route_after_critic,
    route_after_realist,
    route_after_review,
    route_after_synthesizer,
    END,
)
from backend.core.storage import (
    save_meta,
    save_artifact,
    get_artifact,
    list_sessions,
    delete_session,
    clear_all_sessions,
    get_full_session,
    get_meta,
    get_session_token_usage,
    reset_session_ledger,
    init_new_run,
    update_run_status,
    get_current_run,
    get_dna,
    save_dna,
    update_session_title,
    rollback_cabinet_chat,
    list_calculation_artifacts,
    CHECKPOINTS_DB_PATH,
    STORAGE_DIR,
)
from backend.core.cabinet import ask_cabinet, generate_cabinet_patch
from backend.core.gemini_client import call_gemini_async
from backend.core.prompts import (
    INTAKE_ARCHITECT_PROMPT,
    SPEC_DNA_EXTRACTOR_PROMPT,
)

# Заполняются в lifespan, когда открыта база чекпоинтов
council_graph = None
council_checkpointer = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Держит базу чекпоинтов открытой, пока работает сервер."""
    global council_graph, council_checkpointer
    async with AsyncSqliteSaver.from_conn_string(str(CHECKPOINTS_DB_PATH)) as checkpointer:
        council_checkpointer = checkpointer
        await checkpointer.setup()
        workflow = get_workflow()
        council_graph = workflow.compile(checkpointer=checkpointer)
        print(f"[Lifespan] Граф готов, чекпоинты: {CHECKPOINTS_DB_PATH}")
        yield


app = FastAPI(
    title="Agent Council - Strategic AI Architect",
    version="2.0.0",
    lifespan=lifespan
)

# Активные сессии в памяти:
# {thread_id: {"queue": asyncio.Queue, "task": str, "task_handle": asyncio.Task}}
sessions: Dict[str, Dict[str, Any]] = {}
cabinet_active_tasks: Dict[str, asyncio.Task] = {}

STATIC_DIR = Path(__file__).resolve().parent / "static"


UI_NODE_MAP: Dict[str, str] = {
    "clarification_check": "director",
    "clarify_interrupt": "director",
    "conflict_interrupt": "director",
    "director": "director",
    "critic": "critic",
    "realist": "realist",
    "validator": "validator",
    "synthesizer": "synthesizer",
    "audit_gate": "synthesizer",
    "review": "synthesizer",
}


VALID_INTERRUPT_NODES = {"clarify_interrupt", "conflict_interrupt", "review"}

# Следующий узел нужен интерфейсу заранее, чтобы показать "Критик начал работу"
NEXT_NODE = {
    "clarification_check": route_after_clarification_check,
    "clarify_interrupt": "director",
    "conflict_interrupt": "director",
    "director": "critic",
    "critic": route_after_critic,
    "realist": route_after_realist,
    "validator": "synthesizer",
    "synthesizer": route_after_synthesizer,
    "audit_gate": "review",
    "review": route_after_review,
}


def map_node_to_ui(node_name: Optional[str]) -> Optional[str]:
    """В интерфейсе пять шагов, а узлов в графе десять."""
    if not node_name:
        return node_name
    return UI_NODE_MAP.get(node_name, node_name)


class StartRequest(BaseModel):
    task: str
    thread_id: Optional[str] = None
    reference_dna: Optional[str] = None
    model_preset: Optional[str] = "standard"


class ResumeRequest(BaseModel):
    response: Any  # Текст ответа на уточнение ИЛИ {"action": "approve"|"refine", "feedback": "..."}
    model_preset: Optional[str] = None


class UpdateSessionTitleRequest(BaseModel):
    title: str


class CabinetRollbackRequest(BaseModel):
    turn_index: int


class CabinetMessageRequest(BaseModel):
    message: str


class UpdateSpecificationRequest(BaseModel):
    specification: str


def is_approve(response: Any) -> bool:
    if isinstance(response, dict):
        return str(response.get("action", "")).strip().lower() == "approve"
    return isinstance(response, str) and response.strip().lower() in ("approve", "ok", "принять")


async def run_graph_worker(
    thread_id: str, 
    resume_input: Optional[Any] = None, 
    from_checkpoint: bool = False,
    restart_input: Optional[Dict[str, Any]] = None
):
    """
    Прогоняет граф в фоне и складывает события в очередь, из которой читает SSE.
    Запускает с нуля, после паузы (resume_input), с чекпоинта (from_checkpoint) или заново с правками (restart_input).
    """
    session = sessions.get(thread_id)
    if not session:
        return

    queue = session["queue"]
    config = {"configurable": {"thread_id": thread_id}}

    try:
        if restart_input is not None:
            input_data = restart_input
            save_meta(thread_id, {"status": "refining"})
            await queue.put({
                "event": "node_start",
                "node": "director",
                "status_text": "Пересматривает концепт по правкам..."
            })
        elif resume_input is not None:
            input_data = Command(resume=resume_input)
            if not is_approve(resume_input):
                await queue.put({
                    "event": "node_start",
                    "node": "director",
                    "status_text": "Формирует концепт с учетом правок..."
                })
        elif from_checkpoint:
            input_data = None
            save_meta(thread_id, {"status": "debating"})
        else:
            initial_usage = {
                "prompt_tokens": 0,
                "candidates_tokens": 0,
                "total_tokens": 0,
                "total_cost_usd": 0.0,
            }
            preset = normalize_preset(session.get("model_preset"))
            input_data = {
                "thread_id": thread_id,
                "task": session["task"],
                "model_preset": preset,
                "task_profile": {},
                "facts_ledger": [],
                "failed_hypotheses": [],
                "confirmed_invariants": [],
                "clarification_dialogue": [],
                "is_clarified": False,
                "director_draft": "",
                "critic_report": "",
                "realist_report": "",
                "sources": [],
                "calculations": [],
                "validation_report": "",
                "validation_status": "",
                "blocking_issues": [],
                "constraint_conflict": None,
                "audit_report": None,
                "final_specification": "",
                "status": "clarifying",
                "user_feedback": None,
                "reference_dna": session.get("reference_dna"),
                "current_run": get_current_run(thread_id),
                "token_usage": initial_usage,
                "pivot_count": 0,
                "rejection_reason": None,
                "is_aborted": False
            }
            save_meta(thread_id, {
                "task": session["task"],
                "status": "clarifying",
                "model_preset": preset,
                "task_profile": {},
                "failed_hypotheses": [],
                "facts_ledger": [],
                "sources": [],
                "token_usage": initial_usage,
                "pivot_count": 0,
                "is_aborted": False
            })
            await queue.put({
                "event": "node_start",
                "node": "director",
                "status_text": "Формирует концепт..."
            })

        merged_state: Dict[str, Any] = {}
        try:
            pre_state = await council_graph.aget_state(config)
            if pre_state and isinstance(getattr(pre_state, "values", None), dict):
                merged_state.update(pre_state.values)
        except Exception:
            pass
        if isinstance(input_data, dict):
            merged_state.update(input_data)

        has_interrupted = False
        async for output in council_graph.astream(input_data, config=config, stream_mode="updates"):
            for node_name, node_output in output.items():
                if node_name == "__interrupt__":
                    has_interrupted = True
                    interrupt_val = None
                    if isinstance(node_output, (tuple, list)) and len(node_output) > 0:
                        raw_int = node_output[0]
                        interrupt_val = getattr(raw_int, "value", raw_int)
                    else:
                        interrupt_val = getattr(node_output, "value", node_output)

                    await queue.put({
                        "event": "interrupt",
                        "payload": interrupt_val
                    })
                    continue

                if isinstance(node_output, dict):
                    merged_state.update(node_output)
                    node_output["token_usage"] = get_session_token_usage(thread_id)

                    rejection = node_output.get("rejection_reason")
                    if rejection and merged_state.get("pivot_count", 0) < 1:
                        await queue.put({
                            "event": "pivot",
                            "pivot_count": 1,
                            "reason": rejection
                        })

                ui_node = map_node_to_ui(node_name)
                await queue.put({
                    "event": "node_update",
                    "node": ui_node,
                    "raw_node": node_name,
                    "data": node_output
                })

                next_node = NEXT_NODE.get(node_name)
                if callable(next_node):
                    next_node = next_node(merged_state)

                if next_node and next_node != END and next_node not in VALID_INTERRUPT_NODES:
                    ui_next_node = map_node_to_ui(next_node)
                    status_map = {
                        "director": "Пивот: смена парадигмы..." if node_name in ("critic", "realist") else "Пересматривает концепт по правкам...",
                        "critic": "Анализирует логику...",
                        "realist": "Поиск фактов в Google...",
                        "validator": "Стресс-тест данных...",
                        "synthesizer": "Остановка проекта (Double Death)..." if node_name in ("critic", "realist") else "Синтез спецификации...",
                        "audit_gate": "Независимый аудит спецификации...",
                    }
                    await queue.put({
                        "event": "node_start",
                        "node": ui_next_node,
                        "status_text": status_map.get(next_node, status_map.get(ui_next_node, "Выполняется..."))
                    })

        graph_state = await council_graph.aget_state(config)
        
        if not has_interrupted and graph_state.tasks and any(task.interrupts for task in graph_state.tasks):
            interrupt_payload = None
            for task in graph_state.tasks:
                if task.interrupts:
                    interrupt_payload = getattr(task.interrupts[0], "value", task.interrupts[0])
                    break
            
            await queue.put({
                "event": "interrupt",
                "payload": interrupt_payload
            })
        elif not graph_state.next:
            final_spec = graph_state.values.get("final_specification", "")
            final_usage = get_session_token_usage(thread_id)
            meta_status = (get_meta(thread_id) or {}).get("status")
            is_aborted = graph_state.values.get("is_aborted", False) or meta_status == "aborted"

            if is_aborted:
                save_meta(thread_id, {"status": "aborted", "is_aborted": True})
                update_run_status(thread_id, get_current_run(thread_id), "aborted")
                await queue.put({
                    "event": "aborted",
                    "message": "Сессия остановлена Советом: обе технические гипотезы отклонены (Double Death)."
                })
            else:
                save_meta(thread_id, {
                    "status": "completed"
                })
                update_run_status(thread_id, get_current_run(thread_id), "completed")
                await queue.put({
                    "event": "completed",
                    "specification": final_spec,
                    "token_usage": final_usage
                })

    except asyncio.CancelledError:
        print(f"[Graph Worker] Задача {thread_id} была принудительно отменена (СТОП).")
        save_meta(thread_id, {"status": "aborted"})
        update_run_status(thread_id, get_current_run(thread_id), "aborted")
        await queue.put({
            "event": "aborted",
            "message": "Генерация была принудительно остановлена пользователем."
        })
        raise

    except Exception as e:
        print(f"[Graph Worker Error] {str(e)}")
        save_meta(thread_id, {"status": "error"})
        update_run_status(thread_id, get_current_run(thread_id), "error")
        await queue.put({
            "event": "error",
            "message": str(e)
        })

    finally:
        if session:
            session["is_active"] = False


@app.post("/api/council/start")
async def start_council(req: StartRequest):
    """Создаёт сессию или перезапускает существующую с нуля."""
    task_text = req.task.strip()
    if not task_text:
        raise HTTPException(status_code=400, detail="Задача не может быть пустой")

    thread_id = req.thread_id.strip() if req.thread_id else str(uuid.uuid4())[:8]

    old_session = sessions.get(thread_id)
    if old_session and old_session.get("task_handle"):
        try:
            old_session["task_handle"].cancel()
        except Exception:
            pass

    # Иначе граф продолжит со старого чекпоинта
    if req.thread_id and council_checkpointer:
        try:
            await council_checkpointer.adelete_thread(thread_id)
        except Exception as e:
            print(f"[Checkpointer] adelete_thread error: {e}")
        reset_session_ledger(thread_id)

    queue = asyncio.Queue()
    preset = normalize_preset(req.model_preset)

    sessions[thread_id] = {
        "queue": queue,
        "task": task_text,
        "reference_dna": req.reference_dna,
        "model_preset": preset,
        "is_active": True,
        "task_handle": None
    }

    init_new_run(thread_id, run_type="initial")
    meta_updates: Dict[str, Any] = {"model_preset": preset}
    if req.reference_dna:
        meta_updates["reference_dna"] = req.reference_dna
    save_meta(thread_id, meta_updates)

    # Ссылка на задачу нужна кнопке СТОП
    task_handle = asyncio.create_task(run_graph_worker(thread_id))
    sessions[thread_id]["task_handle"] = task_handle

    return {"thread_id": thread_id, "status": "started", "model_preset": preset}


def safe_json_dumps(obj: Any) -> str:
    """json.dumps, который понимает объекты Interrupt из LangGraph."""
    def default_handler(o):
        if hasattr(o, "value"):
            return o.value
        if hasattr(o, "__dict__"):
            return o.__dict__
        return str(o)
    return json.dumps(obj, default=default_handler, ensure_ascii=False)


@app.get("/api/council/stream/{thread_id}")
async def stream_council(thread_id: str):
    """SSE: отдаёт события из очереди сессии."""
    session = sessions.get(thread_id)
    if not session:
        meta = get_meta(thread_id)
        if meta:
            return {"status": meta.get("status", "completed")}
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    queue = session["queue"]

    async def event_generator():
        try:
            yield f"data: {safe_json_dumps({'event': 'connected', 'thread_id': thread_id})}\n\n"

            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=120.0)
                    yield f"data: {safe_json_dumps(item)}\n\n"

                    if item.get("event") in ["completed", "aborted", "error"]:
                        break
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    yield f"data: {safe_json_dumps({'event': 'error', 'message': str(e)})}\n\n"
                    break
        finally:
            task_handle = session.get("task_handle")
            if sessions.get(thread_id) is session and (not session.get("is_active") or (task_handle and task_handle.done())):
                sessions.pop(thread_id, None)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


@app.post("/api/council/abort/{thread_id}")
async def abort_council(thread_id: str):
    """Кнопка СТОП: отменяет задачу вместе с запросом к Gemini."""
    session = sessions.get(thread_id)
    if not session:
        save_meta(thread_id, {"status": "aborted"})
        return {"status": "aborted", "message": "Сессия отмечена как прерванная"}

    task_handle = session.get("task_handle")
    if task_handle and not task_handle.done():
        task_handle.cancel()
        print(f"[Council] Аварийный сигнал СТОП для сессии {thread_id}")

    save_meta(thread_id, {"status": "aborted"})
    return {"status": "aborted", "thread_id": thread_id}


@app.post("/api/council/resume/{thread_id}")
async def resume_council(thread_id: str, req: ResumeRequest):
    """Передаёт графу ответ пользователя после паузы."""
    meta = get_meta(thread_id) or {}
    session_status = meta.get("status")
    explicit_preset = normalize_preset(req.model_preset) if req.model_preset else None

    old_session = sessions.get(thread_id)
    if old_session and old_session.get("task_handle") and not old_session["task_handle"].done():
        try:
            old_session["task_handle"].cancel()
        except Exception:
            pass

    session = sessions.get(thread_id)
    if not session:
        queue = asyncio.Queue()
        session = {
            "queue": queue,
            "task": meta.get("task", ""),
            "model_preset": explicit_preset or normalize_preset(meta.get("model_preset")),
            "is_active": True,
            "task_handle": None
        }
        sessions[thread_id] = session
    else:
        session["is_active"] = True
        if explicit_preset:
            session["model_preset"] = explicit_preset

    if explicit_preset:
        save_meta(thread_id, {"model_preset": explicit_preset})

    curr_state = None
    has_interrupts = False
    interrupted_nodes = set()
    if council_graph:
        try:
            config = {"configurable": {"thread_id": thread_id}}
            curr_state = await council_graph.aget_state(config)
            if curr_state and curr_state.tasks:
                interrupted_nodes = {
                    getattr(task, "name", None)
                    for task in curr_state.tasks
                    if getattr(task, "interrupts", None)
                }
                has_interrupts = bool(interrupted_nodes)
        except Exception:
            pass

    has_legacy_interrupt = has_interrupts and not bool(interrupted_nodes & VALID_INTERRUPT_NODES)
    is_approve_action = is_approve(req.response)

    # Граф не стоит на паузе, поэтому просто отмечаем сессию утверждённой
    if is_approve_action and (
        session_status in ("completed", "aborted") or not has_interrupts or has_legacy_interrupt
    ):
        save_meta(thread_id, {"is_approved": True, "status": "completed"})
        update_run_status(thread_id, get_current_run(thread_id), "completed")
        return {"status": "approved", "thread_id": thread_id}

    # Command(resume=...) работает, только если граф стоит на interrupt(). Для завершённых сессий
    # и чекпоинтов старой версии графа (там были узлы с другими именами) начинаем круг заново.
    should_restart = (
        session_status in ("completed", "aborted")
        or not has_interrupts
        or has_legacy_interrupt
    )
    if should_restart:
        feedback = req.response
        if isinstance(feedback, dict):
            feedback = feedback.get("feedback") or feedback.get("message") or ""
        feedback_str = str(feedback or "").strip()
        if not feedback_str:
            raise HTTPException(status_code=400, detail="Текст замечаний для доработки не может быть пустым")

        task_text = meta.get("task") or session.get("task", "")
        curr_vals = curr_state.values if (curr_state and isinstance(getattr(curr_state, "values", None), dict)) else {}
        existing_dialogue = list(curr_vals.get("clarification_dialogue") or [])
        model_preset = normalize_preset(explicit_preset or meta.get("model_preset") or curr_vals.get("model_preset"))
        task_profile = dict(curr_vals.get("task_profile") or meta.get("task_profile") or {})
        failed_hypotheses = list(curr_vals.get("failed_hypotheses") or meta.get("failed_hypotheses") or [])
        facts_ledger = list(curr_vals.get("facts_ledger") or meta.get("facts_ledger") or [])
        confirmed_invariants = list(curr_vals.get("confirmed_invariants") or [])

        if has_legacy_interrupt and "clarifier" in interrupted_nodes:
            existing_dialogue.append({"role": "user", "content": feedback_str})

        if council_checkpointer and (has_legacy_interrupt or not has_interrupts):
            try:
                await council_checkpointer.adelete_thread(thread_id)
            except Exception as e:
                print(f"[Checkpointer] adelete_thread on legacy/missing checkpoint error: {e}")

        new_run = init_new_run(thread_id, run_type="refine", user_feedback=feedback_str)

        save_meta(thread_id, {
            "status": "refining",
            "current_run": new_run,
            "model_preset": model_preset,
            "task_profile": task_profile,
            "failed_hypotheses": failed_hypotheses,
            "facts_ledger": facts_ledger,
            "sources": [],
            "pivot_count": 0,
            "rejection_reason": None,
            "is_aborted": False,
        })

        existing_spec = get_artifact(thread_id, "05_specification.md") or ""

        restart_input = {
            "thread_id": thread_id,
            "task": task_text,
            "model_preset": model_preset,
            "task_profile": task_profile,
            "facts_ledger": facts_ledger,
            "failed_hypotheses": failed_hypotheses,
            "confirmed_invariants": confirmed_invariants,
            "clarification_dialogue": existing_dialogue,
            "is_clarified": True,
            "director_draft": "",
            "critic_report": "",
            "realist_report": "",
            "sources": [],
            "calculations": [],
            "validation_report": "",
            "validation_status": "",
            "blocking_issues": [],
            "constraint_conflict": None,
            "audit_report": None,
            "final_specification": existing_spec,
            "status": "refining",
            "user_feedback": feedback_str,
            "reference_dna": meta.get("reference_dna"),
            "current_run": new_run,
            "token_usage": get_session_token_usage(thread_id),
            "pivot_count": 0,
            "rejection_reason": None,
            "is_aborted": False
        }

        task_handle = asyncio.create_task(run_graph_worker(thread_id, restart_input=restart_input))
        sessions[thread_id]["task_handle"] = task_handle
        return {"status": "resumed_refining", "thread_id": thread_id, "model_preset": model_preset}

    if is_approve_action:
        save_meta(thread_id, {"is_approved": True, "status": "completed"})
        update_run_status(thread_id, get_current_run(thread_id), "completed")

    resume_payload = req.response
    if explicit_preset and isinstance(req.response, dict) and not req.response.get("model_preset"):
        resume_payload = {**req.response, "model_preset": explicit_preset}

    task_handle = asyncio.create_task(run_graph_worker(thread_id, resume_input=resume_payload))
    sessions[thread_id]["task_handle"] = task_handle

    return {"status": "resumed", "thread_id": thread_id}


@app.get("/api/council/sessions")
async def get_sessions_list():
    return {"sessions": list_sessions()}


@app.post("/api/council/continue/{thread_id}")
async def continue_council(thread_id: str):
    """Продолжает прерванный граф с последнего чекпоинта."""
    if not council_graph:
        raise HTTPException(status_code=500, detail="Граф не инициализирован")

    config = {"configurable": {"thread_id": thread_id}}
    try:
        graph_state = await council_graph.aget_state(config)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка чтения чекпоинта: {e}")

    if not graph_state or not graph_state.next:
        raise HTTPException(
            status_code=400,
            detail="Сессия уже завершена или для нее нет сохраненных шагов для продолжения."
        )

    old_session = sessions.get(thread_id)
    if old_session and old_session.get("task_handle"):
        try:
            old_session["task_handle"].cancel()
        except Exception:
            pass

    queue = asyncio.Queue()
    meta = get_meta(thread_id) or {}
    task_text = graph_state.values.get("task") or meta.get("task", "")

    sessions[thread_id] = {
        "queue": queue,
        "task": task_text,
        "model_preset": normalize_preset(meta.get("model_preset")),
        "is_active": True,
        "task_handle": None
    }

    update_run_status(thread_id, get_current_run(thread_id), "running")
    task_handle = asyncio.create_task(run_graph_worker(thread_id, from_checkpoint=True))
    sessions[thread_id]["task_handle"] = task_handle

    raw_next_node = graph_state.next[0] if graph_state.next else "unknown"
    next_node = map_node_to_ui(raw_next_node)
    return {
        "thread_id": thread_id,
        "status": "resumed",
        "next_node": next_node
    }


@app.get("/api/council/session/{thread_id}")
async def get_session_details(thread_id: str):
    """Всё, что нужно интерфейсу, чтобы открыть сессию."""
    session_data = get_full_session(thread_id)
    if not session_data:
        raise HTTPException(status_code=404, detail="Сессия не найдена в хранилище")

    can_continue = False
    next_node = None
    interrupt_payload = None
    if council_graph:
        try:
            config = {"configurable": {"thread_id": thread_id}}
            state = await council_graph.aget_state(config)
            if state and state.next:
                can_continue = True
                next_node = map_node_to_ui(state.next[0])
            if state and state.tasks:
                for task in state.tasks:
                    if task.interrupts:
                        raw_int = task.interrupts[0]
                        interrupt_payload = getattr(raw_int, "value", raw_int)
                        if hasattr(interrupt_payload, "__dict__"):
                            interrupt_payload = interrupt_payload.__dict__
                        break
        except Exception as e:
            print(f"[Checkpointer State] Ошибка проверки состояния для {thread_id}: {e}")

    is_running = False
    active_sess = sessions.get(thread_id)
    if active_sess and active_sess.get("task_handle") and not active_sess["task_handle"].done():
        is_running = True

    session_data["can_continue"] = can_continue
    session_data["next_node"] = next_node
    session_data["is_running"] = is_running
    session_data["interrupt_payload"] = interrupt_payload
    session_data["presets"] = MODEL_PRESETS
    return session_data


@app.get("/api/council/session/{thread_id}/run/{run_number}")
async def get_session_run_details(thread_id: str, run_number: int):
    """Данные одного прошлого прогона."""
    session_data = get_full_session(thread_id, run_number=run_number)
    if not session_data:
        raise HTTPException(status_code=404, detail="Сессия или прогон не найдены")

    run_sources = []
    run_meta_path = STORAGE_DIR / "sessions" / thread_id / "runs" / f"run_{int(run_number):02d}" / "meta_run.json"
    if run_meta_path.exists():
        try:
            with open(run_meta_path, "r", encoding="utf-8") as f:
                run_meta = json.load(f)
            run_sources = list(run_meta.get("sources") or [])
        except Exception:
            pass
    elif isinstance(session_data.get("meta"), dict):
        run_sources = list(session_data["meta"].get("sources") or [])

    session_data["sources"] = run_sources
    if isinstance(session_data.get("meta"), dict):
        meta_copy = dict(session_data["meta"])
        meta_copy["sources"] = run_sources
        session_data["meta"] = meta_copy
    if "calculations" not in session_data:
        session_data["calculations"] = list_calculation_artifacts(thread_id, run_number)

    return session_data


@app.get("/api/council/prompts/intake")
async def get_intake_prompt():
    """Промпт для внешнего чата, который помогает сформулировать задачу."""
    return {"prompt": INTAKE_ARCHITECT_PROMPT}


@app.post("/api/council/session/{thread_id}/dna")
async def extract_spec_dna(thread_id: str):
    """Короткая выжимка спецификации для новых сессий. Кэшируется в dna.md."""
    cached_dna = get_dna(thread_id)
    if cached_dna:
        return {"dna": cached_dna, "cached": True, "thread_id": thread_id}

    session_dir = STORAGE_DIR / "sessions" / thread_id
    spec_path = session_dir / "05_specification.md"
    if not spec_path.exists():
        raise HTTPException(
            status_code=400, 
            detail="Спецификация еще не сформирована для этой сессии"
        )

    try:
        with open(spec_path, "r", encoding="utf-8") as f:
            spec_text = f.read()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка чтения спецификации: {e}")

    if not spec_text.strip():
        raise HTTPException(status_code=400, detail="Файл спецификации пуст")

    res = await call_gemini_async(
        prompt=f"СПЕЦИФИКАЦИЯ ПРОЕКТА:\n{spec_text}",
        system_instruction=SPEC_DNA_EXTRACTOR_PROMPT,
        temperature=0.2,
        thread_id=thread_id,
        call_type="dna_extraction"
    )
    dna_text = res.text.strip()
    save_dna(thread_id, dna_text)
    return {"dna": dna_text, "cached": False, "thread_id": thread_id}



@app.patch("/api/council/session/{thread_id}/title")
async def update_session_title_endpoint(thread_id: str, req: UpdateSessionTitleRequest):
    new_title = req.title.strip()
    if not new_title:
        raise HTTPException(status_code=400, detail="Название сессии не может быть пустым")
    try:
        updated_meta = update_session_title(thread_id, new_title)
        return {
            "status": "updated",
            "thread_id": thread_id,
            "title": updated_meta.get("custom_title") or updated_meta.get("task", "")[:60],
            "custom_title": updated_meta.get("custom_title"),
        }
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Сессия не найдена")
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/council/session/{thread_id}")
async def delete_session_endpoint(thread_id: str):
    success = delete_session(thread_id)
    if not success:
        raise HTTPException(status_code=404, detail="Сессия не найдена в хранилище")
    sessions.pop(thread_id, None)
    return {"status": "deleted", "thread_id": thread_id}


@app.delete("/api/council/sessions")
async def clear_all_sessions_endpoint():
    count = clear_all_sessions()
    sessions.clear()
    return {"status": "cleared", "deleted_count": count}


@app.post("/api/cabinet/chat/{thread_id}")
async def cabinet_chat_endpoint(thread_id: str, req: CabinetMessageRequest):
    user_msg = req.message.strip()
    if not user_msg:
        raise HTTPException(status_code=400, detail="Сообщение не может быть пустым")

    task = asyncio.create_task(ask_cabinet(thread_id, user_msg))
    cabinet_active_tasks[thread_id] = task

    try:
        result = await task
        return result
    except asyncio.CancelledError:
        print(f"[Cabinet] Генерация ответа Советника отменена пользователем ({thread_id})")
        raise HTTPException(status_code=499, detail="Генерация отменена пользователем")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cabinet_active_tasks.pop(thread_id, None)


@app.post("/api/cabinet/stop/{thread_id}")
async def cabinet_stop_endpoint(thread_id: str):
    task = cabinet_active_tasks.get(thread_id)
    if task and not task.done():
        task.cancel()
        return {"status": "stopped", "thread_id": thread_id}
    return {"status": "no_active_task", "thread_id": thread_id}


@app.post("/api/cabinet/rollback/{thread_id}")
async def cabinet_rollback_endpoint(thread_id: str, req: CabinetRollbackRequest):
    """Удаляет сообщение turn_index и все после него."""
    try:
        updated_history = rollback_cabinet_chat(thread_id, req.turn_index)
        return {
            "status": "rolled_back",
            "thread_id": thread_id,
            "history": updated_history,
            "turn_index": req.turn_index
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cabinet/patch/{thread_id}")
async def cabinet_patch_endpoint(thread_id: str):
    """Собирает из диалога в Кабинете список правок для Директора."""
    try:
        patch = await generate_cabinet_patch(thread_id)
        return {"patch": patch, "thread_id": thread_id}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/council/specification/{thread_id}")
async def update_specification_endpoint(thread_id: str, req: UpdateSpecificationRequest):
    """Сохраняет спецификацию, отредактированную вручную."""
    spec_text = req.specification
    if not spec_text or not spec_text.strip():
        raise HTTPException(status_code=400, detail="Спецификация не может быть пустой")

    meta = get_meta(thread_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Сессия не найдена в хранилище")

    save_artifact(thread_id, "05_specification.md", spec_text)

    # Чекпоинта может не быть (старая сессия), файл при этом уже сохранён
    if council_graph:
        try:
            config = {"configurable": {"thread_id": thread_id}}
            await council_graph.aupdate_state(config, {"final_specification": spec_text})
        except Exception as e:
            print(f"[LangGraph State Warning] Не удалось обновить чекпоинт: {e}")

    return {
        "status": "updated",
        "thread_id": thread_id,
        "length": len(spec_text)
    }


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "default_preset": DEFAULT_PRESET,
        "default_model": DEFAULT_MODEL,
        "presets": MODEL_PRESETS,
        "pricing": MODEL_PRICING,
    }


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

@app.get("/")
async def serve_index():
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {"message": "Strategic Council backend is running."}
