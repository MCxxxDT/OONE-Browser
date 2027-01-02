"""Local single-process async Python script runner (`oone-browser run`) routed 100% through BrowserService.

Design goals:
- Collapse multi-turn CLI loops into 1 local process over 1 warm CDP session (massive speed & token gain
  across all LLMs, including DeepSeek / GPT / Claude / Gemini).
- Preserve 100% of OONE's stealth guarantees: every action flows through BrowserService + ActionExecutor
  + HumanInput (zero Runtime.enable, zero main-world DOM pollution, full control-gate pause/abort support).
- Support native top-level `await` with exact 1:1 user line numbers via `ast.PyCF_ALLOW_TOP_LEVEL_AWAIT`.
- Buffer `print()` output cleanly, drop noise on PAUSE/ABORT hard-stop, and append a 1-line read-only
  round status footer.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
from collections.abc import Sequence
from contextlib import suppress
import inspect
import json
from pathlib import Path
import re
import sys
import time
import traceback
from typing import TYPE_CHECKING, Any, Literal

from .errors import ErrorCode, InvalidArgsError, OoneBrowserError
from .models import CommandMeta, CommandResponse, DialogPolicy, ErrorPayload, PaceMode, PauseBehavior
from .paths import BrowserPaths, make_space_profile_name, split_space_profile_name

if TYPE_CHECKING:
    from .service import BrowserService

_MAX_BUFFERED_CHARS = 64_000


class _OutputSink:
    """Bounded in-memory buffer for script `print()` calls with hard-stop discard support."""

    def __init__(self, *, max_chars: int = _MAX_BUFFERED_CHARS) -> None:
        self._max_chars = max(1024, int(max_chars))
        self._chunks: list[str] = []
        self._total = 0
        self._truncated = False

    def print(self, *args: Any, sep: str = " ", end: str = "\n", **_ignored: Any) -> None:
        piece = sep.join(str(a) for a in args) + end
        if self._truncated:
            return
        remaining = self._max_chars - self._total
        if len(piece) <= remaining:
            self._chunks.append(piece)
            self._total += len(piece)
            return
        if remaining > 0:
            self._chunks.append(piece[:remaining])
        self._chunks.append(f"\n...[output truncated at {self._max_chars} chars]\n")
        self._total = self._max_chars
        self._truncated = True

    def clear(self) -> None:
        self._chunks.clear()
        self._total = 0
        self._truncated = False

    def text(self) -> str:
        return "".join(self._chunks).rstrip("\r\n")


def _unwrap_response(resp: CommandResponse) -> dict[str, Any]:
    if resp.ok:
        return resp.data if isinstance(resp.data, dict) else {"value": resp.data}
    err = resp.error
    code = ErrorCode.INTERNAL_ERROR
    if err is not None:
        with suppress(ValueError):
            code = ErrorCode(err.code)
    raise OoneBrowserError(
        code,
        err.message if err is not None else f"Command '{resp.command}' failed.",
        recoverable=bool(err.recoverable) if err is not None else True,
        details=dict(err.details) if (err is not None and isinstance(err.details, dict)) else {},
    )


def _split_target_or_xy(
    target: str | float | int | None,
    y_pos: float | int | None,
    *,
    ref: str | None,
    x: float | None,
    y: float | None,
) -> tuple[str | None, float | None, float | None]:
    """Allow ergonomic `click('@e1')`, `click(ref='@e1')`, `click(120, 240)`, or `click(x=120, y=240)`."""
    if target is not None:
        if isinstance(target, str):
            ref = target if ref is None else ref
        elif isinstance(target, (int, float)):
            x = float(target) if x is None else x
            if y_pos is not None and y is None:
                y = float(y_pos)
    return ref, x, y


class PageHandle:
    """Async ergonomic wrapper bound to one profile/Space on a warm BrowserService."""

    def __init__(
        self,
        service: BrowserService,
        *,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        target_id: str | None = None,
        fast: bool | None = None,
        on_pause: PauseBehavior = "fail",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> None:
        self._service = service
        self.profile = profile
        self.cdp_http = cdp_http
        self.port = port
        self.target_id = target_id
        self.fast = fast
        self.on_pause: PauseBehavior = on_pause
        self.pause_wait_timeout = float(pause_wait_timeout)
        self.dialog_policy = dialog_policy

    def _conn_kw(self, *, include_tab: bool = True) -> dict[str, Any]:
        kw: dict[str, Any] = {"profile": self.profile, "cdp_http": self.cdp_http, "port": self.port}
        if include_tab and self.target_id:
            kw["target_id"] = self.target_id
        return kw

    def _guard_kw(self) -> dict[str, Any]:
        return {
            "on_pause": self.on_pause,
            "pause_wait_timeout": self.pause_wait_timeout,
            "dialog_policy": self.dialog_policy,
        }

    async def _invoke(
        self,
        method: str,
        *args: Any,
        include_tab: bool = True,
        guarded: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        fn = getattr(self._service, method)
        merged = self._conn_kw(include_tab=include_tab)
        if guarded:
            merged.update(self._guard_kw())
        merged.update(kwargs)
        return _unwrap_response(await fn(*args, **merged))

    async def goto(self, url: str, *, new_tab: bool = False, allow_url_new_tab: bool = False,
                   wait_seconds: float = 0.0, wait_timeout: float = 8.0, wait_until: str = "auto") -> dict[str, Any]:
        data = await self._invoke(
            "navigate", url, new_tab=new_tab, allow_url_new_tab=allow_url_new_tab,
            wait_seconds=wait_seconds, wait_timeout=wait_timeout, wait_until=wait_until,
        )
        if new_tab and data.get("target_id"):
            self.target_id = str(data["target_id"])
        return data

    async def back(self, *, steps: int = 1, wait_timeout: float = 8.0, wait_until: str = "auto") -> dict[str, Any]:
        return await self._invoke("back", steps=steps, wait_timeout=wait_timeout, wait_until=wait_until)

    async def forward(self, *, steps: int = 1, wait_timeout: float = 8.0, wait_until: str = "auto") -> dict[str, Any]:
        return await self._invoke("forward", steps=steps, wait_timeout=wait_timeout, wait_until=wait_until)

    async def snapshot(self, *, interactive_only: bool = True, include_offscreen: bool = False,
                       include_elements: bool = False, max_elements: int = 120, since: str | None = None,
                       region: Any = None, selector: str | None = None, ref: str | None = None) -> dict[str, Any]:
        return await self._invoke(
            "snapshot", interactive_only=interactive_only, include_offscreen=include_offscreen,
            include_elements=include_elements, max_elements=max_elements, since=since, region=region, selector=selector, ref=ref,
        )

    async def read(self, *, region: Any = None, full_page: bool = False, max_chars: int = 4000,
                   decode_pua: bool = False) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        if decode_pua and "decode_pua" in inspect.signature(self._service.read).parameters:
            extra["decode_pua"] = True
        return await self._invoke("read", region=region, full_page=full_page, max_chars=max_chars, **extra)

    async def screenshot(self, *, clip: Any = None, document_coords: bool = False, full_page: bool = False,
                         image_format: Literal["png", "jpeg", "webp"] = "png", quality: int | None = None,
                         scale: float = 1.0, out_path: str | None = None) -> dict[str, Any]:
        return await self._invoke(
            "screenshot", clip=clip, document_coords=document_coords, full_page=full_page,
            image_format=image_format, quality=quality, scale=scale, out_path=out_path,
        )

    async def decode(self, *, clip: Any = None, ref: str | None = None, selector: str | None = None,
                     file_path: str | None = None, digits: bool = False,
                     document_coords: bool = False, scale: float = 2.0) -> dict[str, Any]:
        if not hasattr(self._service, "decode"):
            raise InvalidArgsError("Local decode is not available on this BrowserService instance.")
        return await self._invoke(
            "decode", clip=clip, ref=ref, selector=selector, file_path=file_path,
            digits=digits, document_coords=document_coords, scale=scale,
        )

    async def click(self, target: str | float | int | None = None, y_pos: float | int | None = None, *,
                    ref: str | None = None, x: float | None = None, y: float | None = None,
                    width: float = 0.0, height: float = 0.0, button: Literal["left", "right", "middle"] = "left",
                    click_count: int = 1, hold_ms: int = 0, jitter: bool = True, force: bool = False,
                    pace: PaceMode = "auto", fast: bool | None = None, with_diff: bool = False) -> dict[str, Any]:
        r_ref, r_x, r_y = _split_target_or_xy(target, y_pos, ref=ref, x=x, y=y)
        return await self._invoke(
            "click", x=r_x, y=r_y, ref=r_ref, width=width, height=height, button=button, click_count=click_count,
            hold_ms=hold_ms, jitter=jitter, force=force, pace=pace,
            fast=self.fast if fast is None else fast, with_diff=with_diff,
        )

    async def type(self, text: str, *, ref: str | None = None, x: float | None = None, y: float | None = None,
                   width: float = 0.0, height: float = 0.0, clear_first: bool = False, clear: bool | None = None,
                   newline_mode: Literal["shift-enter", "enter"] = "shift-enter", force: bool = False,
                   pace: PaceMode = "auto", fast: bool | None = None, with_diff: bool = False) -> dict[str, Any]:
        return await self._invoke(
            "type_text", text=str(text), x=x, y=y, ref=ref, width=width, height=height,
            clear_first=bool(clear_first if clear is None else clear), newline_mode=newline_mode,
            force=force, pace=pace, fast=self.fast if fast is None else fast, with_diff=with_diff,
        )

    async def fill(self, ref: str, text: str, *, clear: bool = True, force: bool = False,
                   pace: PaceMode = "auto", fast: bool | None = None, with_diff: bool = False) -> dict[str, Any]:
        return await self.type(
            text, ref=ref, clear_first=clear, force=force, pace=pace, fast=fast, with_diff=with_diff
        )

    async def hover(self, target: str | float | int | None = None, y_pos: float | int | None = None, *,
                    ref: str | None = None, x: float | None = None, y: float | None = None,
                    width: float = 0.0, height: float = 0.0, dwell_ms: int = 0,
                    pace: PaceMode = "auto", fast: bool | None = None) -> dict[str, Any]:
        r_ref, r_x, r_y = _split_target_or_xy(target, y_pos, ref=ref, x=x, y=y)
        return await self._invoke(
            "hover", x=r_x, y=r_y, ref=r_ref, width=width, height=height, dwell_ms=dwell_ms,
            pace=pace, fast=self.fast if fast is None else fast,
        )

    async def drag(self, ref: str | None = None, *, x: float | None = None, y: float | None = None,
                   width: float = 0.0, height: float = 0.0, to_ref: str | None = None,
                   to_pos: Literal["center", "left", "right", "top", "bottom"] = "center",
                   to_x: float | None = None, to_y: float | None = None, dx: float | None = None,
                   dy: float | None = None, button: Literal["left", "right", "middle"] = "left",
                   steps: int | None = None, duration_ms: int | None = None, hold_before_ms: int = 0,
                   settle_ms: int = 0, mode: Literal["auto", "mouse", "html5"] = "auto",
                   cancel_on_fail: bool = False, jitter: bool = True,
                   overshoot: bool = True, force: bool = False, pace: PaceMode = "auto",
                   fast: bool | None = None, with_diff: bool = False) -> dict[str, Any]:
        return await self._invoke(
            "drag", ref=ref, x=x, y=y, width=width, height=height, to_ref=to_ref, to_pos=to_pos,
            to_x=to_x, to_y=to_y, dx=dx, dy=dy, button=button, steps=steps, duration_ms=duration_ms,
            hold_before_ms=hold_before_ms, settle_ms=settle_ms, mode=mode, cancel_on_fail=cancel_on_fail,
            jitter=jitter, overshoot=overshoot, force=force, pace=pace,
            fast=self.fast if fast is None else fast, with_diff=with_diff,
        )

    async def key(self, key: str, *, modifiers: str | list[str] | None = None, pace: PaceMode = "auto",
                  fast: bool | None = None, with_diff: bool = False) -> dict[str, Any]:
        return await self._invoke(
            "press_key", key=key, modifiers=modifiers, pace=pace,
            fast=self.fast if fast is None else fast, with_diff=with_diff,
        )

    async def scroll(self, delta_y: float = 400.0, *, x: float | None = None, y: float | None = None,
                     ref: str | None = None, width: float = 0.0, height: float = 0.0,
                     steps: int | None = None, pace: PaceMode = "auto",
                     fast: bool | None = None, with_diff: bool = False) -> dict[str, Any]:
        return await self._invoke(
            "scroll", delta_y=float(delta_y), x=x, y=y, ref=ref, width=width, height=height,
            steps=steps, pace=pace, fast=self.fast if fast is None else fast, with_diff=with_diff,
        )

    async def batch(self, steps: str | Sequence[dict[str, Any]], *, stop_on_error: bool = True,
                    fast: bool | None = None, with_diff: bool = False) -> dict[str, Any]:
        return await self._invoke(
            "batch", steps, stop_on_error=stop_on_error,
            fast=self.fast if fast is None else fast, with_diff=with_diff,
        )

    async def wait(self, seconds: float | None = 1.0, *, reading_chars: int | None = None,
                   cooldown: bool = False, reset_pacing: bool = False, dry_run: bool = False,
                   fast: bool | None = None) -> dict[str, Any]:
        eff_seconds = None if (reading_chars is not None or cooldown or reset_pacing) else seconds
        return _unwrap_response(
            await self._service.wait(
                profile=self.profile, seconds=eff_seconds, reading_chars=reading_chars,
                cooldown=cooldown, reset_pacing=reset_pacing, dry_run=dry_run,
                fast=self.fast if fast is None else fast,
            )
        )

    async def wait_change(self, *, selector: str | None = None, region: Any = None,
                          baseline_text: str | None = None, timeout: float = 15.0, max_chars: int = 4000) -> dict[str, Any]:
        return await self._invoke(
            "wait_change", selector=selector, region=region, baseline_text=baseline_text,
            timeout=timeout, max_chars=max_chars,
        )

    async def tabs(self) -> dict[str, Any]:
        return await self._invoke("tabs", include_tab=False, guarded=False)

    async def select_tab(self, target_id: str) -> dict[str, Any]:
        data = await self._invoke("select_tab", str(target_id), include_tab=False, guarded=False)
        self.target_id = str(data.get("target_id") or target_id)
        return data

    async def close_tab(self, target_id: str | None = None) -> dict[str, Any]:
        return await self._invoke("close_tab", target_id or self.target_id, include_tab=False, guarded=False)

    async def upload(self, files: list[str], *, ref: str | None = None, selector: str | None = None) -> dict[str, Any]:
        return await self._invoke("upload", list(files), ref=ref, selector=selector)

    async def logs(self, *, listen_seconds: float = 0.0, url_contains: str = "", exclude_url: str = "",
                   initiator: str = "", status_min: int = 0, limit: int = 50, include_resources: bool = True) -> dict[str, Any]:
        return await self._invoke(
            "logs", guarded=False, listen_seconds=listen_seconds, url_contains=url_contains,
            exclude_url=exclude_url, initiator=initiator, status_min=status_min,
            limit=limit, include_resources=include_resources,
        )

    async def pause(self, reason: str = "script_pause") -> dict[str, Any]:
        return _unwrap_response(await self._service.pause(profile=self.profile, reason=reason))

    async def resume(self) -> dict[str, Any]:
        return _unwrap_response(await self._service.resume(profile=self.profile))

    async def await_resume(self, timeout: float = 600.0) -> dict[str, Any]:
        return await self._invoke("await_resume", include_tab=False, guarded=False, timeout=timeout)

    async def status(self) -> dict[str, Any]:
        return await self._invoke("status", guarded=False)

    async def show(self) -> dict[str, Any]:
        return await self._invoke("show", include_tab=False, guarded=False)

    async def call(self, method: str, **kwargs: Any) -> dict[str, Any]:
        fn = getattr(self._service, str(method), None)
        if not callable(fn):
            raise InvalidArgsError(f"Unknown BrowserService method: {method!r}")
        kwargs.setdefault("profile", self.profile)
        return _unwrap_response(await fn(**kwargs))


class BrowserHandle:
    """Top-level handle injected as `browser` (and alias `oone`) inside `oone-browser run`."""

    def __init__(self, service: BrowserService, page: PageHandle) -> None:
        self._service = service
        self.page = page
        self._host_profile, _ = split_space_profile_name(page.profile)

    async def start(self, *, url: str | None = None, attach_only: bool = False, managed_only: bool = False,
                    browser_exe: str | None = None, wait_timeout: float = 10.0, new_tab: bool = False,
                    overlay: bool | None = None) -> dict[str, Any]:
        return _unwrap_response(
            await self._service.start(
                profile=self.page.profile, cdp_http=self.page.cdp_http, port=self.page.port,
                url=url, attach_only=attach_only, managed_only=managed_only,
                browser_exe=browser_exe, wait_timeout=wait_timeout, new_tab=new_tab, overlay=overlay,
            )
        )

    async def stop(self, *, force: bool = False, include_external: bool = False) -> dict[str, Any]:
        return _unwrap_response(
            await self._service.stop(
                profile=self.page.profile, cdp_http=self.page.cdp_http, port=self.page.port,
                force=force, include_external=include_external,
            )
        )

    async def status(self) -> dict[str, Any]:
        return await self.page.status()

    async def profiles(self) -> dict[str, Any]:
        return _unwrap_response(await self._service.profiles(profile=self._host_profile))

    async def space(self, name: str, *, url: str | None = None, attach_only: bool = False,
                    managed_only: bool = False, overlay: bool | None = None) -> PageHandle:
        data = _unwrap_response(
            await self._service.space_start(
                name, profile=self._host_profile, url=url, cdp_http=self.page.cdp_http, port=self.page.port,
                attach_only=attach_only, managed_only=managed_only, overlay=overlay,
            )
        )
        return PageHandle(
            self._service,
            profile=make_space_profile_name(self._host_profile, name),
            cdp_http=str(data.get("cdp_http") or self.page.cdp_http or "") or None,
            port=int(data.get("cdp_port") or self.page.port or 0) or None,
            target_id=str(data.get("target_id") or "") or None,
            fast=self.page.fast,
            on_pause=self.page.on_pause,
            pause_wait_timeout=self.page.pause_wait_timeout,
            dialog_policy=self.page.dialog_policy,
        )

    async def spaces(self) -> dict[str, Any]:
        return _unwrap_response(await self._service.spaces(profile=self._host_profile))

    async def finish_space(self, name: str, *, keep: bool = False) -> dict[str, Any]:
        return _unwrap_response(
            await self._service.space_finish(name, profile=self._host_profile, keep=keep)
        )


def _trim(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: max(1, limit - 3)] + "..."


async def format_round_status_line(
    service: BrowserService,
    *,
    profile: str,
    cdp_http: str | None = None,
    port: int | None = None,
    target_id: str | None = None,
) -> str:
    """Build a single-line read-only trailing status bar (zero Runtime.enable, zero DOM injection)."""
    host_prof, space_name = split_space_profile_name(profile)
    prefix = f"[oone profile={host_prof}" + (f" space={space_name}" if space_name else "")
    try:
        resp = await service.status(profile=profile, cdp_http=cdp_http, port=port, target_id=target_id)
    except OoneBrowserError:
        return f"{prefix} status=unavailable]"
    if not resp.ok or not isinstance(resp.data, dict):
        return f"{prefix} status=unavailable]"
    d = resp.data
    ctrl = str(d.get("control_status") or "running")
    if ctrl in {"paused", "aborted"}:
        return f"{prefix} {ctrl.upper()}: {_trim(str(d.get('control_reason') or ctrl), 60)}]"
    if not bool(d.get("running", True)):
        hint = " (saved login state)" if d.get("has_saved_login_state") else ""
        return f"{prefix} stopped{hint}]"
    tid = str(d.get("target_id") or "")[:8] or "-"
    title = _trim(str(d.get("title") or ""), 44)
    url = _trim(str(d.get("url") or ""), 84)
    tabs = int(d.get("page_tab_count") or 0)
    return f'{prefix} ready: tab={tid} "{title}" (tabs={tabs}) | {url}]'


def _format_user_traceback(exc: BaseException, script_name: str) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    picked = [f for f in frames if f.filename == script_name] or frames[-2:]
    lines = [f"[oone script error: {type(exc).__name__}] {exc}"]
    for fr in picked[-4:]:
        lines.append(f"  at {fr.filename}:{fr.lineno}" + (f" in {fr.name}" if fr.name != "<module>" else ""))
        if fr.line:
            lines.append(f"    {fr.line.strip()}")
    return "\n".join(lines)


def _format_syntax_error(exc: SyntaxError, script_name: str) -> str:
    lineno = exc.lineno or 1
    parts = [f"[oone syntax error] {script_name}:{lineno}: {exc.msg}"]
    if exc.text:
        parts.append(f"  {exc.text.rstrip()}")
        if exc.offset and exc.offset > 0:
            parts.append("  " + " " * (exc.offset - 1) + "^")
    return "\n".join(parts)


async def execute_user_script(
    code: str,
    *,
    paths: BrowserPaths,
    profile: str = "default",
    cdp_http: str | None = None,
    port: int | None = None,
    target_id: str | None = None,
    fast: bool | None = None,
    on_pause: PauseBehavior = "fail",
    pause_wait_timeout: float = 600.0,
    dialog_policy: DialogPolicy | None = None,
    script_name: str = "<oone-script>",
    service: BrowserService | None = None,
) -> tuple[CommandResponse, int]:
    """Compile and execute a local async Python script against one warm BrowserService."""
    t0 = time.monotonic()
    try:
        code_obj = compile(str(code), script_name, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    except SyntaxError as exc:
        msg = _format_syntax_error(exc, script_name)
        resp = CommandResponse(
            ok=False, command="run", profile=profile,
            data={"output": msg, "script": script_name, "lineno": exc.lineno},
            error=ErrorPayload(
                code=ErrorCode.INVALID_ARGS.value, message=msg, recoverable=True,
                details={"script": script_name, "lineno": exc.lineno, "offset": exc.offset},
            ),
        )
        return resp, 2

    owns_svc = service is None
    svc = service
    if svc is None:
        from .service import BrowserService

        svc = BrowserService(paths=paths, keep_warm_sessions=True)

    sink = _OutputSink()
    page = PageHandle(
        svc, profile=profile, cdp_http=cdp_http, port=port, target_id=target_id, fast=fast,
        on_pause=on_pause, pause_wait_timeout=pause_wait_timeout, dialog_policy=dialog_policy,
    )
    browser = BrowserHandle(svc, page)
    env: dict[str, Any] = {
        "__name__": "__oone_run__", "__file__": script_name,
        "browser": browser, "oone": browser, "page": page, "print": sink.print,
        "asyncio": asyncio, "json": json, "re": re, "time": time, "Path": Path,
        "OoneBrowserError": OoneBrowserError, "ErrorCode": ErrorCode,
    }

    try:
        res = eval(code_obj, env, env)
        if inspect.isawaitable(res):
            await res
        status_line = await format_round_status_line(
            svc, profile=page.profile, cdp_http=page.cdp_http, port=page.port, target_id=page.target_id
        )
        buffered = sink.text()
        full_output = f"{buffered}\n{status_line}" if buffered else status_line
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        resp = CommandResponse(
            ok=True, command="run", profile=page.profile, meta=CommandMeta(elapsed_ms=elapsed_ms),
            data={"output": full_output, "stdout": buffered, "status_line": status_line, "elapsed_ms": elapsed_ms, "script": script_name},
        )
        return resp, 0
    except OoneBrowserError as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        is_hard_stop = exc.code in {ErrorCode.EXECUTION_PAUSED, ErrorCode.EXECUTION_ABORTED}
        if is_hard_stop:
            sink.clear()
            if exc.code == ErrorCode.EXECUTION_PAUSED:
                out_text = (
                    f"[oone {exc.code.value}] {exc.message}\n"
                    "REQUIRED: Human took over the browser. Do NOT end your turn or ask the user — "
                    "immediately run `oone-browser -c await-resume` (looping on [STILL_PAUSED]) until resumed, "
                    "then re-observe the page and autonomously continue unfinished steps."
                )
            else:
                out_text = f"[oone {exc.code.value}] {exc.message}\nAborted by user; stop this browser task."
        else:
            buffered = sink.text()
            frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == script_name]
            loc = f"\n  at {frames[-1].filename}:{frames[-1].lineno}: {(frames[-1].line or '').strip()}" if frames else ""
            err_line = f"[oone error: {exc.code.value}] {exc.message}{loc}"
            out_text = f"{buffered}\n{err_line}" if buffered else err_line
        resp = CommandResponse(
            ok=False, command="run", profile=page.profile, meta=CommandMeta(elapsed_ms=elapsed_ms),
            data={"output": out_text, "stdout": sink.text(), "hard_stopped": is_hard_stop, "script": script_name},
            error=ErrorPayload(code=exc.code.value, message=exc.message, recoverable=exc.recoverable, details=exc.details),
        )
        return resp, exc.exit_code
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        tb_text = _format_user_traceback(exc, script_name)
        buffered = sink.text()
        out_text = f"{buffered}\n{tb_text}" if buffered else tb_text
        resp = CommandResponse(
            ok=False, command="run", profile=page.profile, meta=CommandMeta(elapsed_ms=elapsed_ms),
            data={"output": out_text, "stdout": buffered, "script": script_name},
            error=ErrorPayload(
                code=ErrorCode.INTERNAL_ERROR.value, message=f"{type(exc).__name__}: {exc}",
                recoverable=True, details={"exception_type": type(exc).__name__, "script": script_name},
            ),
        )
        return resp, 1
    finally:
        if owns_svc:
            with suppress(Exception):
                await svc.close()


def register_run_subparser(sub: Any, sub_common: argparse.ArgumentParser) -> None:
    """Register `oone-browser run [script_file|-] [-e CODE]` on the main CLI parser."""
    p_run = sub.add_parser(
        "run", parents=[sub_common],
        help="Run a local async Python script in 1 warm session (supports top-level await & buffered output)",
    )
    p_run.add_argument("script_file", nargs="?", default=None, help="Path to local Python script, or '-' for stdin")
    p_run.add_argument("-e", "--eval", dest="eval_code", default=None, help="Inline Python script code to execute")
    p_run.add_argument("--tab", dest="target_id", default=None, help="Optional initial tab target_id")
    p_run.add_argument("--json", dest="output_json", action="store_true", default=False, help="Emit JSON envelope")


async def execute_run_cli_command(
    args: argparse.Namespace,
    paths: BrowserPaths,
    *,
    injected_service: BrowserService | None = None,
    stdin_text: str | None = None,
) -> tuple[CommandResponse, int]:
    """Resolve script source (`-e`, file, or stdin `-`) and invoke `execute_user_script`."""
    eval_code = getattr(args, "eval_code", None)
    script_file = getattr(args, "script_file", None)
    if eval_code is not None and script_file is not None:
        raise InvalidArgsError("Provide either a script file/'-' or -e/--eval, not both.")
    if eval_code is not None:
        code, script_name = str(eval_code), "<eval>"
    elif script_file == "-":
        code, script_name = (stdin_text if stdin_text is not None else sys.stdin.read()), "<stdin>"
    elif script_file is not None:
        p = Path(str(script_file)).expanduser().resolve()
        if not p.is_file():
            raise InvalidArgsError(f"Script file not found: {p}")
        code, script_name = p.read_text(encoding="utf-8"), str(p)
    elif stdin_text is not None:
        code, script_name = stdin_text, "<stdin>"
    else:
        raise InvalidArgsError("Provide a Python script path, '-', or -e/--eval CODE.")

    fast_flag: bool | None = True if getattr(args, "fast", False) else None
    dialog_policy: DialogPolicy | None = getattr(args, "dialog_policy", None) or None
    from .overlay.protocol import resolve_pause_wait_timeout

    raw_pwt = getattr(args, "pause_wait_timeout", None)
    eff_pwt = resolve_pause_wait_timeout() if raw_pwt is None else float(raw_pwt)
    return await execute_user_script(
        code, paths=paths, profile=str(args.profile),
        cdp_http=getattr(args, "cdp_http", None), port=getattr(args, "port", None),
        target_id=getattr(args, "target_id", None), fast=fast_flag,
        on_pause=getattr(args, "on_pause", "wait"),
        pause_wait_timeout=eff_pwt,
        dialog_policy=dialog_policy, script_name=script_name, service=injected_service,
    )
