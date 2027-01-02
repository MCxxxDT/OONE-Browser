"""Pure-stdlib ultra-compact CLI response formatter for Coding Agents (`-c` / `--compact` / `OONE_BROWSER_COMPACT=1`).

Preserves 100% of safety/control signals (`paused_and_resumed`, `dialogs_handled`,
`new_tabs_opened`, `main_world_fallback`, `pua_spans`, error codes & exit codes) while
eliminating ~70-80% of JSON envelope boilerplate and string-escaping token tax.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

_UNTRUSTED_START = "<<<UNTRUSTED_PAGE_DATA>>>"
_UNTRUSTED_END = "<<<END_UNTRUSTED_PAGE_DATA>>>"
_UNTRUSTED_MARKER_RE = re.compile(r"<<<\s*(?:END_)?UNTRUSTED_PAGE_DATA\s*>>>", re.IGNORECASE)


def _wrap_untrusted_page_data(text: str) -> str:
    """Frame external page text with an unmistakable data boundary while neutralizing delimiter breakouts."""
    safe = _UNTRUSTED_MARKER_RE.sub("[stripped_boundary_tag]", text)
    return f"{_UNTRUSTED_START}\n{safe}\n{_UNTRUSTED_END}"


def is_compact_output_enabled(explicit_flag: bool | None) -> bool:
    """Resolve CLI compact mode from explicit `-c/--compact`/`--no-compact` flag or `OONE_BROWSER_COMPACT=1`."""
    if explicit_flag is not None:
        return bool(explicit_flag)
    return os.getenv("OONE_BROWSER_COMPACT", "").strip().lower() in {"1", "true", "yes"}


def _fmt_num(val: Any) -> str:
    if isinstance(val, float):
        return str(int(val)) if val.is_integer() else f"{val:.1f}"
    return str(val)


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _collect_meta_alerts(meta: dict[str, Any], data: dict[str, Any]) -> list[str]:
    alerts: list[str] = []
    if data.get("still_paused"):
        cur = data.get("current_page") if isinstance(data.get("current_page"), dict) else {}
        reason = data.get("pause_reason") or data.get("control_reason") or "user_takeover"
        url = cur.get("url") or ""
        alerts.append(
            f"[STILL_PAUSED] waited={data.get('waited_seconds', 0)}s reason={reason} url={url} "
            "| DO NOT end turn or ask user; immediately run `oone-browser -c await-resume` (or browser_await_resume) to keep listening."
        )
    elif data.get("paused_and_resumed"):
        cur = data.get("current_page") if isinstance(data.get("current_page"), dict) else {}
        reason = data.get("pause_reason") or "user_takeover"
        url = cur.get("url") or ""
        alerts.append(
            f"[PAUSED_AND_RESUMED] action_skipped_for_recheck=true reason={reason} "
            f"waited={data.get('waited_seconds', 0)}s url={url} "
            "(re-snapshot before retrying; immediately continue unfinished steps without stopping for user chat)"
        )
    dialogs = meta.get("dialogs_handled")
    if isinstance(dialogs, list) and dialogs:
        items = [
            f"{d.get('type', 'dialog')}:{str(d.get('message', ''))[:80]}->{d.get('policy_applied') or d.get('action', '')}"
            for d in dialogs
            if isinstance(d, dict)
        ]
        if items:
            alerts.append("[DIALOGS] " + "; ".join(items))
    new_tabs = meta.get("new_tabs_opened")
    if isinstance(new_tabs, list) and new_tabs:
        alerts.append("[NEW_TABS] " + ",".join(str(t) for t in new_tabs))
    if meta.get("main_world_fallback"):
        alerts.append("[WARN] main_world_fallback=true")
    ov = meta.get("overlay")
    if isinstance(ov, dict) and ov.get("warning"):
        alerts.append(f"[OVERLAY_WARN] {ov['warning']}")
    return alerts


def _append_pua_if_present(lines: list[str], obj: dict[str, Any]) -> None:
    spans = obj.get("pua_spans")
    if isinstance(spans, list) and spans:
        decoded = [s for s in spans if isinstance(s, dict) and s.get("decoded_text")]
        unresolved = [s for s in spans if isinstance(s, dict) and not s.get("decoded_text")]
        if decoded:
            summary = [f"{s.get('decoded_text')}({s.get('engine', 'local')})" for s in decoded]
            lines.append("[PUA_DECODED] " + ", ".join(summary))
        if unresolved:
            lines.append("[PUA] " + _compact_json(unresolved))


def _append_inline_diff(lines: list[str], data: dict[str, Any]) -> None:
    diff = data.get("diff")
    if not isinstance(diff, dict):
        return
    snap_id = str(diff.get("snapshot_id") or "")
    if snap_id:
        hdr = f"# snap={snap_id}"
        if diff.get("delta_mode") and diff.get("base_snapshot_id"):
            hdr += f" delta={diff['base_snapshot_id']}"
        elif diff.get("fallback_reason"):
            hdr += f" full({diff['fallback_reason']})"
        lines.append(f"{hdr} [untrusted]")
    txt = str(diff.get("text") or "").strip()
    if txt:
        lines.append(txt)
    _append_pua_if_present(lines, diff)


def _fmt_click(data: dict[str, Any], elapsed_ms: int) -> str:
    target = data.get("ref") or f"({_fmt_num(data.get('x'))},{_fmt_num(data.get('y'))})"
    hold = f" hold={data['hold_ms']}ms" if data.get("hold_ms") else ""
    return f"OK click {target} ({_fmt_num(data.get('x'))},{_fmt_num(data.get('y'))}){hold} {elapsed_ms}ms"


def _fmt_drag(data: dict[str, Any], elapsed_ms: int) -> str:
    eng = f" [{data['drag_engine']}]" if data.get("drag_engine") and data.get("drag_engine") != "mouse" else ""
    pos = f" to_pos={data['to_pos']}" if data.get("to_pos") and data.get("to_pos") != "center" else ""
    warn = f" [WARN: {data['drag_warning']}]" if data.get("drag_warning") else ""
    return (
        f"OK drag ({_fmt_num(data.get('from_x'))},{_fmt_num(data.get('from_y'))})"
        f"->({_fmt_num(data.get('to_x'))},{_fmt_num(data.get('to_y'))}){pos}{eng} "
        f"{_fmt_num(data.get('distance_px'))}px {data.get('frames', 0)}f{warn} {elapsed_ms}ms"
    )


def _fmt_hover(data: dict[str, Any], elapsed_ms: int) -> str:
    target = data.get("ref") or f"({_fmt_num(data.get('x'))},{_fmt_num(data.get('y'))})"
    return f"OK hover {target} ({_fmt_num(data.get('x'))},{_fmt_num(data.get('y'))}) {elapsed_ms}ms"


def _fmt_type(data: dict[str, Any], elapsed_ms: int) -> str:
    ver = data.get("verification") if isinstance(data.get("verification"), dict) else {}
    v_note = f" len:{ver.get('value_length_before')}->{ver.get('value_length_after')}" if ver.get("probed") else ""
    warn = f" [WARN: {data['verification_warning']}]" if data.get("verification_warning") else ""
    return f"OK type {data.get('chars', 0)}ch{v_note}{warn} {elapsed_ms}ms"


def _fmt_key(data: dict[str, Any], elapsed_ms: int) -> str:
    mods = data.get("modifiers")
    m_str = ("+" + "+".join(mods)) if isinstance(mods, list) and mods else (f"+{mods}" if mods else "")
    return f"OK key {data.get('key', '')}{m_str} {elapsed_ms}ms"


def _fmt_scroll(data: dict[str, Any], elapsed_ms: int) -> str:
    flags = [k for k in ("at_top", "at_bottom") if data.get(k)]
    if data.get("moved") is False:
        flags.append("not_moved")
    fl = (" [" + ",".join(flags) + "]") if flags else ""
    return (
        f"OK scroll dy={_fmt_num(data.get('actual_delta_y', data.get('delta_y')))} "
        f"y:{_fmt_num(data.get('scroll_y_before'))}->{_fmt_num(data.get('scroll_y_after'))} "
        f"({data.get('scroll_target', 'page')}){fl} {elapsed_ms}ms"
    )


def _fmt_upload(data: dict[str, Any], elapsed_ms: int) -> str:
    cnt = data.get("file_count", 0)
    warn = f" [WARN: {data['verification_warning']}]" if data.get("verification_warning") else ""
    hint = f" ({data['verification_hint']})" if data.get("verification_hint") else ""
    return f"OK upload {cnt}f{warn}{hint} {elapsed_ms}ms"


_ACTION_FORMATTERS = {
    "click": _fmt_click,
    "drag": _fmt_drag,
    "hover": _fmt_hover,
    "type": _fmt_type,
    "key": _fmt_key,
    "scroll": _fmt_scroll,
    "upload": _fmt_upload,
}


def _fmt_batch_text_op(idx: Any, op: str, sdata: dict[str, Any], _ms: int, lines: list[str]) -> None:
    if sdata.get("text"):
        lines.append(f"--- step#{idx} {op} ---")
        txt = str(sdata["text"]).strip()
        lines.append(_wrap_untrusted_page_data(txt) if op == "read" else txt)
        _append_pua_if_present(lines, sdata)
    else:
        lines.append(f"  step#{idx} {op} ok")


def _fmt_batch_screenshot(idx: Any, _op: str, sdata: dict[str, Any], _ms: int, lines: list[str]) -> None:
    w = sdata.get("image_width", sdata.get("width", 0))
    h = sdata.get("image_height", sdata.get("height", 0))
    lines.append(f"  step#{idx} screenshot {sdata.get('path', '')} {w}x{h}")


def _fmt_batch_wait_change(idx: Any, _op: str, sdata: dict[str, Any], _ms: int, lines: list[str]) -> None:
    lines.append(f"  step#{idx} wait_change changed={sdata.get('changed', False)} {sdata.get('waited_seconds', 0)}s")
    added = sdata.get("added_lines")
    if isinstance(added, list) and added:
        lines.append("    + " + " | ".join(str(a) for a in added[:10]))


_BATCH_STEP_HANDLERS = {
    "snapshot": _fmt_batch_text_op,
    "read": _fmt_batch_text_op,
    "screenshot": _fmt_batch_screenshot,
    "wait_change": _fmt_batch_wait_change,
    "scroll_to_text": lambda i, _o, d, _m, out: out.append(
        f"  step#{i} scroll_to_text found={d.get('found')} scrolls={d.get('scrolls', 0)}"
        + (" clicked" if d.get("clicked") else "")
    ),
    "upload": lambda i, _o, d, _m, out: out.append(
        f"  step#{i} upload files={d.get('file_count', len(d.get('files') or []))}"
    ),
    "status": lambda i, _o, d, _m, out: out.append(
        f"  step#{i} status | {d.get('title', '')} | {d.get('url', '')}"
    ),
    "wait": lambda i, _o, d, _m, out: out.append(f"  step#{i} wait {d.get('slept_seconds', 0)}s"),
    "assert_text": lambda i, _o, d, _m, out: out.append(f"  step#{i} assert_text matched={d.get('matched', True)}"),
    "wait_text": lambda i, _o, d, _m, out: out.append(
        f"  step#{i} wait_text matched={d.get('matched', True)} {d.get('waited_seconds', 0)}s"
    ),
}


def _format_batch_steps(results: list[Any], lines: list[str]) -> None:
    for item in results:
        if not isinstance(item, dict):
            continue
        idx = item.get("index", 0)
        op = str(item.get("op") or "")
        step_ms = int(item.get("elapsed_ms") or 0)
        sdata = item.get("data") if isinstance(item.get("data"), dict) else {}
        if not item.get("ok") and not item.get("skipped"):
            err = item.get("error") if isinstance(item.get("error"), dict) else {}
            lines.append(f"  step#{idx} {op} ERR {err.get('code', 'ERROR')}: {err.get('message', '')}")
            continue
        if item.get("skipped"):
            reason = sdata.get("skipped_reason") or ("optional" if item.get("ok") else "aborted")
            lines.append(f"  step#{idx} {op} skipped({reason})")
            continue
        step_fn = _BATCH_STEP_HANDLERS.get(op)
        if step_fn is not None:
            step_fn(idx, op, sdata, step_ms, lines)
        elif op in _ACTION_FORMATTERS:
            summary = _ACTION_FORMATTERS[op](sdata, step_ms).removeprefix("OK ")
            lines.append(f"  step#{idx} {summary}")
        else:
            lines.append(f"  step#{idx} {op} ok {step_ms}ms")


def _fmt_start(data: dict[str, Any], meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    ov = data.get("overlay") if isinstance(data.get("overlay"), dict) else {}
    ov_s = f" overlay={ov.get('running')}" if ov else ""
    res_s = " resumed=True" if data.get("resumed_last_url") else ""
    lines = [
        f"OK start {data.get('ownership', meta.get('ownership', ''))} port={data.get('cdp_port', '')} "
        f"tab={data.get('target_id', '')} vis={data.get('visibility', meta.get('visibility', ''))} "
        f"tabs={data.get('page_tab_count', meta.get('page_tab_count', 0))}{ov_s}{res_s} {elapsed_ms}ms",
        f"  {data.get('title', '')} | {data.get('url', '')}",
    ]
    if data.get("resume_hint"):
        lines.append(f"[HINT] {data['resume_hint']}")
    if data.get("fingerprint_risk_hint"):
        lines.append(f"[HINT] {data['fingerprint_risk_hint']}")
    return lines


def _fmt_status(data: dict[str, Any], meta: dict[str, Any], _elapsed_ms: int) -> list[str]:
    running = bool(data.get("running", data.get("connected", False)))
    ctrl = f" control={data['control_status']}" if data.get("control_status") not in {None, "", "running"} else ""
    if not running:
        pers = bool(data.get("has_persistent_profile"))
        login = bool(data.get("has_saved_login_state"))
        resume = bool(data.get("can_resume_managed"))
        last = f" last_used={data['last_used_at_utc']}" if data.get("last_used_at_utc") else ""
        last_u = f" last_url={data['last_url']}" if data.get("last_url") else ""
        spaces = data.get("active_spaces") or []
        sp_s = f" spaces={','.join(str(s) for s in spaces)}" if spaces else ""
        lines = [
            f"OK status running=False persistent_profile={pers} saved_login={login} "
            f"can_resume_managed={resume}{ctrl}{sp_s}{last_u}{last}"
        ]
        if data.get("resume_hint"):
            lines.append(f"[HINT] {data['resume_hint']}")
        return lines
    vp = data.get("viewport") if isinstance(data.get("viewport"), dict) else {}
    vp_s = f" vp={_fmt_num(vp.get('width', 0))}x{_fmt_num(vp.get('height', 0))}" if vp else ""
    spaces = data.get("active_spaces") or []
    sp_s = f" spaces={','.join(str(s) for s in spaces)}" if spaces else ""
    return [
        f"OK status running=True {data.get('ownership', meta.get('ownership', ''))} "
        f"port={data.get('cdp_port', '')} tab={data.get('target_id', '')} "
        f"vis={data.get('visibility', meta.get('visibility', ''))} "
        f"tabs={data.get('page_tab_count', meta.get('page_tab_count', 0))}{vp_s}{ctrl}{sp_s}",
        f"  {data.get('title', '')} | {data.get('url', '')}",
    ]


def _fmt_profiles(data: dict[str, Any], _meta: dict[str, Any], _elapsed_ms: int) -> list[str]:
    profs = data.get("profiles") if isinstance(data.get("profiles"), list) else []
    lines = [f"OK profiles ({len(profs)}) root={data.get('data_dir', '')}"]
    for p in profs:
        if not isinstance(p, dict):
            continue
        state = f"RUN({p.get('ownership', '')}:{p.get('cdp_port', 0)})" if p.get("running") else "STOP"
        login = "login=saved" if p.get("has_saved_login_state") else ("profile=init" if p.get("has_persistent_profile") else "empty")
        ctrl = f" [{p['control_status']}]" if p.get("control_status") not in {None, "", "running"} else ""
        sp = p.get("active_spaces") or []
        sp_s = f" spaces={','.join(str(s) for s in sp)}" if sp else ""
        lines.append(f"  {p.get('profile', '')} | {state} | {login}{ctrl}{sp_s}")
    return lines


def _fmt_space_start(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    ov = data.get("overlay") if isinstance(data.get("overlay"), dict) else {}
    ov_s = f" overlay={ov.get('running')}" if ov else ""
    return [
        f"OK space_start space={data.get('space', '')} port={data.get('cdp_port', '')} "
        f"win={data.get('window_id', '')} hwnd={data.get('pinned_hwnd', 0)} "
        f"tab={data.get('target_id', '')} reused={data.get('reused_existing', False)}{ov_s} {elapsed_ms}ms"
    ]


def _fmt_spaces(data: dict[str, Any], _meta: dict[str, Any], _elapsed_ms: int) -> list[str]:
    items = data.get("spaces") if isinstance(data.get("spaces"), list) else []
    lines = [f"OK spaces ({len(items)}) host={data.get('host_profile', '')}"]
    for s in items:
        if not isinstance(s, dict):
            continue
        lines.append(
            f"  {s.get('space', '')} | port={s.get('cdp_port', 0)} win={s.get('window_id', '')} "
            f"hwnd={s.get('pinned_hwnd', 0)} tabs={s.get('tab_count', 0)} "
            f"ctrl={s.get('control_status', 'running')} ov={s.get('overlay_running', False)}"
        )
    return lines


def _fmt_space_finish(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    return [
        f"OK space_finish space={data.get('space', '')} kept={data.get('kept', False)} "
        f"closed_tabs={data.get('closed_count', 0)} host_untouched=True {elapsed_ms}ms"
    ]


def _fmt_tabs(data: dict[str, Any], _meta: dict[str, Any], _elapsed_ms: int) -> list[str]:
    tabs = data.get("tabs") if isinstance(data.get("tabs"), list) else []
    lines = [f"OK tabs ({len(tabs)})"]
    for t in tabs:
        if isinstance(t, dict):
            act = "*" if t.get("is_active") else " "
            lines.append(f" {act} {t.get('target_id', '')} | {t.get('title', '')} | {t.get('url', '')}")
    return lines


def _fmt_stop(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    return [f"OK stop closed={data.get('closed', False)} detached={data.get('detached', False)} {elapsed_ms}ms"]


def _fmt_screenshot(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    w = data.get("image_width", data.get("width", 0))
    h = data.get("image_height", data.get("height", 0))
    css_w = data.get("css_width")
    css_h = data.get("css_height")
    scale = data.get("coord_scale")
    scale_note = ""
    if css_w and css_h and scale:
        s_val = float(scale)
        if abs(s_val - 1.0) <= 0.03:
            scale_note = f" (css={_fmt_num(css_w)}x{_fmt_num(css_h)} 1:1)"
        else:
            scale_note = (
                f" (css={_fmt_num(css_w)}x{_fmt_num(css_h)} scale={_fmt_num(round(s_val, 2))}; "
                f"click/hover use css_xy=img_xy/{_fmt_num(round(s_val, 2))})"
            )
    return [
        f"OK screenshot {data.get('path', '')} {w}x{h}{scale_note} "
        f"{data.get('format', '')} {data.get('bytes', 0)}B {elapsed_ms}ms"
    ]


def _fmt_history_nav(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    direction = str(data.get("direction") or "back")
    if not data.get("navigated"):
        reason = str(data.get("reason") or "no_history")
        return [f"OK {direction} ({reason}) | {data.get('title', '')} | {data.get('url', '')} {elapsed_ms}ms"]
    state_lbl = f"partial({data.get('ready_state') or 'loading'})" if data.get("partial") else str(data.get("completion_status") or "ok")
    return [f"OK {direction} {state_lbl} | {data.get('title', '')} | {data.get('url', '')} {elapsed_ms}ms"]


def _fmt_navigate(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    if data.get("partial"):
        ready = str(data.get("ready_state") or data.get("completion_status") or "loading")
        state_lbl = f"partial({ready})"
    else:
        state_lbl = str(
            data.get("completion_status")
            or data.get("ready_state")
            or data.get("load_state")
            or "ok"
        )
    return [
        f"OK navigate {state_lbl} | {data.get('title', '')} | {data.get('url', '')} {elapsed_ms}ms"
    ]


def _fmt_snapshot(data: dict[str, Any], _meta: dict[str, Any], _elapsed_ms: int) -> list[str]:
    hdr = f"# snap={data.get('snapshot_id', '')}"
    if data.get("delta_mode"):
        hdr += f" delta={data.get('base_snapshot_id', '')}"
    elif isinstance(data.get("delta"), dict) and data["delta"].get("fallback_reason"):
        hdr += f" full({data['delta']['fallback_reason']})"
    lines = [f"{hdr} [untrusted]"]
    if data.get("text"):
        lines.append(str(data["text"]).strip())
    _append_pua_if_present(lines, data)
    return lines


def _fmt_read(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    flags = [
        lbl
        for key, lbl in (("overlay_backdrop_detected", "OVERLAY_BACKDROP"), ("truncated", "truncated"))
        if data.get(key)
    ]
    fl = (" [" + ",".join(flags) + "]") if flags else ""
    lines = [f"OK read | {data.get('title', '')} | {data.get('url', '')}{fl} {elapsed_ms}ms"]
    if data.get("text"):
        lines.append(_wrap_untrusted_page_data(str(data["text"]).strip()))
    _append_pua_if_present(lines, data)
    return lines


def _fmt_wait_change(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    changed = bool(data.get("changed"))
    waited = data.get("waited_seconds", 0)
    hdr = f"OK wait_change changed={changed} waited={waited}s {elapsed_ms}ms"
    lines = [hdr]
    added = data.get("added_lines") if isinstance(data.get("added_lines"), list) else []
    if added:
        lines.append(_wrap_untrusted_page_data("[ADDED]\n" + "\n".join(str(ln) for ln in added[:30])))
    elif data.get("text"):
        lines.append(_wrap_untrusted_page_data(str(data["text"]).strip()))
    return lines


def _fmt_batch(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    lines = [f"OK batch {data.get('completed_steps', 0)}/{data.get('total_steps', 0)} {elapsed_ms}ms"]
    if isinstance(data.get("results"), list):
        _format_batch_steps(data["results"], lines)
    _append_inline_diff(lines, data)
    return lines


def _fmt_decode(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    if data.get("decoded"):
        txt = str(data.get("decoded_text") or "")
        dig = f" digits={data['digits']}" if data.get("digits") and str(data["digits"]) != txt else ""
        return [
            f"OK decode {txt!r}{dig} conf={data.get('confidence', 0)} engine={data.get('engine', 'local')} {elapsed_ms}ms"
        ]
    return [
        f"OK decode needs_vision=true conf={data.get('confidence', 0)} engine={data.get('engine', 'none')} "
        f"clip={_compact_json(data.get('clip'))} {elapsed_ms}ms"
    ]


def _fmt_await_resume(data: dict[str, Any], _meta: dict[str, Any], elapsed_ms: int) -> list[str]:
    cur = data.get("current_page") if isinstance(data.get("current_page"), dict) else {}
    url = cur.get("url") or ""
    if data.get("still_paused"):
        return []
    return [
        f"[RESUMED] waited={data.get('waited_seconds', 0)}s url={url} {elapsed_ms}ms "
        "| Control handed back: immediately re-snapshot/read and continue unfinished steps without stopping for user chat."
    ]


_COMMAND_FORMATTERS = {
    "start": _fmt_start,
    "status": _fmt_status,
    "profiles": _fmt_profiles,
    "space_start": _fmt_space_start,
    "spaces": _fmt_spaces,
    "space_finish": _fmt_space_finish,
    "tabs": _fmt_tabs,
    "stop": _fmt_stop,
    "screenshot": _fmt_screenshot,
    "decode": _fmt_decode,
    "navigate": _fmt_navigate,
    "back": _fmt_history_nav,
    "forward": _fmt_history_nav,
    "snapshot": _fmt_snapshot,
    "read": _fmt_read,
    "wait_change": _fmt_wait_change,
    "batch": _fmt_batch,
    "await_resume": _fmt_await_resume,
}


def _format_error_response(cmd: str, resp: dict[str, Any], data: dict[str, Any], alerts: list[str]) -> str:
    err = resp.get("error") if isinstance(resp.get("error"), dict) else {}
    code = str(err.get("code") or "ERROR")
    msg = str(err.get("message") or "")
    lines = [*alerts, f"ERR {cmd} {code}: {msg}"]
    details = err.get("details") if isinstance(err.get("details"), dict) else {}
    if details:
        keep = {k: v for k, v in details.items() if k not in {"partial_results"} and v not in (None, "", [], {})}
        if keep:
            lines.append("  details=" + _compact_json(keep))
    if cmd == "batch" and isinstance(data.get("results"), list):
        lines.append(
            f"  batch {data.get('completed_steps', 0)}/{data.get('total_steps', 0)} "
            f"skipped={data.get('aborted_queue_count', 0)}"
        )
        _format_batch_steps(data["results"], lines)
    _append_inline_diff(lines, data)
    return "\n".join(lines)


def format_compact_response(resp: dict[str, Any]) -> str:
    """Format a standard CommandResponse dict into ultra-compact LLM-friendly plain text."""
    cmd = str(resp.get("command") or "cli")
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    meta = resp.get("meta") if isinstance(resp.get("meta"), dict) else {}
    elapsed_ms = int(meta.get("elapsed_ms") or 0)
    alerts = _collect_meta_alerts(meta, data)

    if not resp.get("ok"):
        return _format_error_response(cmd, resp, data, alerts)
    if data.get("still_paused") or data.get("paused_and_resumed"):
        return "\n".join(alerts)

    lines = list(alerts)
    action_fn = _ACTION_FORMATTERS.get(cmd)
    if action_fn is not None:
        lines.append(action_fn(data, elapsed_ms))
        _append_inline_diff(lines, data)
        return "\n".join(lines)

    cmd_fn = _COMMAND_FORMATTERS.get(cmd)
    if cmd_fn is not None:
        lines.extend(cmd_fn(data, meta, elapsed_ms))
        return "\n".join(lines)

    lines.append(f"OK {cmd} {_compact_json(data)}")
    return "\n".join(lines)


__all__ = [
    "format_compact_response",
    "is_compact_output_enabled",
]
