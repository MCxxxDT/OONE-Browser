"""Safe cookie and Web Storage export/import (zero Runtime.enable, zero stdout secret echo)."""

from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
from typing import Any

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.redaction import redact_url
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
        cdp_params: dict[str, Any] = {}
        if urls:
            cdp_params["urls"] = [str(u) for u in urls if str(u).strip()]
        res = await session.send(
            "Network.getCookies",
            cdp_params,
            session_id=session.sid,
            timeout=timeout,
        )
        raw_cookies = res.get("cookies")
        if isinstance(raw_cookies, list):
            cookies = [dict(c) for c in raw_cookies if isinstance(c, dict)]

    origin = ""
    local_storage: dict[str, str] = {}
    session_storage: dict[str, str] = {}
    if include_storage:
        with suppress(Exception):
            raw = await session.evaluate_isolated(_READ_STORAGE_JS, await_promise=False, timeout=min(3.0, timeout))
            if isinstance(raw, str) and raw.startswith("{"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("kind") == "oone_storage_dump":
                    origin = str(parsed.get("origin") or "")
                    if isinstance(parsed.get("local_storage"), dict):
                        local_storage = {str(k): str(v) for k, v in parsed["local_storage"].items()}
                    if isinstance(parsed.get("session_storage"), dict):
                        session_storage = {str(k): str(v) for k, v in parsed["session_storage"].items()}

    bundle = {
        "schema_version": 1,
        "exported_at_utc": ensure_utc(clk.now()).isoformat(),
        "origin": redact_url(origin) if origin else "",
        "cookies": cookies,
        "local_storage": local_storage,
        "session_storage": session_storage,
    }
    tmp = target_file.with_suffix(target_file.suffix + ".tmp")
    tmp.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name != "nt":
        with suppress(OSError):
            os.chmod(tmp, 0o600)
    tmp.replace(target_file)
    if os.name != "nt":
        with suppress(OSError):
            os.chmod(target_file, 0o600)

    domains = sorted({str(c.get("domain") or "") for c in cookies if c.get("domain")})
    return {
        "exported": True,
        "path": str(target_file),
        "origin": redact_url(origin) if origin else "",
        "cookie_count": len(cookies),
        "cookie_domains": domains[:50],
        "local_storage_count": len(local_storage),
        "local_storage_keys": sorted(local_storage.keys())[:50],
        "session_storage_count": len(session_storage),
        "session_storage_keys": sorted(session_storage.keys())[:50],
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

    cookies_imported = 0
    if include_cookies and isinstance(parsed.get("cookies"), list):
        clean_cookies: list[dict[str, Any]] = []
        for item in parsed["cookies"]:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            filtered = {k: v for k, v in item.items() if k in _ALLOWED_COOKIE_KEYS and v is not None}
            # Chromium Network.setCookies rejects negative/zero session expires if passed directly.
            if "expires" in filtered:
                try:
                    if float(filtered["expires"]) <= 0:
                        filtered.pop("expires", None)
                except (TypeError, ValueError):
                    filtered.pop("expires", None)
            clean_cookies.append(filtered)
        if clean_cookies:
            await session.send(
                "Network.setCookies",
                {"cookies": clean_cookies},
                session_id=session.sid,
                timeout=timeout,
            )
            cookies_imported = len(clean_cookies)

    local_imported = 0
    session_imported = 0
    if include_storage:
        loc_map = parsed.get("local_storage") if isinstance(parsed.get("local_storage"), dict) else {}
        ses_map = parsed.get("session_storage") if isinstance(parsed.get("session_storage"), dict) else {}
        if loc_map or ses_map:
            expr = _WRITE_STORAGE_JS_TEMPLATE.replace(
                "__PAYLOAD__",
                json.dumps({"local_storage": loc_map, "session_storage": ses_map}, ensure_ascii=False),
            )
            raw = await session.evaluate_isolated(expr, await_promise=False, timeout=min(4.0, timeout))
            if isinstance(raw, str) and raw.startswith("{"):
                with suppress(Exception):
                    wres = json.loads(raw)
                    if isinstance(wres, dict) and wres.get("kind") == "oone_storage_write":
                        local_imported = int(wres.get("local_storage_imported") or 0)
                        session_imported = int(wres.get("session_storage_imported") or 0)

    return {
        "imported": True,
        "path": str(src),
        "cookies_imported": cookies_imported,
        "local_storage_imported": local_imported,
        "session_storage_imported": session_imported,
        "secrets_redacted_from_stdout": True,
    }
