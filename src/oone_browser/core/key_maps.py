"""Stateless keyboard lookup tables, modifier bitmasks, and ASCII/CJK text segmentation."""

from __future__ import annotations

import sys

from ..errors import InvalidArgsError

_SPECIAL_KEYS: dict[str, tuple[str, int, str]] = {
    "Enter": ("Enter", 13, "\r"),
    "Backspace": ("Backspace", 8, ""),
    "Escape": ("Escape", 27, ""),
    "Tab": ("Tab", 9, "\t"),
    "Delete": ("Delete", 46, ""),
    "ArrowUp": ("ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", 39, ""),
    "Home": ("Home", 36, ""),
    "End": ("End", 35, ""),
    "PageUp": ("PageUp", 33, ""),
    "PageDown": ("PageDown", 34, ""),
    "Space": ("Space", 32, " "),
}
_SPECIAL_KEYS_LOWER: dict[str, str] = {k.lower(): k for k in _SPECIAL_KEYS}

_PUNCT_KEYS: dict[str, tuple[str, int]] = {
    " ": ("Space", 32),
    "-": ("Minus", 189),
    "=": ("Equal", 187),
    "[": ("BracketLeft", 219),
    "]": ("BracketRight", 221),
    "\\": ("Backslash", 220),
    ";": ("Semicolon", 186),
    "'": ("Quote", 222),
    ",": ("Comma", 188),
    ".": ("Period", 190),
    "/": ("Slash", 191),
    "`": ("Backquote", 192),
}

_SHIFT_SYMBOLS: dict[str, tuple[str, int]] = {
    "!": ("Digit1", 49),
    "@": ("Digit2", 50),
    "#": ("Digit3", 51),
    "$": ("Digit4", 52),
    "%": ("Digit5", 53),
    "^": ("Digit6", 54),
    "&": ("Digit7", 55),
    "*": ("Digit8", 56),
    "(": ("Digit9", 57),
    ")": ("Digit0", 48),
    "_": ("Minus", 189),
    "+": ("Equal", 187),
    "{": ("BracketLeft", 219),
    "}": ("BracketRight", 221),
    "|": ("Backslash", 220),
    ":": ("Semicolon", 186),
    '"': ("Quote", 222),
    "<": ("Comma", 188),
    ">": ("Period", 190),
    "?": ("Slash", 191),
    "~": ("Backquote", 192),
}

_MODIFIER_BITS: dict[str, int] = {
    "alt": 1,
    "ctrl": 2,
    "control": 2,
    "meta": 4,
    "cmd": 4,
    "command": 4,
    "shift": 8,
}


def parse_modifiers(raw: str | list[str] | None) -> int:
    """Convert modifier names (e.g. 'ctrl,shift' or ['ControlOrMeta']) to CDP bitmask."""
    if not raw:
        return 0
    tokens = [t.strip().lower() for t in (raw.split(",") if isinstance(raw, str) else raw) if t and t.strip()]
    mask = 0
    for tok in tokens:
        if tok == "controlormeta":
            mask |= 4 if sys.platform == "darwin" else 2
            continue
        bit = _MODIFIER_BITS.get(tok)
        if bit is None:
            raise InvalidArgsError(f"Unsupported key modifier: {tok!r}")
        mask |= bit
    return mask


def resolve_key_spec(key: str) -> tuple[str, str, int, str, bool]:
    """Resolve a key name or single character to `(key, code, vk, text, auto_shift)`."""
    canonical = key if key in _SPECIAL_KEYS else _SPECIAL_KEYS_LOWER.get(key.lower())
    if canonical is not None:
        code, vk, txt = _SPECIAL_KEYS[canonical]
        key_name = " " if canonical == "Space" else canonical
        return key_name, code, vk, txt, False
    if len(key) == 1:
        if "a" <= key <= "z":
            up = key.upper()
            return key, f"Key{up}", ord(up), key, False
        if "A" <= key <= "Z":
            return key, f"Key{key}", ord(key), key, True
        if "0" <= key <= "9":
            return key, f"Digit{key}", ord(key), key, False
        if key in _PUNCT_KEYS:
            code, vk = _PUNCT_KEYS[key]
            return key, code, vk, key, False
        if key in _SHIFT_SYMBOLS:
            code, vk = _SHIFT_SYMBOLS[key]
            return key, code, vk, key, True
    return key, key, ord(key[0].upper()) if key else 0, key if len(key) == 1 else "", False


def segment_text_runs(text: str) -> list[tuple[str, str]]:
    """Split text into `newline` / `ascii` / `ime` segments matching natural typing."""
    runs: list[tuple[str, str]] = []
    kind: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        if kind is not None and buf:
            runs.append((kind, "".join(buf)))
            buf.clear()

    for ch in text:
        if ch == "\n":
            _flush()
            kind = None
            runs.append(("newline", "\n"))
        elif 0x20 <= ord(ch) <= 0x7E:
            if kind != "ascii":
                _flush()
                kind = "ascii"
            buf.append(ch)
        else:
            if kind != "ime":
                _flush()
                kind = "ime"
            buf.append(ch)
    _flush()
    return runs
