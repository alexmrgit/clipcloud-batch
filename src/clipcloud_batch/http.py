"""Small HTTP layer on the standard library.

The one thing it must get right: tell "the request surely did not leave this computer"
(safe to send again) apart from "it may have reached the server" (never send a POST again).
"""
from __future__ import annotations

import http.client
import json
import socket
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from . import __version__

USER_AGENT = f"clipcloud-batch/{__version__}"


class NotSent(Exception):
    """The connection failed before the request went out. Sending it again is safe."""


class MaybeSent(Exception):
    """The request may have reached the server (timeout or broken connection after sending)."""


@dataclass
class Response:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def header(self, name: str) -> str | None:
        name = name.lower()
        for k, v in self.headers.items():
            if k.lower() == name:
                return v
        return None


_ssl_context: ssl.SSLContext | None = None


def ssl_context() -> ssl.SSLContext:
    """The certificates of the system plus the ones from certifi. A Python from python.org on a Mac and
    the packaged app have no certificates of their own, so every https request would fail."""
    global _ssl_context
    if _ssl_context is None:
        ctx = ssl.create_default_context()
        try:
            import certifi
            ctx.load_verify_locations(certifi.where())
        except (ImportError, OSError):
            pass
        _ssl_context = ctx
    return _ssl_context


_NOT_SENT_REASONS = (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)


class Http:
    """Sends one request. Tests replace this with a fake that has the same `request` method."""

    def request(self, method: str, url: str, headers: dict[str, str] | None = None,
                json_body: Any = None, timeout: float = 60) -> Response:
        hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, */*"}
        hdrs.update(headers or {})
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as res:
                return Response(res.status, res.read(), dict(res.headers.items()))
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except OSError:
                body = b""
            return Response(e.code, body, dict(e.headers.items()) if e.headers else {})
        except urllib.error.URLError as e:
            # urllib wraps errors from connecting and sending. Only a refused connection, a failed
            # DNS lookup or a bad certificate prove the server never saw the request.
            # A proxy that refused the CONNECT ("Tunnel connection failed: 403") never passed it on.
            if isinstance(e.reason, _NOT_SENT_REASONS) or "Tunnel connection failed" in str(e.reason):
                raise NotSent(str(e.reason)) from e
            raise MaybeSent(str(e.reason)) from e
        except (TimeoutError, ConnectionError, OSError, http.client.HTTPException) as e:
            raise MaybeSent(str(e) or type(e).__name__) from e
