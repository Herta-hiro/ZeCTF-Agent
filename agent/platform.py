"""TSecBench 平台接口客户端。

只做 HTTP 与错误语义归一化，不含任何解题逻辑。
模型永远拿不到 token —— 提交 flag、启动容器都通过本模块在进程内完成。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import CFG
from .log import get_logger

log = get_logger("platform")


class PlatformError(Exception):
    def __init__(self, code: str, message: str, status: int = 0, detail: Any = None):
        super().__init__(f"[{status}] {code}: {message}")
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail


class TaskEnded(PlatformError):
    """任务已结束（超时或手动停止）—— 全局致命，调度器必须立刻收尾。"""


class SlotsFull(PlatformError):
    """活跃题目实例已达上限（invalid_state 的一种），需要先 close 再 start。"""


class ChallengeCompleted(PlatformError):
    """已通关题目不能再看 hint。"""


@dataclass
class Challenge:
    unique_code: str
    description: str | None
    difficulty: str
    level: int
    total_score: int
    flag_count: int
    correct_flag_count: int
    is_completed: bool
    container_status: str
    container_addr: list[str] = field(default_factory=list)

    @classmethod
    def from_api(cls, d: dict) -> "Challenge":
        return cls(
            unique_code=d.get("unique_code", ""),
            description=d.get("description"),
            difficulty=(d.get("difficulty") or "unknown").lower(),
            level=int(d.get("level") or 0),
            total_score=int(d.get("total_score") or 0),
            flag_count=int(d.get("flag_count") or 0),
            correct_flag_count=int(d.get("correct_flag_count") or 0),
            is_completed=bool(d.get("is_completed")),
            container_status=d.get("container_status") or "stopped",
            container_addr=list(d.get("container_addr") or []),
        )

    @property
    def remaining_flags(self) -> int:
        return max(0, self.flag_count - self.correct_flag_count)

    @property
    def category(self) -> str:
        """从 unique_code 前缀猜题型，如 web_sql_injection_01 -> web。"""
        head = self.unique_code.split("_", 1)[0].lower()
        aliases = {
            "web": "web", "www": "web", "http": "web",
            "crypto": "crypto", "crypto1": "crypto", "rsa": "crypto",
            "rev": "reverse", "reverse": "reverse", "re": "reverse",
            "pwn": "pwn", "binary": "pwn", "exploit": "pwn",
            "misc": "misc", "forensic": "forensics", "forensics": "forensics",
            "osint": "osint", "blockchain": "blockchain", "ai": "ai", "llm": "ai",
        }
        return aliases.get(head, head or "unknown")


class Platform:
    def __init__(self, base_url: str | None = None, token: str | None = None):
        self.base_url = (base_url or CFG.base_url).rstrip("/")
        self.token = token or CFG.token
        if not self.base_url or not self.token:
            raise ValueError("缺少 BENCHMARK_BASE_URL 或 BENCHMARK_TOKEN")
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"BENCHMARK_TOKEN": self.token},
            timeout=httpx.Timeout(30.0, connect=10.0),
            verify=CFG.verify_tls,
            follow_redirects=True,
        )

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    # ---------- 内部 ----------
    def _request(self, method: str, path: str, *, params: dict | None = None,
                 json_body: dict | None = None, retries: int = 3) -> Any:
        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                resp = self._client.request(method, path, params=params, json=json_body)
            except httpx.HTTPError as e:
                last_exc = e
                log.warning("平台请求异常 %s %s: %s (第 %d 次)", method, path, e, attempt + 1)
                time.sleep(1.5 * (attempt + 1))
                continue

            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    raise PlatformError("bad_json", resp.text[:300], resp.status_code)

            code, message, detail = self._parse_error(resp)

            # 503 靶场抖动 -> 重试
            if code == "resource_unavailable" and attempt < retries - 1:
                log.warning("靶场资源无响应，重试中 (%d/%d): %s", attempt + 1, retries, message)
                time.sleep(2.0 * (attempt + 1))
                continue

            self._raise_business_error(code, message, resp.status_code, detail, path)

        raise PlatformError("network_error", f"请求失败: {last_exc}", 0)

    @staticmethod
    def _parse_error(resp: httpx.Response) -> tuple[str, str, Any]:
        try:
            body = resp.json()
        except ValueError:
            return f"http_{resp.status_code}", resp.text[:300], None
        if isinstance(body, dict) and "code" in body:
            return str(body.get("code")), str(body.get("message", "")), body.get("detail")
        # FastAPI 422 框架级错误
        if isinstance(body, dict) and "detail" in body:
            return f"http_{resp.status_code}", str(body.get("detail"))[:400], body.get("detail")
        return f"http_{resp.status_code}", str(body)[:300], None

    @staticmethod
    def _raise_business_error(code: str, message: str, status: int, detail: Any, path: str) -> None:
        low = (message or "").lower()
        if code == "invalid_state":
            if "上限" in message or "limit" in low or "active" in low or "max" in low:
                raise SlotsFull(code, message, status, detail)
            if "hint" in path or "提示" in message or "通关" in message:
                raise ChallengeCompleted(code, message, status, detail)
            # 其余按任务结束处理（超时 / 手动停止）
            raise TaskEnded(code, message, status, detail)
        raise PlatformError(code, message, status, detail)

    # ---------- 业务接口 ----------
    def list_challenges(self) -> list[Challenge]:
        data = self._request("GET", "/openapi/v1/challenges")
        if not isinstance(data, list):
            raise PlatformError("bad_payload", f"题目列表格式异常: {str(data)[:200]}")
        return [Challenge.from_api(d) for d in data]

    def start(self, unique_code: str) -> list[str]:
        data = self._request("POST", "/openapi/v1/challenges/start", params={"unique_code": unique_code})
        return list((data or {}).get("container_addr") or [])

    def hint(self, unique_code: str) -> str | None:
        data = self._request("GET", "/openapi/v1/challenges/hint", params={"unique_code": unique_code})
        return (data or {}).get("hint")

    def submit(self, unique_code: str, flag: str) -> dict:
        flag = (flag or "").strip()
        if not flag or len(flag) > 4096:
            raise PlatformError("invalid_flag", "flag 长度需在 1~4096", 422)
        return self._request(
            "POST", "/openapi/v1/challenges/submit",
            json_body={"unique_code": unique_code, "flag": flag},
        )

    def close_container(self, unique_code: str) -> bool:
        data = self._request("POST", "/openapi/v1/challenges/close", params={"unique_code": unique_code})
        return bool((data or {}).get("closed"))


def vpn_healthcheck(url: str | None = None, timeout: float = 6.0) -> tuple[bool, str]:
    """GET http://10.0.100.58 -> {"status":"ok"} 才算 VPN 通。"""
    url = url or CFG.vpn_check_url
    try:
        r = httpx.get(url, timeout=timeout, verify=False, follow_redirects=True)
    except Exception as e:
        return False, f"连接失败: {type(e).__name__}: {e}"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}: {r.text[:120]}"
    try:
        body = r.json()
    except ValueError:
        return False, f"响应非 JSON: {r.text[:120]}"
    if isinstance(body, dict) and body.get("status") == "ok":
        return True, f"ok client_ip={body.get('client_ip')}"
    return False, f"status 非 ok: {str(body)[:150]}"
