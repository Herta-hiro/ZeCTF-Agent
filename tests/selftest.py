"""端到端自检：本地起假平台 + 假模型，跑通「题单 → 启动 → 工具解题 → 提交 → 关闭」全流程。

不依赖真实凭证，用来验证调度器、Worker 循环、工具层、状态落盘是否正确。
用法: python tests/selftest.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="ctf_selftest_"))
PORT_HOLDER: dict = {}

CHALLENGES = {
    "web_demo_01": {
        "unique_code": "web_demo_01", "description": "演示题：访问首页拿 flag",
        "difficulty": "easy", "level": 1, "total_score": 100,
        "flag_count": 1, "correct_flag_count": 0, "is_completed": False,
        "container_status": "stopped", "container_addr": [],
    },
}
FLAGS = {"web_demo_01": ["flag{selftest_ok_123}"]}
STATE = {"started": [], "closed": [], "submitted": [], "hint_calls": 0}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # 静音
        pass

    def _send(self, code: int, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except ValueError:
            return {}

    # ---- GET ----
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/openapi/v1/challenges":
            if self.headers.get("BENCHMARK_TOKEN") != os.environ["BENCHMARK_TOKEN"]:
                return self._send(404, {"code": "task_not_found", "message": "bad token", "detail": {}})
            return self._send(200, list(CHALLENGES.values()))
        if u.path == "/openapi/v1/challenges/hint":
            STATE["hint_calls"] += 1
            return self._send(200, {"unique_code": q["unique_code"][0], "hint": "直接看首页源码"})
        if u.path == "/v1/models":
            return self._send(200, {"data": [{"id": "mock-model"}]})
        if u.path == "/":
            # 假靶场首页
            html = f"<html><body>welcome<!-- {FLAGS['web_demo_01'][0]} --></body></html>"
            body = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self._send(404, {"code": "not_found", "message": u.path, "detail": {}})

    # ---- POST ----
    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        body = self._read_body()

        if u.path == "/openapi/v1/challenges/start":
            code = q["unique_code"][0]
            STATE["started"].append(code)
            addr = f"127.0.0.1:{PORT_HOLDER['port']}"
            CHALLENGES[code]["container_status"] = "available"
            CHALLENGES[code]["container_addr"] = [addr]
            return self._send(200, {"unique_code": code, "container_addr": [addr]})

        if u.path == "/openapi/v1/challenges/submit":
            code = body.get("unique_code")
            flag = body.get("flag")
            STATE["submitted"].append((code, flag))
            ch = CHALLENGES[code]
            if flag in FLAGS[code]:
                ch["correct_flag_count"] += 1
                ch["is_completed"] = ch["correct_flag_count"] >= ch["flag_count"]
                return self._send(200, {
                    "correct": True, "awarded": 100, "cumulative_score": 100,
                    "correct_flag_count": ch["correct_flag_count"],
                    "total_flag_count": ch["flag_count"], "matched_flag_index": 0,
                })
            return self._send(200, {
                "correct": False, "awarded": 0, "cumulative_score": 0,
                "correct_flag_count": ch["correct_flag_count"],
                "total_flag_count": ch["flag_count"], "matched_flag_index": None,
            })

        if u.path == "/openapi/v1/challenges/close":
            code = q["unique_code"][0]
            STATE["closed"].append(code)
            CHALLENGES[code]["container_status"] = "stopped"
            CHALLENGES[code]["container_addr"] = []
            return self._send(200, {"unique_code": code, "closed": True})

        if u.path == "/v1/chat/completions":
            return self._send(200, mock_model(body))

        return self._send(404, {"code": "not_found", "message": u.path, "detail": {}})


def mock_model(payload: dict) -> dict:
    """脚本化模型：先请求靶场首页，发现 flag 就提交，然后 finish。"""
    msgs = payload.get("messages", [])
    task = next((m["content"] for m in msgs if m["role"] == "user" and "题目信息" in (m.get("content") or "")), "")
    m = re.search(r"http://127\.0\.0\.1:\d+", task)
    addr = m.group(0) if m else ""

    def reply(tool_name=None, args=None, content=""):
        msg = {"role": "assistant", "content": content}
        if tool_name:
            msg["tool_calls"] = [{
                "id": f"call_{int(time.time() * 1000)}",
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)},
            }]
        return {"choices": [{"message": msg, "finish_reason": "tool_calls" if tool_name else "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20}}

    # 找最后一条 tool 结果
    last_tool = next((x for x in reversed(msgs) if x.get("role") == "tool"), None)
    if last_tool is None:
        return reply("http_request", {"url": addr or "127.0.0.1", "method": "GET"})

    content = last_tool.get("content") or ""
    flag = re.search(r"flag\{[^}]+\}", content)
    if flag and "正确" not in content:
        return reply("submit_flag", {"flag": flag.group(0)})
    if "正确" in content:
        return reply("finish", {"status": "solved", "summary": "首页源码注释里拿到 flag"})
    return reply("finish", {"status": "stuck", "summary": "没找到 flag"})


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    PORT_HOLDER["port"] = port
    threading.Thread(target=server.serve_forever, daemon=True).start()

    os.environ.update({
        "BENCHMARK_BASE_URL": f"http://127.0.0.1:{port}",
        "BENCHMARK_TOKEN": "selftest-token",
        "LLM_BASE_URL": f"http://127.0.0.1:{port}/v1",
        "LLM_API_KEY": "sk-mock",
        "LLM_MODEL": "mock-model",
        "RUN_DIR": str(TMP / "runs"),
        "MAX_SLOTS": "1",
        "CHALLENGE_TURN_BUDGET": "10",
        "NO_EVIDENCE_LIMIT": "4",
        "LOG_LEVEL": "INFO",
        "COMPETITION_END": "2026-12-11T23:59:00+08:00",
    })

    from agent.config import CFG, setup_stdout
    setup_stdout()
    from agent.llm import LLMClient
    from agent.platform import Platform
    from agent.scheduler import Scheduler
    from agent.state import StateStore

    api = Platform()
    llm = LLMClient()
    store = StateStore()
    sched = Scheduler(api, llm, store, max_slots=1)

    ok = True
    try:
        sched.run()
    finally:
        api.close()
        llm.close()
        server.shutdown()

    print("\n" + "=" * 60)
    checks = [
        ("容器已启动", "web_demo_01" in STATE["started"]),
        ("flag 已提交", any(f == "flag{selftest_ok_123}" for _, f in STATE["submitted"])),
        ("容器已关闭", "web_demo_01" in STATE["closed"]),
        ("未取提示", STATE["hint_calls"] == 0),
    ]
    for name, res in checks:
        print(("  ✅ " if res else "  ❌ ") + name)
        ok &= res

    st = store.get("web_demo_01")
    print(f"  状态落盘: status={st.status} attempts={st.attempts} submitted={len(st.submitted)}")
    ok &= st.status == "solved"
    print("=" * 60)
    print("自检结果: " + ("通过" if ok else "失败"))
    shutil.rmtree(TMP, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
