import os
from pathlib import Path
from typing import Dict, Any, Optional
from dotenv import load_dotenv

env_path = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=env_path)

# Модель и пресет по умолчанию
DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
_raw_preset = os.getenv("DEFAULT_PRESET", "standard").strip().lower()
DEFAULT_PRESET = _raw_preset if _raw_preset in ("economy", "standard", "deep") else "standard"

# Тарифы за 1 000 000 токенов (input, cached_input, output) в USD
MODEL_PRICING: Dict[str, Dict[str, float]] = {
    "gemini-4-hydrogen": {"input": 1.50, "cached_input": 0.075, "output": 7.50},
    "gemini-4-argon": {"input": 2.00, "cached_input": 0.20, "output": 10.00},
    "gemini-3.8-flash": {"input": 0.75, "cached_input": 0.075, "output": 3.75},
    "gemini-3.1-pro": {"input": 2.00, "cached_input": 0.20, "output": 12.00},
}

# Пресеты моделей и глубины мышления по ролям
MODEL_PRESETS: Dict[str, Dict[str, Dict[str, str]]] = {
    "economy": {
        "clarifier": {"model": "gemini-3.8-flash", "thinking_level": "low"},
        "director": {"model": "gemini-3.8-flash", "thinking_level": "medium"},
        "critic": {"model": "gemini-3.8-flash", "thinking_level": "medium"},
        "realist": {"model": "gemini-3.8-flash", "thinking_level": "low"},
        "validator": {"model": "gemini-3.8-flash", "thinking_level": "medium"},
        "synthesizer": {"model": "gemini-3.8-flash", "thinking_level": "medium"},
        "audit_gate": {"model": "gemini-3.8-flash", "thinking_level": "low"},
        "cabinet": {"model": "gemini-3.8-flash", "thinking_level": "low"},
        "cabinet_patch": {"model": "gemini-3.8-flash", "thinking_level": "medium"},
    },
    "standard": {
        "clarifier": {"model": "gemini-4-hydrogen", "thinking_level": "low"},
        "director": {"model": "gemini-4-hydrogen", "thinking_level": "high"},
        "critic": {"model": "gemini-4-hydrogen", "thinking_level": "high"},
        "realist": {"model": "gemini-4-hydrogen", "thinking_level": "medium"},
        "validator": {"model": "gemini-4-hydrogen", "thinking_level": "high"},
        "synthesizer": {"model": "gemini-4-hydrogen", "thinking_level": "high"},
        "audit_gate": {"model": "gemini-4-hydrogen", "thinking_level": "low"},
        "cabinet": {"model": "gemini-4-hydrogen", "thinking_level": "medium"},
        "cabinet_patch": {"model": "gemini-4-hydrogen", "thinking_level": "medium"},
    },
    "deep": {
        "clarifier": {"model": "gemini-4-hydrogen", "thinking_level": "medium"},
        "director": {"model": "gemini-4-argon", "thinking_level": "high"},
        "critic": {"model": "gemini-4-argon", "thinking_level": "xhigh"},
        "realist": {"model": "gemini-4-hydrogen", "thinking_level": "high"},
        "validator": {"model": "gemini-4-argon", "thinking_level": "xhigh"},
        "synthesizer": {"model": "gemini-4-argon", "thinking_level": "high"},
        "audit_gate": {"model": "gemini-4-hydrogen", "thinking_level": "medium"},
        "cabinet": {"model": "gemini-4-hydrogen", "thinking_level": "medium"},
        "cabinet_patch": {"model": "gemini-4-hydrogen", "thinking_level": "high"},
    },
}


def normalize_preset(preset: Optional[str]) -> str:
    """Нормализует model_preset в допустимое значение (economy | standard | deep)."""
    p = (preset or DEFAULT_PRESET or "standard").strip().lower()
    return p if p in MODEL_PRESETS else DEFAULT_PRESET


def resolve_role_llm_config(role: str, preset: Optional[str] = None) -> Dict[str, Any]:
    """
    Возвращает {model, thinking_level} для указанной роли и пресета.
    Поддерживает переопределение через переменные окружения GEMINI_MODEL_<ROLE>
    и GEMINI_THINKING_<ROLE>.
    """
    preset_name = normalize_preset(preset)

    role_key = (role or "").strip().lower()
    base_cfg = MODEL_PRESETS[preset_name].get(
        role_key,
        {"model": DEFAULT_MODEL, "thinking_level": "medium"},
    )
    resolved = dict(base_cfg)

    env_model = os.getenv(f"GEMINI_MODEL_{role_key.upper()}", "").strip()
    if env_model:
        resolved["model"] = env_model

    env_thinking = os.getenv(f"GEMINI_THINKING_{role_key.upper()}", "").strip().lower()
    if env_thinking:
        resolved["thinking_level"] = env_thinking

    return resolved


# Параметры для Google Cloud Vertex AI (с авторизацией через ADC)
GOOGLE_CLOUD_PROJECT = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
GOOGLE_CLOUD_LOCATION = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1").strip()

# Прямой API-ключ Gemini (альтернативный способ)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

# Режим работы: если задан проект, по умолчанию включаем vertexai=True
USE_VERTEX_AI = bool(GOOGLE_CLOUD_PROJECT)

print(f"[Config] Модель: {DEFAULT_MODEL} | Пресет: {DEFAULT_PRESET}")
if USE_VERTEX_AI:
    print(f"[Config] Режим: Google Cloud Vertex AI (ADC), Проект: {GOOGLE_CLOUD_PROJECT}, Локация: {GOOGLE_CLOUD_LOCATION}")
elif GEMINI_API_KEY:
    print("[Config] Режим: Gemini Developer API (по API-ключу)")
else:
    print("[Config] Внимание: Ни GOOGLE_CLOUD_PROJECT, ни GEMINI_API_KEY не заданы в .env. Попытка использования ADC по умолчанию.")
