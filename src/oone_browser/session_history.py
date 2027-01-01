"""Zero-Runtime.enable browser history navigation (`back` / `forward`) via CDP Page.getNavigationHistory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from .core.redaction import redact_url
from .errors import InvalidArgsError
from .models import OwnershipMode, WindowVisibilityState
from .page_meta import read_raw_page_meta, read_sanitized_page_info, wait_for_navigation_commit

if TYPE_CHECKING:
    from .session_manager import SessionManager


async def execute_session_history_nav(
    mgr: SessionManager,
    *,
    direction: Literal["back", "forward"],
    steps: int = 1,
    profile: str = "default",
    cdp_http: str | None = None,
    port: int | None = None,
    target_id: str | None = None,
    wait_timeout: float = 8.0,
    wait_until: str = "auto",
    quiet_tail_seconds: float = 2.0,
    dialog_policy: Any = None,
) -> tuple[dict[str, Any], WindowVisibilityState, OwnershipMode]:
    """Navigate browser tab history back or forward cleanly using CDP Page.navigateToHistoryEntry."""
    import asyncio
    from .session_start import _maybe_unminimize_managed_window

    step_count = int(steps)
    if step_count < 1 or step_count > 20:
        raise InvalidArgsError(f"History navigation steps must be between 1 and 20, got {steps}.")

    async with mgr.attached_session(
        profile=profile, cdp_http=cdp_http, port=port, target_id=target_id, dialog_policy=dialog_policy
    ) as (store, _state, host, session, ownership):
        await _maybe_unminimize_managed_window(host, ownership=ownership)
        hist = await session.send("Page.getNavigationHistory", {}, session_id=session.sid, timeout=4.0)
        cur_idx = int(hist.get("currentIndex") if isinstance(hist, dict) and hist.get("currentIndex") is not None else -1)
        entries = hist.get("entries") if isinstance(hist, dict) and isinstance(hist.get("entries"), list) else []
        target_idx = (cur_idx - step_count) if direction == "back" else (cur_idx + step_count)

        if cur_idx < 0 or not entries or target_idx < 0 or target_idx >= len(entries):
            page_info, visibility, (page_tab_count, window_count) = await asyncio.gather(
                read_sanitized_page_info(session),
                host.async_get_window_visibility_state(session=session),
                mgr.collect_runtime_counts(session, host),
            )
            return (
                {
                    "target_id": session.tab_id,
                    "direction": direction,
                    "steps": step_count,
                    "navigated": False,
                    "reason": "at_history_start" if direction == "back" else "at_history_end",
                    "history_index": cur_idx,
                    "history_length": len(entries),
                    "can_go_back": cur_idx > 0,
                    "can_go_forward": 0 <= cur_idx < len(entries) - 1,
                    "page_tab_count": page_tab_count,
                    "window_count": window_count,
                    **page_info,
                },
                visibility,
                ownership,
            )

        target_entry = entries[target_idx]
        entry_id = int(target_entry["id"])
        target_url = str(target_entry.get("url") or "")
        lease = store.acquire_suppression_lease(reason=direction, ttl_seconds=60.0)
        try:
            previous_url = str((await read_raw_page_meta(session, timeout=1.5)).get("url") or "")
            await session.send("Page.navigateToHistoryEntry", {"entryId": entry_id}, session_id=session.sid, timeout=6.0)
            store.invalidate_active_snapshot(target_id=session.tab_id)
            commit_info = await wait_for_navigation_commit(
                session,
                expected_url=target_url or previous_url,
                previous_url=previous_url,
                timeout=max(0.2, float(wait_timeout)),
                wait_until=wait_until,
                clock=mgr._clock,
            )
            page_info, visibility, (page_tab_count, window_count) = await asyncio.gather(
                read_sanitized_page_info(session),
                host.async_get_window_visibility_state(session=session),
                mgr.collect_runtime_counts(session, host),
            )
            store.record_last_url(str(page_info.get("url") or ""))
            dialogs_handled = session.consume_handled_dialogs()
            mw_fallback = session.consume_main_world_fallback_flag()
            payload_out: dict[str, Any] = {
                "target_id": session.tab_id,
                "direction": direction,
                "steps": step_count,
                "navigated": True,
                "from_url": redact_url(previous_url),
                "history_index": target_idx,
                "history_length": len(entries),
                "can_go_back": target_idx > 0,
                "can_go_forward": target_idx < len(entries) - 1,
                "committed": bool(commit_info.get("committed", True)),
                "partial": bool(commit_info.get("partial")),
                "completion_status": str(commit_info.get("status") or "complete"),
                "ready_state": str(commit_info.get("ready_state") or "complete"),
                "navigation_elapsed_seconds": commit_info["elapsed_seconds"],
                "page_tab_count": page_tab_count,
                "window_count": window_count,
                **page_info,
            }
            if dialogs_handled:
                payload_out["dialogs_handled"] = dialogs_handled
                payload_out["_dialogs_handled"] = dialogs_handled
            if mw_fallback:
                payload_out["main_world_fallback"] = True
                payload_out["_main_world_fallback"] = True
            return payload_out, visibility, ownership
        finally:
            store.release_suppression_lease(lease, trailing_seconds=quiet_tail_seconds)
