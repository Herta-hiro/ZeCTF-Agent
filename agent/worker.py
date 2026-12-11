"""解题 Worker：一道题一个独立上下文，模型 ↔ 工具循环。

负责：轮次/时间预算、停滞检测、提示决策、多 flag 跟踪、上下文裁剪、进度落盘。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CFG
from .llm import LLMClient, LLMError
from .log import get_logger
from .platform import Challenge, Platform
from .prompts import build_system_prompt, build_task_prompt
from .state import ChallengeState, StateStore
from .tools import TOOL_SCHEMAS, ToolBox, ToolResult, scan_flag_candidates, truncate

log = get_logger("worker")

MAX_CONTEXT_MESSAGES = 24
MAX_CONTEXT_CHARS = 90_000


@dataclass
class RunResult:
    unique_code: str
    status: str            # solved / partial / stuck / timeout / error
    flags_found: int
    turns: int
    summary: str
    elapsed: float


class Worker:
    def __init__(self, ch: Challenge, platform_api: Platform, llm: LLMClient,
                 store: StateStore, container_addr: list[str],
                 time_budget: int | None = None, turn_budget: int | None = None):
        self.ch = ch
        self.api = platform_api
        self.llm = llm
        self.store = store
        self.state: ChallengeState = store.get(ch.unique_code)
        self.addr = container_addr
        self.time_budget = time_budget or CFG.challenge_time_budget
        self.turn_budget = turn_budget or CFG.challenge_turn_budget
        self.workdir = CFG.run_dir / "work" / ch.unique_code
        self.toolbox = ToolBox(ch.unique_code, platform_api, self.workdir, on_flag_found=self._on_flag)
        self.toolbox.hint_used = self.state.hint_used
        self.toolbox.hint_text = self.state.hint_text
        self.turns = 0
        self.stall = 0
        self.flags_found = 0
        self.api_correct_count = ch.correct_flag_count
        self.hint_extension_used = False
        self.deadline = time.time() + self.time_budget
        self._seen_calls: set[str] = set()
        self._repeat_streak = 0

    # ---------- 回调 ----------
    def _on_flag(self, flag: str) -> None:
        self.flags_found += 1
        self.state.record_submit(flag, True)
        self.state.add_finding(f"已正确提交 flag: {flag[:80]}")
        self.stall = 0
        log.info("[%s] 🎯 flag 正确: %s", self.ch.unique_code, flag[:80])

    def _sync_progress(self, raw: dict) -> None:
        """用平台返回的权威计数覆盖本地推算，避免多 flag 时重复计数。"""
        got, total = raw.get("correct_flag_count"), raw.get("total_flag_count")
        if got is not None:
            self.api_correct_count = int(got)
        if total:
            self.ch.flag_count = int(total)

    def _record_wrong(self, flag: str) -> None:
        self.state.record_submit(flag, False)

    # ---------- 主循环 ----------
    def run(self) -> RunResult:
        start = time.time()
        self.state.status = "running"
        self.state.last_run_ts = start
        self.state.save()

        messages = self._init_messages()
        status = "stuck"
        summary = ""

        try:
            while self.turns < self.turn_budget and time.time() < self.deadline:
                self.turns += 1
                self.state.attempts += 1

                try:
                    msg = self.llm.chat(messages, tools=TOOL_SCHEMAS)
                except LLMError as e:
                    log.error("[%s] 模型调用失败: %s", self.ch.unique_code, e)
                    status, summary = "error", f"模型调用失败: {e}"
                    break

                messages.append(self._normalize_assistant(msg))
                calls = msg.get("tool_calls") or []

                if not calls:
                    # 模型只说话不动手：提醒一次，连续两次就结束
                    self.stall += 1
                    content = (msg.get("content") or "").strip()
                    log.info("[%s] 第 %d 轮无工具调用: %s", self.ch.unique_code, self.turns, content[:160])
                    if self.stall >= 3:
                        status, summary = "stuck", f"模型连续 {self.stall} 轮未调用工具。最后发言: {content[:300]}"
                        break
                    messages.append({
                        "role": "user",
                        "content": "你没有调用任何工具。请立即调用一个工具推进解题（run_shell / http_request / run_python / submit_flag / finish）。",
                    })
                    continue

                turn_breakthrough = False
                finished = False
                for call in calls:
                    name, args, call_id = self._parse_call(call)
                    if name == "finish":
                        status = args.get("status", "stuck")
                        summary = args.get("summary", "")
                        finished = True
                        break

                    result = self._exec_tool(name, args)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": name,
                        "content": result.to_model(),
                    })

                    if self._is_breakthrough(name, args, result):
                        turn_breakthrough = True
                    self._harvest(result)

                    if self._all_flags_done():
                        status = "solved"
                        summary = summary or "全部 flag 已提交"
                        finished = True
                        break

                if finished:
                    break

                if turn_breakthrough:
                    self.stall = 0
                else:
                    self.stall += 1

                # 重复调用同一工具+同样参数 -> 提醒
                if self._repeat_streak >= 2:
                    messages.append({
                        "role": "user",
                        "content": "你已经连续用同样的参数调用同样的工具，没有新信息。换一个完全不同的攻击面或思路，或者调用 finish(stuck) 让调度器换题。",
                    })
                    self._repeat_streak = 0

                # 停滞处理
                if self.stall >= CFG.no_evidence_limit:
                    if self._should_take_hint():
                        log.info("[%s] 停滞 %d 轮，取提示续命", self.ch.unique_code, self.stall)
                        hr = self.toolbox.get_hint("连续多轮无新证据")
                        self.state.hint_used = True
                        self.state.hint_text = self.toolbox.hint_text
                        self.state.add_finding(f"提示: {self.toolbox.hint_text or '(空)'}")
                        self.state.save()
                        messages.append({
                            "role": "user",
                            "content": f"【平台提示】{hr.output}\n\n已停滞多轮，请基于提示换一个方向。若仍无进展，调用 finish(stuck)。",
                        })
                        self.stall = CFG.no_evidence_limit - 3
                        self.hint_extension_used = True
                        self.deadline = max(self.deadline, time.time() + 300)
                    else:
                        status = "stuck"
                        summary = summary or f"连续 {self.stall} 轮无新证据，放弃让位。"
                        break

                self._compact(messages)

            else:
                # 循环自然结束（轮次或时间用尽）
                status = "timeout"
                summary = summary or f"预算用尽（{self.turns} 轮 / {int(time.time() - start)}s）"

            if self.flags_found > 0 and status in ("stuck", "timeout", "error"):
                status = "partial"

        except Exception as e:
            log.exception("[%s] Worker 异常", self.ch.unique_code)
            status = "error"
            summary = f"{type(e).__name__}: {e}"

        elapsed = time.time() - start
        self.state.status = status
        self.state.summary = summary[:1500]
        if status in ("stuck", "timeout", "error"):
            self.state.cooldown_until = time.time() + CFG.retry_cooldown
        self.state.save()

        return RunResult(self.ch.unique_code, status, self.flags_found, self.turns, summary, elapsed)

    # ---------- 内部 ----------
    def _init_messages(self) -> list[dict]:
        sys_prompt = build_system_prompt(self.ch.category)
        task = build_task_prompt(
            {
                "unique_code": self.ch.unique_code,
                "difficulty": self.ch.difficulty,
                "level": self.ch.level,
                "total_score": self.ch.total_score,
                "flag_count": self.ch.flag_count,
                "correct_flag_count": self.ch.correct_flag_count,
                "description": self.ch.description,
            },
            self.addr,
            self.state.digest(),
            self.time_budget,
        )
        return [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": task},
        ]

    @staticmethod
    def _normalize_assistant(msg: dict) -> dict:
        out: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("tool_calls"):
            out["tool_calls"] = msg["tool_calls"]
        return out

    @staticmethod
    def _parse_call(call: dict) -> tuple[str, dict, str]:
        fn = call.get("function") or {}
        name = fn.get("name") or call.get("name") or ""
        raw = fn.get("arguments") or call.get("arguments") or "{}"
        if isinstance(raw, dict):
            args = raw
        else:
            try:
                args = json.loads(raw)
            except (ValueError, TypeError):
                args = {}
        return name, args, call.get("id") or f"call_{int(time.time() * 1000)}"

    def _exec_tool(self, name: str, args: dict) -> ToolResult:
        sig = f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)[:200]}"
        if sig in self._seen_calls:
            self._repeat_streak += 1
        else:
            self._repeat_streak = 0
            self._seen_calls.add(sig)

        tb = self.toolbox
        try:
            if name == "run_shell":
                r = tb.run_shell(args.get("command", ""), args.get("timeout"))
            elif name == "run_python":
                r = tb.run_python(args.get("code", ""), args.get("timeout"))
            elif name == "http_request":
                r = tb.http_request(
                    args.get("url", ""), args.get("method", "GET"), args.get("headers"),
                    args.get("body"), args.get("timeout"), args.get("follow_redirects", True),
                )
            elif name == "read_file":
                r = tb.read_file(args.get("path", ""), int(args.get("max_bytes") or 200_000))
            elif name == "write_file":
                r = tb.write_file(args.get("path", ""), args.get("content", ""))
            elif name == "list_files":
                r = tb.list_files(args.get("subdir", "."))
            elif name == "submit_flag":
                flag = (args.get("flag") or "").strip()
                if self.state.already_submitted(flag):
                    r = ToolResult(False, f"这个 flag 已经提交过了：{flag[:60]}。找下一个。", "", [], {"dup_local": True})
                else:
                    r = tb.submit_flag(flag)
                    self._sync_progress(r.meta.get("raw") or {})
                    if not r.ok and not (r.meta or {}).get("duplicate"):
                        self._record_wrong(flag)
            elif name == "get_hint":
                r = tb.get_hint(args.get("reason", ""))
                self.state.hint_used = True
                self.state.hint_text = tb.hint_text
                self.state.add_finding(f"提示: {tb.hint_text or '(空)'}")
                self.state.save()
            elif name == "save_note":
                note = args.get("note", "")
                r = tb.save_note(note)
                self.state.add_finding(note)
                self.state.save()
            else:
                r = ToolResult(False, f"未知工具: {name}。可用工具: run_shell, run_python, http_request, read_file, write_file, list_files, submit_flag, get_hint, save_note, finish")
        except Exception as e:
            log.exception("工具执行异常 %s", name)
            r = ToolResult(False, f"工具执行异常 {type(e).__name__}: {e}")

        log.info("[%s] turn=%d %s -> ok=%s %s", self.ch.unique_code, self.turns, name, r.ok, r.output[:120].replace("\n", " "))
        return r

    def _is_breakthrough(self, name: str, args: dict, r: ToolResult) -> bool:
        if name == "submit_flag" and r.ok:
            return True
        if name in ("save_note", "get_hint"):
            return True
        if r.candidates:
            return True
        return False

    def _harvest(self, r: ToolResult) -> None:
        for c in r.candidates:
            if self.state.add_candidate(c):
                self.state.add_finding(f"发现疑似 flag: {c[:80]}")
                log.info("[%s] 候选 flag: %s", self.ch.unique_code, c[:80])
        if r.candidates:
            self.state.save()

    def _all_flags_done(self) -> bool:
        if not self.flags_found:
            return False
        return self.ch.flag_count > 0 and self.api_correct_count >= self.ch.flag_count

    def _should_take_hint(self) -> bool:
        if self.state.hint_used or self.hint_extension_used:
            return False
        if self.ch.remaining_flags <= 0:
            return False
        if self.ch.total_score < 50:
            return False
        return True

    def _compact(self, messages: list[dict]) -> None:
        """按总字符数裁剪上下文，保留系统提示 + 任务 + 进度摘要 + 最近若干轮。"""
        def total() -> int:
            return sum(len(str(m.get("content") or "")) + len(str(m.get("tool_calls") or "")) for m in messages)

        if total() <= MAX_CONTEXT_CHARS and len(messages) <= MAX_CONTEXT_MESSAGES:
            return
        head = messages[:2]
        tail = messages[-(MAX_CONTEXT_MESSAGES - 3):]
        digest = self.state.digest()
        messages[:] = head + [{"role": "user", "content": f"（上下文已压缩，以下为进度摘要）\n{digest}"}] + tail
