"""Incremental delta snapshot matching, stable @eN ref preservation, and compact diff formatting (Issue #16)."""

from __future__ import annotations

import re
from typing import Any

from .models import ElementBounds, SnapshotElement, SnapshotPayload

_REF_NUM_RE = re.compile(r"^@?e(\d+)$")


def _parse_ref_num(ref: str) -> int:
    m = _REF_NUM_RE.match(str(ref or "").strip())
    return int(m.group(1)) if m else 0


def can_compute_delta(
    *,
    target_id: str,
    url_fingerprint: str,
    previous_snapshot: SnapshotPayload | None,
) -> tuple[bool, str | None]:
    """Check whether `previous_snapshot` is eligible as an incremental delta baseline."""
    if previous_snapshot is None:
        return False, "snapshot_not_found"
    if target_id and previous_snapshot.target_id and target_id != previous_snapshot.target_id:
        return False, "tab_changed"
    if url_fingerprint and previous_snapshot.url_fingerprint and url_fingerprint != previous_snapshot.url_fingerprint:
        return False, "url_changed"
    return True, None


def _center_dist(a: ElementBounds, b: ElementBounds) -> float:
    return abs(a.center_x - b.center_x) + abs(a.center_y - b.center_y)


def _match_previous_element(
    el: SnapshotElement,
    prev_elements: list[SnapshotElement],
    used_prev_indices: set[int],
    by_backend: dict[tuple[str, int], int],
    by_sem: dict[tuple[str, str, str], list[int]],
) -> SnapshotElement | None:
    # Pass 1: exact DOM node identity across SPA updates (even if text/state/bounds changed).
    if el.backend_node_id > 0:
        idx = by_backend.get((el.frame_id, el.backend_node_id))
        if idx is not None and idx not in used_prev_indices:
            used_prev_indices.add(idx)
            return prev_elements[idx]

    # Pass 2: semantic (frame_id, role, name) + nearest spatial box within 48px.
    sem_key = (el.frame_id, el.role, el.name)
    cand_indices = [i for i in by_sem.get(sem_key, ()) if i not in used_prev_indices]
    if cand_indices:
        best_idx = min(cand_indices, key=lambda i: _center_dist(el.bounds, prev_elements[i].bounds))
        if _center_dist(el.bounds, prev_elements[best_idx].bounds) <= 48.0:
            used_prev_indices.add(best_idx)
            return prev_elements[best_idx]
        # Pass 3: unique named semantic match even if shifted further (e.g. scrolled/reflowed).
        if el.name and len(cand_indices) == 1:
            used_prev_indices.add(best_idx)
            return prev_elements[best_idx]
    return None


def assign_stable_refs(
    new_elements: list[SnapshotElement],
    previous_snapshot: SnapshotPayload,
) -> list[SnapshotElement]:
    """Preserve `@eN` refs from `previous_snapshot` for unchanged/mutated elements and assign fresh monotonic refs to new ones."""
    prev_elements = list(previous_snapshot.elements)
    by_backend: dict[tuple[str, int], int] = {}
    by_sem: dict[tuple[str, str, str], list[int]] = {}
    max_ref_num = 0

    for idx, prev in enumerate(prev_elements):
        max_ref_num = max(max_ref_num, _parse_ref_num(prev.ref))
        if prev.backend_node_id > 0:
            by_backend[(prev.frame_id, prev.backend_node_id)] = idx
        by_sem.setdefault((prev.frame_id, prev.role, prev.name), []).append(idx)

    used_prev_indices: set[int] = set()
    next_ref_num = max_ref_num + 1

    # Two-phase assignment: first lock exact backend_node_id matches so Pass 2/3 never steal them.
    assigned: list[str] = [""] * len(new_elements)
    for i, el in enumerate(new_elements):
        if el.backend_node_id > 0:
            idx = by_backend.get((el.frame_id, el.backend_node_id))
            if idx is not None and idx not in used_prev_indices:
                used_prev_indices.add(idx)
                assigned[i] = prev_elements[idx].ref

    for i, el in enumerate(new_elements):
        if assigned[i]:
            continue
        matched = _match_previous_element(el, prev_elements, used_prev_indices, by_backend, by_sem)
        if matched is not None:
            assigned[i] = matched.ref
        else:
            assigned[i] = f"@e{next_ref_num}"
            next_ref_num += 1

    for el, ref in zip(new_elements, assigned):
        el.ref = ref
    return new_elements


def _element_changed(cur: SnapshotElement, prev: SnapshotElement) -> bool:
    if (
        cur.role != prev.role
        or cur.name != prev.name
        or cur.value != prev.value
        or cur.description != prev.description
        or cur.disabled != prev.disabled
        or cur.checked != prev.checked
        or cur.expanded != prev.expanded
    ):
        return True
    return (
        abs(cur.bounds.x - prev.bounds.x) >= 12.0
        or abs(cur.bounds.y - prev.bounds.y) >= 12.0
        or abs(cur.bounds.width - prev.bounds.width) >= 12.0
        or abs(cur.bounds.height - prev.bounds.height) >= 12.0
    )


def _format_element_line(prefix: str, el: SnapshotElement) -> str:
    b = el.bounds
    parts = [f"{prefix} {el.ref}", f"[{el.role}]"]
    if el.name:
        parts.append(f'"{el.name}"')
    if el.value:
        parts.append(f'val="{el.value}"')
    if el.description and el.description != el.name:
        parts.append(f"desc=\"{el.description}\"")
    parts.append(f"({int(round(b.x))},{int(round(b.y))} {int(round(b.width))}x{int(round(b.height))})")
    flags: list[str] = []
    if el.disabled:
        flags.append("disabled")
    if el.checked is not None:
        flags.append(f"checked={str(el.checked).lower()}")
    if el.expanded is not None:
        flags.append(f"expanded={str(el.expanded).lower()}")
    if flags:
        parts.append("[" + ",".join(flags) + "]")
    return " ".join(parts)


def compute_snapshot_delta(
    current: SnapshotPayload,
    previous: SnapshotPayload,
) -> tuple[dict[str, Any], str]:
    """Compute structured delta summary and ultra-compact delta observation text."""
    prev_by_ref = {el.ref: el for el in previous.elements if el.ref}
    cur_by_ref = {el.ref: el for el in current.elements if el.ref}

    added: list[SnapshotElement] = []
    changed: list[SnapshotElement] = []
    unchanged_count = 0

    for el in current.elements:
        old = prev_by_ref.get(el.ref)
        if old is None:
            added.append(el)
        elif _element_changed(el, old):
            changed.append(el)
        else:
            unchanged_count += 1

    removed = [el for el in previous.elements if el.ref and el.ref not in cur_by_ref]
    title_changed = current.title != previous.title
    scroll_changed = (
        abs(current.scroll_x - previous.scroll_x) >= 12.0
        or abs(current.scroll_y - previous.scroll_y) >= 12.0
    )

    lines = [
        f"[PAGE DELTA] {current.url} | {current.title} | base={previous.snapshot_id} -> {current.snapshot_id} | "
        f"vp={int(round(current.viewport.width))}x{int(round(current.viewport.height))}",
        f"[SUMMARY] total={current.element_count} | unchanged={unchanged_count} (omitted) | "
        f"+{len(added)} added | ~{len(changed)} changed | -{len(removed)} removed",
    ]
    if title_changed:
        lines.append(f'[TITLE] "{previous.title}" -> "{current.title}"')
    if scroll_changed:
        lines.append(
            f"[SCROLL] ({int(round(previous.scroll_x))},{int(round(previous.scroll_y))}) -> "
            f"({int(round(current.scroll_x))},{int(round(current.scroll_y))})"
        )
    for el in added:
        lines.append(_format_element_line("+", el))
    for el in changed:
        lines.append(_format_element_line("~", el))
    for el in removed:
        lines.append(f'- {el.ref} [{el.role}] "{el.name}"')
    if not added and not changed and not removed and not title_changed and not scroll_changed:
        lines.append("[NO CHANGES] All tracked elements and page state are identical to baseline.")

    delta_meta: dict[str, Any] = {
        "mode": "delta",
        "base_snapshot_id": previous.snapshot_id,
        "added_count": len(added),
        "changed_count": len(changed),
        "removed_count": len(removed),
        "unchanged_count": unchanged_count,
        "title_changed": title_changed,
        "scroll_changed": scroll_changed,
        "added_refs": [el.ref for el in added],
        "changed_refs": [el.ref for el in changed],
        "removed_refs": [el.ref for el in removed],
    }
    return delta_meta, "\n".join(lines)


__all__ = [
    "assign_stable_refs",
    "can_compute_delta",
    "compute_snapshot_delta",
]
