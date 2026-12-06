from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    llm_mode: Literal["fixture", "live"] = "fixture"
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "llama3.1:8b"
    llm_api_key: str = ""
    llm_timeout_s: float = 20.0
    llm_record: bool = False
    fixtures_dir: Path = PROJECT_ROOT / "fixtures" / "llm"
    db_path: Path = PROJECT_ROOT / "var" / "triage.sqlite3"
    max_concurrent_llm: int = 8
    llm_queue_wait_s: float = 0.5
    low_confidence_threshold: float = 0.6
    breaker_failure_threshold: int = 5
    breaker_window_s: float = 30.0
    breaker_cooldown_s: float = 30.0

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ.get
        mode = env("TRIAGE_LLM_MODE", "fixture")
        if mode not in ("fixture", "live"):
            raise ValueError("TRIAGE_LLM_MODE must be 'fixture' or 'live'")
        return cls(
            llm_mode=mode,  # type: ignore[arg-type]
            llm_base_url=env("TRIAGE_LLM_BASE_URL", cls.llm_base_url),
            llm_model=env("TRIAGE_LLM_MODEL", cls.llm_model),
            llm_api_key=env("TRIAGE_LLM_API_KEY", ""),
            llm_timeout_s=float(env("TRIAGE_LLM_TIMEOUT_S", cls.llm_timeout_s)),
            llm_record=env("TRIAGE_LLM_RECORD", "0") == "1",
            fixtures_dir=Path(env("TRIAGE_FIXTURES_DIR", str(cls.fixtures_dir))),
            db_path=Path(env("TRIAGE_DB_PATH", str(cls.db_path))),
            max_concurrent_llm=int(env("TRIAGE_MAX_CONCURRENT_LLM", cls.max_concurrent_llm)),
            llm_queue_wait_s=float(env("TRIAGE_LLM_QUEUE_WAIT_S", cls.llm_queue_wait_s)),
            breaker_failure_threshold=int(env("TRIAGE_BREAKER_FAILURES", cls.breaker_failure_threshold)),
            breaker_window_s=float(env("TRIAGE_BREAKER_WINDOW_S", cls.breaker_window_s)),
            breaker_cooldown_s=float(env("TRIAGE_BREAKER_COOLDOWN_S", cls.breaker_cooldown_s)),
        )
