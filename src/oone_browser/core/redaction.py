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
        "code",
        "session_id",
        "sid",
        "jwt",
        "username",
        "user_id",
        "userid",
        "account",
        "account_id",
        "member_id",
        "login_id",
        "uid",
        "openid",
        "unionid",
        "buyerid",
        "buyer_id",
        "sellerid",
        "seller_id",
        "customerid",
        "customer_id",
        "employeeid",
        "employee_id",
        "recruiterid",
        "recruiter_id",
        "ownerid",
        "owner_id",
        "bossid",
        "boss_id",
    }
)

_RE_COOKIE_HEADER = re.compile(r"(?im)\b((?:set-)?cookie)\s*:\s*[^\r\n]+")
_RE_BEARER = re.compile(r"(?i)\b(Bearer|Basic|Token|ApiKey)\s+[A-Za-z0-9._~+/=-]{8,}")
_RE_API_KEY = re.compile(
    r"\b(?:(?:sk|pk|rk|ak|xox[baprs])-[A-Za-z0-9_-]{12,}"
    r"|(?:gh[pous]|github_pat)[_-][A-Za-z0-9_-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
)
_RE_INLINE_SECRET = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|ticket)\b(\s*[:=]\s*)(?!\[REDACTED(?:_[A-Z]+)?\])([^\s&;,'\"\)\]\}>]+)"
)
_RE_SECRET_LABEL = re.compile(
    r"(?i)(?:\b(?:password|passwd|pwd|passcode|secret|api[\s_-]?key|apikey|access[\s_-]?token|"
    r"refresh[\s_-]?token|auth[\s_-]?token|bearer[\s_-]?token|session[\s_-]?token|id[\s_-]?token|"
    r"private[\s_-]?key|client[\s_-]?secret|credential|credentials)\b|"
    r"密码|口令|密钥|秘钥|访问令牌|认证令牌)"
)
_RE_OPAQUE_QUERY_BLOB = re.compile(r"^[A-Za-z0-9._~+/=-]{64,}$")
_RE_ENCRYPTED_ID_KEY = re.compile(r"^enc(?:rypt(?:ed)?)?_?[a-z0-9_]*id$", re.IGNORECASE)
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RE_CN_PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
_RE_PUA = re.compile(r"[\uE000-\uF8FF]")
_RE_PUA_CONTEXT = re.compile(r"[^\n]{0,10}[\uE000-\uF8FF]+[^\n]{0,10}")


def _is_secret_key(key: str) -> bool:
    low = str(key or "").strip().lower().replace("-", "_")
    return low in _SECRET_KEYS or any(low.endswith(suf) for suf in _SECRET_SUFFIXES)


def is_secret_label(label: str) -> bool:
    """Return True when an input field's accessible label/name clearly denotes a credential or secret."""
    clean = str(label or "").strip()
    if not clean:
        return False
    norm = re.sub(r"[\s-]+", "_", clean.lower())
    return _is_secret_key(norm) or bool(_RE_SECRET_LABEL.search(clean))


def _is_pii_key(key: str) -> bool:
    low = str(key or "").strip().lower().replace("-", "_")
    return low in _PII_KEYS


def _is_sensitive_query_pair(key: str, value: str) -> bool:
    low = key.strip().lower()
    if low in _SENSITIVE_QUERY_KEYS or _is_secret_key(key) or _RE_ENCRYPTED_ID_KEY.match(low):
        return True
    val = str(value or "").strip()
    if len(val) >= 64 and not val.lower().startswith(("http://", "https://")) and _RE_OPAQUE_QUERY_BLOB.match(val):
        return True
    return False


def _redact_query_string(raw_query: str) -> str:
    pairs = parse_qsl(raw_query, keep_blank_values=True)
    encoded_pairs: list[str] = []
    for k, v in pairs:
        k_enc = quote_plus(k)
        if _is_sensitive_query_pair(k, v):
            encoded_pairs.append(f"{k_enc}={REDACTED}")
        else:
            v_redacted = redact_text(v)
            if v_redacted in {REDACTED, REDACTED_EMAIL, REDACTED_PHONE}:
                encoded_pairs.append(f"{k_enc}={v_redacted}")
            else:
                encoded_pairs.append(f"{k_enc}={quote_plus(v_redacted)}")
    return "&".join(encoded_pairs)


def _redact_url_fragment(fragment: str) -> str:
    if not fragment:
        return ""
    if "?" in fragment:
        prefix, frag_q = fragment.split("?", 1)
        return f"{redact_text(prefix)}?{_redact_query_string(frag_q)}"
    if "=" in fragment:
        return _redact_query_string(fragment)
    return redact_text(fragment)


def detect_pua_font_obfuscation(text: str) -> dict[str, Any]:
    """Detect Unicode Private Use Area (U+E000..U+F8FF) glyphs from custom anti-scrape WebFonts."""
    if not text:
        return {"detected": False, "count": 0, "samples": []}
    matches = _RE_PUA.findall(text)
    if not matches:
        return {"detected": False, "count": 0, "samples": []}
    samples: list[str] = []
    for m in _RE_PUA_CONTEXT.finditer(text):
        snippet = m.group(0).strip()
        if snippet and snippet not in samples:
            samples.append(snippet[:40])
            if len(samples) >= 3:
                break
    return {"detected": True, "count": len(matches), "samples": samples}


def redact_text(text: str) -> str:
    """Scrub headers, bearer tokens, inline secrets, emails, and phone numbers from text."""
    if not text:
        return ""
    out = str(text)
    out = _RE_COOKIE_HEADER.sub(lambda m: f"{m.group(1)}: {REDACTED}", out)
    out = _RE_BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _RE_INLINE_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    out = _RE_API_KEY.sub(REDACTED, out)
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
    safe_query = _redact_query_string(parts.query) if parts.query else ""
    safe_fragment = _redact_url_fragment(parts.fragment)
    return urlunsplit((parts.scheme, netloc, safe_path, safe_query, safe_fragment))


def redact_mapping(value: Any, *, _in_secret_subtree: bool = False) -> Any:
    """Recursively redact nested mappings/sequences, locking secret subtrees monotonically."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            child_secret = _in_secret_subtree or _is_secret_key(key_str) or _is_pii_key(key_str)
            if child_secret and not isinstance(v, (Mapping, list, tuple)):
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
        if value.lower().startswith(("http://", "https://", "ws://", "wss://")):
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
