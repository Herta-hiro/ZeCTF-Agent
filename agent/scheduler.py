"""调度器：三槽位并发、选题排序、预算控制、容器生命周期、任务结束收尾。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from .config import CFG
from .llm import LLMClient
from .log import get_logger
from .platform import (Challenge, ChallengeCompleted, Platform, PlatformError,
                       SlotsFull, TaskEnded)
from .state import StateStore
from .worker import RunResult, Worker

log = get_logger("scheduler")

# 难度 -> (估计成功率, 估计耗时秒)
DIFFICULTY_PRIOR = {
    "easy": (0.75, 600),
    "medium": (0.45, 1200),
    "hard": (0.20, 1800),
    "unknown": (0.40, 1200),
}

# 题型 -> 本地工具适配度（Windows 环境，无 gdb/pwntools）
CATEGORY_PRIOR = {
    "web": 1.0, "crypto": 0.85, "misc": 0.8, "forensics": 0.7,
    "ai": 0.7, "reverse": 0.5, "osint": 0.6, "blockchain": 0.4, "pwn": 0.25,
}


@dataclass
class Slot:
    challenge: Challenge
    thread: threading.Thread
    result: RunResult | None = None


class Scheduler:
    def __init__(self, platform_api: Platform, llm: LLMClient, store: StateStore,
                 max_slots: int | None = None, single: str | None = None):
        self.api = platform_api
        self.llm = llm
        self.store = store
        self.max_slots = max_slots or CFG.max_slots
        self.single = single
        self.active: dict[str, Slot] = {}
        self._lock = threading.Lock()
        self.stop_flag = threading.Event()
        self.total_flags = 0

    # ---------- 选题 ----------
    def score(self, ch: Challenge) -> float:
        st = self.store.get(ch.unique_code)
        if ch.is_completed or ch.remaining_flags <= 0:
            return -1.0
        if st.status == "solved":
            return -1.0
        if st.cooldown_until > time.time():
            return -1.0

        p, t = DIFFICULTY_PRIOR.get(ch.difficulty, DIFFICULTY_PRIOR["unknown"])
        cat = CATEGORY_PRIOR.get(ch.category, 0.5)
        per_flag = ch.total_score / max(1, ch.flag_count)
        value = per_flag * ch.remaining_flags

        # 有历史进展的题（已经解出部分 flag）优先续做
        progress_bonus = 1.6 if ch.correct_flag_count > 0 else 1.0
        # 之前跑过但没解出来的，降权
        retry_penalty = 0.6 if st.attempts > 0 and ch.correct_flag_count == 0 else 1.0
        # level 越低越基础，略微优先
        level_bonus = 1.0 + max(0, (5 - ch.level)) * 0.05

        return value * p * cat * progress_bonus * retry_penalty * level_bonus / t

    def pick_candidates(self, challenges: list[Challenge]) -> list[Challenge]:
        with self._lock:
            busy = set(self.active)
        scored = []
        for ch in challenges:
            if ch.unique_code in busy:
                continue
            if self.single and ch.unique_code != self.single:
                continue
            s = self.score(ch)
            if s > 0:
                scored.append((s, ch))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [ch for _, ch in scored]

    # ---------- 槽位 ----------
    def _start_slot(self, ch: Challenge) -> bool:
        code = ch.unique_code
        try:
            addr = self.api.start(code)
        except SlotsFull as e:
            log.warning("槽位已满: %s", e.message)
            return False
        except TaskEnded:
            log.error("任务已结束，停止调度")
            self.stop_flag.set()
            return False
        except PlatformError as e:
            log.warning("[%s] 启动失败: %s", code, e)
            st = self.store.get(code)
            st.cooldown_until = time.time() + 120
            st.save()
            return False

        if not addr:
            log.warning("[%s] 未返回入口地址，仍尝试解题", code)

        worker = Worker(ch, self.api, self.llm, self.store, addr)
        t = threading.Thread(target=self._run_worker, args=(worker, ch), name=f"w-{code}", daemon=True)
        slot = Slot(ch, t)
        with self._lock:
            self.active[code] = slot
        t.start()
        log.info("▶ 启动槽位 %s (难度=%s 分值=%d 入口=%s)", code, ch.difficulty, ch.total_score, addr)
        return True

    def _run_worker(self, worker: Worker, ch: Challenge) -> None:
        try:
            res = worker.run()
        except Exception as e:
            log.exception("[%s] worker 崩溃", ch.unique_code)
            res = RunResult(ch.unique_code, "error", 0, 0, f"{type(e).__name__}: {e}", 0.0)
        with self._lock:
            slot = self.active.get(ch.unique_code)
            if slot:
                slot.result = res
        self.total_flags += res.flags_found
        log.info("■ 槽位结束 %s status=%s flags=%d turns=%d 用时=%ds :: %s",
                 res.unique_code, res.status, res.flags_found, res.turns, int(res.elapsed), res.summary[:200])

    def _reap(self) -> None:
        dead = []
        with self._lock:
            for code, slot in self.active.items():
                if not slot.thread.is_alive():
                    dead.append(code)
        for code in dead:
            with self._lock:
                slot = self.active.pop(code, None)
            if not slot:
                continue
            self._close_container(code)

    def _close_container(self, code: str) -> None:
        try:
            self.api.close_container(code)
            log.info("已关闭容器 %s", code)
        except (PlatformError, Exception) as e:
            log.warning("关闭容器 %s 失败: %s", code, e)

    def _close_all(self) -> None:
        with self._lock:
            codes = list(self.active)
        for code in codes:
            self._close_container(code)
        with self._lock:
            self.active.clear()

    # ---------- 主循环 ----------
    def run(self) -> None:
        log.info("调度启动：槽位=%d 结束时间=%s 剩余=%.0f 分钟",
                 self.max_slots, CFG.end_time().isoformat(), CFG.seconds_left() / 60)

        while not self.stop_flag.is_set():
            if CFG.seconds_left() < CFG.reserve_seconds:
                log.warning("剩余时间不足 %ds，停止接新题", CFG.reserve_seconds)
                break

            self._reap()

            try:
                challenges = self.api.list_challenges()
            except TaskEnded:
                log.error("任务已结束（invalid_state），收尾退出")
                break
            except PlatformError as e:
                log.warning("获取题单失败: %s", e)
                time.sleep(10)
                continue

            if self.single and not any(c.unique_code == self.single for c in challenges):
                log.error("指定题目 %s 不在题单中", self.single)
                break

            with self._lock:
                free = self.max_slots - len(self.active)
            if free > 0:
                for ch in self.pick_candidates(challenges)[:free]:
                    if not self._start_slot(ch):
                        break

            with self._lock:
                running = len(self.active)
            if self.single and running == 0:
                break
            if running == 0 and not self.pick_candidates(challenges):
                log.info("没有可做的题目了")
                break

            time.sleep(5)

        # 收尾：等在跑的槽位结束（最多留 reserve 时间）
        wait_deadline = min(time.time() + max(60, CFG.reserve_seconds), CFG.end_time().timestamp() - 30)
        while time.time() < wait_deadline:
            self._reap()
            with self._lock:
                if not self.active:
                    break
            time.sleep(3)

        self._close_all()
        self.store.save_all()
        log.info("调度结束，本次共拿到 %d 个 flag", self.total_flags)
