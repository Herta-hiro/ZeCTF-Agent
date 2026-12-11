"""每题持久状态：已尝试方法、关键证据、候选 flag、提交反馈。中断后据此续跑。"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

from .config import CFG
from .log import get_logger

log = get_logger("state")


@dataclass
class ChallengeState:
    unique_code: str
    status: str = "pending"          # pending / running / solved / partial / stuck / failed
    attempts: int = 0                # 累计轮次（跨重启累加）
    tried: list[str] = field(default_factory=list)        # 已尝试方法的简述
    findings: list[str] = field(default_factory=list)     # 关键发现
    candidates: list[str] = field(default_factory=list)   # 疑似 flag 候选
    submitted: list[dict] = field(default_factory=list)   # {flag, correct, time}
    hint_used: bool = False
    hint_text: str | None = None
    last_run_ts: float = 0.0
    cooldown_until: float = 0.0
    notes: str = ""
    summary: str = ""

    @property
    def path(self) -> Path:
        d = CFG.run_dir / "state"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{self.unique_code}.json"

    def save(self) -> None:
        try:
            self.path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            log.warning("状态保存失败 %s: %s", self.unique_code, e)

    @classmethod
    def load(cls, unique_code: str) -> "ChallengeState":
        d = CFG.run_dir / "state"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{unique_code}.json"
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                known = {f for f in cls.__dataclass_fields__}
                return cls(**{k: v for k, v in data.items() if k in known})
            except Exception as e:
                log.warning("状态读取失败 %s: %s，重新开始", unique_code, e)
        return cls(unique_code=unique_code)

    def add_tried(self, line: str) -> None:
        line = line.strip()[:200]
        if line and line not in self.tried:
            self.tried.append(line)
            self.tried = self.tried[-40:]

    def add_finding(self, line: str) -> None:
        line = line.strip()[:400]
        if line and line not in self.findings:
            self.findings.append(line)
            self.findings = self.findings[-40:]

    def add_candidate(self, flag: str) -> bool:
        flag = flag.strip()
        if flag and flag not in self.candidates:
            self.candidates.append(flag)
            return True
        return False

    def record_submit(self, flag: str, correct: bool) -> None:
        self.submitted.append({"flag": flag, "correct": correct, "time": time.strftime("%H:%M:%S")})
        self.save()

    def already_submitted(self, flag: str) -> bool:
        return any(s["flag"] == flag for s in self.submitted)

    def digest(self) -> str:
        """给模型看的进度摘要。"""
        parts = [f"【本题历史进度】状态={self.status}，已跑 {self.attempts} 轮"]
        if self.findings:
            parts.append("已确认的发现：\n" + "\n".join(f"  - {f}" for f in self.findings[-15:]))
        if self.tried:
            parts.append("已试过（不要重复）：\n" + "\n".join(f"  - {t}" for t in self.tried[-20:]))
        wrong = [s["flag"] for s in self.submitted if not s["correct"]]
        if wrong:
            parts.append("已提交但错误的 flag（不要再提交）：\n" + "\n".join(f"  - {f}" for f in wrong[-15:]))
        if self.hint_text:
            parts.append(f"已获取的提示：{self.hint_text}")
        if self.summary:
            parts.append(f"上次结论：{self.summary}")
        return "\n".join(parts)


class StateStore:
    """线程安全的状态仓库。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._cache: dict[str, ChallengeState] = {}

    def get(self, unique_code: str) -> ChallengeState:
        with self._lock:
            if unique_code not in self._cache:
                self._cache[unique_code] = ChallengeState.load(unique_code)
            return self._cache[unique_code]

    def all(self) -> dict[str, ChallengeState]:
        with self._lock:
            for p in (CFG.run_dir / "state").glob("*.json") if (CFG.run_dir / "state").exists() else []:
                code = p.stem
                if code not in self._cache:
                    self._cache[code] = ChallengeState.load(code)
            return dict(self._cache)

    def save_all(self) -> None:
        with self._lock:
            for st in self._cache.values():
                st.save()
