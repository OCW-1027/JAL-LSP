"""公開検索サービス (MCP・登録不要) を呼ぶ小さなクライアント.

「0件」と「取得失敗」を取り違えないよう、応答の形が想定と違えば必ず例外にする。
相手の負担にならないよう、全利用者あわせて同時4件まで。続けて失敗したら60秒休む。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request

MAX_PARALLEL = 4
USER_AGENT = "jal-lsp/2.0 (+https://github.com/OCW-1027/JAL-LSP)"


class ServiceError(RuntimeError):
    pass


class Service:
    def __init__(self, url: str, timeout: float = 25):
        self.url, self.timeout = url, timeout
        self._slots = threading.BoundedSemaphore(MAX_PARALLEL)
        self._lock = threading.Lock()
        self._fails, self._until = 0, 0.0

    @property
    def resting(self) -> bool:
        return time.time() < self._until

    def _once(self, tool: str, args: dict) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}}).encode()
        req = urllib.request.Request(self.url, body, {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18", "User-Agent": USER_AGENT})
        with self._slots, urllib.request.urlopen(req, timeout=self.timeout) as r:
            text = r.read().decode("utf-8")
        msg = None
        for line in text.splitlines():
            if line.startswith("data:"):
                m = json.loads(line[5:])
                if "result" in m or "error" in m:
                    msg = m
        msg = msg or json.loads(text)
        res = msg.get("result")
        if not res or res.get("isError"):
            raise ServiceError("service error")
        out = res.get("structuredContent") or json.loads(res["content"][0]["text"])
        return out.get("result", out) if isinstance(out.get("result", out), dict) else out

    def call(self, tool: str, args: dict, list_key: str, tries: int = 3) -> dict:
        """list_key の一覧が入った応答だけを成功とみなす."""
        for i in range(tries):
            if self.resting:
                raise ServiceError("resting")
            try:
                res = self._once(tool, args)
                if res.get("error") or not isinstance(res.get(list_key), list):
                    raise ServiceError(f"unexpected response: {str(res.get('error'))[:80]}")
                with self._lock:
                    self._fails = 0
                return res
            except Exception as e:
                with self._lock:
                    self._fails += 1
                    if self._fails >= 8 or getattr(e, "code", None) == 429:
                        self._fails, self._until = 0, time.time() + 60
                if i == tries - 1:
                    raise
                time.sleep(0.8 * (i + 1))
        raise ServiceError("unreachable")
