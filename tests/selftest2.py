"""自检 2：多 flag、错误提交、停滞取提示、重复提交保护。

用法: python tests/selftest2.py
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

TMP = Path(tempfile.mkdtemp(prefix="ctf_selftest2_"))
HOLDER: dict = {}

CH = {
    "unique_code": "web_multi_01", "description": "两枚 flag 的题",
    "difficulty": "easy", "level": 1, "total_score": 200,
    "flag_count": 2, "correct_flag_count": 0, "is_completed": False,
    "container_status": "stopped", "container_addr": [],
}
FLAGS = ["flag{first_one}", "flag{second_one}"]
STATE = {"submitted": [], "hint_calls": 0, "closed": []}
MODEL_CALLS = {"n": 0}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/openapi/v1/challenges":
            return self._send(200, [CH])
        if u.path == "/openapi/v1/challenges/hint":
            STATE["hint_calls"] += 1
            return self._send(200, {"unique_code": q["unique_code"][0], "hint": "第二枚在 /second"})
        if u.path == "/v1/models":
            return self._send(200, {"data": [{"id": "mock"}]})
        if u.path == "/":
            body = f"<html>page1 {FLAGS[0]}</html>".encode()
        elif u.path == "/second":
            body = f"<html>page2 {FLAGS[1]}</html>".encode()
        else:
            return self._send(404, {"code": "nf", "message": u.path, "detail": {}})
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else {}

        if u.path == "/openapi/v1/challenges/start":
            addr = f"127.0.0.1:{HOLDER['port']}"
            return self._send(200, {"unique_code": q["unique_code"][0], "container_addr": [addr]})

        if u.path == "/openapi/v1/challenges/submit":
            flag = body.get("flag")
            STATE["submitted"].append(flag)
            if flag in FLAGS:
                if flag in STATE.get("_done", []):
                    return self._send(409, {"code": "duplicate", "message": "重复提交", "detail": {}})
                STATE.setdefault("_done", []).append(flag)
                CH["correct_flag_count"] += 1
                CH["is_completed"] = CH["correct_flag_count"] >= CH["flag_count"]
                return self._send(200, {"correct": True, "awarded": 100,
                                        "cumulative_score": 100 * CH["correct_flag_count"],
                                        "correct_flag_count": CH["correct_flag_count"],
                                        "total_flag_count": 2, "matched_flag_index": 0})
            return self._send(200, {"correct": False, "awarded": 0, "cumulative_score": 0,
                                    "correct_flag_count": CH["correct_flag_count"],
                                    "total_flag_count": 2, "matched_flag_index": None})

        if u.path == "/openapi/v1/challenges/close":
            STATE["closed"].append(q["unique_code"][0])
            return self._send(200, {"unique_code": q["unique_code"][0], "closed": True})

        if u.path == "/v1/chat/completions":
            return self._send(200, scripted(body))

        return self._send(404, {"code": "nf", "message": u.path, "detail": {}})


def scripted(payload: dict) -> dict:
    """脚本：首页拿 flag1 -> 提交 -> 故意提交一个错的 -> 提交重复 flag1 -> 卡住 -> 取提示 -> /second -> 提交 flag2。"""
    msgs = payload.get("messages", [])
    task = next((m["content"] for m in msgs if m["role"] == "user" and "题目信息" in (m.get("content") or "")), "")
    m = re.search(r"http://127\.0\.0\.1:\d+", task)
    addr = m.group(0) if m else ""

    def reply(name=None, args=None, content=""):
        msg = {"role": "assistant", "content": content}
        if name:
            msg["tool_calls"] = [{"id": f"c{int(time.time()*1000)}", "type": "function",
                                  "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]
        return {"choices": [{"message": msg}], "usage": {}}

    MODEL_CALLS["n"] += 1
    step = MODEL_CALLS["n"]
    plan = {
        1: ("http_request", {"url": addr}),
        2: ("submit_flag", {"flag": FLAGS[0]}),
        3: ("submit_flag", {"flag": "flag{wrong_guess}"}),
        4: ("submit_flag", {"flag": FLAGS[0]}),
        5: ("run_shell", {"command": "echo nothing-new"}),
        6: ("run_shell", {"command": "echo still-nothing"}),
        7: ("run_shell", {"command": "echo nope"}),
        8: ("run_shell", {"command": "echo hmm"}),
        9: ("run_shell", {"command": "echo stuck"}),
        10: ("run_shell", {"command": "echo really-stuck"}),
    }
    if step in plan:
        name, args = plan[step]
        return reply(name, args)
    if step == 11:
        # 已被调度器自动取提示，模型应当看到提示；这里直接请求第二页
        return reply("http_request", {"url": addr + "/second"})
    if step == 12:
        return reply("submit_flag", {"flag": FLAGS[1]})
    return reply("finish", {"status": "solved", "summary": "两枚都拿到"})


def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    HOLDER["port"] = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    os.environ.update({
        "BENCHMARK_BASE_URL": f"http://127.0.0.1:{HOLDER['port']}",
        "BENCHMARK_TOKEN": "t",
        "LLM_BASE_URL": f"http://127.0.0.1:{HOLDER['port']}/v1",
        "LLM_API_KEY": "k",
        "LLM_MODEL": "mock",
        "RUN_DIR": str(TMP / "runs"),
        "MAX_SLOTS": "1",
        "CHALLENGE_TURN_BUDGET": "20",
        "NO_EVIDENCE_LIMIT": "6",
        "LOG_LEVEL": "WARNING",
        "COMPETITION_END": "2026-12-11T23:59:00+08:00",
    })

    from agent.config import setup_stdout
    setup_stdout()
    from agent.llm import LLMClient
    from agent.platform import Platform
    from agent.scheduler import Scheduler
    from agent.state import StateStore

    api, llm, store = Platform(), LLMClient(), StateStore()
    sched = Scheduler(api, llm, store, max_slots=1)
    try:
        sched.run()
    finally:
        api.close()
        llm.close()
        srv.shutdown()

    st = store.get("web_multi_01")
    print("\n" + "=" * 60)
    checks = [
        ("flag1 已提交", FLAGS[0] in STATE["submitted"]),
        ("flag2 已提交", FLAGS[1] in STATE["submitted"]),
        ("错误 flag 也提交了（验证不扣分路径）", "flag{wrong_guess}" in STATE["submitted"]),
        ("停滞触发了取提示", STATE["hint_calls"] >= 1),
        ("容器已关闭", "web_multi_01" in STATE["closed"]),
        ("状态=solved", st.status == "solved"),
        ("落盘 2 条正确提交", sum(1 for s in st.submitted if s["correct"]) == 2),
    ]
    ok = True
    for name, res in checks:
        print(("  ✅ " if res else "  ❌ ") + name)
        ok &= res
    print(f"  轮次={MODEL_CALLS['n']} 提交序列={[s[:22] for s in STATE['submitted']]}")
    print("=" * 60)
    print("自检2结果: " + ("通过" if ok else "失败"))
    shutil.rmtree(TMP, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
