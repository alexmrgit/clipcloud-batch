"""Open the window with a pretend ClipCloud server: no key, no network, no cost.

    python tools/demo.py [--port 8765] [--app] [--slow SECONDS] [--free N] [--samples FOLDER] [--no-key]

Prompts with the word "blood" are blocked, with "explode" fail, with "vanish" get lost and with "maybe"
end uncertain, so every state can be seen. --samples: a folder of images to answer with.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import random
import re
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]


def picture(prompt: str, w: int, h: int, samples: list[Path]) -> bytes:
    from PIL import Image, ImageDraw, ImageFilter, ImageOps
    seed = int(hashlib.sha1(prompt.encode()).hexdigest()[:8], 16)
    rnd = random.Random(seed + random.randrange(1000))
    words = set(re.findall(r"[a-z]+", prompt.lower()))
    match = [p for p in samples if set(re.findall(r"[a-z]+", p.stem.lower())) & words]
    if match:
        im = ImageOps.fit(Image.open(rnd.choice(match)).convert("RGB"), (w, h))
    else:
        im = Image.new("RGB", (w, h), tuple(rnd.randrange(40, 200) for _ in range(3)))
        d = ImageDraw.Draw(im)
        for _ in range(9):
            x, y, r = rnd.randrange(w), rnd.randrange(h), rnd.randrange(w // 8, w // 2)
            d.ellipse((x - r, y - r, x + r, y + r), fill=tuple(rnd.randrange(40, 255) for _ in range(3)))
        im = im.filter(ImageFilter.GaussianBlur(w // 14))
    buf = io.BytesIO()
    im.save(buf, "WEBP", quality=88)
    return buf.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--app", action="store_true", help="the app window instead of the browser")
    ap.add_argument("--slow", type=float, default=12, help="about how long a job takes, seconds")
    ap.add_argument("--free", type=int, help="a free key with this many images left (default: $4.20 paid)")
    ap.add_argument("--samples")
    ap.add_argument("--no-key", action="store_true", help="start without a key; any clip-... key works")
    ap.add_argument("--config", help="settings folder (default: a new empty one)")
    a = ap.parse_args()
    os.environ["CLIPCLOUD_BATCH_CONFIG"] = a.config or tempfile.mkdtemp(prefix="clipcloud-batch-demo-")
    for k in ("CLIPCLOUD_API_KEY", "API_MARKET_KEY", "APIFY_TOKEN"):
        os.environ.pop(k, None)
    if not a.no_key:
        os.environ["CLIPCLOUD_API_KEY"] = "clip-demo"

    from clipcloud_batch import gui, routes
    from clipcloud_batch.http import MaybeSent, Response
    from fakes import jr

    samples = sorted(p for p in Path(a.samples).iterdir()
                     if p.suffix in (".webp", ".jpg", ".png")) if a.samples else []
    # credits per image from https://clipcloud.cliplabs.top/pricing/ (November 2026)
    credits = {"lowquality": .2, "standard-512": .3, "standard": .7, "smallHQ": .8, "standard-2": 1.7, "HD-HQ": 1.9,
               "standard-2-FullHD": 3.2, "FullHD-HQ-v": 3.4, "FullHD-HQ-h": 3.8, "photo-portrait": 1.8, "oldphoto": 2.3,
               "tilt-shift": 2.4, "photorealistic-1": 2.9, "photo-horizontal": 3.4, "illustration": .7,
               "neon-noir": .7, "graffiti": .8, "pop-art-512": 1.4, "aquarelle": 1.6, "baroque": 1.6,
               "neon-lines": 1.6, "pop-art": 1.9, "anime": 2.1, "pixel-art": 2.4, "HQ-512-768-v": .9,
               "HQ-768-512-h": .9, "HQ-832-448-h": .9, "HQ-832-640-h": 1, "HQ-1024-640-h": 1.1, "HQ-640-1024-v": 1.1,
               "HQ-1200-640-h": 1.5, "HQ-1280-720-h": 1.9, "HQ-1024-1920-v": 5, "HQ-4K-h": 5.8, "HQ-1920-1024-h": 6.3}
    jobs: dict[str, dict] = {}
    state = {"balance": 0 if a.free is not None else 1680.0, "free": a.free if a.free is not None else 25}
    lock = threading.Lock()

    class Http:
        def request(self, method, url, headers=None, json_body=None, timeout=60):
            path = url.split("clipai.pro", 1)[-1]
            time.sleep(random.uniform(0.05, 0.25))
            if path == "/api/styles":
                return jr(200, {"success": True, "styles": [{"name": k, "width": w, "height": h}
                                                            for k, (_, w, h) in routes.KNOWN_STYLES.items()]})
            if path == "/api/users/mybalance":
                return jr(200, {"balance": state["balance"], "free_balance": state["free"]})
            if method == "POST":
                b = json_body
                n, price = b.get("count", 1), credits[b["styleName"]]
                if b.get("check_cost"):
                    return jr(200, {"success": True, "cost": price * n})
                time.sleep(random.uniform(0.3, 1))
                if "maybe" in b["prompt"]:
                    raise MaybeSent("The read operation timed out")
                with lock:
                    if state["balance"] >= price * n:
                        state["balance"] -= price * n
                        free = 0
                    elif state["free"] >= n:
                        state["free"] -= n
                        free = n
                    else:
                        return jr(400, {"success": False, "message": "Not enough balance"})
                cid = str(uuid.uuid4())
                jobs[cid] = {"b": b, "at": time.time() + a.slow * random.uniform(0.5, 1.8), "cost": price * n,
                             "free": free}
                return jr(200, {"success": True, "creation_id": cid})
            if path.startswith("/api/creation/"):
                job = jobs.get(path.rsplit("/", 1)[-1])
                if not job or "vanish" in job["b"]["prompt"]:
                    return jr(500, {"message": "Object reference not set to an instance of an object."})
                if time.time() < job["at"]:
                    return jr(200, {"success": True, "status": "in_progress"})
                p, n = job["b"]["prompt"], job["b"].get("count", 1)
                if "blood" in p:
                    return jr(200, {"success": False, "message": "Error! All images was censored.", "censored": n})
                if "explode" in p:
                    return jr(200, {"success": False, "message": "Generation failed"})
                cid = path.rsplit("/", 1)[-1]
                return jr(200, {"success": True, "results": [f"https://demo.clipai.pro/img/{cid}/{i}" for i in range(n)],
                                "cost": 0 if job["free"] else job["cost"], "free_cost": job["free"], "censored": 0})
            if path.startswith("/img/"):
                b = jobs[path.split("/")[2]]["b"]
                _, w, h = routes.KNOWN_STYLES[b["styleName"]]
                return Response(200, picture(b["prompt"], w, h, samples), {"Content-Type": "image/webp"})
            return Response(404, b"not found")

    http = Http()
    gui.make_route = lambda name, key, soft_id=None: routes.make_route(name, key, soft_id=soft_id, http=http)
    routes.DirectRoute.poll_interval = 2.0
    if a.app:
        from clipcloud_batch.desktop import main as app_main
        return app_main([])
    return gui.serve(port=a.port, open_browser=False)


if __name__ == "__main__":
    sys.exit(main())
