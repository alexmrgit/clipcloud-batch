"""Readable names for the ClipCloud styles, so the window can show "Watercolor" next to "aquarelle"."""
from __future__ import annotations

from typing import Any

# name: (title, group). The order is the order in the window.
INFO: dict[str, tuple[str, str]] = {
    "HD-HQ": ("HD", "any"),
    "FullHD-HQ-h": ("Full HD wide", "any"),
    "FullHD-HQ-v": ("Full HD tall", "any"),
    "photorealistic-1": ("Realistic photo", "photo"),
    "illustration": ("Book illustration", "art"),
    "aquarelle": ("Watercolor", "art"),
    "anime": ("Anime", "art"),
    "pixel-art": ("Pixel art", "art"),
    "pop-art": ("Pop art", "art"),
    "baroque": ("Baroque", "art"),
    "graffiti": ("Graffiti", "art"),
    "neon-noir": ("Neon noir", "art"),
    "neon-lines": ("Neon lines", "art"),
    "oldphoto": ("Old photo", "photo"),
    "photo-portrait": ("Portrait photo", "photo"),
    "photo-horizontal": ("Large wide photo", "photo"),
    "tilt-shift": ("Tilt-shift", "photo"),
    "HQ-4K-h": ("4K wide", "any"),
    "HQ-1920-1024-h": ("Wide 1920", "any"),
    "HQ-1024-1920-v": ("Tall 1920", "any"),
    "HQ-1280-720-h": ("Wide 1280", "any"),
    "HQ-1200-640-h": ("Wide 1200", "any"),
    "HQ-1024-640-h": ("Wide 1024", "any"),
    "HQ-832-640-h": ("Wide 832", "any"),
    "HQ-832-448-h": ("Very wide 832", "any"),
    "HQ-768-512-h": ("Wide 768", "any"),
    "HQ-640-1024-v": ("Tall 1024", "any"),
    "HQ-512-768-v": ("Tall 768", "any"),
    "standard-2": ("Second model, wide", "any"),
    "standard-2-FullHD": ("Second model, Full HD", "any"),
    "smallHQ": ("Small", "any"),
    "standard": ("Fast", "any"),
    "standard-512": ("Fast small", "any"),
    "pop-art-512": ("Pop art small", "art"),
    "lowquality": ("Draft", "any"),
}


def describe(s: dict[str, Any]) -> dict[str, Any]:
    """A style from the API with a title, a group and a shape."""
    name = str(s["name"])
    title, group = INFO.get(name, (name, "any"))
    w, h = s.get("width"), s.get("height")
    shape = ""
    if isinstance(w, (int, float)) and isinstance(h, (int, float)) and h:
        shape = "square" if 0.95 < w / h < 1.05 else ("wide" if w > h else "tall")
    return {"name": name, "title": title, "group": group, "shape": shape, "size": f"{w or '?'}×{h or '?'}",
            "sample": name in INFO}


def ordered(styles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    place = {n: i for i, n in enumerate(INFO)}
    return sorted((describe(s) for s in styles), key=lambda s: place.get(s["name"], 999))
