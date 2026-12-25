"""Check a built app: start it, use the window server the way the page does, quit.

    python tools/smoke.py "dist/ClipCloud Batch.app/Contents/MacOS/ClipCloud Batch"
"""
import base64
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def main() -> int:
    exe = os.path.abspath(sys.argv[1])
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "CLIPCLOUD_BATCH_CONFIG": tempfile.mkdtemp()}
    for k in ("CLIPCLOUD_API_KEY", "API_MARKET_KEY", "APIFY_TOKEN"):
        env.pop(k, None)
    p = subprocess.Popen([exe, "gui", "--port", str(port), "--no-browser"], env=env)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            try:
                page = urllib.request.urlopen(base + "/", timeout=5).read().decode()
                break
            except OSError:
                if p.poll() is not None:
                    raise SystemExit(f"The app ended with code {p.returncode}")
                time.sleep(0.5)
        else:
            raise SystemExit("The app did not answer in a minute")
        token = re.search(r'name="token" content="([^"]+)"', page).group(1)

        def post(path, body=None):
            req = urllib.request.Request(base + path, json.dumps(body or {}).encode(),
                                         {"X-Token": token, "Content-Type": "application/json"})
            try:
                return json.loads(urllib.request.urlopen(req, timeout=90).read())
            except urllib.error.HTTPError as e:
                return json.loads(e.read())

        for path in ("/app.js", "/style.css", "/icon.png", "/styles/HD-HQ.webp"):
            assert urllib.request.urlopen(base + path).read(), path
        print("version", post("/api/state")["version"])
        # an Excel file: openpyxl works inside the app
        from openpyxl import Workbook
        wb, buf = Workbook(), io.BytesIO()
        for row in (["prompt", "style"], ["a red fox", "watercolor"], ["a cat", ""]):
            wb.active.append(row)
        wb.save(buf)
        t = post("/api/table", {"filename": "t.xlsx", "data": base64.b64encode(buf.getvalue()).decode()})
        pv = post("/api/preview", {"mapping": t["mapping"], "style": "HD-HQ"})
        assert [r["style"] for r in pv["rows"]] == ["aquarelle", "HD-HQ"], pv
        # https with the certificates of the app: the server must answer that the key is wrong
        if "--offline" not in sys.argv:
            answer = post("/api/key", {"route": "direct", "key": "clip-smoke-test-not-a-key"})
            assert "not accepted" in answer.get("error", ""), answer
            print("https ok:", answer["error"])
        assert post("/api/quit")["ok"]
        p.wait(20)
        print("quit ok")
    finally:
        if p.poll() is None:
            p.kill()
    if sys.platform.startswith("linux") or "--no-window" in sys.argv:
        return 0
    # the app window itself: it writes the name of its web view when the page is shown, then closes
    mark = os.path.join(env["CLIPCLOUD_BATCH_CONFIG"], "window-ok")
    p = subprocess.Popen([exe], env={**env, "CLIPCLOUD_BATCH_WINDOW_TEST": mark})
    try:
        p.wait(60)
        assert os.path.exists(mark), "the window did not open"
        print("window ok:", open(mark, encoding="utf-8").read())
        return 0
    finally:
        if p.poll() is None:
            p.kill()


if __name__ == "__main__":
    sys.exit(main())
