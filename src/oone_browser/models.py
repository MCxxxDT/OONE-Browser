"""Strongly-typed Pydantic v2 data contracts shared by CLI, MCP, and storage."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

WindowVisibilityState = Literal[
    "visible_foreground",
    "visible_unfocused",
    "minimized",
    "hidden",
    "unknown",
]
OwnershipMode = Literal["managed", "external", "none"]
ControlStatus = Literal["running", "paused", "aborted"]
PaceMode = Literal["auto", "brisk", "stealth", "none"]
PauseBehavior = Literal["wait", "fail"]
DialogPolicy = Literal["dismiss", "accept", "manual"]
AfterTakeoverPolicy = Literal["handoff", "verify"]
ConfirmationPolicy = Literal["ask_all", "by_risk", "allow_all"]
RiskLevel = Literal["low", "medium", "high"]
BrowserPreflightStatus = Literal[
    "ready",
    "launchable",
    "browser_missing",
    "port_conflict",
    "launch_timeout",
]


class BrowserPreflightResult(BaseModel):
    """Structured browser availability and CDP port diagnostics."""

    model_config = ConfigDict(extra="forbid")

    status: BrowserPreflightStatus
    cdp_http: str
    cdp_port: int
    browser_name: str | None = None
    executable_path: str | None = None
    listening_pids: list[int] = Field(default_factory=list)
    suggested_free_port: int | None = None
    reason_code: str = ""


class ViewportMetrics(BaseModel):
    """CSS layout viewport and full content dimensions."""

    model_config = ConfigDict(extra="forbid")

    width: float = 0.0
    height: float = 0.0
    device_scale_factor: float = 1.0
    content_width: float = 0.0
    content_height: float = 0.0


class TabInfo(BaseModel):
    """Sanitized representation of an open browser page target."""

    model_config = ConfigDict(extra="forbid")

    target_id: str
    title: str = ""
    url: str = ""
    is_active: bool = False


class PacingSnapshot(BaseModel):
    """Cross-process persisted natural pacing state."""

    model_config = ConfigDict(extra="forbid")

    consecutive_actions: int = 0
    total_actions: int = 0
    micro_rest_count: int = 0
    last_action_at_utc: float = 0.0
    recent_action_timestamps: list[float] = Field(default_factory=list)
    next_recommended_cooldown_seconds: float = 0.0


class ProfileState(BaseModel):
    """Persisted runtime state for a single logical browser profile."""

    model_config = ConfigDict(extra="forbid")

    profile: str
    cdp_http: str = ""
    cdp_port: int = 0
    ownership: OwnershipMode = "none"
    active_target_id: str | None = None
    owned_pids: list[int] = Field(default_factory=list)
    cursor_x: float | None = None
    cursor_y: float | None = None
    cursor_updated_at: float = 0.0
    pacing: PacingSnapshot = Field(default_factory=PacingSnapshot)
    suppressed_until_utc: float = 0.0
    control_status: ControlStatus = "running"
    control_reason: str = ""
    last_url: str = ""
    updated_at_utc: float = 0.0


class CommandMeta(BaseModel):
    """Consistent operational metadata attached to every CLI/MCP response."""

    model_config = ConfigDict(extra="forbid")

    visibility: WindowVisibilityState = "unknown"
    ownership: OwnershipMode = "none"
    paced_wait_seconds: float = 0.0
    consecutive_actions: int = 0
    next_recommended_cooldown_seconds: float = 0.0
    elapsed_ms: int = 0
    page_tab_count: int = 0
    window_count: int = 0
    new_tabs_opened: list[str] = Field(default_factory=list)
    resumed_from_pause: bool = False
    main_world_fallback: bool = False
    dialogs_handled: list[dict[str, Any]] = Field(default_factory=list)
    overlay: dict[str, Any] | None = None


class ElementBounds(BaseModel):
    """CSS viewport bounding box and center coordinates for an interactive element."""

    model_config = ConfigDict(extra="forbid")

    x: float
    y: float
    width: float
    height: float
    center_x: float
    center_y: float


class SnapshotElement(BaseModel):
    """Compact semantic AX element paired with exact CSS bounds for human-paced ref actions."""

    model_config = ConfigDict(extra="forbid")

    ref: str
    role: str
    name: str = ""
    value: str = ""
    description: str = ""
    bounds: ElementBounds
    focusable: bool = False
    disabled: bool = False
    checked: bool | None = None
    expanded: bool | None = None
    frame_id: str = ""
    backend_node_id: int = 0


class SnapshotPayload(BaseModel):
    """Cached compact AX snapshot persisted across CLI invocations."""

    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    target_id: str
    url: str = ""
    url_fingerprint: str = ""
    title: str = ""
    viewport: ViewportMetrics = Field(default_factory=ViewportMetrics)
    scroll_x: float = 0.0
    scroll_y: float = 0.0
    element_count: int = 0
    offscreen_count: int = 0
    overlay_detected: bool = False
    occluded_count: int = 0
    truncated: bool = False
    captured_at_utc: str = ""
    content_fingerprint: str = ""
    scan_options: dict[str, Any] = Field(default_factory=dict)
    font_obfuscation_detected: bool = False
    pua_char_count: int = 0
    text: str = ""
    elements: list[SnapshotElement] = Field(default_factory=list)


class RecipeAnchor(BaseModel):
    """Deterministic AX semantic anchor used by batch `match` and Stage 3 recipes (never fragile blind pixel coords)."""

    model_config = ConfigDict(extra="forbid")

    role: str = ""
    name: str = ""
    name_contains: str = ""
    nth: int | None = None
    allow_disabled: bool = False


class BatchStep(BaseModel):
    """Single validated step inside a multi-step `oone-browser batch` payload."""

    model_config = ConfigDict(extra="forbid")

    op: Literal[
        "snapshot",
        "read",
        "assert_text",
        "wait_text",
        "wait_change",
        "click",
        "drag",
        "hover",
        "type",
        "key",
        "scroll",
        "scroll_to_text",
        "upload",
        "wait",
        "screenshot",
        "status",
    ]
    ref: str | None = Field(default=None, validation_alias=AliasChoices("ref", "from_ref"))
    match: RecipeAnchor | None = None
    x: float | None = Field(default=None, validation_alias=AliasChoices("x", "from_x"))
    y: float | None = Field(default=None, validation_alias=AliasChoices("y", "from_y"))
    to_ref: str | None = None
    to_x: float | None = None
    to_y: float | None = None
    dx: float | None = None
    width: float = 0.0
    height: float = 0.0
    button: Literal["left", "right", "middle"] = "left"
    click_count: int = Field(default=1, validation_alias=AliasChoices("click_count", "count"))
    hold_ms: int = 0
    hold_before_ms: int = 0
    settle_ms: int = 0
    to_pos: Literal["center", "left", "right", "top", "bottom"] = "center"
    mode: Literal["auto", "mouse", "html5"] = "auto"
    cancel_on_fail: bool = False
    duration_ms: int | None = None
    overshoot: bool = True
    jitter: bool = True
    force: bool = False
    text: str | None = None
    clear_first: bool = Field(default=False, validation_alias=AliasChoices("clear_first", "clear"))
    newline_mode: Literal["shift-enter", "enter"] = Field(
        default="shift-enter", validation_alias=AliasChoices("newline_mode", "newline")
    )
    key: str | None = None
    modifiers: str | list[str] | None = None
    delta_y: float | None = Field(default=None, validation_alias=AliasChoices("delta_y", "dy"))
    steps: int | None = None
    seconds: float | None = None
    timeout: float | None = None
    reading_chars: int | None = None
    cooldown: bool = False
    dry_run: bool = False
    clip: str | dict[str, Any] | list[float] | None = None
    region: str | dict[str, Any] | list[float] | None = None
    follow_new_tab: bool = False
    dwell_ms: int = 0
    document_coords: bool = False
    full_page: bool = False
    max_chars: int = 4000
    contains: str | list[str] | None = None
    not_contains: str | list[str] | None = None
    gone: str | list[str] | None = None
    case_sensitive: bool = False
    image_format: Literal["png", "jpeg"] = Field(
        default="jpeg", validation_alias=AliasChoices("image_format", "format")
    )
    quality: int | None = 85
    scale: float = 1.0
    out_path: str | None = Field(default=None, validation_alias=AliasChoices("out_path", "out"))
    interactive_only: bool = True
    include_offscreen: bool = False
    include_elements: bool = False
    max_elements: int = 120
    since: str | None = None
    files: list[str] | str | None = Field(default=None, validation_alias=AliasChoices("files", "file"))
    selector: str | None = None
    max_scrolls: int = 12
    click_matched: bool = False
    optional: bool = False
    if_text: str | list[str] | None = None
    if_not_text: str | list[str] | None = None
    auto_scroll: bool = True
    dialog_policy: DialogPolicy | None = None
    pace: PaceMode = "auto"


class BatchStepResult(BaseModel):
    """Per-step execution result returned by `oone-browser batch`."""

    model_config = ConfigDict(extra="forbid")

    index: int
    op: str
    ok: bool
    skipped: bool = False
    data: dict[str, Any] | None = None
    error: ErrorPayload | None = None
    elapsed_ms: int = 0


class RecipeStep(BaseModel):
    """Single parameterized step in a reusable Stage 3 zero-Token recipe."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["click", "type", "key", "scroll", "wait", "assert_anchor", "assert_url"]
    label: str = ""
    anchor: RecipeAnchor | None = None
    text_template: str | None = Field(default=None, validation_alias=AliasChoices("text_template", "text"))
    clear_first: bool = Field(default=False, validation_alias=AliasChoices("clear_first", "clear"))
    newline_mode: Literal["shift-enter", "enter"] = Field(
        default="shift-enter", validation_alias=AliasChoices("newline_mode", "newline")
    )
    button: Literal["left", "right", "middle"] = "left"
    click_count: int = Field(default=1, validation_alias=AliasChoices("click_count", "count"))
    key: str | None = None
    modifiers: str | list[str] | None = None
    delta_y: float | None = Field(default=None, validation_alias=AliasChoices("delta_y", "dy"))
    steps: int | None = None
    seconds: float | None = None
    url_pattern: str | None = None
    include_offscreen: bool = False
    wait_for_anchor_seconds: float = 3.0
    pace: PaceMode = "auto"
    irreversible: bool = False
    risk_level: RiskLevel | None = None


class RecipeDefinition(BaseModel):
    """Stored fixed-workflow recipe with strict preconditions and parameterized variables."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    start_url_pattern: str = ""
    precondition_anchors: list[RecipeAnchor] = Field(default_factory=list)
    variables: list[str] = Field(default_factory=list)
    steps: list[RecipeStep] = Field(default_factory=list)
    created_at_utc: str = ""
    updated_at_utc: str = ""
    version: int = 1


class RecipeStepOutcome(BaseModel):
    """Per-step execution record emitted by zero-Token recipe replay."""

    model_config = ConfigDict(extra="forbid")

    index: int
    op: str
    label: str = ""
    ok: bool
    matched_ref: str | None = None
    data: dict[str, Any] | None = None
    elapsed_ms: int = 0


class ErrorPayload(BaseModel):
    """Machine-readable error payload embedded in failed responses."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    recoverable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class CommandResponse(BaseModel):
    """Uniform JSON envelope returned by all CLI subcommands and MCP tools."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    command: str
    profile: str
    data: dict[str, Any] | None = None
    meta: CommandMeta = Field(default_factory=CommandMeta)
    error: ErrorPayload | None = None


class WatchEvent(BaseModel):
    """Sanitized, zero-LLM generic page state change or health notification."""

    model_config = ConfigDict(extra="forbid")

    event_id: str
    event_kind: Literal["change", "health"] = "change"
    profile: str
    cdp_port: int
    target_id: str = ""
    sources: list[str]
    url: str = ""
    title: str = ""
    previous_title: str = ""
    digest_changed: bool = False
    occurred_at_utc: str
    details: dict[str, Any] = Field(default_factory=dict)
