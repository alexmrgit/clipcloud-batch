"""A fake ClipCloud server and HTTP layer for tests."""
from __future__ import annotations

import io
import json
import re
import threading
import time
import uuid
from typing import Any, Callable

from clipcloud_batch.http import Response


def webp_bytes(color=(200, 80, 40)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, "WEBP")
    return buf.getvalue()


def jr(status: int, body: Any, headers: dict[str, str] | None = None) -> Response:
    return Response(status, json.dumps(body).encode(), headers or {})


class FakeHttp:
    """Routes requests to handler functions: handler(method, url, headers, body) -> Response or raises."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict, Any]] = []
        self.handlers: list[tuple[str, re.Pattern, Callable]] = []
        self._lock = threading.Lock()

    def on(self, method: str, pattern: str, fn: Callable) -> None:
        self.handlers.append((method, re.compile(pattern), fn))

    def request(self, method, url, headers=None, json_body=None, timeout=60):
        with self._lock:
            self.calls.append((method, url, dict(headers or {}), json_body))
        for m, pat, fn in self.handlers:
            if m == method and pat.search(url):
                return fn(method, url, headers or {}, json_body)
        return Response(404, b"not found")

    def count(self, method: str, pattern: str) -> int:
        p = re.compile(pattern)
        return sum(1 for m, u, _, b in self.calls if m == method and p.search(u)
                   and not (isinstance(b, dict) and b.get("check_cost")))


class FakeClipCloud:
    """Direct ClipCloud API with jobs that finish after `ready_after` checks."""

    def __init__(self, http: FakeHttp, base="https://clipcloud.test", ready_after=1, price=0.2):
        self.http = http
        self.base = base
        self.ready_after = ready_after
        self.price = price
        self.jobs: dict[str, dict[str, Any]] = {}
        self.censor_words = {"blood"}
        self.balance = 1000.0
        self.free = 25
        self.post_delay = 0.0
        self.in_flight = 0
        self.max_in_flight = 0
        self.lock = threading.Lock()
        self.png = webp_bytes()
        http.on("POST", r"/api/creation$", self.post)
        http.on("GET", r"/api/creation/", self.get)
        http.on("GET", r"/api/styles$", lambda *a: jr(200, {"success": True, "styles": [
            {"name": "HD-HQ", "width": 1024, "height": 1024, "isFree": True},
            {"name": "lowquality", "width": 512, "height": 512, "isFree": True}]}))
        http.on("GET", r"/api/users/mybalance$", lambda *a: jr(200, {"success": True, "balance": self.balance,
                                                                     "free_balance": self.free}))
        http.on("GET", r"/img/", self.img)
        http.on("GET", r"/html/", lambda *a: Response(200, b"<html>login</html>", {"Content-Type": "text/html"}))
        self.gone: set[str] = set()       # jobs that answer 500 (lost) until removed

    def img(self, method, url, headers, body):
        return Response(200, self.png, {"Content-Type": "image/webp"})

    def post(self, method, url, headers, body):
        if body.get("check_cost"):
            return jr(200, {"success": True, "cost": self.price * body.get("count", 1)})
        with self.lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.post_delay:
                time.sleep(self.post_delay)
            if body.get("styleName") not in ("HD-HQ", "lowquality"):
                return jr(400, {"success": False, "message": f"Style name '{body.get('styleName')}' is invalid"})
            cid = str(uuid.uuid4())
            self.jobs[cid] = {"body": body, "checks": 0}
            return jr(200, {"success": True, "creation_id": cid})
        finally:
            with self.lock:
                self.in_flight -= 1

    def get(self, method, url, headers, body):
        cid = url.rsplit("/", 1)[-1]
        job = self.jobs.get(cid)
        if job is None or cid in self.gone:
            return jr(500, {"success": False, "message": "Object reference not set to an instance of an object."})
        job["checks"] += 1
        if job["checks"] < self.ready_after:
            return jr(200, {"success": True, "status": "in_progress"})
        b = job["body"]
        n = b.get("count", 1)
        if any(w in b["prompt"] for w in self.censor_words):
            return jr(200, {"success": False, "message": "Error! All images was censored.", "censored": n})
        if "explode" in b["prompt"]:
            return jr(200, {"success": False, "message": "Generation failed"})
        kind = "html" if "htmlpage" in b["prompt"] else "img"
        return jr(200, {"success": True, "results": [f"{self.base}/{kind}/{cid}-{i}.webp" for i in range(n)],
                        "cost": self.price * n, "censored": 0})
