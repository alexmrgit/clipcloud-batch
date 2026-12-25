"""The standalone app: the same window without a browser and without a terminal.

On Windows and macOS the page is shown in the system web view. Where there is none (Linux, an old
Windows without WebView2) it opens in the browser and has a Quit item in its menu.
With arguments the app works as the command line: ClipCloud-Batch run prompts.csv
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any

from .gui import App, serve, start_server
from .routes import soft_id_from_env

TITLE = "ClipCloud Batch"


def _webview() -> Any:
    if sys.platform.startswith("linux") or os.environ.get("CLIPCLOUD_BATCH_BROWSER"):
        return None
    try:
        import webview
        return webview
    except Exception:  # noqa: BLE001  (a missing part of the system must not stop the app)
        return None


def _state_file():
    from .settings import CONFIG_DIR
    return CONFIG_DIR / "app-window.json"


def _load_size() -> tuple[int, int]:
    try:
        d = json.loads(_state_file().read_text("utf-8"))
        return max(700, min(int(d["width"]), 4000)), max(520, min(int(d["height"]), 3000))
    except (OSError, ValueError, KeyError, TypeError):
        return 1240, 860


def _save_size(width: int, height: int) -> None:
    try:
        _state_file().parent.mkdir(parents=True, exist_ok=True)
        _state_file().write_text(json.dumps({"width": width, "height": height}), "utf-8")
    except OSError:
        pass


def run_window(webview: Any) -> int:
    app = App(soft_id_from_env())
    app.is_app = True
    httpd, url = start_server(app)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    webview.settings["ALLOW_DOWNLOADS"] = True            # "Save an example table"
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    width, height = _load_size()
    window = webview.create_window(TITLE, url, width=width, height=height, min_size=(420, 520), text_select=True)
    size = [width, height]
    done = {"quit": False, "old": False}

    def pick_folder(start: str) -> str:
        kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
        if kind is None:
            kind = webview.FOLDER_DIALOG
        got = window.create_file_dialog(kind, directory=start)
        return str(got[0] if isinstance(got, (list, tuple)) else got) if got else ""

    def quit_app() -> None:
        done["quit"] = True
        window.destroy()

    def closing() -> bool:
        """Closing during a batch asks first. The page asks: it sees the flag with its next progress
        request. If it did not take the flag for a few seconds, it hangs, and the window just closes."""
        hangs = app.close_asked and time.time() - app.close_asked > 5
        if done["quit"] or hangs or not app.running():
            _save_size(*size)
            return True
        app.close_asked = app.close_asked or time.time()
        return False

    def initialized(renderer: str) -> bool:
        """Windows without WebView2 offers the Internet Explorer engine. The page needs a newer one."""
        done["old"] = renderer == "mshtml"
        return not done["old"]

    def loaded() -> None:
        """tools/smoke.py: say that the window has shown the page, then close it."""
        test = os.environ.get("CLIPCLOUD_BATCH_WINDOW_TEST")
        if test:
            with open(test, "w", encoding="utf-8") as f:
                f.write(str(webview.renderer))
            quit_app()

    def resized(w: int, h: int) -> None:
        size[:] = [int(w), int(h)]

    app.pick_folder = pick_folder
    app.on_quit = quit_app
    window.events.initialized += initialized
    window.events.loaded += loaded
    window.events.closing += closing
    window.events.resized += resized
    webview.start()
    app.finish(20)
    httpd.shutdown()
    if done["old"]:
        raise RuntimeError("WebView2 is not installed")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    argv = [a for a in argv if not a.startswith("-psn_")]      # added by old versions of macOS
    if argv:
        from .cli import main as cli_main
        return cli_main(argv)
    webview = _webview()
    if webview is not None:
        try:
            return run_window(webview)
        except Exception as e:  # noqa: BLE001  (no WebView2 and the like: the browser always works)
            print(f"The window could not be opened ({e}). Using the browser.", flush=True)
    return serve()


if __name__ == "__main__":
    sys.exit(main())
