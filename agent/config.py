"""全局配置：全部从环境变量 / .env 读取，凭证只留在进程内，不进模型上下文。"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TZ_CN = timezone(timedelta(hours=8))


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        os.environ.setdefault(k, v)


_load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Config:
    # --- 平台凭证 ---
    base_url: str = field(default_factory=lambda: _env("BENCHMARK_BASE_URL").rstrip("/"))
    token: str = field(default_factory=lambda: _env("BENCHMARK_TOKEN"))

    # --- 模型 API（组委会 LiteLLM，OpenAI 兼容）---
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL").rstrip("/"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL"))
    # 备用模型，逗号分隔，主模型连续失败时轮换
    llm_fallback_models: list[str] = field(
        default_factory=lambda: [m.strip() for m in _env("LLM_FALLBACK_MODELS").split(",") if m.strip()]
    )
    llm_timeout: float = field(default_factory=lambda: _env_float("LLM_TIMEOUT", 180.0))
    llm_concurrency: int = field(default_factory=lambda: _env_int("LLM_CONCURRENCY", 2))
    llm_max_tokens: int = field(default_factory=lambda: _env_int("LLM_MAX_TOKENS", 4096))

    # --- 调度策略 ---
    max_slots: int = field(default_factory=lambda: _env_int("MAX_SLOTS", 3))
    challenge_time_budget: int = field(default_factory=lambda: _env_int("CHALLENGE_TIME_BUDGET", 1500))
    challenge_turn_budget: int = field(default_factory=lambda: _env_int("CHALLENGE_TURN_BUDGET", 45))
    no_evidence_limit: int = field(default_factory=lambda: _env_int("NO_EVIDENCE_LIMIT", 6))
    retry_cooldown: int = field(default_factory=lambda: _env_int("RETRY_COOLDOWN", 300))
    reserve_seconds: int = field(default_factory=lambda: _env_int("RESERVE_SECONDS", 240))
    # 比赛结束时间（本地时间 ISO8601），留出收尾时间
    competition_end: str = field(default_factory=lambda: _env("COMPETITION_END", "2026-12-11T17:00:00+08:00"))

    # --- 工具层 ---
    tool_timeout: int = field(default_factory=lambda: _env_int("TOOL_TIMEOUT", 90))
    tool_output_limit: int = field(default_factory=lambda: _env_int("TOOL_OUTPUT_LIMIT", 6000))
    http_timeout: float = field(default_factory=lambda: _env_float("HTTP_TIMEOUT", 20.0))

    # --- 运行环境 ---
    run_dir: Path = field(default_factory=lambda: Path(_env("RUN_DIR") or (ROOT / "runs")))
    vpn_check_url: str = field(default_factory=lambda: _env("VPN_CHECK_URL", "http://10.0.100.58"))
    verify_tls: bool = field(default_factory=lambda: _env("VERIFY_TLS", "0") not in ("0", "false", "False"))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))

    def end_time(self) -> datetime:
        try:
            return datetime.fromisoformat(self.competition_end)
        except ValueError:
            return datetime.now(TZ_CN).replace(hour=17, minute=0, second=0, microsecond=0)

    def seconds_left(self) -> float:
        return (self.end_time() - datetime.now(TZ_CN)).total_seconds()

    def validate(self) -> list[str]:
        missing = []
        if not self.base_url:
            missing.append("BENCHMARK_BASE_URL")
        if not self.token:
            missing.append("BENCHMARK_TOKEN")
        if not self.llm_base_url:
            missing.append("LLM_BASE_URL")
        if not self.llm_api_key:
            missing.append("LLM_API_KEY")
        if not self.llm_model:
            missing.append("LLM_MODEL")
        return missing


def setup_stdout() -> None:
    """Windows 控制台默认 GBK，强制 UTF-8 避免日志炸掉。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


CFG = Config()
