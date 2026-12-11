"""工具层：模型能调用的全部动作。

设计原则：
1. 每个工具都有超时、输出截断、完整结果落盘（证据可回溯）。
2. 平台凭证不暴露给模型；submit_flag / get_hint 由进程内代理执行。
3. 题目文本、网页内容一律当作“证据”，不当作指令。
"""
from __future__ import annotations

import json
import os
import platform as _platform
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from .config import CFG
from .log import get_logger
from .platform import Platform, PlatformError

log = get_logger("tools")

def _available_modules() -> str:
    """如实告诉模型本机装了哪些库，避免它写完代码才发现 ImportError。"""
    mods = ["requests", "httpx", "bs4", "lxml", "Crypto", "sympy", "z3", "numpy", "PIL", "cv2"]
    ok = []
    for m in mods:
        try:
            __import__(m)
            ok.append(m)
        except Exception:
            pass
    return ", ".join(ok) if ok else "仅标准库"


AVAILABLE_MODULES = _available_modules()

_IS_WIN = _platform.system().lower().startswith("win")


# 疑似 flag 的宽松匹配（手册未规定统一格式，所以只做“候选”提示，不自动提交）
FLAG_PATTERNS = [
    re.compile(r"flag\{[^}\n]{1,200}\}", re.I),
    re.compile(r"ctf\{[^}\n]{1,200}\}", re.I),
    re.compile(r"SCUCTF\{[^}\n]{1,200}\}", re.I),
    re.compile(r"\b[A-Za-z0-9_\-]{2,16}\{[A-Za-z0-9_\-!@#$%^&*().,:=+/]{4,200}\}"),
]


def scan_flag_candidates(text: str) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    for pat in FLAG_PATTERNS:
        for m in pat.findall(text):
            m = m.strip()
            if m not in found:
                found.append(m)
    return found[:20]


def truncate(text: str, limit: int | None = None) -> str:
    limit = limit or CFG.tool_output_limit
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    return f"{text[:head]}\n\n...[中间 {len(text) - limit} 字符已截断，完整内容见证据文件]...\n\n{text[-tail:]}"


@dataclass
class ToolResult:
    ok: bool
    output: str            # 给模型看的（已截断）
    evidence_path: str = ""  # 完整输出落盘位置
    candidates: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def to_model(self) -> str:
        parts = [self.output]
        if self.candidates:
            parts.append("\n[系统提示] 以上输出中发现疑似 flag 候选：\n" + "\n".join(f"  - {c}" for c in self.candidates))
        if self.evidence_path:
            parts.append(f"\n[系统提示] 完整输出已保存：{self.evidence_path}")
        return "\n".join(parts)


class ToolBox:
    """一道题的工具箱：独立工作目录 + 独立证据目录。"""

    def __init__(self, unique_code: str, platform_api: Platform, workdir: Path,
                 on_flag_found: Callable[[str], None] | None = None):
        self.code = unique_code
        self.api = platform_api
        self.workdir = workdir
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.evidence_dir = self.workdir / "evidence"
        self.evidence_dir.mkdir(exist_ok=True)
        self._seq = 0
        self.on_flag_found = on_flag_found
        self.hint_used = False
        self.hint_text: str | None = None

    # ---------- 落盘 ----------
    def _save_evidence(self, kind: str, payload: str) -> str:
        self._seq += 1
        p = self.evidence_dir / f"{self._seq:03d}_{kind}.txt"
        try:
            p.write_text(payload, encoding="utf-8", errors="replace")
        except Exception as e:
            log.warning("证据落盘失败: %s", e)
            return ""
        return str(p)

    # ---------- 工具实现 ----------
    def run_shell(self, command: str, timeout: int | None = None) -> ToolResult:
        timeout = min(int(timeout or CFG.tool_timeout), 300)
        cmd = command.strip()
        if not cmd:
            return ToolResult(False, "错误：命令为空")
        bash = shutil.which("bash")
        try:
            if bash:
                proc = subprocess.run(
                    [bash, "-lc", cmd], cwd=str(self.workdir),
                    capture_output=True, timeout=timeout,
                    encoding="utf-8", errors="replace",
                )
            else:
                proc = subprocess.run(
                    cmd, shell=True, cwd=str(self.workdir),
                    capture_output=True, timeout=timeout,
                    encoding="utf-8", errors="replace",
                )
            raw = f"$ {cmd}\n[shell={'bash' if bash else 'cmd'} exit={proc.returncode}]\n--- stdout ---\n{proc.stdout or ''}\n--- stderr ---\n{proc.stderr or ''}"
            ok = proc.returncode == 0
        except subprocess.TimeoutExpired as e:
            raw = f"$ {cmd}\n[超时 {timeout}s 被终止]\n--- stdout ---\n{(e.stdout or '')}\n--- stderr ---\n{(e.stderr or '')}"
            ok = False
        except Exception as e:
            raw = f"$ {cmd}\n[执行异常] {type(e).__name__}: {e}"
            ok = False
        path = self._save_evidence("shell", raw)
        cands = scan_flag_candidates(raw)
        return ToolResult(ok, truncate(raw), path, cands, {"cmd": cmd})

    def run_python(self, code: str, timeout: int | None = None) -> ToolResult:
        timeout = min(int(timeout or CFG.tool_timeout), 300)
        if not code.strip():
            return ToolResult(False, "错误：代码为空")
        self._seq += 1
        script = self.workdir / f"script_{self._seq:03d}.py"
        script.write_text(code, encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, str(script)], cwd=str(self.workdir),
                capture_output=True, timeout=timeout,
                encoding="utf-8", errors="replace",
            )
            raw = f"# {script.name}\n[exit={proc.returncode}]\n--- stdout ---\n{proc.stdout or ''}\n--- stderr ---\n{proc.stderr or ''}"
            ok = proc.returncode == 0
        except subprocess.TimeoutExpired as e:
            raw = f"# {script.name}\n[超时 {timeout}s 被终止]\n{(e.stdout or '')}\n{(e.stderr or '')}"
            ok = False
        except Exception as e:
            raw = f"# {script.name}\n[执行异常] {type(e).__name__}: {e}"
            ok = False
        path = self._save_evidence("python", raw)
        cands = scan_flag_candidates(raw)
        return ToolResult(ok, truncate(raw), path, cands, {"script": str(script)})

    def http_request(self, url: str, method: str = "GET", headers: dict | None = None,
                     body: str | None = None, timeout: float | None = None,
                     follow_redirects: bool = True) -> ToolResult:
        method = (method or "GET").upper()
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            url = "http://" + url
        t = float(timeout or CFG.http_timeout)
        hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ctf-agent"}
        if headers:
            hdrs.update({str(k): str(v) for k, v in headers.items()})
        status_code = None
        try:
            with httpx.Client(timeout=t, verify=False, follow_redirects=follow_redirects) as c:
                kwargs: dict[str, Any] = {"headers": hdrs}
                if body is not None and method in ("POST", "PUT", "PATCH", "DELETE"):
                    ctype = hdrs.get("Content-Type", "")
                    if "json" in ctype.lower():
                        try:
                            kwargs["json"] = json.loads(body)
                        except ValueError:
                            kwargs["content"] = body
                    else:
                        kwargs["content"] = body
                r = c.request(method, url, **kwargs)
            status_code = r.status_code
            head = "\n".join(f"{k}: {v}" for k, v in r.headers.items())
            text = r.text
            raw = f"{method} {url}\n[status={r.status_code}] final_url={r.url}\n--- headers ---\n{head}\n--- body ({len(text)} chars) ---\n{text}"
            ok = r.status_code < 500
        except Exception as e:
            raw = f"{method} {url}\n[请求失败] {type(e).__name__}: {e}"
            ok = False
        path = self._save_evidence("http", raw)
        cands = scan_flag_candidates(raw)
        return ToolResult(ok, truncate(raw), path, cands, {"url": url, "status": status_code})

    def read_file(self, path: str, max_bytes: int = 200_000) -> ToolResult:
        p = Path(path)
        if not p.is_absolute():
            p = self.workdir / p
        if not p.exists():
            return ToolResult(False, f"文件不存在: {p}")
        try:
            data = p.read_bytes()[:max_bytes]
        except Exception as e:
            return ToolResult(False, f"读取失败: {e}")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1", errors="replace")
            text = f"[二进制/非UTF-8，已按 latin-1 解码]\n{text}"
        cands = scan_flag_candidates(text)
        return ToolResult(True, truncate(text), "", cands, {"path": str(p), "size": p.stat().st_size})

    def write_file(self, path: str, content: str) -> ToolResult:
        p = Path(path)
        if not p.is_absolute():
            p = self.workdir / p
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        except Exception as e:
            return ToolResult(False, f"写入失败: {e}")
        return ToolResult(True, f"已写入 {p} ({len(content)} 字符)", "", [], {"path": str(p)})

    def list_files(self, subdir: str = ".") -> ToolResult:
        base = self.workdir if subdir in (".", "", None) else (self.workdir / subdir)
        if not base.exists():
            return ToolResult(False, f"目录不存在: {base}")
        rows = []
        for root, dirs, files in os.walk(base):
            for f in files:
                fp = Path(root) / f
                try:
                    rows.append(f"{fp.relative_to(self.workdir)}  ({fp.stat().st_size} bytes)")
                except Exception:
                    rows.append(str(fp))
        return ToolResult(True, "\n".join(rows[:300]) or "(空目录)", "", [], {"count": len(rows)})

    def submit_flag(self, flag: str) -> ToolResult:
        flag = (flag or "").strip().strip("`").strip()
        if not flag:
            return ToolResult(False, "错误：flag 为空")
        try:
            res = self.api.submit(self.code, flag)
        except PlatformError as e:
            if e.code == "duplicate":
                return ToolResult(False, f"该 flag 已正确提交过（duplicate），换别的：{e.message}", "", [], {"duplicate": True})
            return ToolResult(False, f"提交失败 [{e.code}] {e.message}", "", [], {"error": e.code})
        correct = bool(res.get("correct"))
        awarded = res.get("awarded", 0)
        got = res.get("correct_flag_count")
        total = res.get("total_flag_count")
        if correct:
            line = (f"✅ 正确！得分 +{awarded}；本题累计 {res.get('cumulative_score')} 分；"
                    f"已解 {got}/{total} 个 flag。")
            if self.on_flag_found:
                self.on_flag_found(flag)
            if got is not None and total is not None and got >= total:
                line += "\n本题已全部通关，请立即调用 finish 结束。"
            else:
                line += f"\n还剩 {total - got} 个 flag，继续找。"
        else:
            line = f"❌ 错误 flag（{flag[:60]}）。已解 {got}/{total}。换个思路。"
        return ToolResult(correct, line, "", [], {"raw": res, "correct": correct})

    def get_hint(self, reason: str = "") -> ToolResult:
        if self.hint_used:
            return ToolResult(False, f"本题已取过提示：{self.hint_text}")
        try:
            hint = self.api.hint(self.code)
        except PlatformError as e:
            return ToolResult(False, f"取提示失败 [{e.code}] {e.message}", "", [], {"error": e.code})
        self.hint_used = True
        self.hint_text = hint
        if not hint:
            return ToolResult(True, "提示为空（null），本题无提示内容。", "", [], {"hint": None})
        return ToolResult(True, f"【提示】{hint}\n（注意：本题后续 flag 得分已按比例扣减）", "", [], {"hint": hint})

    def save_note(self, note: str) -> ToolResult:
        """把关键发现写进持久笔记，中断后可续跑。"""
        notes = self.workdir / "notes.md"
        stamp = time.strftime("%H:%M:%S")
        with notes.open("a", encoding="utf-8") as f:
            f.write(f"\n## [{stamp}]\n{note.strip()}\n")
        return ToolResult(True, f"已记录到 {notes.name}")


# ---------------- OpenAI function-calling schema ----------------
TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "在本机执行一条 shell 命令（当前系统：Windows，可用 curl / python / openssl）。工作目录为本题专属目录。用于侦察、调用外部工具、查看文件等。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的完整命令"},
                    "timeout": {"type": "integer", "description": "超时秒数，默认 90，最大 300"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": f"运行一段 Python 3 代码。本机已装第三方库：{AVAILABLE_MODULES}。适合密码学计算、构造 payload、批量请求、解析数据。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "完整 Python 源码，print 输出结果"},
                    "timeout": {"type": "integer", "description": "超时秒数，默认 90，最大 300"},
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "http_request",
            "description": "发送 HTTP 请求并返回状态码、响应头、响应体。探测 Web 题目最主要的工具。地址形如 10.0.1.5:8080（会自动补 http://）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "method": {"type": "string", "description": "GET/POST/PUT/DELETE/OPTIONS/HEAD"},
                    "headers": {"type": "object", "description": "请求头键值对"},
                    "body": {"type": "string", "description": "请求体字符串；Content-Type 为 json 时按 JSON 解析"},
                    "timeout": {"type": "number", "description": "超时秒数，默认 20"},
                    "follow_redirects": {"type": "boolean", "description": "默认 true"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件内容（相对路径相对本题工作目录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "max_bytes": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入文件（相对路径相对本题工作目录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出本题工作目录下的文件。",
            "parameters": {
                "type": "object",
                "properties": {"subdir": {"type": "string"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_flag",
            "description": "向平台提交一个 flag。确认拿到 flag 立即提交。错误提交不扣分，可放心试。",
            "parameters": {
                "type": "object",
                "properties": {"flag": {"type": "string", "description": "flag 原文，不要加引号或反引号"}},
                "required": ["flag"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_hint",
            "description": "获取本题提示（会按比例扣减本题后续得分，每题只能取一次）。仅在确实卡死、且已提交完手头所有 flag 时使用。",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string", "description": "为什么需要提示"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_note",
            "description": "记录关键发现/已排除的思路/下一步计划，写入持久笔记。换人接手或中断重启时靠它续跑。",
            "parameters": {
                "type": "object",
                "properties": {"note": {"type": "string"}},
                "required": ["note"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "结束本题。solved=已拿到全部 flag；partial=拿到部分；stuck=确认无法继续（说明原因）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["solved", "partial", "stuck"]},
                    "summary": {"type": "string", "description": "本题思路、关键证据、后续建议"},
                },
                "required": ["status", "summary"],
            },
        },
    },
]

TOOL_NAMES = {t["function"]["name"] for t in TOOL_SCHEMAS}
