"""公開検索サービス (MCP・登録不要) を呼ぶ小さなクライアント.

「0件」と「取得失敗」を取り違えないよう、応答の形が想定と違えば必ず例外にする。
相手の負担にならないよう、全利用者あわせて同時4件まで。続けて失敗したら少し休む。
接続を断られた (401/403) 場合は再試行せず10分休む。
"""
from __future__ import annotations

import json
import random
import re
import threading
import time
import urllib.request

MAX_PARALLEL = 4
USER_AGENT = "jal-lsp/2.0 (+https://github.com/OCW-1027/JAL-LSP)"


class ServiceError(RuntimeError):
    pass


class Service:
    def __init__(self, url: str, timeout: float = 25, parallel: int = MAX_PARALLEL):
        self.url, self.timeout = url, timeout
        self._slots = threading.BoundedSemaphore(parallel)
        self._lock = threading.Lock()
        self._fails, self._until = 0, 0.0
        self.last_error = ""
        self.refused = False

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
            raise ServiceError("service error: " + str(res or msg.get("error"))[:160])
        out = res.get("structuredContent") or json.loads(res["content"][0]["text"])
        return out.get("result", out) if isinstance(out.get("result", out), dict) else out

    def call(self, tool: str, args: dict, list_key: str, tries: int = 3, busy_tries: int = 8) -> dict:
        """list_key の一覧が入った応答だけを成功とみなす.

        「混雑中・○秒後に」の案内は失敗に数えず、案内どおり待ってから取り直す。"""
        fails = busy = 0
        while True:
            if self.resting:
                raise ServiceError("resting")
            try:
                res = self._once(tool, args)
                if res.get("error") or not isinstance(res.get(list_key), list):
                    raise ServiceError(f"unexpected response: {str(res.get('error'))[:80]}")
                with self._lock:
                    self._fails, self.refused = 0, False
                return res
            except Exception as e:
                m = re.search(r"again in (\d+) second", str(e))
                if m and busy < busy_tries:
                    busy += 1
                    time.sleep(min(int(m.group(1)), 15) + random.uniform(0.3, 1.5))
                    continue
                code = getattr(e, "code", None)
                fails += 1
                with self._lock:
                    self._fails += 1
                    self.last_error = repr(e)[:200]
                    if code in (401, 403):
                        self.refused, self._until = True, time.time() + 600
                    elif code == 429:
                        self._until = time.time() + 30
                    elif self._fails >= 12:
                        self._fails, self._until = 0, time.time() + 20
                if fails >= tries or code in (401, 403, 429):
                    raise
                time.sleep(0.8 * fails)
