"""Technology-neutral secret, credential, URL, and PII redaction helpers."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlsplit, urlunsplit

REDACTED = "[REDACTED]"
REDACTED_EMAIL = "[REDACTED_EMAIL]"
REDACTED_PHONE = "[REDACTED_PHONE]"

_SECRET_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "secret_key",
        "client_secret",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "id_token",
        "bearer_token",
        "session_token",
        "token",
        "cookie",
        "cookies",
        "set_cookie",
        "authorization",
        "private_key",
        "credential",
        "credentials",
        "ticket",
    }
)
_SECRET_SUFFIXES = (
    "_password",
    "_passwd",
    "_pwd",
    "_secret",
    "_api_key",
    "_apikey",
    "_token",
    "_cookie",
    "_cookies",
    "_credential",
    "_credentials",
    "_ticket",
)
_PII_KEYS = frozenset(
    {
        "email",
        "email_address",
        "phone",
        "phone_number",
        "mobile",
        "mobile_number",
        "telephone",
        "tel",
    }
)
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "key",
        "secret",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "session_token",
        "password",
        "passwd",
        "pwd",
        "cookie",
        "session",
        "ticket",
        "sig",
        "signature",
        "auth",
        "csrf",
        "csrf_token",
        "xsrf",
        "nonce",
        "x5secdata",
        "_lgt_",
    }
)

_RE_COOKIE_HEADER = re.compile(r"(?im)\b((?:set-)?cookie)\s*:\s*[^\r\n]+")
_RE_BEARER = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_RE_API_KEY = re.compile(r"\b(?:sk|pk|rk|ak|ghp|gho|xox[baprs])-[A-Za-z0-9_-]{12,}\b")
_RE_INLINE_SECRET = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|ticket)\b(\s*[:=]\s*)([^\s&;,'\"\)\]\}>]+)"
)
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RE_CN_PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")


def _is_secret_key(key: str) -> bool:
    low = str(key or "").strip().lower().replace("-", "_")
    return low in _SECRET_KEYS or any(low.endswith(suf) for suf in _SECRET_SUFFIXES)


def _is_pii_key(key: str) -> bool:
    low = str(key or "").strip().lower().replace("-", "_")
    return low in _PII_KEYS


def redact_text(text: str) -> str:
    """Scrub headers, bearer tokens, inline secrets, emails, and phone numbers from text."""
    if not text:
        return ""
    out = str(text)
    out = _RE_COOKIE_HEADER.sub(lambda m: f"{m.group(1)}: {REDACTED}", out)
    out = _RE_BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _RE_API_KEY.sub(REDACTED, out)
    out = _RE_INLINE_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    out = _RE_EMAIL.sub(REDACTED_EMAIL, out)
    out = _RE_CN_PHONE.sub(REDACTED_PHONE, out)
    return out


def redact_url(url: str) -> str:
    """Scrub userinfo, sensitive query values, path PII, and fragment secrets from a URL."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return redact_text(raw)

    netloc = parts.netloc
    if "@" in netloc:
        _, host_part = netloc.rsplit("@", 1)
        netloc = f"{REDACTED}@{host_part}"

    safe_path = redact_text(parts.path) if parts.path else ""

    safe_query = ""
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        encoded_pairs: list[str] = []
        for k, v in pairs:
            k_enc = quote_plus(k)
            if k.strip().lower() in _SENSITIVE_QUERY_KEYS or _is_secret_key(k):
                encoded_pairs.append(f"{k_enc}={REDACTED}")
            else:
                v_redacted = redact_text(v)
                if v_redacted in {REDACTED, REDACTED_EMAIL, REDACTED_PHONE}:
                    encoded_pairs.append(f"{k_enc}={v_redacted}")
                else:
                    encoded_pairs.append(f"{k_enc}={quote_plus(v_redacted)}")
        safe_query = "&".join(encoded_pairs)

    safe_fragment = ""
    if parts.fragment:
        if "=" in parts.fragment:
            frag_pairs = parse_qsl(parts.fragment, keep_blank_values=True)
            frag_parts: list[str] = []
            for k, v in frag_pairs:
                if k.strip().lower() in _SENSITIVE_QUERY_KEYS or _is_secret_key(k):
                    frag_parts.append(f"{quote_plus(k)}={REDACTED}")
                else:
                    frag_parts.append(f"{quote_plus(k)}={quote_plus(redact_text(v))}")
            safe_fragment = "&".join(frag_parts)
        else:
            safe_fragment = redact_text(parts.fragment)

    return urlunsplit((parts.scheme, netloc, safe_path, safe_query, safe_fragment))


def redact_mapping(value: Any, *, _in_secret_subtree: bool = False) -> Any:
    """Recursively redact nested mappings/sequences, locking secret subtrees monotonically."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            child_secret = _in_secret_subtree or _is_secret_key(key_str)
            if child_secret and not isinstance(v, (Mapping, list, tuple)):
                out[key_str] = REDACTED if v not in (None, "") else v
            elif _is_pii_key(key_str) and not isinstance(v, (Mapping, list, tuple)):
                out[key_str] = REDACTED if v not in (None, "") else v
            else:
                out[key_str] = redact_mapping(v, _in_secret_subtree=child_secret)
        return out
    if isinstance(value, list):
        return [redact_mapping(item, _in_secret_subtree=_in_secret_subtree) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_mapping(item, _in_secret_subtree=_in_secret_subtree) for item in value)
    if isinstance(value, str):
        if _in_secret_subtree:
            return REDACTED if value else value
        if value.startswith(("http://", "https://", "ws://", "wss://")):
            return redact_url(value)
        return redact_text(value)
    if _in_secret_subtree and value is not None:
        return REDACTED
    return value


def _compact_query_string(query: str, *, max_query_chars: int) -> str:
    if not query or len(query) <= max_query_chars:
        return query
    folded_pairs: list[str] = []
    for k, v in parse_qsl(query, keep_blank_values=True):
        if v == REDACTED:
            folded_pairs.append(f"{quote_plus(k)}={REDACTED}")
        elif len(v) > 36:
            folded_pairs.append(f"{quote_plus(k)}={quote_plus(v[:18])}...[+{len(v) - 18}c]")
        else:
            folded_pairs.append(f"{quote_plus(k)}={quote_plus(v)}")
    rejoined = "&".join(folded_pairs)
    if len(rejoined) > max_query_chars:
        omitted = len(rejoined) - max_query_chars
        return f"{rejoined[:max_query_chars]}...[+{omitted} chars]"
    return rejoined


def compact_url_for_display(
    url: str,
    *,
    max_query_chars: int = 80,
    max_total_chars: int = 160,
) -> str:
    """Fold excessively long query strings and opaque params for token-efficient snapshot headers."""
    safe = redact_url(url)
    if not safe:
        return safe
    try:
        parts = urlsplit(safe)
    except ValueError:
        extra = len(safe) - max_total_chars
        return f"{safe[:max_total_chars]}...[+{extra} chars]" if extra > 0 else safe

    if len(safe) <= max_total_chars and len(parts.query) <= max_query_chars:
        return safe

    query = _compact_query_string(parts.query, max_query_chars=max_query_chars)
    rebuilt = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    if len(rebuilt) > max_total_chars:
        omitted = len(rebuilt) - max_total_chars
        return f"{rebuilt[:max_total_chars]}...[+{omitted} chars]"
    return rebuilt
