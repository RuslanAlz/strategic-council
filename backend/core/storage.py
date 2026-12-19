"""
Хранение сессий на диске.

storage/
├── checkpoints.sqlite                  # SQLite база чекпоинтов LangGraph
└── sessions/
    └── {thread_id}/
        ├── meta.json                   # Метаданные (дата, задача, статус, токены, $)
        ├── 01_director_draft.md        # Артефакт Директора
        ├── 02_critic.md                # Артефакт Критика (Зам Директора)
        ├── 03_realist.md               # Артефакт Реалиста
        ├── 04_validator.md             # Артефакт Зама Реалиста
        ├── 05_specification.md         # Финальная Мастер-Спецификация
        ├── cabinet_chat.json           # История диалога в Кабинете
        └── runs/
            └── run_XX/
                ├── meta_run.json
                └── calculations/
"""

import json
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent.parent
STORAGE_DIR = BASE_DIR / "storage"
SESSIONS_DIR = STORAGE_DIR / "sessions"
CHECKPOINTS_DB_PATH = STORAGE_DIR / "checkpoints.sqlite"

STORAGE_DIR.mkdir(parents=True, exist_ok=True)
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

_STORAGE_LOCK = threading.RLock()


def _atomic_write_text(path: Path, content: str) -> None:
    """Пишет через временный файл, чтобы при сбое не остался обрезанный."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        raise


def _atomic_write_json(path: Path, data: Any) -> None:
    serialized = json.dumps(data, ensure_ascii=False, indent=2)
    _atomic_write_text(path, serialized)


def get_session_dir(thread_id: str) -> Path:
    session_dir = SESSIONS_DIR / thread_id
    session_dir.mkdir(parents=True, exist_ok=True)
    return session_dir


def record_ledger_entry(
    thread_id: str,
    call_type: str,
    model: str,
    prompt_tokens: int,
    candidates_tokens: int,
    total_tokens: int,
    cost_usd: float,
    thoughts_tokens: int = 0
) -> Dict[str, Any]:
    """Дописывает вызов LLM в ledger.jsonl. Из этого журнала считается стоимость сессии."""
    session_dir = get_session_dir(thread_id)
    ledger_path = session_dir / "ledger.jsonl"
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "thread_id": thread_id,
        "call_type": call_type,
        "model": model,
        "prompt_tokens": int(prompt_tokens),
        "candidates_tokens": int(candidates_tokens),
        "thoughts_tokens": int(thoughts_tokens),
        "total_tokens": int(total_tokens),
        "cost_usd": round(float(cost_usd), 6),
    }
    with _STORAGE_LOCK:
        try:
            with open(ledger_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                f.flush()
        except Exception as e:
            print(f"[Ledger Error] Не удалось записать в ledger.jsonl ({thread_id}): {e}")
    return entry


def get_session_token_usage(thread_id: str) -> Dict[str, Any]:
    """Расход сессии: сумма по ledger.jsonl, а если журнала нет, данные из meta.json."""
    session_dir = get_session_dir(thread_id)
    meta_path = session_dir / "meta.json"

    ledger_path = session_dir / "ledger.jsonl"
    if ledger_path.exists():
        prompt_tokens = 0
        candidates_tokens = 0
        thoughts_tokens = 0
        total_tokens = 0
        total_cost_usd = 0.0
        has_records = False
        try:
            with open(ledger_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    prompt_tokens += int(rec.get("prompt_tokens", 0))
                    candidates_tokens += int(rec.get("candidates_tokens", 0))
                    thoughts_tokens += int(rec.get("thoughts_tokens", 0))
                    total_tokens += int(rec.get("total_tokens", 0))
                    total_cost_usd += float(rec.get("cost_usd", 0.0))
                    has_records = True
            if has_records:
                return {
                    "prompt_tokens": prompt_tokens,
                    "candidates_tokens": candidates_tokens,
                    "thoughts_tokens": thoughts_tokens,
                    "total_tokens": total_tokens,
                    "total_cost_usd": round(total_cost_usd, 6),
                }
        except Exception as e:
            print(f"[Ledger Error] Ошибка чтения ledger.jsonl ({thread_id}): {e}")

    if meta_path.exists():
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
                if "token_usage" in existing and isinstance(existing["token_usage"], dict):
                    return dict(existing["token_usage"])
        except Exception:
            pass

    return {
        "prompt_tokens": 0,
        "candidates_tokens": 0,
        "thoughts_tokens": 0,
        "total_tokens": 0,
        "total_cost_usd": 0.0,
    }


def reset_session_ledger(thread_id: str) -> None:
    with _STORAGE_LOCK:
        session_dir = get_session_dir(thread_id)
        ledger_path = session_dir / "ledger.jsonl"
        if ledger_path.exists():
            try:
                ledger_path.unlink()
            except Exception as e:
                print(f"[Ledger Warning] Не удалось удалить ledger.jsonl ({thread_id}): {e}")


def _apply_meta_defaults(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Поля, которых нет в meta.json старых сессий."""
    meta.setdefault("model_preset", "standard")
    meta.setdefault("task_profile", {})
    meta.setdefault("failed_hypotheses", [])
    meta.setdefault("facts_ledger", [])
    meta.setdefault("sources", [])
    return meta


def save_meta(thread_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    """Обновляет meta.json. token_usage из updates игнорируется и всегда считается по журналу."""
    with _STORAGE_LOCK:
        session_dir = get_session_dir(thread_id)
        meta_path = session_dir / "meta.json"

        meta: Dict[str, Any] = {
            "thread_id": thread_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "task": "",
            "status": "clarifying",
            "token_usage": {
                "prompt_tokens": 0,
                "candidates_tokens": 0,
                "total_tokens": 0,
                "total_cost_usd": 0.0,
            },
            "sources": [],
            "model_preset": "standard",
            "task_profile": {},
            "failed_hypotheses": [],
            "facts_ledger": [],
        }

        if meta_path.exists():
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                    meta.update(existing)
            except Exception as e:
                print(f"[Storage Warning] Не удалось прочесть существующий meta.json ({thread_id}): {e}")

        _apply_meta_defaults(meta)
        meta["updated_at"] = datetime.now(timezone.utc).isoformat()

        for k, v in updates.items():
            if k not in ("token_usage", "add_token_usage", "token_usage_delta"):
                meta[k] = v

        meta["token_usage"] = get_session_token_usage(thread_id)

        try:
            _atomic_write_json(meta_path, meta)
        except Exception as e:
            print(f"[Storage Error] Ошибка сохранения meta.json ({thread_id}): {e}")

        if "sources" in updates:
            run_num = meta.get("current_run")
            if isinstance(run_num, int) and run_num >= 1:
                run_meta_path = session_dir / "runs" / f"run_{run_num:02d}" / "meta_run.json"
                if run_meta_path.exists():
                    try:
                        with open(run_meta_path, "r", encoding="utf-8") as f:
                            run_meta = json.load(f)
                        run_meta["sources"] = list(updates["sources"] or [])
                        run_meta["updated_at"] = meta["updated_at"]
                        _atomic_write_json(run_meta_path, run_meta)
                    except Exception as e:
                        print(f"[Storage Warning] Не удалось обновить sources в meta_run.json ({thread_id}): {e}")

        return meta


def get_meta(thread_id: str) -> Optional[Dict[str, Any]]:
    meta_path = get_session_dir(thread_id) / "meta.json"
    if not meta_path.exists():
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        _apply_meta_defaults(meta)
        meta["token_usage"] = get_session_token_usage(thread_id)
        return meta
    except Exception:
        return None


def get_current_run(thread_id: str) -> int:
    meta = get_meta(thread_id)
    if meta and "current_run" in meta and isinstance(meta["current_run"], int):
        return meta["current_run"]
    return 1


def get_run_dir(thread_id: str, run_number: Optional[int] = None) -> Path:
    session_dir = get_session_dir(thread_id)
    if run_number is None:
        run_number = get_current_run(thread_id)
    run_dir = session_dir / "runs" / f"run_{int(run_number):02d}"
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def init_new_run(
    thread_id: str,
    run_type: str = "initial",
    reason: Optional[str] = None,
    user_feedback: Optional[str] = None
) -> int:
    """Создаёт runs/run_XX. Номер растёт только на пивоте и доработке."""
    with _STORAGE_LOCK:
        session_dir = get_session_dir(thread_id)
        meta = get_meta(thread_id) or {}

        current = meta.get("current_run")
        if current is None:
            new_run = 1
        else:
            new_run = int(current) + 1 if run_type in ("pivot", "refine") else int(current)

        run_dir = session_dir / "runs" / f"run_{new_run:02d}"
        run_dir.mkdir(parents=True, exist_ok=True)

        now_iso = datetime.now(timezone.utc).isoformat()
        meta_run = {
            "run_id": f"run_{new_run:02d}",
            "run_number": new_run,
            "run_type": run_type,
            "status": "running",
            "reason": reason,
            "user_feedback": user_feedback,
            "sources": [],
            "created_at": now_iso,
        }
        try:
            _atomic_write_json(run_dir / "meta_run.json", meta_run)
        except Exception as e:
            print(f"[Storage Error] Не удалось создать meta_run.json ({thread_id}): {e}")

        runs_history = list(meta.get("runs_history") or [])
        existing_entry = next((r for r in runs_history if r.get("run_number") == new_run), None)
        if not existing_entry:
            runs_history.append({
                "run_number": new_run,
                "run_id": f"run_{new_run:02d}",
                "run_type": run_type,
                "status": "running",
                "reason": reason,
                "user_feedback": user_feedback,
                "created_at": now_iso,
            })
        else:
            existing_entry.update({
                "run_type": run_type,
                "status": "running",
                "reason": reason,
                "user_feedback": user_feedback,
            })

        save_meta(thread_id, {
            "current_run": new_run,
            "runs_history": runs_history,
            "sources": [],
        })
        return new_run


def update_run_status(thread_id: str, run_number: int, status: str, extra: Optional[Dict[str, Any]] = None) -> None:
    with _STORAGE_LOCK:
        session_dir = get_session_dir(thread_id)
        run_dir = session_dir / "runs" / f"run_{run_number:02d}"
        meta_run_path = run_dir / "meta_run.json"

        meta_run: Dict[str, Any] = {}
        if meta_run_path.exists():
            try:
                with open(meta_run_path, "r", encoding="utf-8") as f:
                    meta_run = json.load(f)
            except Exception:
                pass

        meta_run["status"] = status
        meta_run["updated_at"] = datetime.now(timezone.utc).isoformat()
        if extra:
            meta_run.update(extra)

        try:
            _atomic_write_json(meta_run_path, meta_run)
        except Exception as e:
            print(f"[Storage Warning] Ошибка обновления meta_run.json ({thread_id}): {e}")

        meta = get_meta(thread_id) or {}
        runs_history = list(meta.get("runs_history") or [])
        for entry in runs_history:
            if entry.get("run_number") == run_number:
                entry["status"] = status
                if extra:
                    entry.update(extra)
                break
        save_meta(thread_id, {"runs_history": runs_history})


def save_artifact(thread_id: str, filename: str, content: str, run_number: Optional[int] = None) -> None:
    """Пишет отчёт в папку прогона и копию в корень сессии, где лежит последняя версия."""
    if not content:
        return
    with _STORAGE_LOCK:
        session_dir = get_session_dir(thread_id)
        if run_number is None:
            run_number = get_current_run(thread_id)

        run_dir = get_run_dir(thread_id, run_number)
        file_path_run = run_dir / filename
        try:
            _atomic_write_text(file_path_run, content)
        except Exception as e:
            print(f"[Storage Error] Ошибка записи артефакта в {run_dir} ({thread_id}): {e}")

        head_path = session_dir / filename
        try:
            _atomic_write_text(head_path, content)
        except Exception as e:
            print(f"[Storage Error] Ошибка зеркалирования артефакта в HEAD {filename} ({thread_id}): {e}")


def save_calculation_artifact(
    thread_id: str,
    run_number: Optional[int],
    index: int,
    code: str,
    outcome: str,
    output: str,
    label: str = "check",
) -> Dict[str, Any]:
    with _STORAGE_LOCK:
        resolved_run = int(run_number) if run_number is not None else get_current_run(thread_id)
        calc_dir = get_run_dir(thread_id, resolved_run) / "calculations"
        calc_dir.mkdir(parents=True, exist_ok=True)

        safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", (label or "check").strip()).strip("_")[:40] or "check"
        stem = f"calc_{int(index):02d}_{safe_label}"
        code_path = calc_dir / f"{stem}.py"
        output_path = calc_dir / f"{stem}_output.txt"

        _atomic_write_text(code_path, code or "")
        output_body = f"OUTCOME: {outcome}\n\n{output or ''}" if outcome else (output or "")
        _atomic_write_text(output_path, output_body)

        return {
            "index": int(index),
            "label": safe_label,
            "run_number": resolved_run,
            "outcome": outcome or "",
            "code_file": code_path.name,
            "output_file": output_path.name,
            "code_path": str(code_path),
            "output_path": str(output_path),
            "code": code or "",
            "output": output or "",
        }


def list_calculation_artifacts(thread_id: str, run_number: Optional[int] = None) -> List[Dict[str, Any]]:
    resolved_run = int(run_number) if run_number is not None else get_current_run(thread_id)
    calc_dir = get_run_dir(thread_id, resolved_run) / "calculations"
    if not calc_dir.exists():
        return []

    results: List[Dict[str, Any]] = []
    for py_file in sorted(calc_dir.glob("calc_*.py")):
        stem = py_file.stem
        out_file = calc_dir / f"{stem}_output.txt"
        try:
            code_text = py_file.read_text(encoding="utf-8")
        except Exception:
            code_text = ""
        outcome = ""
        output_text = ""
        if out_file.exists():
            try:
                raw_out = out_file.read_text(encoding="utf-8")
                if raw_out.startswith("OUTCOME: "):
                    first_nl = raw_out.find("\n\n")
                    if first_nl != -1:
                        outcome = raw_out[len("OUTCOME: "):first_nl].strip()
                        output_text = raw_out[first_nl + 2:]
                    else:
                        outcome = raw_out[len("OUTCOME: "):].strip()
                else:
                    output_text = raw_out
            except Exception:
                pass

        match = re.match(r"^calc_(\d+)_(.+)$", stem)
        idx = int(match.group(1)) if match else len(results) + 1
        label = match.group(2) if match else stem
        results.append({
            "index": idx,
            "label": label,
            "run_number": resolved_run,
            "outcome": outcome,
            "code_file": py_file.name,
            "output_file": out_file.name if out_file.exists() else "",
            "code_path": str(py_file),
            "output_path": str(out_file) if out_file.exists() else "",
            "code": code_text,
            "output": output_text,
        })
    return results


def get_artifact(thread_id: str, filename: str, run_number: Optional[int] = None) -> Optional[str]:
    """Отчёт из указанного прогона, а если его там нет, последняя версия из корня сессии."""
    session_dir = get_session_dir(thread_id)
    if run_number is not None:
        p = session_dir / "runs" / f"run_{int(run_number):02d}" / filename
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()
            except Exception:
                pass
    head_p = session_dir / filename
    if head_p.exists():
        try:
            with open(head_p, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            pass
    return None


def save_dna(thread_id: str, dna_text: str) -> None:
    if not dna_text:
        return
    with _STORAGE_LOCK:
        session_dir = get_session_dir(thread_id)
        dna_path = session_dir / "dna.md"
        try:
            _atomic_write_text(dna_path, dna_text)
        except Exception as e:
            print(f"[Storage Error] Ошибка сохранения dna.md ({thread_id}): {e}")


def get_dna(thread_id: str) -> Optional[str]:
    session_dir = get_session_dir(thread_id)
    dna_path = session_dir / "dna.md"
    if dna_path.exists():
        try:
            with open(dna_path, "r", encoding="utf-8") as f:
                text = f.read().strip()
                if text:
                    return text
        except Exception:
            pass
    return None


def update_session_title(thread_id: str, new_title: str) -> Dict[str, Any]:
    clean_title = new_title.strip()
    if not clean_title:
        raise ValueError("Название сессии не может быть пустым")
    if len(clean_title) > 100:
        clean_title = clean_title[:100]

    with _STORAGE_LOCK:
        session_dir = get_session_dir(thread_id)
        meta_path = session_dir / "meta.json"
        if not meta_path.exists():
            raise FileNotFoundError(f"Сессия {thread_id} не найдена")

        meta = get_meta(thread_id) or {}
        meta["custom_title"] = clean_title
        meta["updated_at"] = datetime.now(timezone.utc).isoformat()

        try:
            _atomic_write_json(meta_path, meta)
        except Exception as e:
            print(f"[Storage Error] Ошибка обновления названия в meta.json ({thread_id}): {e}")
            raise

        return meta


def list_sessions() -> List[Dict[str, Any]]:
    results = []
    if not SESSIONS_DIR.exists():
        return results

    for item in SESSIONS_DIR.iterdir():
        if item.is_dir():
            meta = get_meta(item.name)
            if meta:
                results.append({
                    "thread_id": meta.get("thread_id", item.name),
                    "task": meta.get("task", "Без описания"),
                    "custom_title": meta.get("custom_title"),
                    "title": meta.get("custom_title") or meta.get("task", "Без описания")[:60],
                    "status": meta.get("status", "unknown"),
                    "created_at": meta.get("created_at", ""),
                    "updated_at": meta.get("updated_at", ""),
                    "current_run": meta.get("current_run", 1),
                    "model_preset": meta.get("model_preset", "standard"),
                    "total_cost_usd": meta.get("token_usage", {}).get("total_cost_usd", 0.0),
                    "total_tokens": meta.get("token_usage", {}).get("total_tokens", 0),
                    "has_dna": (item / "dna.md").exists(),
                })

    results.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return results


def get_full_session(thread_id: str, run_number: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Сессия целиком. Старым сессиям без runs/ создаёт run_01."""
    session_dir = get_session_dir(thread_id)
    meta = get_meta(thread_id)
    if not meta:
        return None

    runs_dir = session_dir / "runs"
    if not runs_dir.exists():
        run1_dir = runs_dir / "run_01"
        run1_dir.mkdir(parents=True, exist_ok=True)
        for fname in ["01_director_draft.md", "02_critic.md", "03_realist.md", "04_validator.md", "05_specification.md"]:
            src = session_dir / fname
            if src.exists():
                try:
                    with open(src, "r", encoding="utf-8") as sf, open(run1_dir / fname, "w", encoding="utf-8") as df:
                        df.write(sf.read())
                except Exception:
                    pass
        meta["current_run"] = 1
        meta["runs_history"] = [{
            "run_number": 1,
            "run_id": "run_01",
            "run_type": "initial",
            "status": meta.get("status", "completed"),
            "created_at": meta.get("created_at", ""),
        }]
        save_meta(thread_id, {
            "current_run": 1,
            "runs_history": meta["runs_history"]
        })

    target_dir = session_dir
    if run_number is not None:
        target_dir = session_dir / "runs" / f"run_{int(run_number):02d}"

    def read_text_safe(fname: str) -> str:
        p = target_dir / fname
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()
            except Exception:
                return ""
        fallback = session_dir / fname
        if fallback.exists() and run_number is None:
            try:
                with open(fallback, "r", encoding="utf-8") as f:
                    return f.read()
            except Exception:
                return ""
        return ""

    cabinet_chat = get_cabinet_chat(thread_id)
    cached_dna = get_dna(thread_id)
    viewing_run = run_number if run_number is not None else meta.get("current_run", 1)

    return {
        "meta": meta,
        "director_draft": read_text_safe("01_director_draft.md"),
        "critic_report": read_text_safe("02_critic.md"),
        "realist_report": read_text_safe("03_realist.md"),
        "validation_report": read_text_safe("04_validator.md"),
        "final_specification": read_text_safe("05_specification.md"),
        "cabinet_chat": cabinet_chat,
        "calculations": list_calculation_artifacts(thread_id, viewing_run),
        "runs_history": meta.get("runs_history") or [],
        "current_run": meta.get("current_run", 1),
        "viewing_run": viewing_run,
        "dna": cached_dna,
    }


def save_cabinet_chat(thread_id: str, chat_history: List[Dict[str, Any]], run_number: Optional[int] = None) -> None:
    """Новым сообщениям проставляет номер прогона."""
    with _STORAGE_LOCK:
        session_dir = get_session_dir(thread_id)
        chat_file = session_dir / "cabinet_chat.json"
        active_run = int(run_number) if run_number is not None else get_current_run(thread_id)

        tagged_history: List[Dict[str, Any]] = []
        for msg in chat_history:
            item = dict(msg)
            if "run_number" not in item or item["run_number"] is None:
                item["run_number"] = active_run
            tagged_history.append(item)

        try:
            _atomic_write_json(chat_file, tagged_history)
        except Exception as e:
            print(f"[Storage Error] Ошибка сохранения cabinet_chat.json ({thread_id}): {e}")


def get_cabinet_chat(thread_id: str) -> List[Dict[str, Any]]:
    session_dir = get_session_dir(thread_id)
    chat_file = session_dir / "cabinet_chat.json"
    if chat_file.exists():
        try:
            with open(chat_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def get_cabinet_chat_since_run(thread_id: str, run_number: int) -> List[Dict[str, Any]]:
    history = get_cabinet_chat(thread_id)
    min_run = int(run_number)
    return [msg for msg in history if int(msg.get("run_number", 1)) >= min_run]


def rollback_cabinet_chat(thread_id: str, turn_index: int) -> List[Dict[str, Any]]:
    """Удаляет реплику turn_index и все после неё."""
    with _STORAGE_LOCK:
        history = get_cabinet_chat(thread_id)
        if 0 <= turn_index < len(history):
            history = history[:turn_index]
            save_cabinet_chat(thread_id, history)
        return history


def delete_session(thread_id: str) -> bool:
    session_dir = SESSIONS_DIR / thread_id
    if session_dir.exists():
        try:
            shutil.rmtree(session_dir, ignore_errors=True)
            print(f"[Storage] Сессия {thread_id} успешно удалена")
            return True
        except Exception as e:
            print(f"[Storage Error] Ошибка удаления сессии {thread_id}: {e}")
            return False
    return False


def clear_all_sessions() -> int:
    count = 0
    if SESSIONS_DIR.exists():
        for item in SESSIONS_DIR.iterdir():
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
                count += 1
    print(f"[Storage] Очищено {count} сессий")
    return count
