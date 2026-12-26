"""Payment routes: the same job sent through ClipCloud directly, api.market or Apify.

Every route answers the same questions: start a job (once), check it, download a file,
price per image, and (where the route has it) the balance.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlparse

from .http import Http, MaybeSent, NotSent, Response

CREDIT_USD = 0.0025          # 1 ClipCloud credit
DIRECT_BASE = "https://clipcloud.clipai.pro"
APIMARKET_BASE = "https://prod.api.market/api/v1/cliplabs/clipcloud"
APIFY_BASE = "https://api.apify.com"
APIFY_ACTOR = "cliplabs~clipcloud-image-generator"


def soft_id_from_env() -> int | None:
    """Optional ClipCloud developer id (soft_id) from CLIPCLOUD_SOFT_ID. Not sent unless set."""
    raw = (os.environ.get("CLIPCLOUD_SOFT_ID") or "").strip()
    return int(raw) if raw.isdigit() else None

BLOCKED = "All images were blocked by the content filter."

# ClipCloud styles with their size and price tier (the tiers are the charge events of the Apify actor).
# Used where the live list cannot be read: the Apify route has no ClipCloud key.
KNOWN_STYLES: dict[str, tuple[str, int, int]] = {
    "lowquality": ("image-draft", 512, 512), "standard-512": ("image-draft", 512, 512),
    "standard": ("image-basic", 1024, 1024), "smallHQ": ("image-basic", 512, 512),
    "graffiti": ("image-basic", 1216, 832), "illustration": ("image-basic", 1024, 1024),
    "neon-noir": ("image-basic", 1024, 1024), "HQ-768-512-h": ("image-basic", 768, 512),
    "HQ-832-448-h": ("image-basic", 832, 448), "HQ-832-640-h": ("image-basic", 832, 640),
    "HQ-1024-640-h": ("image-basic", 1024, 640), "HQ-512-768-v": ("image-basic", 512, 768),
    "HQ-640-1024-v": ("image-basic", 640, 1024), "HD-HQ": ("image-hd", 1024, 1024),
    "standard-2": ("image-hd", 1280, 832), "aquarelle": ("image-hd", 1024, 1024),
    "pop-art": ("image-hd", 1024, 1024), "pop-art-512": ("image-hd", 512, 512),
    "neon-lines": ("image-hd", 1152, 896), "photo-portrait": ("image-hd", 1152, 896),
    "anime": ("image-hd", 1024, 1024), "baroque": ("image-hd", 1024, 1024),
    "HQ-1200-640-h": ("image-hd", 1216, 640), "HQ-1280-720-h": ("image-hd", 1280, 768),
    "oldphoto": ("image-hd-plus", 1024, 1024), "pixel-art": ("image-hd-plus", 1024, 1024),
    "tilt-shift": ("image-hd-plus", 1024, 1024), "photorealistic-1": ("image-hd-plus", 1280, 1024),
    "FullHD-HQ-h": ("image-fullhd", 1536, 1024), "FullHD-HQ-v": ("image-fullhd", 1024, 1536),
    "standard-2-FullHD": ("image-fullhd", 1536, 1024), "photo-horizontal": ("image-fullhd", 2560, 1408),
    "HQ-4K-h": ("image-4k", 3840, 2048), "HQ-1920-1024-h": ("image-4k", 1920, 1024),
    "HQ-1024-1920-v": ("image-4k", 1024, 1920),
}
PRICE_CHECKS = 3             # price checks at the same time: ClipCloud refuses some of them at about 8
EVENTS_RETRY = 10            # seconds before unread Apify prices are asked again
POST_TIMEOUT = 60            # under load ClipCloud may hold a POST for 18-35 s


class RouteError(Exception):
    pass


class Rejected(RouteError):
    """The server refused the job. Nothing was started or charged."""

    def __init__(self, message: str, out_of_balance: bool = False, bad_key: bool = False):
        super().__init__(message)
        self.out_of_balance = out_of_balance
        self.bad_key = bad_key


class AuthError(RouteError):
    """The key or token was not accepted."""


class Busy(RouteError):
    """The route said it did not start the job and asks to try again later. Safe to resend."""

    def __init__(self, message: str, retry_after: float = 60):
        super().__init__(message)
        self.retry_after = retry_after


class Uncertain(RouteError):
    """The job may or may not have started (and may be charged). Never resend automatically."""


@dataclass
class Submitted:
    remote_id: str
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Poll:
    state: str                         # running | done | censored | failed | lost | auth
    urls: list[str] = field(default_factory=list)
    cost_usd: float | None = None
    free_images: int | None = None
    censored: int = 0
    message: str = ""
    retry_after: float = 0.0           # the server asked to wait this long before the next check


def _msg(res: Response, default: str = "") -> str:
    data = res.json()
    if isinstance(data, dict):
        err = data.get("error")
        m = data.get("message") or (err.get("message") if isinstance(err, dict) else err)
        if m:
            return str(m)[:300]
    text = res.body[:200].decode("utf-8", "replace").strip()
    return text or default or f"HTTP {res.status}"


def _retry_after(res: Response, default: float = 60) -> float:
    try:
        return max(1.0, float(res.header("Retry-After") or default))
    except ValueError:
        return default


_BALANCE_WORDS = ("balance", "not enough", "insufficient", "top up", "free generations")


class Route:
    name = "route"
    label = "Route"
    poll_interval = 30.0               # seconds between checks of one job
    supports_soft_id = False
    lost_after = 5                     # error answers in a row before a job is reported (not resent)

    def __init__(self, http: Http | None = None):
        self.http = http or Http()
        self._prices: dict[str, float | None] = {}
        self._price_gate = threading.Semaphore(PRICE_CHECKS)

    # --- to implement -------------------------------------------------------------------
    def submit(self, prompt: str, style: str, count: int = 1, negative: str = "") -> Submitted:
        raise NotImplementedError

    def poll(self, remote_id: str, extra: dict[str, Any]) -> Poll:
        raise NotImplementedError

    def styles(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def price_usd(self, style: str) -> float | None:
        """Price of one image of this style in US dollars, or None if the route cannot tell.
        Busy: the server refused the question, ask again in a moment."""
        return None

    def per_job_usd(self) -> float:
        """A fixed price per request on top of the images (an Apify run start)."""
        return 0.0

    def check(self) -> None:
        """Raise AuthError if the key is not accepted, RouteError if the service cannot be reached."""
        self.styles()

    def balance(self) -> dict[str, Any] | None:
        """{"usd": paid balance, "free_left": free images left today} or None."""
        return None

    # --- shared -------------------------------------------------------------------------
    def _get(self, url: str, headers: dict[str, str] | None = None, timeout: float = 60) -> Response:
        """A GET for information (styles, balance). Network problems become a RouteError with a plain
        message; a wrong key says so."""
        try:
            res = self.http.request("GET", url, headers or {}, timeout=timeout)
        except (NotSent, MaybeSent) as e:
            raise RouteError(f"Cannot reach {urlparse(url).hostname}: {e}. Check the internet connection.") from e
        if res.status in (401, 403):
            raise AuthError(f"The {self.label} was not accepted: {_msg(res)}")
        return res

    def download_headers(self, url: str) -> dict[str, str]:
        return {}

    def download(self, url: str) -> bytes:
        last = ""
        for attempt in range(3):
            try:
                res = self.http.request("GET", url, headers=self.download_headers(url), timeout=120)
            except (NotSent, MaybeSent) as e:          # a download is free: try again
                last = str(e)
                time.sleep(2 * (attempt + 1) if self.poll_interval else 0)
                continue
            if res.ok and res.body:
                return res.body
            last = f"HTTP {res.status}" + (" (the link has expired)" if res.status == 404 else "")
            if res.status == 404:
                break
        raise RouteError(f"Image download failed: {last}")


class DirectRoute(Route):
    """ClipCloud API with a clip-... key."""
    name = "direct"
    label = "ClipCloud key"
    supports_soft_id = True

    def __init__(self, key: str, base: str = DIRECT_BASE, soft_id: int | None = None,
                 http: Http | None = None):
        super().__init__(http)
        key = (key or "").strip()
        if key and not key.startswith("clip-"):
            raise RouteError("A ClipCloud key starts with clip-. For api.market or Apify choose that route.")
        if not key:
            raise RouteError("No ClipCloud key. Get a free one (25 images a day) at "
                             "https://clipcloud.cliplabs.top/panel/ or in @clipcloudbot, then set "
                             "CLIPCLOUD_API_KEY or pass --key-file.")
        self.key = key.strip()
        self.base = base.rstrip("/")
        self.soft_id = soft_id
        self._gone: dict[str, int] = {}

    def _h(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.key}

    def submit(self, prompt, style, count=1, negative=""):
        body: dict[str, Any] = {"prompt": prompt, "styleName": style, "count": count}
        if negative:
            body["negative_prompt"] = negative
        if self.soft_id is not None:
            body["soft_id"] = self.soft_id
        try:
            res = self.http.request("POST", self.base + "/api/creation", self._h(), body, POST_TIMEOUT)
        except NotSent as e:
            raise Busy(f"Could not connect to ClipCloud: {e}", 30) from e
        except MaybeSent as e:
            raise Uncertain(f"No answer from ClipCloud after sending ({e}). "
                            "The job may have started.") from e
        data = res.json() if isinstance(res.json(), dict) else {}
        if res.ok and data.get("success") and data.get("creation_id"):
            return Submitted(str(data["creation_id"]))
        msg = _msg(res)
        if res.status == 429:          # too many requests: refused before anything started
            raise Busy(f"ClipCloud asks to slow down: {msg}", _retry_after(res, 30))
        if res.status in (400, 401, 403, 404, 415, 422):
            low = msg.lower()
            raise Rejected(msg, out_of_balance=any(w in low for w in _BALANCE_WORDS),
                           bad_key=res.status in (401, 403) or "api key" in low or "authorization" in low)
        raise Uncertain(f"ClipCloud answered {res.status}: {msg}. The job may have started.")

    def poll(self, remote_id, extra):
        try:
            res = self.http.request("GET", self.base + "/api/creation/" + quote(remote_id, safe=""),
                                    self._h(), timeout=60)
        except (NotSent, MaybeSent) as e:
            return Poll("running", message=f"network: {e}")
        if res.status in (429, 502, 503, 504):
            return Poll("running", message=f"HTTP {res.status}",
                        retry_after=_retry_after(res, 0) if res.header("Retry-After") else 0.0)
        if res.status in (401, 403):
            return Poll("auth", message=f"The ClipCloud key was not accepted: {_msg(res)}")
        data = res.json() if isinstance(res.json(), dict) else {}
        if res.status in (404, 500):
            # unknown id or a server error. It does not prove the job is gone: after a few answers in a
            # row the row is reported, and checking it again later is free.
            n = self._gone[remote_id] = self._gone.get(remote_id, 0) + 1
            if n >= self.lost_after:
                return Poll("lost", message=f"ClipCloud answered with an error {n} times ({res.status}: "
                                            f"{_msg(res)}). The job may still finish.")
            return Poll("running", message=f"HTTP {res.status}")
        self._gone.pop(remote_id, None)
        if res.status == 400:
            return Poll("failed", message=_msg(res))
        if not res.ok:
            return Poll("running", message=f"HTTP {res.status}")
        cost = data.get("cost")
        cost_usd = round(float(cost) * CREDIT_USD, 6) if isinstance(cost, (int, float)) else None
        free = data.get("free_cost") if isinstance(data.get("free_cost"), (int, float)) else None
        censored = int(data.get("censored") or 0) if isinstance(data.get("censored"), (int, float)) else 0
        if isinstance(data.get("results"), list):
            urls = [u for u in data["results"] if isinstance(u, str)]
            return Poll("done", urls, cost_usd, free, censored)
        if data.get("success") is False and data.get("status") != "in_progress":
            if censored > 0:
                return Poll("censored", [], 0.0, 0, censored, BLOCKED)
            return Poll("failed", message=_msg(res, "The job failed"))
        return Poll("running")

    def styles(self):
        res = self._get(self.base + "/api/styles", self._h())
        data = res.json()
        if not res.ok or not isinstance(data, dict):
            raise RouteError(f"Could not get styles: {_msg(res)}")
        return [s for s in data.get("styles", []) if isinstance(s, dict) and s.get("name")]

    def price_usd(self, style):
        with self._price_gate:              # shared by every plan and price list asked at the moment
            if style in self._prices:
                return self._prices[style]
            body = {"prompt": "price check", "styleName": style, "count": 1, "check_cost": True}
            try:
                res = self.http.request("POST", self.base + "/api/creation", self._h(), body, POST_TIMEOUT)
            except (NotSent, MaybeSent) as e:      # check_cost never starts a job: safe to ask again later
                raise RouteError(f"Could not get the price: {e}") from e
            data = res.json() if isinstance(res.json(), dict) else {}
            if not res.ok or not isinstance(data.get("cost"), (int, float)):
                msg = _msg(res)
                text = f"Could not get the price of {style}: {msg}"
                if res.status in (401, 403):
                    raise AuthError(text)
                if "is invalid" in msg:        # an unknown style: asking again gives the same answer
                    raise RouteError(text)
                raise Busy(text)
            self._prices[style] = round(float(data["cost"]) * CREDIT_USD, 6)
            return self._prices[style]

    def balance(self):
        res = self._get(self.base + "/api/users/mybalance", self._h())
        data = res.json() if isinstance(res.json(), dict) else {}
        if not res.ok:
            raise RouteError(f"Could not get the balance: {_msg(res)}")
        return {"usd": round(float(data.get("balance") or 0) * CREDIT_USD, 4),
                "free_left": int(data.get("free_balance") or 0)}


class ApiMarketRoute(Route):
    """ClipCloud through api.market (pay per image on api.market)."""
    name = "apimarket"
    label = "api.market key"
    poll_interval = 0.0                # each check already waits up to 110 s on the server

    def __init__(self, key: str, base: str = APIMARKET_BASE, http: Http | None = None, wait: int = 110):
        super().__init__(http)
        if not key:
            raise RouteError("No api.market key. Copy it from your api.market dashboard, then set API_MARKET_KEY "
                             "or pass --key-file.")
        self.key = key.strip()
        self.base = base.rstrip("/")
        self.wait = wait
        self._gone: dict[str, int] = {}
        self._list_lock = threading.Lock()

    def _h(self):
        return {"x-api-market-key": self.key}

    def submit(self, prompt, style, count=1, negative=""):
        body: dict[str, Any] = {"prompt": prompt, "styleName": style, "count": count}
        if negative:
            body["negative_prompt"] = negative
        try:
            res = self.http.request("POST", self.base + "/api/creation", self._h(), body, POST_TIMEOUT)
        except NotSent as e:
            raise Busy(f"Could not connect to api.market: {e}", 30) from e
        except MaybeSent as e:
            raise Uncertain(f"No answer from api.market after sending ({e}). The job may have started.") from e
        data = res.json() if isinstance(res.json(), dict) else {}
        if res.ok and data.get("creation_id"):
            return Submitted(str(data["creation_id"]), {"usd": data.get("usd")})
        msg = _msg(res)
        # 503 with Retry-After from the ClipLabs proxy and 429 from the api.market gateway both
        # mean the job was not started and nothing was charged.
        if res.status == 503:          # the ClipLabs proxy answers 503 only when it started nothing
            raise Busy(msg, _retry_after(res))
        if res.status == 429:
            raise Busy(msg, _retry_after(res, 10))
        if res.status in (400, 401, 402, 403, 404, 415, 422):
            low = msg.lower()
            bad_key = res.status in (401, 403) or "api-market-key" in low or "api key" in low
            if bad_key:
                msg = "Check your api.market key. " + msg
            raise Rejected(msg, out_of_balance=res.status == 402 or any(w in low for w in _BALANCE_WORDS),
                           bad_key=bad_key)
        raise Uncertain(f"api.market answered {res.status}: {msg}. The job may have started.")

    def poll(self, remote_id, extra):
        url = f"{self.base}/api/creation/{quote(remote_id, safe='')}?wait={self.wait}"
        try:
            res = self.http.request("GET", url, self._h(), timeout=self.wait + 10)
        except (NotSent, MaybeSent) as e:
            return Poll("running", message=f"network: {e}")
        if res.status in (429, 502, 503, 504):
            return Poll("running", message=f"HTTP {res.status}",
                        retry_after=_retry_after(res, 0) if res.header("Retry-After") else 0.0)
        if res.status in (401, 403) or (res.status == 400 and "key" in _msg(res).lower()):
            return Poll("auth", message="Check your api.market key. " + _msg(res))
        if res.status == 404:
            n = self._gone[remote_id] = self._gone.get(remote_id, 0) + 1
            if n >= self.lost_after:
                return Poll("lost", message=_msg(res, "Not found or expired") + " The job may still finish.")
            return Poll("running", message="HTTP 404")
        if not res.ok:
            return Poll("running", message=f"HTTP {res.status}")
        self._gone.pop(remote_id, None)
        data = res.json() if isinstance(res.json(), dict) else {}
        status = data.get("status")
        usd = data.get("usd") if isinstance(data.get("usd"), (int, float)) else None
        censored = int(data.get("censored") or 0) if isinstance(data.get("censored"), (int, float)) else 0
        if status == "succeeded" or isinstance(data.get("results"), list) and status != "failed":
            urls = [u for u in data.get("results") or [] if isinstance(u, str)]
            return Poll("done", urls, usd, None, censored)
        if status == "failed":
            if censored > 0:
                return Poll("censored", [], usd or 0.0, None, censored, BLOCKED)
            return Poll("failed", message=_msg(res, "The job failed"))
        return Poll("running")

    def styles(self):
        res = self._get(self.base + "/api/styles", self._h())
        data = res.json()
        if not res.ok or not isinstance(data, dict):
            raise RouteError(f"Could not get styles: {_msg(res)}")
        out = [s for s in data.get("styles", []) if isinstance(s, dict) and s.get("name")]
        # in one step: another thread must not see half of the list
        self._prices = {s["name"]: float(s["usd_per_image"]) for s in out
                        if isinstance(s.get("usd_per_image"), (int, float))}
        return out

    def price_usd(self, style):
        with self._list_lock:               # one request for the list, not one per style
            if not self._prices:
                self.styles()
            return self._prices.get(style)


class ApifyRoute(Route):
    """ClipCloud through the Apify actor (pay with Apify credits)."""
    name = "apify"
    label = "Apify token"
    poll_interval = 0.0                # each check already waits up to 60 s on Apify

    def __init__(self, token: str, actor: str = APIFY_ACTOR, base: str = APIFY_BASE, http: Http | None = None):
        super().__init__(http)
        if not token:
            raise RouteError("No Apify token. Copy it from Apify Console > Settings > API & Integrations, then set "
                             "APIFY_TOKEN or pass --key-file.")
        self.token = token.strip()
        self.actor = actor.replace("/", "~")
        self.base = base.rstrip("/")
        self._gone: dict[str, int] = {}
        self._events: dict[str, float] = {}
        self._events_failed = float("-inf")  # when the prices could not be read
        self._events_lock = threading.Lock()

    def _h(self):
        return {"Authorization": "Bearer " + self.token}

    def submit(self, prompt, style, count=1, negative=""):
        body: dict[str, Any] = {"prompt": prompt, "styleName": style, "count": count}
        if negative:
            body["negativePrompt"] = negative
        url = f"{self.base}/v2/acts/{self.actor}/runs"
        try:
            res = self.http.request("POST", url, self._h(), body, POST_TIMEOUT)
        except NotSent as e:
            raise Busy(f"Could not connect to Apify: {e}", 30) from e
        except MaybeSent as e:
            raise Uncertain(f"No answer from Apify after sending ({e}). A run may have started.") from e
        data = (res.json() or {}).get("data") if isinstance(res.json(), dict) else None
        if res.ok and isinstance(data, dict) and data.get("id"):
            return Submitted(str(data["id"]), {"dataset": data.get("defaultDatasetId")})
        msg = _msg(res)
        if res.status == 429:
            raise Busy(msg, _retry_after(res, 10))
        if res.status in (400, 401, 402, 403, 404):
            low = msg.lower()
            raise Rejected(msg, out_of_balance=res.status == 402 or "credit" in low or "limit" in low,
                           bad_key=res.status == 401)
        raise Uncertain(f"Apify answered {res.status}: {msg}. A run may have started.")

    def poll(self, remote_id, extra):
        try:
            res = self.http.request("GET", f"{self.base}/v2/actor-runs/{quote(remote_id, safe='')}?waitForFinish=60",
                                    self._h(), timeout=75)
        except (NotSent, MaybeSent) as e:
            return Poll("running", message=f"network: {e}")
        if res.status in (401, 403):
            return Poll("auth", message=f"The Apify token was not accepted: {_msg(res)}")
        if res.status == 404:
            n = self._gone[remote_id] = self._gone.get(remote_id, 0) + 1
            if n >= self.lost_after:
                return Poll("lost", message="Apify does not find this run. It may still finish.")
            return Poll("running", message="HTTP 404")
        if not res.ok:
            return Poll("running", message=f"HTTP {res.status}")
        self._gone.pop(remote_id, None)
        run = (res.json() or {}).get("data") or {}
        status = run.get("status")
        if status in ("READY", "RUNNING", "TIMING-OUT", "ABORTING", None):
            return Poll("running")
        cost = _apify_cost(run)
        if status != "SUCCEEDED":
            return Poll("failed", cost_usd=cost, message=f"Apify run {status}: {run.get('statusMessage') or ''}".strip())
        dataset = extra.get("dataset") or run.get("defaultDatasetId")
        try:
            res = self.http.request("GET", f"{self.base}/v2/datasets/{dataset}/items?clean=true&format=json",
                                    self._h(), timeout=60)
        except (NotSent, MaybeSent) as e:
            return Poll("running", message=f"network: {e}")
        items = res.json() if res.ok else None
        if not isinstance(items, list):
            return Poll("running", message=f"dataset HTTP {res.status}")
        urls, errors, censored = [], [], 0
        for it in items:
            if not isinstance(it, dict):
                continue
            img = it.get("image") if isinstance(it.get("image"), dict) else {}
            if it.get("status") == "succeeded" and img.get("url"):
                urls.append(img["url"])
            elif it.get("status") == "failed":
                err = it.get("error") if isinstance(it.get("error"), dict) else {"message": str(it.get("error"))}
                text = " ".join(str(v) for v in err.values()).lower()
                if "censor" in text or "content filter" in text or "blocked" in text:
                    censored += 1
                errors.append(str(err.get("message") or err.get("type") or "failed"))
        if urls:
            return Poll("done", urls, cost, None, censored)
        if censored:
            return Poll("censored", [], cost, None, censored, errors[0] if errors else "All images were blocked")
        return Poll("failed", cost_usd=cost, message="; ".join(errors[:2]) or "The run gave no images")

    def download_headers(self, url):
        host = urlparse(url).hostname or ""
        # the token goes only to Apify itself, never to another host
        if host == "apify.com" or host.endswith(".apify.com"):
            return self._h()
        return {}

    def styles(self):
        """The actor takes the ClipCloud style names. They come with the package: reading the live list
        needs a ClipCloud key, which an Apify user does not have."""
        return [{"name": k, "width": w, "height": h, "tier": t} for k, (t, w, h) in KNOWN_STYLES.items()]

    def check(self):
        res = self._get(f"{self.base}/v2/users/me", self._h(), timeout=30)
        if not res.ok:
            raise RouteError(f"Could not check the Apify token: {_msg(res)}")

    def _prices_per_event(self) -> dict[str, float]:
        with self._events_lock:             # prices are asked from several threads at once
            # a failed read is not kept: the prices would stay unknown until the program is closed
            if not self._events and time.monotonic() - self._events_failed > EVENTS_RETRY:
                self._events = self._read_events()
                self._events_failed = float("-inf") if self._events else time.monotonic()
            return self._events

    def _read_events(self) -> dict[str, float]:
        """Price per charge event of the actor's pricing in force now, {} if it cannot be read."""
        try:
            res = self.http.request("GET", f"{self.base}/v2/acts/{self.actor}", self._h(), timeout=30)
            info = ((res.json() or {}).get("data") or {}).get("pricingInfos") or []
            current = _current_pricing(info)
            events = (current.get("pricingPerEvent") or {}).get("actorChargeEvents") or {}
            out = {}
            for name, ev in events.items():
                price = _event_price(ev)
                if price is not None:
                    out[name] = price
            return out
        except (NotSent, MaybeSent, AttributeError, TypeError, ValueError):
            return {}

    def price_usd(self, style):
        """One image: the style's tier event, plus its "-start" event where the actor has one."""
        events = self._prices_per_event()
        tier = KNOWN_STYLES.get(style, ("",))[0]
        if tier == "image-hd-plus" and tier not in events:      # older actor versions: HD price
            tier = "image-hd"
        if tier not in events:
            return None
        return round(events[tier] + events.get(tier + "-start", 0.0), 6)

    def per_job_usd(self):
        return self._prices_per_event().get("apify-actor-start", 0.0)


def _event_price(ev: Any) -> float | None:
    """The event price in USD. With Store tier discounts Apify lists only tiered prices: then the
    price of the FREE tier (the one most users pay) is used."""
    if not isinstance(ev, dict):
        return None
    if isinstance(ev.get("eventPriceUsd"), (int, float)):
        return float(ev["eventPriceUsd"])
    tiered = ev.get("eventTieredPricingUsd")
    if isinstance(tiered, dict):
        free = tiered.get("FREE")
        price = free.get("tieredEventPriceUsd") if isinstance(free, dict) else None
        if isinstance(price, (int, float)):
            return float(price)
    return None


def _current_pricing(infos: list[Any]) -> dict[str, Any]:
    """The newest pricing entry that has already started (Apify lists future price changes too)."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    best, best_at = {}, None
    for i, info in enumerate(infos):
        if not isinstance(info, dict):
            continue
        raw = info.get("startedAt")
        try:
            at = datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
        except ValueError:
            at = None
        if at is not None and at > now:
            continue
        key = at or datetime.min.replace(tzinfo=timezone.utc)
        if best_at is None or key >= best_at:
            best, best_at = info, key
    return best


def _apify_cost(run: dict[str, Any]) -> float | None:
    counts = run.get("chargedEventCounts")
    events = ((run.get("pricingInfo") or {}).get("pricingPerEvent") or {}).get("actorChargeEvents") or {}
    if isinstance(counts, dict) and events:
        total = 0.0
        for name, n in counts.items():
            price = _event_price(events.get(name) or {})
            if isinstance(price, (int, float)) and isinstance(n, (int, float)):
                total += price * n
        return round(total, 6)
    return None


ROUTES = {
    "direct": ("ClipCloud key (CLIPCLOUD_API_KEY)", "CLIPCLOUD_API_KEY"),
    "apimarket": ("api.market key (API_MARKET_KEY)", "API_MARKET_KEY"),
    "apify": ("Apify token (APIFY_TOKEN)", "APIFY_TOKEN"),
    "rapidapi": ("RapidAPI (not available yet)", "RAPIDAPI_KEY"),
}


def make_route(name: str, key: str, soft_id: int | None = None, http: Http | None = None,
               base: str | None = None) -> Route:
    if name == "direct":
        # CLIPCLOUD_BASE_URL: another address, for example the mirror https://clipcloud-rumirror.clipai.pro
        return DirectRoute(key, base or os.environ.get("CLIPCLOUD_BASE_URL") or DIRECT_BASE, soft_id=soft_id,
                           http=http)
    if name == "apimarket":
        return ApiMarketRoute(key, base or APIMARKET_BASE, http=http)
    if name == "apify":
        return ApifyRoute(key, base=base or APIFY_BASE, http=http)
    if name == "rapidapi":
        raise RouteError("The RapidAPI route is not available yet. Use direct, apimarket or apify.")
    raise RouteError(f"Unknown route {name!r}. Use direct, apimarket or apify.")
