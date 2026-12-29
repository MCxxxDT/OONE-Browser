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

from collections.abc import Mapping
from contextlib import suppress
from fnmatch import fnmatchcase
import json
import re
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.redaction import redact_url
from .errors import ErrorCode, InvalidArgsError, OoneBrowserError
from .models import (
    RecipeAnchor,
    RecipeDefinition,
    RecipeStep,
    RiskLevel,
    SnapshotElement,
    SnapshotPayload,
)
from .paths import BrowserPaths, validate_profile_name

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


def _match_wildcard_url(
    pat: str,
    *,
    cur_scheme: str,
    cur_netloc: str,
    cur_path: str,
    cur_pq: str,
) -> bool:
    if "://" not in pat:
        return fnmatchcase(f"{cur_scheme}://{cur_netloc}{cur_pq}", pat)
    scheme_pat, rest = pat.split("://", 1)
    if "/" in rest:
        host_pat, path_rest = rest.split("/", 1)
        path_pat = "/" + path_rest
    elif "?" in rest:
        host_pat, query_rest = rest.split("?", 1)
        path_pat = "/?" + query_rest
    else:
        host_pat, path_pat = rest, "/*"
    if not fnmatchcase(cur_scheme, scheme_pat.lower()):
        return False
    if not fnmatchcase(cur_netloc, host_pat.lower()):
        return False
    if "?" in path_pat:
        return fnmatchcase(cur_pq, path_pat)
    return fnmatchcase(cur_path, path_pat) or fnmatchcase(cur_pq, path_pat)


def url_matches_pattern(current_url: str, pattern: str) -> bool:
    """Match sanitized URL by strict origin + segment-boundary path (or bounded wildcard globs)."""
    pat = str(pattern or "").strip()
    if not pat:
        return True
    cur = redact_url(str(current_url or "").strip())
    p_cur = _safe_urlparse(cur) if cur else None
    if p_cur is None:
        return False

    cur_scheme = p_cur.scheme.lower()
    cur_netloc = _normalize_netloc(p_cur)
    cur_path = p_cur.path or "/"
    cur_pq = f"{cur_path}?{p_cur.query}" if p_cur.query else cur_path

    if "*" in pat:
        return _match_wildcard_url(
            pat, cur_scheme=cur_scheme, cur_netloc=cur_netloc, cur_path=cur_path, cur_pq=cur_pq
        )

    p_pat = _safe_urlparse(pat)
    if p_pat is None:
        return False
    if p_pat.scheme and p_pat.netloc:
        if cur_scheme != p_pat.scheme.lower() or cur_netloc != _normalize_netloc(p_pat):
            return False
        if not _path_matches_prefix(cur_path, p_pat.path or "/"):
            return False
        if p_pat.query:
            return p_cur.query == p_pat.query or p_cur.query.startswith(p_pat.query + "&")
        return True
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


def _validate_type_step(step: RecipeStep, ctx: str, discovered_vars: list[str]) -> None:
    if step.text_template is None:
        raise InvalidArgsError(f"{ctx} requires `text_template` (or `text`).")
    if step.anchor is not None:
        validate_anchor_has_selector(step.anchor, context=ctx)
    for v in extract_template_variables(step.text_template):
        if v not in discovered_vars:
            discovered_vars.append(v)


def _validate_recipe_step(step: RecipeStep, idx: int, discovered_vars: list[str]) -> None:
    ctx = f"step[{idx}] ({step.op})"
    if step.op in {"click", "assert_anchor"}:
        validate_anchor_has_selector(step.anchor, context=ctx)
    elif step.op == "type":
        _validate_type_step(step, ctx, discovered_vars)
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
        _validate_recipe_step(step, idx, discovered_vars)

    return recipe.model_copy(update={"variables": discovered_vars})


_COMPATIBLE_ANCHOR_ROLES: dict[str, frozenset[str]] = {
    "button": frozenset({"button", "clickable", "link", "menuitem", "tab", "generic"}),
    "clickable": frozenset({"clickable", "button", "link", "menuitem", "tab", "generic"}),
    "link": frozenset({"link", "button", "clickable", "menuitem", "tab"}),
    "switch": frozenset({"switch", "checkbox", "radio", "button"}),
    "checkbox": frozenset({"checkbox", "switch", "radio"}),
    "textbox": frozenset({"textbox", "searchbox", "combobox"}),
    "combobox": frozenset({"combobox", "listbox", "textbox", "button"}),
}


def resolve_anchor_in_snapshot(
    snapshot: SnapshotPayload,
    anchor: RecipeAnchor,
) -> tuple[SnapshotElement | None, str, int]:
    """Deterministically resolve a semantic AX anchor; falls back to compatible interactive roles if exact role misses."""
    want_role = anchor.role.strip().lower()
    want_name = anchor.name.strip()
    want_sub = anchor.name_contains.strip().lower()

    def _collect(allowed_roles: frozenset[str] | None) -> list[SnapshotElement]:
        found: list[SnapshotElement] = []
        for el in snapshot.elements:
            if allowed_roles is not None and el.role.strip().lower() not in allowed_roles:
                continue
            if want_name and el.name.strip() != want_name:
                continue
            if want_sub and want_sub not in el.name.lower():
                continue
            found.append(el)
        return found

    matches = _collect(frozenset({want_role}) if want_role else None)
    if not matches and want_role and (want_name or want_sub):
        compat = _COMPATIBLE_ANCHOR_ROLES.get(want_role)
        if compat is not None:
            matches = _collect(compat)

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
        import secrets

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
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


def remaining_steps_summary(recipe: RecipeDefinition, from_index: int) -> list[dict[str, Any]]:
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


_remaining_steps_summary = remaining_steps_summary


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


def __getattr__(name: str) -> Any:
    if name == "execute_recipe_on_session":
        from .recipe_executor import execute_recipe_on_session

        globals()["execute_recipe_on_session"] = execute_recipe_on_session
        return execute_recipe_on_session
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
