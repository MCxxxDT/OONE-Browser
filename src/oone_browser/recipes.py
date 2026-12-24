"""Stage 3 zero-Token deterministic recipe storage, strict precondition gates, replay & self-healing.

Safety invariants:
1. Non-fixed tasks are NEVER hijacked: recipes are strictly explicit opt-in (`recipe run`) and
   enforce `start_url_pattern` + `precondition_anchors` before step 0 (0 clicks on mismatch).
2. Semantic AX anchors only: every step resolves live against zero-Runtime.enable AX snapshots;
   missing, ambiguous (>1 without `nth`), or disabled anchors halt immediately for Agent healing.
3. Human takeover mid-recipe is 100% supported (click-on-page / bottom pill `[接管]`), and on
   `[交回 Agent]` the default policy is `handoff` (never blindly continues a potentially disrupted
   plan). Optional `verify` policy continues ONLY if URL, tab, unique anchor, and non-irreversible
   invariants all hold — otherwise automatically downgrades to `handoff`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from fnmatch import fnmatchcase
import json
import random
import re
import time
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from .actions import ActionExecutor
from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.human_input import is_fast_mode
from .core.pacing import gauss_delay
from .core.redaction import redact_url
from .core.transport import RawCdpSession
from .core.window_host import ChromeWindowHost
from .errors import ControlBlockedError, ErrorCode, InvalidArgsError, OoneBrowserError
from .models import (
    ConfirmationPolicy,
    OwnershipMode,
    RecipeAnchor,
    RecipeDefinition,
    RecipeStep,
    RecipeStepOutcome,
    RiskLevel,
    SnapshotElement,
    SnapshotPayload,
    WindowVisibilityState,
)
from .paths import BrowserPaths, validate_profile_name
from .session_manager import read_sanitized_page_info
from .snapshot import capture_ax_snapshot, serialize_snapshot_output
from .state_store import ProfileStateStore

_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def extract_template_variables(template: str | None) -> list[str]:
    """Extract ordered unique `{{var}}` placeholder names from a template string."""
    if not template:
        return []
    seen: list[str] = []
    for match in _TEMPLATE_VAR_RE.finditer(str(template)):
        name = match.group(1)
        if name not in seen:
            seen.append(name)
    return seen


def render_recipe_template(template: str, variables: Mapping[str, str]) -> str:
    """Substitute `{{var}}` placeholders strictly; raises InvalidArgsError if any variable is missing."""
    required = extract_template_variables(template)
    missing = [name for name in required if name not in variables]
    if missing:
        raise InvalidArgsError(
            f"Missing required recipe variable(s): {', '.join(missing)}",
            details={"missing_variables": missing},
        )
    return _TEMPLATE_VAR_RE.sub(lambda m: str(variables[m.group(1)]), template)


def _safe_urlparse(raw: str) -> Any | None:
    """Parse URL safely, returning None on malformed host/IPv6/port syntax instead of raising ValueError."""
    try:
        parsed = urlparse(raw)
        # Trigger port validation explicitly because urlparse defers malformed port ValueError until `.port`.
        _ = parsed.port
        return parsed
    except ValueError:
        return None


def _normalize_netloc(parsed: Any) -> str:
    """Normalize `host[:port]` lowercased and stripped of default scheme ports (80/443)."""
    scheme = str(parsed.scheme or "").lower()
    host = str(parsed.hostname or "").lower()
    if not host:
        return str(parsed.netloc or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parsed.port
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return host
    return f"{host}:{port}"


def url_origin_and_path(url: str) -> str:
    """Normalize URL to `scheme://netloc/path` (dropping query/fragment) for takeover invariance checks."""
    clean = redact_url(str(url or "").strip())
    parsed = _safe_urlparse(clean)
    if parsed is None or not parsed.scheme or not parsed.netloc:
        return clean
    path = parsed.path or "/"
    return f"{parsed.scheme.lower()}://{_normalize_netloc(parsed)}{path}"


def _path_matches_prefix(current_path: str, pattern_path: str) -> bool:
    """Match URL path by segment boundary (`/admin` matches `/admin` and `/admin/x`, NOT `/administrator`)."""
    cur_p = current_path or "/"
    pat_p = pattern_path or "/"
    if pat_p == "/":
        return True
    pat_clean = pat_p.rstrip("/")
    cur_clean = cur_p.rstrip("/")
    return cur_clean == pat_clean or cur_clean.startswith(pat_clean + "/")


def url_matches_pattern(current_url: str, pattern: str) -> bool:
    """Match sanitized URL by strict origin + segment-boundary path (or bounded wildcard globs)."""
    pat = str(pattern or "").strip()
    if not pat:
        return True
    cur = redact_url(str(current_url or "").strip())
    if not cur:
        return False

    p_cur = _safe_urlparse(cur)
    if p_cur is None:
        return False
    cur_scheme = p_cur.scheme.lower()
    cur_netloc = _normalize_netloc(p_cur)
    cur_path = p_cur.path or "/"
    cur_pq = f"{cur_path}?{p_cur.query}" if p_cur.query else cur_path

    has_wildcard = ("*" in pat) or ("?" in pat)
    if has_wildcard:
        # Parse wildcard pattern carefully without letting path `*` match across host boundary.
        if "://" in pat:
            scheme_pat, rest = pat.split("://", 1)
            if "/" in rest:
                host_pat, path_rest = rest.split("/", 1)
                path_pat = "/" + path_rest
            elif "?" in rest:
                host_pat, query_rest = rest.split("?", 1)
                path_pat = "/?" + query_rest
            else:
                host_pat = rest
                path_pat = "/*"
            if not fnmatchcase(cur_scheme, scheme_pat.lower()):
                return False
            if not fnmatchcase(cur_netloc, host_pat.lower()):
                return False
            # Match path/query cleanly against path_pat.
            if "?" in path_pat:
                return fnmatchcase(cur_pq, path_pat)
            return fnmatchcase(cur_path, path_pat) or fnmatchcase(cur_pq, path_pat)
        cur_norm = f"{cur_scheme}://{cur_netloc}{cur_pq}"
        return fnmatchcase(cur_norm, pat)

    p_pat = _safe_urlparse(pat)
    if p_pat is None:
        return False
    if p_pat.scheme and p_pat.netloc:
        if cur_scheme != p_pat.scheme.lower():
            return False
        if cur_netloc != _normalize_netloc(p_pat):
            return False
        if not _path_matches_prefix(cur_path, p_pat.path or "/"):
            return False
        if p_pat.query:
            return p_cur.query == p_pat.query or p_cur.query.startswith(p_pat.query + "&")
        return True
    # Relative path-only pattern (must match on path segment boundary).
    return _path_matches_prefix(cur_path, p_pat.path or pat)


def validate_anchor_has_selector(anchor: RecipeAnchor | None, *, context: str) -> None:
    if anchor is None:
        raise InvalidArgsError(f"{context} requires a semantic `anchor`.")
    if not (anchor.role.strip() or anchor.name.strip() or anchor.name_contains.strip()):
        raise InvalidArgsError(
            f"{context} anchor must specify at least one of `role`, `name`, or `name_contains`."
        )
    if anchor.nth is not None and anchor.nth < 0:
        raise InvalidArgsError(f"{context} anchor.nth must be >= 0.")


def validate_recipe_definition(recipe: RecipeDefinition) -> RecipeDefinition:
    """Validate recipe schema, step fields, and auto-collect declared `{{var}}` variables."""
    validate_profile_name(recipe.name)
    if not recipe.steps:
        raise InvalidArgsError("Recipe must contain at least 1 step.")
    if len(recipe.steps) > 100:
        raise InvalidArgsError("Recipe cannot exceed 100 steps.")

    for idx, anc in enumerate(recipe.precondition_anchors):
        validate_anchor_has_selector(anc, context=f"precondition_anchors[{idx}]")

    discovered_vars: list[str] = list(dict.fromkeys(recipe.variables))
    for idx, step in enumerate(recipe.steps):
        ctx = f"step[{idx}] ({step.op})"
        if step.op in {"click", "assert_anchor"}:
            validate_anchor_has_selector(step.anchor, context=ctx)
        elif step.op == "type":
            if step.text_template is None:
                raise InvalidArgsError(f"{ctx} requires `text_template` (or `text`).")
            if step.anchor is not None:
                validate_anchor_has_selector(step.anchor, context=ctx)
            for v in extract_template_variables(step.text_template):
                if v not in discovered_vars:
                    discovered_vars.append(v)
        elif step.op == "key":
            if not (step.key and step.key.strip()):
                raise InvalidArgsError(f"{ctx} requires non-empty `key`.")
        elif step.op == "scroll":
            if step.delta_y is None:
                raise InvalidArgsError(f"{ctx} requires `delta_y` (or `dy`).")
            if step.anchor is not None:
                validate_anchor_has_selector(step.anchor, context=ctx)
        elif step.op == "wait":
            if step.seconds is None or step.seconds < 0:
                raise InvalidArgsError(f"{ctx} requires non-negative `seconds`.")
        elif step.op == "assert_url":
            if not (step.url_pattern and step.url_pattern.strip()):
                raise InvalidArgsError(f"{ctx} requires `url_pattern`.")

    return recipe.model_copy(update={"variables": discovered_vars})


def resolve_anchor_in_snapshot(
    snapshot: SnapshotPayload,
    anchor: RecipeAnchor,
) -> tuple[SnapshotElement | None, str, int]:
    """Deterministically resolve a semantic AX anchor; never guesses when ambiguous or missing."""
    want_role = anchor.role.strip().lower()
    want_name = anchor.name.strip()
    want_sub = anchor.name_contains.strip().lower()

    matches: list[SnapshotElement] = []
    for el in snapshot.elements:
        if want_role and el.role.strip().lower() != want_role:
            continue
        if want_name and el.name.strip() != want_name:
            continue
        if want_sub and want_sub not in el.name.lower():
            continue
        matches.append(el)

    count = len(matches)
    if count == 0:
        return None, "anchor_not_found", 0

    if anchor.nth is not None:
        if 0 <= anchor.nth < count:
            chosen = matches[anchor.nth]
        else:
            return None, "anchor_nth_out_of_range", count
    else:
        if count > 1:
            return None, "anchor_ambiguous", count
        chosen = matches[0]

    if chosen.disabled and not anchor.allow_disabled:
        return None, "anchor_disabled", count

    return chosen, "ok", count


def check_takeover_invariance(
    *,
    before_page: Mapping[str, Any],
    after_page: Mapping[str, Any],
    fresh_snapshot: SnapshotPayload | None,
    next_step: RecipeStep | None,
) -> tuple[bool, str]:
    """Verify strict 4-way invariance before allowing opt-in `--after-takeover verify` continuation."""
    if next_step is None:
        return False, "no_remaining_step"
    if next_step.irreversible:
        return False, "next_step_irreversible"
    if next_step.op == "type" and not next_step.clear_first:
        return False, "type_step_not_idempotent_without_clear"

    before_tid = str(before_page.get("target_id") or "")
    after_tid = str(after_page.get("target_id") or "")
    if before_tid and after_tid and before_tid != after_tid:
        return False, "active_tab_changed"

    before_url = url_origin_and_path(str(before_page.get("url") or ""))
    after_url = url_origin_and_path(str(after_page.get("url") or ""))
    if before_url and after_url and before_url != after_url:
        return False, "page_url_changed"

    before_tabs = int(before_page.get("page_tab_count") or 0)
    after_tabs = int(after_page.get("page_tab_count") or 0)
    if before_tabs > 0 and after_tabs > before_tabs:
        return False, "extra_tabs_opened_during_takeover"

    if next_step.anchor is not None:
        if fresh_snapshot is None:
            return False, "snapshot_unavailable"
        elem, reason, _cnt = resolve_anchor_in_snapshot(fresh_snapshot, next_step.anchor)
        if elem is None:
            return False, f"next_step_{reason}"

    return True, "invariant_ok"


class RecipeStore:
    """Atomic JSON persistence for validated Stage 3 recipes under `<data_root>/recipes/`."""

    def __init__(self, paths: BrowserPaths, *, clock: Clock | None = None) -> None:
        self._paths = paths
        self._clock: Clock = clock or DEFAULT_CLOCK

    def save(self, raw: RecipeDefinition | Mapping[str, Any] | str) -> RecipeDefinition:
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise InvalidArgsError(f"Invalid recipe JSON: {exc}") from exc
        elif isinstance(raw, RecipeDefinition):
            parsed = raw.model_dump()
        elif isinstance(raw, Mapping):
            parsed = dict(raw)
        else:
            raise InvalidArgsError("Recipe payload must be a JSON string, mapping, or RecipeDefinition.")

        try:
            recipe = RecipeDefinition.model_validate(parsed)
        except ValidationError as exc:
            first = exc.errors()[0]["msg"] if exc.errors() else str(exc)
            raise InvalidArgsError(f"Invalid recipe definition: {first}") from exc

        recipe = validate_recipe_definition(recipe)
        now_iso = ensure_utc(self._clock.now()).isoformat()
        target = self._paths.recipe_path(recipe.name)
        created_at = recipe.created_at_utc or now_iso
        version = recipe.version
        if target.is_file():
            with suppress(Exception):
                existing = RecipeDefinition.model_validate_json(target.read_text(encoding="utf-8"))
                created_at = existing.created_at_utc or created_at
                version = max(recipe.version, existing.version + 1)

        final = recipe.model_copy(
            update={
                "created_at_utc": created_at,
                "updated_at_utc": now_iso,
                "version": version,
            }
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(final.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(target)
        return final

    def load(self, name: str) -> RecipeDefinition:
        target = self._paths.recipe_path(name)
        if not target.is_file():
            raise OoneBrowserError(
                ErrorCode.RECIPE_NOT_FOUND,
                f"Recipe '{name}' not found.",
                details={"name": name},
                recoverable=True,
            )
        try:
            return RecipeDefinition.model_validate_json(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InvalidArgsError(f"Corrupted recipe '{name}': {exc}") from exc

    def list_recipes(self) -> list[dict[str, Any]]:
        rdir = self._paths.recipes_dir
        if not rdir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for fpath in sorted(rdir.glob("*.json")):
            with suppress(Exception):
                rec = RecipeDefinition.model_validate_json(fpath.read_text(encoding="utf-8"))
                items.append(
                    {
                        "name": rec.name,
                        "description": rec.description,
                        "start_url_pattern": rec.start_url_pattern,
                        "step_count": len(rec.steps),
                        "variables": rec.variables,
                        "version": rec.version,
                        "updated_at_utc": rec.updated_at_utc,
                    }
                )
        return items

    def delete(self, name: str) -> bool:
        target = self._paths.recipe_path(name)
        if not target.is_file():
            return False
        target.unlink()
        return True

    def patch_step(
        self,
        name: str,
        step_index: int,
        *,
        anchor: RecipeAnchor | Mapping[str, Any] | None = None,
        label: str | None = None,
        text_template: str | None = None,
        url_pattern: str | None = None,
        irreversible: bool | None = None,
    ) -> RecipeDefinition:
        """Self-healing helper: update a single broken step's anchor or parameters and bump version."""
        rec = self.load(name)
        if step_index < 0 or step_index >= len(rec.steps):
            raise InvalidArgsError(
                f"step_index {step_index} out of range for recipe '{name}' ({len(rec.steps)} steps)."
            )
        updates: dict[str, Any] = {}
        if anchor is not None:
            parsed_anc = anchor if isinstance(anchor, RecipeAnchor) else RecipeAnchor.model_validate(dict(anchor))
            updates["anchor"] = parsed_anc
        if label is not None:
            updates["label"] = label
        if text_template is not None:
            updates["text_template"] = text_template
        if url_pattern is not None:
            updates["url_pattern"] = url_pattern
        if irreversible is not None:
            updates["irreversible"] = bool(irreversible)

        new_steps = list(rec.steps)
        new_steps[step_index] = new_steps[step_index].model_copy(update=updates)
        patched = rec.model_copy(update={"steps": new_steps})
        return self.save(patched)


def _remaining_steps_summary(recipe: RecipeDefinition, from_index: int) -> list[dict[str, Any]]:
    return [
        {
            "index": i,
            "op": s.op,
            "label": s.label,
            "irreversible": s.irreversible,
            "anchor": s.anchor.model_dump() if s.anchor else None,
        }
        for i, s in enumerate(recipe.steps[from_index:], start=from_index)
    ]


_HIGH_RISK_STEP_KEYWORDS: tuple[str, ...] = (
    "提交",
    "付款",
    "支付",
    "下单",
    "删除",
    "清空",
    "注销",
    "发送",
    "发布",
    "submit",
    "pay",
    "checkout",
    "purchase",
    "delete",
    "remove",
    "confirm",
    "send",
    "publish",
)


def classify_step_risk(step: RecipeStep) -> tuple[RiskLevel, str]:
    """Classify a recipe step into explicit `low` / `medium` / `high` risk tier with reason."""
    if step.irreversible:
        return "high", "marked_irreversible"
    if step.risk_level is not None:
        return step.risk_level, f"explicit_risk_{step.risk_level}"
    hint_parts = [
        str(step.label or ""),
        str(step.anchor.name if step.anchor else ""),
        str(step.anchor.name_contains if step.anchor else ""),
    ]
    joined = " ".join(hint_parts).lower()
    if step.op in {"click", "key"} and any(tok in joined for tok in _HIGH_RISK_STEP_KEYWORDS):
        return "high", "high_risk_action_keyword"
    if step.op in {"click", "type", "key"}:
        return "medium", f"state_mutating_{step.op}"
    return "low", f"non_mutating_{step.op}"


async def execute_recipe_on_session(
    session: RawCdpSession,
    store: ProfileStateStore,
    host: ChromeWindowHost,
    executor: ActionExecutor,
    recipe: RecipeDefinition,
    *,
    profile: str,
    variables: Mapping[str, str] | None = None,
    start_step: int = 0,
    stop_before_irreversible: bool = True,
    confirmation_policy: ConfirmationPolicy = "by_risk",
    skip_gates: bool = False,
    dry_run: bool = False,
    fast: bool | None = None,
    visibility: WindowVisibilityState = "unknown",
    ownership: OwnershipMode = "none",
    clock: Clock | None = None,
    on_overlay_label: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    """Execute a validated recipe with 0 LLM tokens, strict preconditions, and safe pause/heal handoffs."""
    vars_map = dict(variables or {})
    if start_step < 0 or start_step >= len(recipe.steps):
        raise InvalidArgsError(
            f"--start-step {start_step} out of range for recipe '{recipe.name}' ({len(recipe.steps)} steps)."
        )

    # Pre-validate ALL required template variables across remaining steps BEFORE touching the browser!
    rendered_texts: dict[int, str] = {}
    for idx in range(start_step, len(recipe.steps)):
        st = recipe.steps[idx]
        if st.op == "type" and st.text_template is not None:
            rendered_texts[idx] = render_recipe_template(st.text_template, vars_map)

    page_targets = await session.get_page_targets()
    page_count = len(page_targets)
    win_count = await host.async_count_visible_windows(session=session)
    page_info = await read_sanitized_page_info(session)
    cur_url = str(page_info.get("url") or "")

    # Gate 1: Strict precondition check on BOTH start_step == 0 AND start_step > 0 (unless --skip-gates is explicit!).
    if not skip_gates:
        entry_url_pattern = (
            recipe.steps[start_step].url_pattern
            if (start_step > 0 and recipe.steps[start_step].url_pattern)
            else recipe.start_url_pattern
        )
        if entry_url_pattern and not url_matches_pattern(cur_url, entry_url_pattern):
            raise OoneBrowserError(
                ErrorCode.RECIPE_PRECONDITION_MISMATCH,
                f"Current URL does not match recipe '{recipe.name}' URL gate '{entry_url_pattern}' "
                f"(start_step={start_step}). Aborting recipe with 0 clicks so Agent can handle this task normally.",
                recoverable=True,
                details={
                    "recipe": recipe.name,
                    "start_step": start_step,
                    "fallback_to_agent": True,
                    "reason": "start_url_mismatch" if start_step == 0 else "resume_url_mismatch",
                    "expected_url_pattern": entry_url_pattern,
                    "current_url": cur_url,
                },
            )
        if recipe.precondition_anchors:
            pre_snap = await capture_ax_snapshot(
                session,
                interactive_only=False,
                include_offscreen=True,
                page_tab_count=page_count,
                clock=clock,
            )
            store.save_snapshot(pre_snap)
            for a_idx, anc in enumerate(recipe.precondition_anchors):
                elem, reason, cnt = resolve_anchor_in_snapshot(pre_snap, anc)
                if elem is None:
                    raise OoneBrowserError(
                        ErrorCode.RECIPE_PRECONDITION_MISMATCH,
                        f"Recipe '{recipe.name}' precondition anchor #{a_idx} failed ({reason}, start_step={start_step}). "
                        "Aborting recipe with 0 clicks so Agent can handle this task normally.",
                        recoverable=True,
                        details={
                            "recipe": recipe.name,
                            "start_step": start_step,
                            "fallback_to_agent": True,
                            "reason": f"precondition_{reason}",
                            "precondition_index": a_idx,
                            "candidate_count": cnt,
                            "current_url": cur_url,
                            "current_snapshot_text": pre_snap.text,
                        },
                    )

    if dry_run:
        first_step = recipe.steps[start_step]
        first_anchor_ok = True
        first_anchor_reason = "no_anchor"
        first_ref: str | None = None
        if first_step.anchor is not None:
            # Match precondition_anchors offscreen consistency for assert_anchor & dry-run discovery.
            check_offscreen = bool(first_step.include_offscreen or first_step.op == "assert_anchor")
            snap = await capture_ax_snapshot(
                session,
                interactive_only=(first_step.op != "assert_anchor"),
                include_offscreen=check_offscreen,
                page_tab_count=page_count,
                clock=clock,
            )
            store.save_snapshot(snap)
            el, reason, _cnt = resolve_anchor_in_snapshot(snap, first_step.anchor)
            if el is None and not check_offscreen:
                # Fallback check offscreen so dry-run reports that the anchor exists (will auto-scroll).
                snap_off = await capture_ax_snapshot(
                    session,
                    interactive_only=True,
                    include_offscreen=True,
                    page_tab_count=page_count,
                    clock=clock,
                )
                el_off, reason_off, _ = resolve_anchor_in_snapshot(snap_off, first_step.anchor)
                if el_off is not None:
                    el = el_off
                    reason = "ok_offscreen_will_scroll"
                else:
                    reason = reason_off
            first_anchor_ok = el is not None
            first_anchor_reason = reason
            first_ref = el.ref if el is not None else None
        return (
            {
                "recipe": recipe.name,
                "status": "dry_run_ok" if first_anchor_ok else "dry_run_anchor_mismatch",
                "dry_run": True,
                "preconditions_ok": not skip_gates,
                "gates_skipped": bool(skip_gates),
                "start_step": start_step,
                "total_steps": len(recipe.steps),
                "first_step_anchor_ok": first_anchor_ok,
                "first_step_anchor_reason": first_anchor_reason,
                "first_step_matched_ref": first_ref,
                "page_tab_count": page_count,
                "window_count": win_count,
            },
            0.0,
            None,
        )

    outcomes: list[RecipeStepOutcome] = []
    total_paced_wait = 0.0
    last_pacing: dict[str, Any] | None = None
    all_new_tabs: list[str] = []
    eff_policy: ConfirmationPolicy = (
        "allow_all" if (not stop_before_irreversible and confirmation_policy == "by_risk") else confirmation_policy
    )
    high_risk_auto_allowed = False
    eff_fast_replay = is_fast_mode(fast)
    jitter_rng = getattr(executor, "_rng", None) or random

    for idx in range(start_step, len(recipe.steps)):
        step = recipe.steps[idx]
        step_t0 = time.monotonic()

        # Controlled inter-step micro-jitter during non-fast replay so repeated runs never share robotic cadence.
        if idx > start_step and not eff_fast_replay:
            step_jitter = round(gauss_delay(0.12, 0.42, rng=jitter_rng), 3)
            await asyncio.sleep(step_jitter)
            total_paced_wait += step_jitter

        # Tiered confirmation guardrail: ask_all | by_risk (default) | allow_all
        step_risk, risk_reason = classify_step_risk(step)
        needs_confirm = False
        if eff_policy == "ask_all" and step_risk in {"medium", "high"}:
            needs_confirm = True
        elif eff_policy == "by_risk" and (step.irreversible or step_risk == "high"):
            needs_confirm = True
        elif eff_policy == "allow_all" and (step.irreversible or step_risk == "high"):
            high_risk_auto_allowed = True

        if needs_confirm:
            snap = await capture_ax_snapshot(
                session,
                interactive_only=True,
                include_offscreen=step.include_offscreen,
                page_tab_count=len(await session.get_page_targets()),
                clock=clock,
            )
            store.save_snapshot(snap)
            return (
                {
                    "recipe": recipe.name,
                    "status": "awaiting_confirmation",
                    "confirmation_policy": eff_policy,
                    "risk_level": step_risk,
                    "risk_reason": risk_reason,
                    "stopped_before_irreversible": bool(step.irreversible or step_risk == "high"),
                    "gates_skipped": bool(skip_gates),
                    "next_step_index": idx,
                    "completed_steps": len(outcomes),
                    "total_steps": len(recipe.steps),
                    "results": [o.model_dump() for o in outcomes],
                    "remaining_steps": _remaining_steps_summary(recipe, idx),
                    "current_snapshot": serialize_snapshot_output(snap, include_elements=False),
                    "page_tab_count": len(await session.get_page_targets()),
                    "window_count": await host.async_count_visible_windows(session=session),
                    "new_tabs_opened": all_new_tabs,
                },
                round(total_paced_wait, 3),
                last_pacing,
            )

        if on_overlay_label is not None:
            desc = step.label or step.op
            with suppress(Exception):
                on_overlay_label(f"配方 [{idx + 1}/{len(recipe.steps)}] {desc}")

        # Capture current page identity before executing step so takeover can diff cleanly!
        pre_targets = await session.get_page_targets()
        pre_info = await read_sanitized_page_info(session)
        before_page = {
            "target_id": str(session.tab_id or ""),
            "url": str(pre_info.get("url") or ""),
            "title": str(pre_info.get("title") or ""),
            "page_tab_count": len(pre_targets),
        }

        matched_el: SnapshotElement | None = None
        if step.anchor is not None:
            interactive_only = step.op != "assert_anchor"
            want_offscreen = bool(step.include_offscreen or step.op == "assert_anchor")
            eff_fast = is_fast_mode(fast)
            max_wait_s = 0.0 if eff_fast else max(0.0, float(step.wait_for_anchor_seconds))
            poll_deadline = time.monotonic() + max_wait_s
            scrolled_attempts = 0
            anchor_reason = "anchor_not_found"
            cand_count = 0

            while True:
                snap = await capture_ax_snapshot(
                    session,
                    interactive_only=interactive_only,
                    include_offscreen=want_offscreen,
                    page_tab_count=len(pre_targets),
                    clock=clock,
                )
                store.save_snapshot(snap)
                matched_el, anchor_reason, cand_count = resolve_anchor_in_snapshot(snap, step.anchor)
                if matched_el is not None:
                    break

                # If actionable step missed in-viewport, check if the anchor exists offscreen and auto-scroll!
                if not want_offscreen and anchor_reason == "anchor_not_found" and scrolled_attempts < 2:
                    snap_off = await capture_ax_snapshot(
                        session,
                        interactive_only=interactive_only,
                        include_offscreen=True,
                        page_tab_count=len(pre_targets),
                        clock=clock,
                    )
                    off_el, _off_reason, _off_cnt = resolve_anchor_in_snapshot(snap_off, step.anchor)
                    if off_el is not None:
                        vp_h = float(snap_off.viewport.height or 720.0)
                        dy_needed = off_el.bounds.center_y - (vp_h * 0.45)
                        dy_clamped = max(-650.0, min(650.0, dy_needed))
                        if abs(dy_clamped) >= 20.0:
                            scrolled_attempts += 1
                            await executor.scroll(
                                session,
                                store,
                                profile=profile,
                                delta_y=dy_clamped,
                                pace="none",
                                fast=fast,
                                visibility=visibility,
                                ownership=ownership,
                            )
                            continue

                # Bounded short wait for async SPA modals / drawers to finish rendering.
                if anchor_reason in {"anchor_not_found", "anchor_disabled"} and time.monotonic() < poll_deadline:
                    # Respect pause/abort immediately during polling wait.
                    if executor._control_gate is not None:  # noqa: SLF001
                        from .hooks import enforce_control_gate

                        await enforce_control_gate(
                            executor._control_gate,  # noqa: SLF001
                            profile=profile,
                            command="recipe",
                        )
                    await asyncio.sleep(0.28)
                    continue
                break

            if matched_el is None:
                raise OoneBrowserError(
                    ErrorCode.RECIPE_STEP_FAILED,
                    f"Recipe '{recipe.name}' step #{idx} ({step.label or step.op}) failed anchor lookup: "
                    f"{anchor_reason} (candidates={cand_count}). Stopping safely for Agent self-healing.",
                    recoverable=True,
                    details={
                        "recipe": recipe.name,
                        "status": "needs_agent_heal",
                        "failed_step_index": idx,
                        "anchor_reason": anchor_reason,
                        "candidate_count": cand_count,
                        "expected_anchor": step.anchor.model_dump(),
                        "completed_steps": len(outcomes),
                        "total_steps": len(recipe.steps),
                        "partial_results": [o.model_dump() for o in outcomes],
                        "remaining_steps": _remaining_steps_summary(recipe, idx),
                        "current_url": str(pre_info.get("url") or ""),
                        "current_snapshot_text": snap.text,
                        "heal_hint": (
                            f"Inspect current_snapshot_text, handle any popup or layout change, "
                            f"update step #{idx} via `oone-browser recipe patch {recipe.name} --step {idx} ...`, "
                            f"then resume via `--start-step {idx}` (or `{idx + 1}` if already performed)."
                        ),
                    },
                )

        try:
            step_data: dict[str, Any] = {}
            if step.op == "assert_anchor":
                assert matched_el is not None
                step_data = {"asserted": True, "ref": matched_el.ref, "name": matched_el.name}
            elif step.op == "assert_url":
                assert step.url_pattern is not None
                now_url = str((await read_sanitized_page_info(session)).get("url") or "")
                if not url_matches_pattern(now_url, step.url_pattern):
                    raise OoneBrowserError(
                        ErrorCode.RECIPE_STEP_FAILED,
                        f"Recipe '{recipe.name}' step #{idx} assert_url mismatch: expected '{step.url_pattern}', got '{now_url}'.",
                        recoverable=True,
                        details={
                            "recipe": recipe.name,
                            "status": "needs_agent_heal",
                            "failed_step_index": idx,
                            "anchor_reason": "url_assertion_failed",
                            "expected_url_pattern": step.url_pattern,
                            "current_url": now_url,
                            "completed_steps": len(outcomes),
                            "total_steps": len(recipe.steps),
                            "partial_results": [o.model_dump() for o in outcomes],
                            "remaining_steps": _remaining_steps_summary(recipe, idx),
                        },
                    )
                step_data = {"asserted_url": now_url}
            elif step.op == "click":
                assert matched_el is not None
                step_data, pw, pi = await executor.click(
                    session,
                    store,
                    profile=profile,
                    ref=matched_el.ref,
                    button=step.button,
                    click_count=step.click_count,
                    jitter=True,
                    pace=step.pace,
                    fast=fast,
                    visibility=visibility,
                    ownership=ownership,
                )
                total_paced_wait += pw
                last_pacing = pi
                all_new_tabs.extend(step_data.get("new_tabs_opened") or ())
            elif step.op == "type":
                step_data, pw, pi = await executor.type_text(
                    session,
                    store,
                    profile=profile,
                    text=rendered_texts[idx],
                    ref=matched_el.ref if matched_el is not None else None,
                    clear_first=step.clear_first,
                    newline_mode=step.newline_mode,
                    pace=step.pace,
                    fast=fast,
                    visibility=visibility,
                    ownership=ownership,
                )
                total_paced_wait += pw
                last_pacing = pi
                all_new_tabs.extend(step_data.get("new_tabs_opened") or ())
            elif step.op == "key":
                assert step.key is not None
                step_data, pw, pi = await executor.press_key(
                    session,
                    store,
                    profile=profile,
                    key=step.key,
                    modifiers=step.modifiers,
                    pace=step.pace,
                    fast=fast,
                    visibility=visibility,
                    ownership=ownership,
                )
                total_paced_wait += pw
                last_pacing = pi
                all_new_tabs.extend(step_data.get("new_tabs_opened") or ())
            elif step.op == "scroll":
                assert step.delta_y is not None
                step_data, pw, pi = await executor.scroll(
                    session,
                    store,
                    profile=profile,
                    delta_y=step.delta_y,
                    ref=matched_el.ref if matched_el is not None else None,
                    steps=step.steps,
                    pace=step.pace,
                    fast=fast,
                    visibility=visibility,
                    ownership=ownership,
                )
                total_paced_wait += pw
                last_pacing = pi
            elif step.op == "wait":
                step_data = await executor.wait(
                    store,
                    profile=profile,
                    seconds=step.seconds,
                    fast=fast,
                )
                total_paced_wait += float(step_data.get("slept_seconds") or 0.0)

            outcomes.append(
                RecipeStepOutcome(
                    index=idx,
                    op=step.op,
                    label=step.label,
                    ok=True,
                    matched_ref=matched_el.ref if matched_el is not None else None,
                    data=step_data,
                    elapsed_ms=int((time.monotonic() - step_t0) * 1000),
                )
            )
        except ControlBlockedError as pause_exc:
            # Attach full resume/handoff context before releasing action.lock!
            pause_exc.details.update(
                {
                    "recipe": recipe.name,
                    "interrupted_step_index": idx,
                    "completed_steps": len(outcomes),
                    "total_steps": len(recipe.steps),
                    "partial_results": [o.model_dump() for o in outcomes],
                    "remaining_steps": _remaining_steps_summary(recipe, idx),
                    "before_takeover_page": before_page,
                }
            )
            raise

    end_tabs = len(await session.get_page_targets())
    end_wins = await host.async_count_visible_windows(session=session)
    return (
        {
            "recipe": recipe.name,
            "status": "completed",
            "zero_token_replay": True,
            "confirmation_policy": eff_policy,
            "high_risk_auto_allowed": high_risk_auto_allowed,
            "gates_skipped": bool(skip_gates),
            "start_step": start_step,
            "completed_steps": len(outcomes),
            "total_steps": len(recipe.steps),
            "results": [o.model_dump() for o in outcomes],
            "page_tab_count": end_tabs,
            "window_count": end_wins,
            "new_tabs_opened": all_new_tabs,
        },
        round(total_paced_wait, 3),
        last_pacing,
    )
