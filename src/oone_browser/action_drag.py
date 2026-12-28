"""Drag endpoint validation, resolution, pre-drag probe, and execution helper (1 feature = 1 file)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from .action_probes import enforce_hit_test_guard, probe_click_target
from .core.human_input import HumanInput
from .core.transport import RawCdpSession
from .errors import ErrorCode, InvalidArgsError, TargetNotFoundError
from .state_store import ProfileStateStore

if TYPE_CHECKING:
    from .actions import ActionExecutor


def validate_drag_args(
    *,
    ref: str | None = None,
    x: float | None = None,
    y: float | None = None,
    to_ref: str | None = None,
    to_x: float | None = None,
    to_y: float | None = None,
    dx: float | None = None,
    dy: float | None = None,
) -> None:
    """Validate mutually-exclusive drag start and destination arguments up front."""
    if ref is not None and (x is not None or y is not None):
        raise InvalidArgsError("Drag start: provide either --ref/--from-ref or (--x, --y), not both.")
    if ref is None and (x is None or y is None):
        raise InvalidArgsError("Drag start: provide either --ref/--from-ref @eN or both --x/--from-x and --y/--from-y.")

    has_to_ref = to_ref is not None
    has_to_xy = to_x is not None or to_y is not None
    has_offset = dx is not None or dy is not None
    if has_to_xy and (to_x is None or to_y is None):
        raise InvalidArgsError("Drag destination: both --to-x and --to-y must be provided together.")
    dest_modes = int(has_to_ref) + int(has_to_xy) + int(has_offset)
    if dest_modes != 1:
        raise InvalidArgsError(
            "Drag destination: provide exactly one of --to-ref @eN, (--to-x, --to-y), or (--dx / --dy)."
        )
    if to_x is not None and to_y is not None and (to_x < 0 or to_y < 0):
        raise InvalidArgsError("Drag destination coordinates (--to-x, --to-y) must be non-negative.")


async def resolve_drag_endpoints(
    executor: ActionExecutor,
    session: RawCdpSession,
    store: ProfileStateStore,
    *,
    ref: str | None = None,
    x: float | None = None,
    y: float | None = None,
    width: float = 0.0,
    height: float = 0.0,
    to_ref: str | None = None,
    to_x: float | None = None,
    to_y: float | None = None,
    dx: float | None = None,
    dy: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Resolve drag source & destination coordinates/boxes from refs, coords, or offsets."""
    validate_drag_args(ref=ref, x=x, y=y, to_ref=to_ref, to_x=to_x, to_y=to_y, dx=dx, dy=dy)
    sx, sy, sw, sh, resolved_ref, start_elem = await executor._resolve_target_box(
        session,
        store,
        x=x,
        y=y,
        ref=ref,
        width=width,
        height=height,
        required=True,
        partial_coords_msg="Drag start requires either --ref or both --x and --y.",
        negative_coords_msg="Drag start coordinates and box dimensions must be non-negative.",
        allow_offscreen_ref=force,
    )
    assert sx is not None and sy is not None
    if not force and start_elem is not None and start_elem.disabled:
        raise TargetNotFoundError(
            f"Drag source {start_elem.ref} ({start_elem.role} {start_elem.name!r}) is disabled; refusing drag (pass --force to override).",
            code=ErrorCode.ELEMENT_DISABLED,
            details={"ref": start_elem.ref, "role": start_elem.role, "name": start_elem.name, "reason": "snapshot_disabled"},
        )

    resolved_to_ref: str | None = None
    ew, eh = 0.0, 0.0
    if to_ref is not None:
        ex, ey, ew, eh, resolved_to_ref, _end_elem = await executor._resolve_target_box(
            session,
            store,
            x=None,
            y=None,
            ref=to_ref,
            width=0.0,
            height=0.0,
            required=True,
            partial_coords_msg="Drag destination requires --to-ref or (--to-x, --to-y).",
            negative_coords_msg="Drag destination coordinates must be non-negative.",
            allow_offscreen_ref=force,
        )
        assert ex is not None and ey is not None
    elif to_x is not None and to_y is not None:
        ex, ey = round(float(to_x), 1), round(float(to_y), 1)
    else:
        ex = max(1.0, round(sx + float(dx or 0.0), 1))
        ey = max(1.0, round(sy + float(dy or 0.0), 1))

    return {
        "from_x": sx,
        "from_y": sy,
        "from_width": sw,
        "from_height": sh,
        "to_x": ex,
        "to_y": ey,
        "to_width": ew,
        "to_height": eh,
        "preserve_delta": (to_ref is None and to_x is None and to_y is None),
        "ref": resolved_ref,
        "to_ref": resolved_to_ref,
        "start_elem": start_elem,
    }


async def run_drag_with_probe(
    session: RawCdpSession,
    hi: HumanInput,
    endpoints: dict[str, Any],
    *,
    button: Literal["left", "right", "middle"] = "left",
    steps: int | None = None,
    duration_ms: int | None = None,
    jitter: bool = True,
    overshoot: bool = True,
    force: bool = False,
) -> tuple[dict[str, Any], float | None, float | None]:
    """Run live-DOM pre-drag hit-test on source point, then execute human Bezier drag."""
    sx = float(endpoints["from_x"])
    sy = float(endpoints["from_y"])
    start_elem = endpoints.get("start_elem")
    resolved_ref = endpoints.get("ref")
    hit = await probe_click_target(
        session,
        sx,
        sy,
        expected_bounds=(start_elem.bounds if start_elem is not None else None),
        expected_role=(start_elem.role if start_elem is not None else ""),
        expected_name=(start_elem.name if start_elem is not None else ""),
    )
    hit_meta = enforce_hit_test_guard(hit, x=sx, y=sy, ref=resolved_ref, force=force, action_noun="drag")

    dragged = await hi.drag(
        sx,
        sy,
        float(endpoints["to_x"]),
        float(endpoints["to_y"]),
        from_width=float(endpoints["from_width"]),
        from_height=float(endpoints["from_height"]),
        to_width=float(endpoints["to_width"]),
        to_height=float(endpoints["to_height"]),
        button=button,
        steps=steps,
        duration_ms=duration_ms,
        jitter=jitter,
        overshoot=overshoot,
        preserve_delta=bool(endpoints.get("preserve_delta")),
        focus=True,
    )
    if resolved_ref is not None:
        dragged["ref"] = resolved_ref
    if endpoints.get("to_ref") is not None:
        dragged["to_ref"] = endpoints["to_ref"]
    if hit_meta is not None:
        dragged["hit_test"] = hit_meta
    return dragged, float(dragged["to_x"]), float(dragged["to_y"])
