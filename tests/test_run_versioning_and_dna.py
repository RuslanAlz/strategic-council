"""
Тесты для версионирования прогонов (Run Versioning), Dual-Write зеркалирования
и кэширования/инъекции Архитектурной ДНК (Reference DNA).
"""

import pytest
import shutil
from pathlib import Path
from backend.core.storage import (
    STORAGE_DIR,
    init_new_run,
    get_current_run,
    update_run_status,
    save_artifact,
    get_full_session,
    save_dna,
    get_dna,
    get_meta,
)
from backend.core.prompts import (
    INTAKE_ARCHITECT_PROMPT,
    SPEC_DNA_EXTRACTOR_PROMPT,
    format_reference_dna_directive,
)


@pytest.fixture
def clean_test_thread():
    thread_id = "test_run_vers_001"
    session_dir = STORAGE_DIR / "sessions" / thread_id
    if session_dir.exists():
        shutil.rmtree(session_dir)
    yield thread_id
    if session_dir.exists():
        shutil.rmtree(session_dir)


def test_run_versioning_lifecycle(clean_test_thread):
    thread_id = clean_test_thread

    # 1. Начальный прогон
    run1 = init_new_run(thread_id, run_type="initial")
    assert run1 == 1
    assert get_current_run(thread_id) == 1

    # Dual-write артефактов в run 1
    save_artifact(thread_id, "01_director_draft.md", "# Draft Run 1")
    save_artifact(thread_id, "05_specification.md", "# Spec Run 1")
    update_run_status(thread_id, 1, status="completed")

    # Проверяем, что файлы лежат и в run_01, и в корне
    sess_dir = STORAGE_DIR / "sessions" / thread_id
    assert (sess_dir / "runs" / "run_01" / "01_director_draft.md").read_text(encoding="utf-8") == "# Draft Run 1"
    assert (sess_dir / "01_director_draft.md").read_text(encoding="utf-8") == "# Draft Run 1"

    # 2. Пивот (запуск run 2)
    run2 = init_new_run(thread_id, run_type="pivot", reason="Fatal reject in critic")
    assert run2 == 2
    assert get_current_run(thread_id) == 2

    # Dual-write артефактов в run 2
    save_artifact(thread_id, "01_director_draft.md", "# Draft Run 2 (Pivot)")
    save_artifact(thread_id, "05_specification.md", "# Spec Run 2")
    update_run_status(thread_id, 2, status="completed")

    # Проверяем изоляцию версий:
    # run 1 сохранил старые данные:
    assert (sess_dir / "runs" / "run_01" / "01_director_draft.md").read_text(encoding="utf-8") == "# Draft Run 1"
    # run 2 содержит новые данные:
    assert (sess_dir / "runs" / "run_02" / "01_director_draft.md").read_text(encoding="utf-8") == "# Draft Run 2 (Pivot)"
    # корень (HEAD) содержит свежие данные:
    assert (sess_dir / "01_director_draft.md").read_text(encoding="utf-8") == "# Draft Run 2 (Pivot)"

    # 3. get_full_session с фильтрацией по run
    full_head = get_full_session(thread_id)
    assert full_head["current_run"] == 2
    assert full_head["director_draft"] == "# Draft Run 2 (Pivot)"
    assert len(full_head["runs_history"]) == 2

    full_run1 = get_full_session(thread_id, run_number=1)
    assert full_run1["viewing_run"] == 1
    assert full_run1["director_draft"] == "# Draft Run 1"

    full_run2 = get_full_session(thread_id, run_number=2)
    assert full_run2["viewing_run"] == 2
    assert full_run2["director_draft"] == "# Draft Run 2 (Pivot)"


def test_dna_caching_and_formatting(clean_test_thread):
    thread_id = clean_test_thread

    # Проверка кэширования ДНК
    assert get_dna(thread_id) is None
    dna_sample = "### 🧬 АРХИТЕКТУРНАЯ ДНК ПРОЕКТА\n- Стек: Python, FastAPI\n- Бюджет: $0"
    save_dna(thread_id, dna_sample)

    assert get_dna(thread_id) == dna_sample

    # Проверка директивы для Директора
    directive = format_reference_dna_directive(dna_sample)
    assert "REFERENCE DNA" in directive
    assert "ДИРЕКТИВА ДИРЕКТОРУ" in directive
    assert dna_sample in directive

    # Пустая ДНК возвращает пустую строку
    assert format_reference_dna_directive("") == ""
    assert format_reference_dna_directive(None) == ""


def test_intake_prompt_available():
    assert len(INTAKE_ARCHITECT_PROMPT) > 500
    assert "Ты — Главный Архитектор-Интервьюер" in INTAKE_ARCHITECT_PROMPT
