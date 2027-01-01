"""Zero-LLM event wake bridge for 7x24 `oone-browser watch` (Hermes-style filter -> single-turn Agent wake)."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any

from .compact_output import _wrap_untrusted_page_data
from .core.clock import Clock, DEFAULT_CLOCK
from .core.redaction import redact_text
from .errors import ErrorCode, InvalidArgsError, OoneBrowserError
from .models import WatchEvent

DEFAULT_WAKE_PROMPT_TEMPLATE = (
    "OONE Browser watch detected a real browser event ({event_kind}, sources={sources}, "
    "profile={profile}, tab={target_id}).\n"
    "Router verdict: action={router_action} reason={router_reason}\n"
    "Inspect the browser with oone-browser, handle this single event cleanly, then exit.\n"
    "{untrusted_context}"
)


def _extract_last_json_object(text: str) -> dict[str, Any] | None:
    """Parse the final JSON object emitted by a router script (tolerating leading plain log lines)."""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except (json.JSONDecodeError, ValueError):
        pass
    for line in reversed(raw.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, ValueError):
            continue
    return None


def _render_untrusted_event_context(event: WatchEvent) -> str:
    """Frame all page-derived watch fields inside strict untrusted boundaries to block prompt injection."""
    lines = [
        f"url: {event.url}",
        f"title: {event.title}",
    ]
    if event.previous_title and event.previous_title != event.title:
        lines.append(f"previous_title: {event.previous_title}")
    region_diff = event.details.get("region_diff") if isinstance(event.details, dict) else None
    if isinstance(region_diff, dict):
        added = str(region_diff.get("added") or "").strip()
        after = str(region_diff.get("after") or "").strip()
        if added:
            lines.append(f"region_added: {added}")
        elif after:
            lines.append(f"region_after: {after}")
    return _wrap_untrusted_page_data("\n".join(lines))


def build_wake_prompt(
    event: WatchEvent,
    *,
    router_result: dict[str, Any] | None = None,
    template: str | None = None,
) -> str:
    """Render a safe single-turn wake prompt where all page content is untrusted-delimited."""
    router = router_result if isinstance(router_result, dict) else {}
    region_diff = event.details.get("region_diff") if isinstance(event.details, dict) else None
    region_text = ""
    if isinstance(region_diff, dict):
        region_text = _wrap_untrusted_page_data(
            str(region_diff.get("added") or region_diff.get("after") or "").strip()
        )
    values = {
        "event_id": event.event_id,
        "event_kind": event.event_kind,
        "profile": event.profile,
        "target_id": event.target_id,
        "sources": ",".join(event.sources),
        "url": _wrap_untrusted_page_data(event.url),
        "title": _wrap_untrusted_page_data(event.title),
        "region_diff": region_text,
        "router_reason": str(router.get("reason") or "event_detected"),
        "router_action": str(router.get("suggested_action") or router.get("action") or "handle_event"),
        "untrusted_context": _render_untrusted_event_context(event),
    }
    tpl = str(template).strip() if template and str(template).strip() else DEFAULT_WAKE_PROMPT_TEMPLATE
    out = tpl
    for key, val in values.items():
        out = out.replace("{" + key + "}", val)
    return out


async def _run_argv_subprocess(
    argv: list[str],
    payload_bytes: bytes,
    *,
    env: dict[str, str],
    timeout: float,
    error_label: str,
) -> tuple[int, str, str]:
    exec_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        exec_kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))

    proc = await asyncio.create_subprocess_exec(*argv, **exec_kwargs)
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(payload_bytes), timeout=timeout)
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(OSError, ValueError):
            await proc.communicate()
        raise OoneBrowserError(
            ErrorCode.WATCH_CALLBACK_FAILED,
            f"{error_label} timed out after {timeout}s.",
            details={"argv0": argv[0]},
            recoverable=True,
        )
    return (
        int(proc.returncode or 0),
        (stdout_b or b"").decode("utf-8", errors="replace"),
        (stderr_b or b"").decode("utf-8", errors="replace"),
    )


def _base_event_env(event: WatchEvent) -> dict[str, str]:
    env = dict(os.environ)
    env["OONE_BROWSER_EVENT_ID"] = event.event_id
    env["OONE_BROWSER_EVENT_KIND"] = event.event_kind
    env["OONE_BROWSER_PROFILE"] = event.profile
    env["OONE_BROWSER_CDP_PORT"] = str(event.cdp_port)
    env["OONE_BROWSER_TARGET_ID"] = event.target_id
    env["OONE_BROWSER_SOURCES"] = ",".join(event.sources)
    return env


class WatchWakeBridge:
    """Zero-token pre-filter + cooldown + single-flight external Agent wake dispatcher for `watch`."""

    def __init__(
        self,
        *,
        wake_argv: list[str],
        router_argv: list[str] | None = None,
        cooldown_seconds: float = 15.0,
        prompt_template: str | None = None,
        timeout_seconds: float = 180.0,
        router_timeout_seconds: float = 30.0,
        clock: Clock | None = None,
    ) -> None:
        if not wake_argv:
            raise InvalidArgsError("Wake bridge requires a non-empty wake command argv.")
        self._wake_argv = list(wake_argv)
        self._router_argv = list(router_argv) if router_argv else None
        self._cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._prompt_template = prompt_template
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._router_timeout_seconds = max(1.0, float(router_timeout_seconds))
        self._clock: Clock = clock or DEFAULT_CLOCK
        self._last_wake_mono: float | None = None
        self._seen_event_ids: deque[str] = deque(maxlen=128)
        self._seen_set: set[str] = set()

    def _remember_event_id(self, event_id: str) -> bool:
        if not event_id:
            return True
        if event_id in self._seen_set:
            return False
        if len(self._seen_event_ids) == self._seen_event_ids.maxlen:
            evicted = self._seen_event_ids.popleft()
            self._seen_set.discard(evicted)
        self._seen_event_ids.append(event_id)
        self._seen_set.add(event_id)
        return True

    async def _evaluate_router(self, event: WatchEvent) -> tuple[bool, dict[str, Any]]:
        if not self._router_argv:
            return True, {}
        rc, out_s, err_s = await _run_argv_subprocess(
            self._router_argv,
            (event.model_dump_json() + "\n").encode("utf-8"),
            env=_base_event_env(event),
            timeout=self._router_timeout_seconds,
            error_label="Watch wake router",
        )
        parsed = _extract_last_json_object(out_s) or {}
        if rc != 0:
            raise OoneBrowserError(
                ErrorCode.WATCH_CALLBACK_FAILED,
                f"Watch wake router exited with code {rc}.",
                details={"argv0": self._router_argv[0], "stderr_preview": redact_text(err_s[:240])},
                recoverable=True,
            )
        if "should_wake_agent" in parsed:
            return bool(parsed["should_wake_agent"]), parsed
        if "wake" in parsed:
            return bool(parsed["wake"]), parsed
        return True, parsed

    def _write_temp_event_file(self, payload: dict[str, Any]) -> Path:
        fd, raw_path = tempfile.mkstemp(prefix="oone_wake_", suffix=".json")
        path = Path(raw_path)
        try:
            if os.name != "nt":
                with suppress(OSError):
                    os.chmod(path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
                fh.write("\n")
        except OSError:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            raise
        return path

    async def handle_event(self, event: WatchEvent) -> dict[str, Any]:
        """Run optional 0-token router, enforce cooldown, and spawn one isolated Agent wake command."""
        if not self._remember_event_id(event.event_id):
            return {"event_id": event.event_id, "woken": False, "skipped_reason": "duplicate_event"}

        should_wake, router_res = await self._evaluate_router(event)
        if not should_wake:
            return {
                "event_id": event.event_id,
                "woken": False,
                "skipped_reason": str(router_res.get("reason") or "router_filtered"),
                "router_action": str(router_res.get("suggested_action") or "ignore"),
            }

        now_mono = float(self._clock.monotonic())
        is_critical = event.event_kind == "health" or str(router_res.get("priority") or "").lower() == "critical"
        if (
            not is_critical
            and self._cooldown_seconds > 0.0
            and self._last_wake_mono is not None
            and (now_mono - self._last_wake_mono) < self._cooldown_seconds
        ):
            return {"event_id": event.event_id, "woken": False, "skipped_reason": "cooldown"}

        prompt = build_wake_prompt(event, router_result=router_res, template=self._prompt_template)
        payload = {"event": event.model_dump(), "router": router_res, "prompt": prompt}
        needs_file = any("{event_file}" in tok for tok in self._wake_argv)
        event_file: Path | None = None
        try:
            if needs_file:
                event_file = self._write_temp_event_file(payload)
            rendered_argv = [
                tok.replace("{prompt}", prompt).replace("{event_file}", str(event_file or ""))
                for tok in self._wake_argv
            ]
            env = _base_event_env(event)
            env["OONE_BROWSER_WAKE_PROMPT"] = prompt
            env["OONE_BROWSER_WAKE_REASON"] = str(router_res.get("reason") or "event_detected")
            env["OONE_BROWSER_WAKE_ACTION"] = str(router_res.get("suggested_action") or "handle_event")
            if event_file is not None:
                env["OONE_BROWSER_WAKE_EVENT_FILE"] = str(event_file)

            rc, out_s, err_s = await _run_argv_subprocess(
                rendered_argv,
                (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"),
                env=env,
                timeout=self._timeout_seconds,
                error_label="Watch wake command",
            )
            self._last_wake_mono = float(self._clock.monotonic())
            return {
                "event_id": event.event_id,
                "event_kind": event.event_kind,
                "woken": True,
                "returncode": rc,
                "router_reason": str(router_res.get("reason") or ""),
                "stdout_bytes": len(out_s.encode("utf-8")),
                "stderr_preview": redact_text(err_s[:240]),
            }
        finally:
            if event_file is not None:
                with suppress(OSError):
                    event_file.unlink(missing_ok=True)


__all__ = [
    "DEFAULT_WAKE_PROMPT_TEMPLATE",
    "WatchWakeBridge",
    "build_wake_prompt",
]
