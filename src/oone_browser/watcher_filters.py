"""Modular scoping, filtering, redacted diffing, and generic health helpers for PageChangeWatcher."""

from __future__ import annotations

from collections.abc import Collection, Sequence
import fnmatch
import json
import re
from typing import Any
from urllib.parse import urlparse

from .core.redaction import redact_text
from .errors import InvalidArgsError, TargetNotFoundError
from .screenshot import parse_clip_spec

VALID_OVERFLOW_MODES = frozenset({"coalesce", "queue"})

_GENERIC_AUTH_PATH_RE = re.compile(
    r"(?:^|/)(?:login|signin|sign-in|log-in|sso/login|auth/login|oauth/authorize|passport/login|account/login|session/new)(?:/|$)",
    re.IGNORECASE,
)
_GENERIC_AUTH_TITLE_RE = re.compile(
    r"(?:session\s+expired|please\s+sign\s+in|please\s+log\s+in|sign\s+in|log\s+in|重新登录|会话过期|登录过期|请先登录|账号登录)",
    re.IGNORECASE,
)
_GENERIC_CAPTCHA_TITLE_RE = re.compile(
    r"(?:verify\s+you\s+are\s+human|human\s+verification|security\s+verification|just\s+a\s+moment|captcha|安全验证|人机验证|滑块验证|行为验证)",
    re.IGNORECASE,
)

# Pure read-only in-page digest: supports full page, CSS region, and/or CSS selector scoping.
# Returns ONLY digest metadata (plus a bounded excerpt ONLY when explicitly requested on a scoped region/selector).
_SCOPED_DIGEST_JS_TEMPLATE = r"""
(() => {
  const REGION = __REGION_JSON__;
  const SELECTOR = __SELECTOR_JSON__;
  const INCLUDE_EXCERPT = __INCLUDE_EXCERPT__;
  const DETECT_HEALTH = __DETECT_HEALTH__;
  const url = location.href || '';
  const title = document.title || '';
  const skipTags = {SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1};

  const isHidden = (el) => {
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && cur !== document.body && depth < 12) {
      depth++;
      if (skipTags[cur.tagName] || cur.hidden || cur.getAttribute('aria-hidden') === 'true') return true;
      const st = window.getComputedStyle(cur);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse') return true;
      const op = parseFloat(st.opacity || '1');
      if (!Number.isNaN(op) && op < 0.05) return true;
      if (st.overflow === 'hidden' || st.overflow === 'clip' || st.overflowX === 'hidden' || st.overflowY === 'hidden') {
        const r = cur.getBoundingClientRect();
        if (r.width <= 1 || r.height <= 1) return true;
      }
      const clip = st.clip || '';
      const rm = clip.match(/rect\(\s*([-\d.]+)(?:px)?\s*,?\s*([-\d.]+)(?:px)?\s*,?\s*([-\d.]+)(?:px)?\s*,?\s*([-\d.]+)(?:px)?\s*\)/i);
      if (rm && (parseFloat(rm[2]) - parseFloat(rm[4]) <= 1 || parseFloat(rm[3]) - parseFloat(rm[1]) <= 1)) return true;
      cur = cur.parentElement;
    }
    return false;
  };
  const isTextHidden = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const st = window.getComputedStyle(el);
    if (!st) return false;
    const c = st.color || '';
    if (c === 'transparent' || /rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*0(?:\.0+)?\s*\)/i.test(c)) return true;
    const fs = parseFloat(st.fontSize || '12');
    return !Number.isNaN(fs) && fs < 1;
  };

  const intersectsRegion = (rc) => {
    if (!REGION) return true;
    if (!rc || (rc.width <= 0 && rc.height <= 0)) return false;
    return (
      rc.right > REGION.x &&
      rc.left < (REGION.x + REGION.width) &&
      rc.bottom > REGION.y &&
      rc.top < (REGION.y + REGION.height)
    );
  };

  let roots = [];
  let selectorMatched = true;
  if (SELECTOR) {
    try {
      const matched = document.querySelectorAll(SELECTOR);
      selectorMatched = matched.length > 0;
      for (let i = 0; i < matched.length && i < 64; i++) roots.push(matched[i]);
    } catch (_err) {
      return JSON.stringify({url, title, text_len: 0, digest: '', selector_invalid: true});
    }
  } else if (document.body) {
    roots.push(document.body);
  }

  const parts = [];
  let charCount = 0;
  const range = REGION ? document.createRange() : null;
  for (let r = 0; r < roots.length && charCount <= 120000; r++) {
    const root = roots[r];
    if (!root) continue;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      const parent = node.parentElement;
      if (parent && skipTags[parent.tagName]) continue;
      const chunk = (node.nodeValue || '').trim();
      if (!chunk) continue;
      if (REGION || SELECTOR) {
        if (parent && (isHidden(parent) || isTextHidden(parent))) continue;
      }
      if (REGION) {
        let rc = null;
        try {
          range.selectNodeContents(node);
          rc = range.getBoundingClientRect();
        } catch (_e) {
          rc = parent ? parent.getBoundingClientRect() : null;
        }
        if (!intersectsRegion(rc)) continue;
      }
      parts.push(chunk);
      charCount += chunk.length + 1;
      if (charCount > 120000) break;
    }
  }

  const norm = parts.join(' ').replace(/\s+/g, ' ').trim();
  let h1 = 0x811c9dc5;
  let h2 = 0x9e3779b1;
  const step = norm.length > 40000 ? Math.ceil(norm.length / 40000) : 1;
  for (let i = 0; i < norm.length; i += step) {
    const c = norm.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0;
    h2 = Math.imul(h2 ^ ((c + i) & 0xffff), 0x01000193) >>> 0;
  }
  const digest = h1.toString(16).padStart(8, '0') + h2.toString(16).padStart(8, '0');
  const out = {url, title, text_len: norm.length, digest};
  if (SELECTOR) out.selector_matched = selectorMatched;
  if (INCLUDE_EXCERPT && (REGION || SELECTOR)) out.excerpt = norm.slice(0, 280);

  if (DETECT_HEALTH) {
    let hasPwd = false;
    let captchaSignal = '';
    const CAP_RE = /(?:recaptcha|hcaptcha|turnstile|arkose|geetest|captcha|verify[-_]?slider|slide[-_]?verify|human[-_]?verify)/i;
    const pwds = document.querySelectorAll('input[type="password"]');
    for (let i = 0; i < pwds.length && i < 8; i++) {
      const el = pwds[i];
      const rc = el.getBoundingClientRect();
      if (rc.width > 0 && rc.height > 0 && !isHidden(el)) {
        hasPwd = true;
        break;
      }
    }
    const frames = document.querySelectorAll('iframe[src]');
    for (let i = 0; i < frames.length && i < 20; i++) {
      const fr = frames[i];
      const src = String(fr.getAttribute('src') || '');
      const m = src.match(CAP_RE);
      if (m) {
        const rc = fr.getBoundingClientRect();
        if (rc.width > 10 && rc.height > 10 && !isHidden(fr)) {
          captchaSignal = 'iframe:' + m[0].toLowerCase();
          break;
        }
      }
    }
    if (!captchaSignal) {
      const els = document.querySelectorAll('[id*="captcha" i],[class*="captcha" i],[id*="verify" i],[class*="verify" i]');
      for (let i = 0; i < els.length && i < 24; i++) {
        const el = els[i];
        const tag = String(el.id || '') + ' ' + String(typeof el.className === 'string' ? el.className : '');
        const m = tag.match(CAP_RE);
        if (m) {
          const rc = el.getBoundingClientRect();
          if (rc.width >= 80 && rc.height >= 40 && !isHidden(el)) {
            captchaSignal = 'dom:' + m[0].toLowerCase();
            break;
          }
        }
      }
    }
    out.has_password_input = hasPwd;
    out.captcha_signal = captchaSignal;
  }
  return JSON.stringify(out);
})()
"""


def parse_overflow_mode(raw: str | None) -> str:
    mode = str(raw or "coalesce").strip().lower()
    if mode not in VALID_OVERFLOW_MODES:
        raise InvalidArgsError(
            f"Unsupported watch --overflow mode {raw!r}; expected one of {sorted(VALID_OVERFLOW_MODES)}."
        )
    return mode


def normalize_string_filters(raw: str | Collection[str] | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        clean = raw.strip()
        return (clean,) if clean else ()
    out: list[str] = []
    for item in raw:
        clean = str(item or "").strip()
        if clean and clean not in out:
            out.append(clean)
    return tuple(out)


def compile_title_regex(pattern: str | None) -> re.Pattern[str] | None:
    clean = str(pattern or "").strip()
    if not clean:
        return None
    try:
        return re.compile(clean)
    except re.error as exc:
        raise InvalidArgsError(f"Invalid --title-regex pattern {clean!r}: {exc}") from exc


def extract_title_match(regex: re.Pattern[str] | None, title: str) -> str | None:
    if regex is None:
        return None
    match = regex.search(str(title or ""))
    if not match:
        return None
    if match.groups():
        first_non_none = next((g for g in match.groups() if g is not None), None)
        if first_non_none is not None:
            return str(first_non_none)
    return str(match.group(0))


def match_url_pattern(url: str, pattern: str) -> bool:
    clean_pat = str(pattern or "").strip()
    if not clean_pat:
        return True
    url_l = str(url or "").lower()
    pat_l = clean_pat.lower()
    if "*" in pat_l or "?" in pat_l:
        return fnmatch.fnmatchcase(url_l, pat_l)
    return pat_l in url_l


def pick_target_id_by_url_pattern(targets: Sequence[dict[str, Any]], url_pattern: str) -> str:
    clean_pat = str(url_pattern or "").strip()
    if not clean_pat:
        raise InvalidArgsError("Empty --url-pattern value.")
    for target in targets:
        if not isinstance(target, dict):
            continue
        url = str(target.get("url") or "")
        tid = str(target.get("targetId") or "")
        if tid and match_url_pattern(url, clean_pat):
            return tid
    raise TargetNotFoundError(
        f"No open browser tab matched --url-pattern {clean_pat!r} (scanned {len(targets)} tabs).",
        details={"url_pattern": clean_pat, "tab_count": len(targets)},
    )


def matches_ws_frame_filters(
    *,
    url: str,
    url_contains: str,
    ws_url_contains: str,
    payload_text: str,
    payload_contains: tuple[str, ...],
    payload_exclude: tuple[str, ...],
) -> bool:
    """In-memory WebSocket frame predicate. Never logs or returns raw payload text."""
    if url_contains and url_contains not in url:
        return False
    if ws_url_contains and ws_url_contains.lower() not in url.lower():
        return False
    if payload_exclude and any(pat in payload_text for pat in payload_exclude):
        return False
    if payload_contains and not any(pat in payload_text for pat in payload_contains):
        return False
    return True


def build_watch_digest_js(
    *,
    region: str | list[float] | dict[str, Any] | None = None,
    selector: str = "",
    include_excerpt: bool = False,
    detect_health: bool = False,
) -> tuple[str, dict[str, float] | None, str]:
    """Validate scoping arguments and construct a read-only isolated-world digest expression."""
    parsed_region = parse_clip_spec(region)
    clean_selector = str(selector or "").strip()
    if include_excerpt and parsed_region is None and not clean_selector:
        raise InvalidArgsError(
            "--include-region-diff requires --region or --selector to avoid emitting full-page text."
        )
    expr = (
        _SCOPED_DIGEST_JS_TEMPLATE.replace(
            "__REGION_JSON__", json.dumps(parsed_region) if parsed_region is not None else "null"
        )
        .replace("__SELECTOR_JSON__", json.dumps(clean_selector) if clean_selector else "null")
        .replace("__INCLUDE_EXCERPT__", "true" if include_excerpt else "false")
        .replace("__DETECT_HEALTH__", "true" if detect_health else "false")
    )
    return expr, parsed_region, clean_selector


def compute_redacted_region_diff(previous_excerpt: str, current_excerpt: str) -> dict[str, str] | None:
    """Compute a compact, strictly-redacted before/after/added summary for a scoped watch region."""
    prev_clean = redact_text(str(previous_excerpt or "").strip())
    cur_clean = redact_text(str(current_excerpt or "").strip())
    if prev_clean == cur_clean:
        return None
    prev_tokens = set(prev_clean.split())
    added_tokens = [tok for tok in cur_clean.split() if tok not in prev_tokens]
    added_preview = " ".join(added_tokens)[:160]
    return {
        "before": prev_clean[:160],
        "after": cur_clean[:160],
        "added": added_preview or cur_clean[:160],
    }


def is_generic_auth_url(url: str) -> bool:
    if not url:
        return False
    path = urlparse(str(url)).path or ""
    return bool(_GENERIC_AUTH_PATH_RE.search(path))


def detect_generic_health_signals(
    snap: dict[str, Any],
    *,
    baseline_was_auth: bool,
) -> list[tuple[str, dict[str, Any]]]:
    """Detect domain-neutral session-expiration or human-verification alerts (read-only, never bypasses)."""
    issues: list[tuple[str, dict[str, Any]]] = []
    cur_url = str(snap.get("url") or "")
    cur_title = str(snap.get("title") or "")
    has_pwd = bool(snap.get("has_password_input"))
    captcha_signal = str(snap.get("captcha_signal") or "").strip()

    if not baseline_was_auth:
        url_auth = is_generic_auth_url(cur_url)
        title_auth = bool(_GENERIC_AUTH_TITLE_RE.search(cur_title))
        if url_auth or (has_pwd and title_auth):
            issues.append(
                (
                    "session_expired",
                    {
                        "reason": "auth_url_redirect" if url_auth else "login_form_detected",
                        "has_password_input": has_pwd,
                    },
                )
            )

    if captcha_signal or _GENERIC_CAPTCHA_TITLE_RE.search(cur_title):
        issues.append(
            (
                "captcha_detected",
                {"signal": captcha_signal or "title_verification_prompt"},
            )
        )
    return issues


def register_watch_subparser(sub: Any, sub_common: Any) -> None:
    """Register the `watch` CLI subcommand flags (kept beside watcher filters to keep cli.py lean)."""
    p_watch = sub.add_parser("watch", parents=[sub_common], help="Zero-LLM generic page state change watcher")
    p_watch.add_argument("--modes", default="nav,title,dom_digest", help="Comma-separated modes")
    p_watch.add_argument("--tab", dest="target_id", default=None, help="Lock watcher to a specific tab target_id")
    p_watch.add_argument("--url-pattern", default=None, help="Lock watcher to first open tab matching URL substring/glob")
    p_watch.add_argument("--region", default=None, help="Scoped CSS viewport clip x,y,w,h for dom_digest")
    p_watch.add_argument("--selector", default="", help="Scoped CSS selector for dom_digest")
    p_watch.add_argument("--title-regex", default=None, help="Only trigger title events when regex match changes")
    p_watch.add_argument("--url-contains", default="", help="Optional generic URL substring filter for network mode")
    p_watch.add_argument("--ws-url-contains", default="", help="Optional WebSocket URL substring filter for network mode")
    p_watch.add_argument("--payload-contains", action="append", default=None, help="Repeatable WS payload inclusion filter (matched in memory only)")
    p_watch.add_argument("--payload-exclude", action="append", default=None, help="Repeatable WS payload exclusion filter (e.g. heartbeat)")
    p_watch.add_argument("--min-bytes", type=int, default=64, help="Min payload bytes for network mode")
    p_watch.add_argument("--include-region-diff", action="store_true", help="Include redacted diff excerpt (requires --region or --selector)")
    p_watch.add_argument("--overflow", choices=["coalesce", "queue"], default="coalesce", help="Callback overflow strategy")
    p_watch.add_argument("--max-queue-size", type=int, default=32, help="Bounded queue size when --overflow queue")
    p_watch.add_argument("--keep-alive", action="store_true", help="Enable periodic gentle tab liveness probes")
    p_watch.add_argument("--keep-alive-interval", type=float, default=45.0, help="Keep-alive probe interval in seconds")
    p_watch.add_argument("--auto-reconnect", action="store_true", help="Automatically reconnect after CDP disconnects")
    p_watch.add_argument("--reconnect-backoff", type=float, default=2.0, help="Base reconnect backoff seconds")
    p_watch.add_argument("--max-reconnect-attempts", type=int, default=0, help="Max reconnect attempts (0=unlimited)")
    p_watch.add_argument("--debounce", type=float, default=1.5)
    p_watch.add_argument("--min-interval", type=float, default=5.0)
    p_watch.add_argument("--poll-interval", type=float, default=2.0)
    p_watch.add_argument("--quiet-tail", type=float, default=2.0)
    p_watch.add_argument("--exec", dest="exec_cmd", default=None, help="External callback command string")
    p_watch.add_argument("--exec-json", default=None, help="External callback JSON argv array")
    p_watch.add_argument("--on-health-exec", dest="on_health_exec_cmd", default=None, help="External callback command for health events")
    p_watch.add_argument("--on-health-exec-json", default=None, help="External callback JSON argv array for health events")
    p_watch.add_argument("--wake-exec", dest="wake_exec_cmd", default=None, help="Single-turn external Agent wake command (supports {prompt}/{event_file})")
    p_watch.add_argument("--wake-exec-json", default=None, help="Single-turn external Agent wake JSON argv array (e.g. ['claude','-p','{prompt}'])")
    p_watch.add_argument("--wake-router", dest="wake_router_cmd", default=None, help="Optional 0-token pre-filter command returning should_wake_agent JSON")
    p_watch.add_argument("--wake-router-json", default=None, help="Optional 0-token pre-filter JSON argv array (e.g. ['node','watch-router.mjs'])")
    p_watch.add_argument("--wake-cooldown", type=float, default=15.0, help="Cooldown seconds between Agent wake invocations (default 15)")
    p_watch.add_argument("--wake-prompt-template", default=None, help="Optional custom wake prompt template ({url},{title},{region_diff},{untrusted_context})")
    p_watch.add_argument("--wake-timeout", type=float, default=180.0, help="Timeout seconds for each woken Agent command (default 180)")
    p_watch.add_argument("--wake-on-health", action="store_true", help="Also route health alerts (session_expired/captcha/tab_closed) through wake bridge")
    p_watch.add_argument("--callback-timeout", type=float, default=120.0)
    p_watch.add_argument("--no-suppress-during-callback", action="store_true")
    p_watch.add_argument("--once", action="store_true", help="Exit after first detected change event")
    p_watch.add_argument("--max-events", type=int, default=None, help="Stop after emitting N events")


def build_watch_service_kwargs(
    args: Any,
    *,
    pause_wait_timeout: float,
    on_event: Any,
    on_health_event: Any,
) -> dict[str, Any]:
    """Extract `BrowserService.watch(...)` kwargs from parsed CLI args (keeps `cli.py` lean)."""
    return {
        "profile": args.profile,
        "cdp_http": args.cdp_http,
        "port": args.port,
        "target_id": args.target_id,
        "url_pattern": args.url_pattern,
        "modes": args.modes,
        "region": args.region,
        "selector": args.selector,
        "title_regex": args.title_regex,
        "url_contains": args.url_contains,
        "ws_url_contains": args.ws_url_contains,
        "payload_contains": args.payload_contains,
        "payload_exclude": args.payload_exclude,
        "min_bytes": args.min_bytes,
        "include_region_diff": args.include_region_diff,
        "overflow": args.overflow,
        "max_queue_size": args.max_queue_size,
        "keep_alive": args.keep_alive,
        "keep_alive_interval_seconds": args.keep_alive_interval,
        "auto_reconnect": args.auto_reconnect,
        "reconnect_backoff_seconds": args.reconnect_backoff,
        "max_reconnect_attempts": args.max_reconnect_attempts,
        "debounce_seconds": args.debounce,
        "min_interval_seconds": args.min_interval,
        "poll_interval_seconds": args.poll_interval,
        "quiet_tail_seconds": args.quiet_tail,
        "suppress_during_callback": not args.no_suppress_during_callback,
        "exec_cmd": args.exec_cmd,
        "exec_json": args.exec_json,
        "on_health_exec_cmd": args.on_health_exec_cmd,
        "on_health_exec_json": args.on_health_exec_json,
        "wake_exec_cmd": getattr(args, "wake_exec_cmd", None),
        "wake_exec_json": getattr(args, "wake_exec_json", None),
        "wake_router_cmd": getattr(args, "wake_router_cmd", None),
        "wake_router_json": getattr(args, "wake_router_json", None),
        "wake_cooldown_seconds": float(getattr(args, "wake_cooldown", 15.0)),
        "wake_prompt_template": getattr(args, "wake_prompt_template", None),
        "wake_timeout_seconds": float(getattr(args, "wake_timeout", 180.0)),
        "wake_on_health": bool(getattr(args, "wake_on_health", False)),
        "callback_timeout": args.callback_timeout,
        "on_pause": str(getattr(args, "on_pause", "wait")),
        "pause_wait_timeout": pause_wait_timeout,
        "once": args.once,
        "max_events": args.max_events,
        "on_event": on_event,
        "on_health_event": on_health_event,
    }
