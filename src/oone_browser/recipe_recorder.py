"""Zero-Runtime.enable semantic recipe recorder (captures AX anchors + auto-parameterizes inputs)."""

from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
import secrets
from typing import Any
from urllib.parse import urlsplit

from .core.clock import Clock, DEFAULT_CLOCK, ensure_utc
from .core.redaction import redact_url
from .errors import InvalidArgsError
from .models import RecipeAnchor, RecipeDefinition, RecipeStep, SnapshotElement
from .paths import BrowserPaths, validate_profile_name
from .recipes import RecipeStore, classify_step_risk

_HIGH_RISK_LABEL_TOKENS: tuple[str, ...] = (
    "提交",
    "付款",
    "支付",
    "确认支付",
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


def _is_high_risk_label(text: str) -> bool:
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _HIGH_RISK_LABEL_TOKENS)


def _derive_url_pattern(url: str) -> str:
    clean = redact_url(str(url or "").strip())
    if not clean:
        return ""
    try:
        sp = urlsplit(clean)
        if sp.scheme and sp.netloc:
            path = sp.path or "/"
            return f"{sp.scheme.lower()}://{sp.netloc.lower()}{path}"
    except ValueError:
        pass
    return clean


def _read_recording(paths: BrowserPaths, profile: str) -> dict[str, Any] | None:
    rec_path = paths.recording_path(profile)
    if not rec_path.is_file():
        return None
    try:
        parsed = json.loads(rec_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _write_recording(paths: BrowserPaths, profile: str, payload: dict[str, Any]) -> Path:
    rec_path = paths.recording_path(profile)
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = rec_path.with_name(f".{rec_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        if os.name != "nt":
            with suppress(OSError):
                os.chmod(tmp, 0o600)
        os.replace(tmp, rec_path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return rec_path


def _clear_recording(paths: BrowserPaths, profile: str) -> None:
    with suppress(OSError):
        paths.recording_path(profile).unlink(missing_ok=True)


def is_recording_active(paths: BrowserPaths, profile: str = "default") -> bool:
    rec = _read_recording(paths, profile)
    return bool(rec and rec.get("active"))


def get_recording_status(paths: BrowserPaths, profile: str = "default") -> dict[str, Any]:
    rec = _read_recording(paths, profile)
    if not rec or not rec.get("active"):
        return {"recording": False, "profile": profile, "step_count": 0}
    steps = rec.get("steps") if isinstance(rec.get("steps"), list) else []
    return {
        "recording": True,
        "profile": profile,
        "name": str(rec.get("name") or ""),
        "start_url_pattern": str(rec.get("start_url_pattern") or ""),
        "precondition_count": len(rec.get("precondition_anchors") or ()),
        "step_count": len(steps),
        "variables": list(rec.get("variables") or ()),
        "started_at_utc": str(rec.get("started_at_utc") or ""),
    }


def start_recipe_recording(
    paths: BrowserPaths,
    profile: str,
    *,
    name: str,
    start_url: str,
    precondition_elements: list[SnapshotElement] | None = None,
    url_pattern: str | None = None,
    description: str = "",
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Start capturing subsequent semantic OONE actions into a draft fixed-workflow recipe."""
    safe_name = validate_profile_name(name)
    clk = clock or DEFAULT_CLOCK
    derived_pattern = str(url_pattern or "").strip() or _derive_url_pattern(start_url)

    pre_anchors: list[dict[str, Any]] = []
    for el in (precondition_elements or ()):
        if el.name and el.role in {"button", "textbox", "searchbox", "combobox", "link", "tab"} and not el.disabled:
            pre_anchors.append(RecipeAnchor(role=el.role, name=el.name).model_dump())
            if len(pre_anchors) >= 2:
                break

    payload = {
        "active": True,
        "name": safe_name,
        "description": str(description or "").strip(),
        "start_url_pattern": derived_pattern,
        "precondition_anchors": pre_anchors,
        "variables": [],
        "steps": [],
        "started_at_utc": ensure_utc(clk.now()).isoformat(),
    }
    _write_recording(paths, profile, payload)
    return {
        "recording": True,
        "name": safe_name,
        "start_url_pattern": derived_pattern,
        "precondition_anchors": pre_anchors,
        "step_count": 0,
    }


def append_recorded_step(
    paths: BrowserPaths,
    profile: str,
    *,
    op: str,
    element: SnapshotElement | None = None,
    clear_first: bool = False,
    newline_mode: str = "shift-enter",
    key: str | None = None,
    modifiers: str | list[str] | None = None,
    delta_y: float | None = None,
) -> bool:
    """Append one semantic step to the active recording without ever storing plaintext typed secrets."""
    rec = _read_recording(paths, profile)
    if not rec or not rec.get("active"):
        return False

    steps = list(rec.get("steps") or ())
    variables = list(rec.get("variables") or ())

    anchor_dict: dict[str, Any] | None = None
    label = op
    if element is not None:
        if element.name:
            anchor_dict = RecipeAnchor(role=element.role, name=element.name).model_dump()
            label = f"{op} {element.name[:40]}"
        else:
            anchor_dict = RecipeAnchor(role=element.role).model_dump()
            label = f"{op} {element.role}"

    step_obj: dict[str, Any]
    if op == "click":
        if anchor_dict is None:
            # Never record blind pixel clicks into semantic recipes.
            return False
        high_risk = _is_high_risk_label(element.name if element else "")
        step_obj = {
            "op": "click",
            "label": label,
            "anchor": anchor_dict,
            "irreversible": high_risk,
            "risk_level": "high" if high_risk else "medium",
        }
    elif op == "type":
        if anchor_dict is None:
            return False
        var_name = f"input_{len(variables) + 1}"
        variables.append(var_name)
        step_obj = {
            "op": "type",
            "label": label,
            "anchor": anchor_dict,
            "text_template": "{{" + var_name + "}}",
            "clear_first": bool(clear_first),
            "newline_mode": newline_mode,
            "risk_level": "medium",
        }
    elif op == "key":
        if not key:
            return False
        high_risk = str(key).strip().lower() == "enter"
        step_obj = {
            "op": "key",
            "label": f"press {key}",
            "key": str(key),
            "modifiers": modifiers,
            "irreversible": False,
            "risk_level": "high" if high_risk else "medium",
        }
    elif op == "scroll":
        if delta_y is None:
            return False
        step_obj = {
            "op": "scroll",
            "label": f"scroll {int(round(float(delta_y)))}px",
            "anchor": anchor_dict,
            "delta_y": round(float(delta_y), 1),
            "risk_level": "low",
        }
    else:
        return False

    # Validate risk classification consistency
    validated_step = RecipeStep.model_validate(step_obj)
    risk_lvl, _reason = classify_step_risk(validated_step)
    final_dict = validated_step.model_dump()
    final_dict["risk_level"] = risk_lvl
    steps.append(final_dict)

    rec["steps"] = steps
    rec["variables"] = variables
    _write_recording(paths, profile, rec)
    return True


def stop_recipe_recording(
    paths: BrowserPaths,
    recipe_store: RecipeStore,
    profile: str,
    *,
    save: bool = True,
    discard: bool = False,
) -> dict[str, Any]:
    """Stop active recording, validate & optionally persist the generated semantic RecipeDefinition."""
    rec = _read_recording(paths, profile)
    if not rec or not rec.get("active"):
        raise InvalidArgsError(f"No active recipe recording for profile '{profile}'.")

    if discard:
        _clear_recording(paths, profile)
        return {
            "recording": False,
            "discarded": True,
            "saved": False,
            "name": str(rec.get("name") or ""),
            "step_count": len(rec.get("steps") or ()),
        }

    steps = list(rec.get("steps") or ())
    if not steps:
        raise InvalidArgsError(
            "Recorded 0 semantic steps (actions must use `--ref @eN` so semantic AX anchors can be captured)."
        )

    draft = {
        "name": str(rec.get("name") or ""),
        "description": str(rec.get("description") or ""),
        "start_url_pattern": str(rec.get("start_url_pattern") or ""),
        "precondition_anchors": list(rec.get("precondition_anchors") or ()),
        "steps": steps,
    }
    if save:
        saved_def: RecipeDefinition = recipe_store.save(draft)
        _clear_recording(paths, profile)
        return {
            "recording": False,
            "saved": True,
            "discarded": False,
            "path": str(paths.recipe_path(saved_def.name)),
            "recipe": saved_def.model_dump(),
        }

    validated = RecipeDefinition.model_validate(draft)
    _clear_recording(paths, profile)
    return {
        "recording": False,
        "saved": False,
        "discarded": False,
        "recipe": validated.model_dump(),
    }
