"""Deterministic font fallback detection.

Scans the deck design fonts and render text frame fonts against the fonts
available on this machine (registry on Windows, common font directories, or
the ``PAPERSTAGE_AVAILABLE_FONTS`` override) and reports missing fonts as
non-blocking QA warnings. Detection only runs when at least one font can be
enumerated; an empty availability set skips the check instead of guessing.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable, Iterable

from ..domain.models import DeckSpec, IssueSeverity, QACategory, RenderReceipt

_FONT_SUFFIX_RE = re.compile(
    r"\s*\((?:TrueType|OpenType|All res|Variable|Type 1|Bitmap|Raster)\)\s*$",
    re.IGNORECASE,
)
_FONT_ALIAS_SPLIT = re.compile(r"\s*&\s*")
_FONT_EXTENSIONS = {".ttf", ".otf", ".ttc", ".otc"}


def normalize_font_name(name: str) -> str:
    return " ".join(str(name or "").split()).strip().casefold()


def _font_directories() -> list[Path]:
    candidates: list[Path] = []
    if os.name == "nt":
        windir = os.getenv("WINDIR", r"C:\Windows")
        candidates.append(Path(windir) / "Fonts")
        local = os.getenv("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    else:
        candidates.extend([
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path.home() / ".fonts",
            Path.home() / ".local" / "share" / "fonts",
            Path("/System/Library/Fonts"),
            Path("/Library/Fonts"),
            Path.home() / "Library" / "Fonts",
        ])
    return [directory for directory in candidates if directory.is_dir()]


def _windows_font_names() -> set[str]:
    try:
        import winreg
    except ImportError:  # pragma: no cover - non-Windows
        return set()
    names: set[str] = set()
    key_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root, key_path) as key:
                index = 0
                while True:
                    try:
                        value_name, value, _kind = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    base = _FONT_SUFFIX_RE.sub("", str(value_name)).strip()
                    for part in _FONT_ALIAS_SPLIT.split(base):
                        if part.strip():
                            names.add(part.strip())
                    if isinstance(value, str) and value:
                        names.add(Path(value).stem)
        except OSError:
            continue
    return names


def local_font_names() -> set[str]:
    """Return font family names available locally (or from env override)."""
    override = os.getenv("PAPERSTAGE_AVAILABLE_FONTS", "").strip()
    if override:
        return {name.strip() for name in override.split(",") if name.strip()}
    names: set[str] = set()
    if os.name == "nt":
        names |= _windows_font_names()
    for directory in _font_directories():
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            try:
                if path.is_file() and path.suffix.lower() in _FONT_EXTENSIONS:
                    names.add(path.stem)
            except OSError:
                continue
    return names


class FontFallbackChecker:
    """Detect deck/render fonts that are missing from the local font list."""

    def __init__(
        self,
        available: Iterable[str] | Callable[[], Iterable[str]] | None = None,
    ) -> None:
        self._available = available

    def available_fonts(self) -> set[str]:
        if self._available is None:
            values = local_font_names()
        elif callable(self._available):
            values = self._available()
        else:
            values = self._available
        return {
            normalize_font_name(name)
            for name in values
            if str(name or "").strip()
        }

    @staticmethod
    def used_fonts(deck: DeckSpec, receipt: RenderReceipt | None = None) -> list[str]:
        fonts: list[str] = []
        for name in (deck.design.title_font, deck.design.body_font):
            if name and name not in fonts:
                fonts.append(name)
        for page in receipt.slides if receipt is not None else []:
            for frame in page.text_frames:
                if frame.font_name and frame.font_name not in fonts:
                    fonts.append(frame.font_name)
        return fonts

    def missing_fonts(self, deck: DeckSpec, receipt: RenderReceipt | None = None) -> list[str]:
        available = self.available_fonts()
        if not available:
            return []
        return [
            font for font in self.used_fonts(deck, receipt)
            if normalize_font_name(font) not in available
        ]


def check_font_fallback(
    deck: DeckSpec,
    receipt: RenderReceipt | None,
    checker: FontFallbackChecker | None = None,
) -> list[dict[str, str]]:
    """Return deterministic, non-blocking findings for missing fonts."""
    checker = checker or FontFallbackChecker()
    return [
        {
            "font": font,
            "severity": IssueSeverity.WARNING.value,
            "category": QACategory.RENDER.value,
            "message": f"字体 {font} 在本机不可用，演示时可能发生字体回退",
            "suggestion": "安装该字体，或改用本机可用字体；可用 PAPERSTAGE_AVAILABLE_FONTS 显式声明可用字体。",
        }
        for font in checker.missing_fonts(deck, receipt)
    ]
