"""Safe cookie and Web Storage export/import (zero Runtime.enable, zero stdout secret echo)."""

from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.redaction import redact_text, redact_url
from .core.transport import RawCdpSession
from .errors import InvalidArgsError

_READ_STORAGE_JS = r"""
(() => {
  const dump = (st) => {
    const out = {};
    if (!st) return out;
    for (let i = 0; i < st.length; i++) {
      const k = st.key(i);
      if (k !== null) out[k] = String(st.getItem(k) ?? '');
    }
    return out;
  };
  return JSON.stringify({
    kind: 'oone_storage_dump',
    origin: location.origin || '',
    local_storage: dump(window.localStorage),
    session_storage: dump(window.sessionStorage)
  });
})()
"""

_WRITE_STORAGE_JS_TEMPLATE = r"""
(() => {
  const payload = __PAYLOAD__;
  const curOrigin = String(location.origin || '');
  const expOrigin = String(payload.expected_origin || '').trim();
  if (expOrigin && /^https?:\/\//i.test(expOrigin) && curOrigin !== expOrigin) {
    return JSON.stringify({
      kind: 'oone_storage_write',
      skipped_reason: 'origin_mismatch',
      expected_origin: expOrigin,
      current_origin: curOrigin,
      local_storage_imported: 0,
      session_storage_imported: 0
    });
  }
  let localCount = 0;
  let sessionCount = 0;
  if (payload.local_storage && window.localStorage) {
    for (const [k, v] of Object.entries(payload.local_storage)) {
      window.localStorage.setItem(String(k), String(v));
      localCount++;
    }
  }
  if (payload.session_storage && window.sessionStorage) {
    for (const [k, v] of Object.entries(payload.session_storage)) {
      window.sessionStorage.setItem(String(k), String(v));
      sessionCount++;
    }
  }
  return JSON.stringify({
    kind: 'oone_storage_write',
    skipped_reason: '',
    current_origin: curOrigin,
    local_storage_imported: localCount,
    session_storage_imported: sessionCount
  });
})()
"""

_ALLOWED_COOKIE_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "value",
        "url",
        "domain",
        "path",
        "secure",
        "httpOnly",
        "sameSite",
        "expires",
        "priority",
        "sameParty",
        "sourceScheme",
        "sourcePort",
        "partitionKey",
    }
)


async def _read_web_storage(
    session: RawCdpSession,
    *,
    timeout: float,
) -> tuple[str, dict[str, str], dict[str, str]]:
    origin = ""
    local_storage: dict[str, str] = {}
    session_storage: dict[str, str] = {}
    with suppress(Exception):
        raw = await session.evaluate_isolated(_READ_STORAGE_JS, await_promise=False, timeout=timeout)
        if not isinstance(raw, str) or not raw.startswith("{"):
            return origin, local_storage, session_storage
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("kind") == "oone_storage_dump":
            origin = str(parsed.get("origin") or "")
            if isinstance(parsed.get("local_storage"), dict):
                local_storage = {str(k): str(v) for k, v in parsed["local_storage"].items()}
            if isinstance(parsed.get("session_storage"), dict):
                session_storage = {str(k): str(v) for k, v in parsed["session_storage"].items()}
    return origin, local_storage, session_storage


def _write_0600_json(target_file: Path, bundle: dict[str, Any]) -> None:
    import secrets

    payload = json.dumps(bundle, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = target_file.with_name(f".{target_file.name}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(payload)
        if os.name != "nt":
            with suppress(OSError):
                os.chmod(tmp, 0o600)
        tmp.replace(target_file)
        if os.name != "nt":
            with suppress(OSError):
                os.chmod(target_file, 0o600)
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


async def export_session_state(
    session: RawCdpSession,
    *,
    out_path: str | Path,
    include_cookies: bool = True,
    include_storage: bool = True,
    urls: list[str] | None = None,
    timeout: float = 6.0,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Export cookies (CDP Network.getCookies) & Web Storage (isolated world) to a 0600 file.

    Returns ONLY non-sensitive summary metadata so raw tokens/cookies never leak into LLM context.
    """
    clean_out = str(out_path or "").strip()
    if not clean_out:
        raise InvalidArgsError("Provide --out <path> to save exported session state securely on disk.")
    target_file = Path(clean_out).expanduser().resolve()
    target_file.parent.mkdir(parents=True, exist_ok=True)

    clk = clock or DEFAULT_CLOCK
    cookies: list[dict[str, Any]] = []
    if include_cookies:
        cdp_params: dict[str, Any] = {"urls": [str(u) for u in urls if str(u).strip()]} if urls else {}
        res = await session.send("Network.getCookies", cdp_params, session_id=session.sid, timeout=timeout)
        raw_cookies = res.get("cookies")
        if isinstance(raw_cookies, list):
            cookies = [dict(c) for c in raw_cookies if isinstance(c, dict)]

    origin, local_storage, session_storage = (
        await _read_web_storage(session, timeout=min(3.0, timeout))
        if include_storage
        else ("", {}, {})
    )

    _write_0600_json(
        target_file,
        {
            "schema_version": 1,
            "exported_at_utc": ensure_utc(clk.now()).isoformat(),
            "origin": redact_url(origin) if origin else "",
            "cookies": cookies,
            "local_storage": local_storage,
            "session_storage": session_storage,
        },
    )

    domains = sorted({str(c.get("domain") or "") for c in cookies if c.get("domain")})
    return {
        "exported": True,
        "path": str(target_file),
        "origin": redact_url(origin) if origin else "",
        "cookie_count": len(cookies),
        "cookie_domains": domains[:50],
        "local_storage_count": len(local_storage),
        "local_storage_keys": [redact_text(k) for k in sorted(local_storage.keys())[:50]],
        "session_storage_count": len(session_storage),
        "session_storage_keys": [redact_text(k) for k in sorted(session_storage.keys())[:50]],
        "secrets_redacted_from_stdout": True,
    }


def _sanitize_import_cookies(raw_cookies: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_cookies, list):
        return []
    clean_cookies: list[dict[str, Any]] = []
    for item in raw_cookies:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        filtered = {k: v for k, v in item.items() if k in _ALLOWED_COOKIE_KEYS and v is not None}
        if "expires" in filtered:
            try:
                if float(filtered["expires"]) <= 0:
                    filtered.pop("expires", None)
            except (TypeError, ValueError):
                filtered.pop("expires", None)
        clean_cookies.append(filtered)
    return clean_cookies


async def _write_web_storage(
    session: RawCdpSession,
    parsed: dict[str, Any],
    *,
    timeout: float,
) -> tuple[int, int, dict[str, str]]:
    loc_map = parsed.get("local_storage") if isinstance(parsed.get("local_storage"), dict) else {}
    ses_map = parsed.get("session_storage") if isinstance(parsed.get("session_storage"), dict) else {}
    if not (loc_map or ses_map):
        return 0, 0, {}
    expected_origin = str(parsed.get("origin") or "").strip()
    expr = _WRITE_STORAGE_JS_TEMPLATE.replace(
        "__PAYLOAD__",
        json.dumps(
            {
                "expected_origin": expected_origin,
                "local_storage": loc_map,
                "session_storage": ses_map,
            },
            ensure_ascii=False,
        ),
    )
    raw = await session.evaluate_isolated(expr, await_promise=False, timeout=timeout)
    if isinstance(raw, str) and raw.startswith("{"):
        with suppress(Exception):
            wres = json.loads(raw)
            if isinstance(wres, dict) and wres.get("kind") == "oone_storage_write":
                meta: dict[str, str] = {}
                if wres.get("skipped_reason"):
                    meta["storage_skipped_reason"] = str(wres["skipped_reason"])
                    meta["expected_origin"] = redact_url(expected_origin)
                    meta["current_origin"] = redact_url(str(wres.get("current_origin") or ""))
                return (
                    int(wres.get("local_storage_imported") or 0),
                    int(wres.get("session_storage_imported") or 0),
                    meta,
                )
    return 0, 0, {}


def _extract_cookie_domains(clean_cookies: list[dict[str, Any]]) -> list[str]:
    domains: set[str] = set()
    for item in clean_cookies:
        dom = str(item.get("domain") or "").strip()
        if not dom and item.get("url"):
            dom = (urlsplit(str(item["url"])).hostname or "").strip()
        if dom:
            domains.add(dom)
    return sorted(domains)[:50]


def _load_state_file(file_path: str | Path) -> tuple[Path, dict[str, Any]]:
    clean_in = str(file_path or "").strip()
    if not clean_in:
        raise InvalidArgsError("Provide --file <path> pointing to a state export JSON file.")
    src = Path(clean_in).expanduser().resolve()
    if not src.is_file():
        raise InvalidArgsError(f"State file not found: {src}", details={"path": str(src)})
    try:
        parsed = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise InvalidArgsError(f"Invalid state JSON file: {exc}") from exc
    if not isinstance(parsed, dict):
        raise InvalidArgsError("State JSON file must decode to a JSON object.")
    return src, parsed


def preview_session_state_import(
    file_path: str | Path,
    *,
    include_cookies: bool = True,
    include_storage: bool = True,
) -> dict[str, Any]:
    """Parse a state export JSON file and return a zero-secret preview of affected domains & storage counts."""
    src, parsed = _load_state_file(file_path)
    clean_cookies = _sanitize_import_cookies(parsed.get("cookies")) if include_cookies else []
    loc_map = (
        parsed.get("local_storage")
        if include_storage and isinstance(parsed.get("local_storage"), dict)
        else {}
    )
    ses_map = (
        parsed.get("session_storage")
        if include_storage and isinstance(parsed.get("session_storage"), dict)
        else {}
    )
    raw_origin = str(parsed.get("origin") or "").strip()
    return {
        "path": str(src),
        "origin": redact_url(raw_origin) if raw_origin else "",
        "cookie_count": len(clean_cookies),
        "cookie_domains": _extract_cookie_domains(clean_cookies),
        "local_storage_count": len(loc_map),
        "local_storage_keys": [redact_text(str(k)) for k in sorted(loc_map.keys())[:50]],
        "session_storage_count": len(ses_map),
        "session_storage_keys": [redact_text(str(k)) for k in sorted(ses_map.keys())[:50]],
        "secrets_redacted_from_stdout": True,
    }


async def import_session_state(
    session: RawCdpSession,
    *,
    file_path: str | Path,
    include_cookies: bool = True,
    include_storage: bool = True,
    timeout: float = 6.0,
) -> dict[str, Any]:
    """Import cookies & Web Storage from a local JSON file with zero secret echo in output."""
    src, parsed = _load_state_file(file_path)
    raw_origin = str(parsed.get("origin") or "").strip()

    cookies_imported = 0
    cookie_domains: list[str] = []
    if include_cookies:
        clean_cookies = _sanitize_import_cookies(parsed.get("cookies"))
        cookie_domains = _extract_cookie_domains(clean_cookies)
        if clean_cookies:
            await session.send("Network.setCookies", {"cookies": clean_cookies}, session_id=session.sid, timeout=timeout)
            cookies_imported = len(clean_cookies)

    local_imported, session_imported, storage_meta = (
        await _write_web_storage(session, parsed, timeout=min(4.0, timeout))
        if include_storage
        else (0, 0, {})
    )

    out: dict[str, Any] = {
        "imported": True,
        "path": str(src),
        "origin": redact_url(raw_origin) if raw_origin else "",
        "cookies_imported": cookies_imported,
        "cookie_domains": cookie_domains,
        "local_storage_imported": local_imported,
        "session_storage_imported": session_imported,
        "secrets_redacted_from_stdout": True,
    }
    if storage_meta:
        out.update(storage_meta)
    return out
