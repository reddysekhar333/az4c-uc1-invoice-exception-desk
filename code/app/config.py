"""Configuration, paths, and AP-POL v4.2 business constants."""
from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent


def load_env_file(path: Path) -> None:
    """Load KEY=value lines from .env without overriding existing environment variables."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file(CODE_DIR / ".env")


def get_data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", str(REPO_DIR))).resolve()


def get_mock_system_dir() -> Path:
    return Path(os.environ.get("MOCK_SYSTEM_DIR", str(REPO_DIR / "mock_system"))).resolve()


def get_state_dir() -> Path:
    return Path(os.environ.get("APP_STATE_DIR", str(CODE_DIR / "state"))).resolve()


def get_traces_dir() -> Path:
    return Path(os.environ.get("APP_TRACES_DIR", str(CODE_DIR / "traces"))).resolve()


# AP-POL v4.2 constants
POLICY_VERSION = "AP-POL v4.2"
HIGH_VALUE_THRESHOLD = Decimal("500000.00")
PRICE_TOLERANCE_PCT = Decimal("0.02")  # +/- 2%
GST_TOTAL_TOLERANCE = Decimal("1.00")  # +/- INR 1
DUPLICATE_DATE_WINDOW_DAYS = 7
BANK_CHANGE_WINDOW_DAYS = 30
MAX_REWORK_ROUNDS = 2
MAX_VALIDATION_RETRIES = 2
MAX_HTTP_RETRIES = 3

# Precedence order (AP-POL section 7.1)
REASON_PRECEDENCE: tuple[str, ...] = (
    "DUPLICATE",
    "VENDOR_BLOCKED",
    "BANK_CHANGE_RISK",
    "UNKNOWN_PO",
    "MISSING_GRN",
    "QTY_SHORT",
    "PRICE_VARIANCE",
    "GST_MISMATCH",
)

REASON_TO_DECISION: dict[str, str] = {
    "CLEAN_MATCH": "pay",
    "QTY_SHORT": "hold",
    "PRICE_VARIANCE": "hold",
    "GST_MISMATCH": "hold",
    "MISSING_GRN": "hold",
    "DUPLICATE": "escalate",
    "VENDOR_BLOCKED": "escalate",
    "BANK_CHANGE_RISK": "escalate",
    "UNKNOWN_PO": "escalate",
}

REASON_POLICY_SECTION: dict[str, str] = {
    "CLEAN_MATCH": "AP-POL §3.1",
    "QTY_SHORT": "AP-POL §3.2",
    "PRICE_VARIANCE": "AP-POL §3.3",
    "GST_MISMATCH": "AP-POL §3.5",
    "DUPLICATE": "AP-POL §4.1",
    "BANK_CHANGE_RISK": "AP-POL §5.1",
    "VENDOR_BLOCKED": "AP-POL §5.2",
    "MISSING_GRN": "AP-POL §6.1",
    "UNKNOWN_PO": "AP-POL §6.2",
}

# Approximate pricing table (USD per 1M tokens) for cost estimation
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    # (input_usd, output_usd)
    "openai/gpt-oss-120b": (0.15, 0.60),
    "openai/gpt-oss-20b": (0.075, 0.30),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.0-flash": (0.10, 0.40),
    "deterministic-local": (0.0, 0.0),
}


def get_llm_settings() -> dict[str, str]:
    """Read only the sanctioned env vars plus optional model-selection overrides."""
    return {
        "groq_api_key": os.environ.get("GROQ_API_KEY", "").strip(),
        "groq_base_url": os.environ.get("GROQ_BASE_URL", "https://api.groq.com").rstrip("/"),
        "gemini_api_key": os.environ.get("GEMINI_API_KEY", "").strip(),
        "gemini_base_url": os.environ.get(
            "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com"
        ).rstrip("/"),
        "orchestrator_model": os.environ.get("ORCHESTRATOR_MODEL", "").strip(),
        "specialist_model": os.environ.get("SPECIALIST_MODEL", "").strip(),
        "llm_mode": os.environ.get("LLM_MODE", "auto").strip().lower(),  # auto | off | strict
    }
