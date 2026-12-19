import tempfile
import shutil
from pathlib import Path
import pytest
import backend.core.storage as storage_mod
import backend.app as app_mod

# Dedicated isolated directory for pytest runs
_TEMP_DIR = Path(tempfile.mkdtemp(prefix="test_council_storage_"))
_TEST_STORAGE = _TEMP_DIR / "storage"
_TEST_SESSIONS = _TEST_STORAGE / "sessions"
_TEST_DB = _TEST_STORAGE / "checkpoints.sqlite"
_TEST_SESSIONS.mkdir(parents=True, exist_ok=True)

# Override storage paths
storage_mod.STORAGE_DIR = _TEST_STORAGE
storage_mod.SESSIONS_DIR = _TEST_SESSIONS
storage_mod.CHECKPOINTS_DB_PATH = _TEST_DB

# Override app paths
app_mod.STORAGE_DIR = _TEST_STORAGE
app_mod.CHECKPOINTS_DB_PATH = _TEST_DB


@pytest.fixture(scope="session", autouse=True)
def isolate_test_storage():
    """Ensures all pytest runs operate in an isolated sandbox, keeping storage/sessions clean."""
    yield
    if _TEMP_DIR.exists():
        shutil.rmtree(_TEMP_DIR, ignore_errors=True)
