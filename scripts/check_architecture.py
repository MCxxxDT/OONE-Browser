"""Zero-dependency architecture health, layer-boundary, and complexity-budget verifier (Issue #15).

Enforces:
1. Strict acyclic layer boundaries (`platform/` never imports `core/` or upper layers;
   `core/` never imports upper domain/facade layers; `command_registry.py` stays lightweight;
   `service.py` stays a thin facade delegating to `services/`).
2. File-size budget (new files <= 800 lines; `service.py` <= 800 lines; legacy large files
   ratcheted so they cannot grow unboundedly).
3. Broad `except Exception` budget (<= 35 across all of `src/oone_browser/`).
4. McCabe C901 cyclomatic complexity budget (new functions <= 15; existing complex functions
   ratcheted so complexity never worsens).
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "oone_browser"

DEFAULT_MAX_FILE_LINES = 800
SERVICE_FACADE_MAX_LINES = 800
MAX_BROAD_EXCEPT_COUNT = 35
DEFAULT_MAX_COMPLEXITY = 15

# Explicit ratchet ceilings for pre-existing large modules (must only shrink over time).
LEGACY_FILE_LINE_CAPS: dict[str, int] = {
    "overlay/windows_overlay.py": 1520,
    "session_manager.py": 1410,
    "core/window_host.py": 990,
    "recipes.py": 980,
    "core/transport.py": 970,
    "snapshot.py": 980,
    "actions.py": 820,
    "command_registry.py": 820,
}

# Explicit ratchet ceilings for pre-existing >15 McCabe complexity functions (new functions MUST be <= 15).
LEGACY_COMPLEXITY_CAPS: dict[str, int] = {
    "batch.py:execute_batch_on_session": 42,
    "cli.py:execute_cli_args": 19,
    "core/human_input.py:HumanInput.type_text": 16,
    "core/transport.py:RawCdpSession._reader_loop": 20,
    "core/transport.py:RawCdpSession.send": 18,
    "core/window_host.py:ChromeWindowHost.shutdown": 26,
    "core/window_host.py:inspect_pid_identity": 22,
    "daemon.py:ProfileDaemonServer._handle_client": 26,
    "daemon.py:daemon_rpc_call": 20,
    "diagnostics.py:collect_page_logs": 27,
    "file_transfer.py:upload_files_on_session": 20,
    "file_transfer.py:wait_for_download_on_session": 18,
    "overlay/windows_overlay.py:WindowsOverlayApp._drain_udp": 29,
    "overlay/windows_overlay.py:WindowsOverlayApp._draw_glow_surface": 18,
    "overlay/windows_overlay.py:WindowsOverlayApp._draw_pill_surface": 25,
    "overlay/windows_overlay.py:WindowsOverlayApp._pill_wndproc": 17,
    "recipe_runner.py:run_recipe_workflow": 23,
    "recipes.py:execute_recipe_on_session": 47,
    "recipes.py:url_matches_pattern": 18,
    "recipes.py:validate_recipe_definition": 22,
    "screenshot.py:capture_screenshot": 19,
    "session_manager.py:SessionManager.attached_session": 24,
    "session_manager.py:SessionManager.start": 40,
    "session_state_io.py:export_session_state": 17,
    "session_state_io.py:import_session_state": 19,
    "snapshot.py:capture_ax_snapshot": 50,
    "watcher.py:PageChangeWatcher._drain_dispatch": 17,
    "watcher.py:PageChangeWatcher.process_cdp_event": 23,
    "watcher.py:PageChangeWatcher.run": 24,
}

FORBIDDEN_PLATFORM_IMPORTS = frozenset(
    {
        "core",
        "services",
        "service",
        "actions",
        "batch",
        "recipes",
        "recipe_runner",
        "recipe_recorder",
        "cli",
        "mcp_server",
        "daemon",
        "session_manager",
        "snapshot",
        "watcher",
        "overlay",
    }
)

FORBIDDEN_CORE_IMPORTS = frozenset(
    {
        "services",
        "service",
        "actions",
        "batch",
        "recipes",
        "recipe_runner",
        "recipe_recorder",
        "cli",
        "mcp_server",
        "daemon",
        "session_manager",
        "snapshot",
        "watcher",
        "overlay",
        "file_transfer",
        "session_state_io",
        "diagnostics",
        "page_read",
        "screenshot",
    }
)

FORBIDDEN_REGISTRY_IMPORTS = frozenset(
    {
        "httpx",
        "websockets",
        "mcp",
        "service",
        "services",
        "session_manager",
        "actions",
        "snapshot",
        "daemon",
    }
)

FORBIDDEN_SERVICE_FACADE_IMPORTS = frozenset(
    {
        "batch",
        "diagnostics",
        "file_transfer",
        "page_read",
        "recipe_recorder",
        "recipe_runner",
        "screenshot",
        "session_state_io",
        "snapshot",
        "watcher",
    }
)


def _mccabe_complexity(node: ast.AST) -> int:
    """Compute standard McCabe cyclomatic complexity matching ruff C901 (excluding nested defs)."""
    score = 1
    stack: list[ast.AST] = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(child, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler)):
            score += 1
        elif isinstance(child, ast.comprehension):
            score += len(child.ifs)
        elif isinstance(child, ast.Try) and child.orelse:
            score += 1
        elif isinstance(child, ast.match_case):
            score += 1
        stack.extend(ast.iter_child_nodes(child))
    return score


def _resolve_import_roots(tree: ast.AST, rel_path: str) -> set[str]:
    """Return top-level package names (relative to oone_browser or third-party) imported in `tree`."""
    parts = Path(rel_path).with_suffix("").parts
    pkg_depth = len(parts) - (1 if parts[-1] == "__init__" else 1)
    roots: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.split(".")[0]
                if head == "oone_browser":
                    sub = alias.name.split(".")[1] if "." in alias.name else ""
                    if sub:
                        roots.add(sub)
                else:
                    roots.add(head)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 0:
                head = mod.split(".")[0] if mod else ""
                if head == "oone_browser":
                    sub = mod.split(".")[1] if "." in mod else ""
                    if sub:
                        roots.add(sub)
                    else:
                        for alias in node.names:
                            roots.add(alias.name.split(".")[0])
                elif head:
                    roots.add(head)
            else:
                # Relative import: climb `node.level - 1` packages from current directory.
                cur_pkg = list(parts[:-1])
                up = node.level - 1
                base = cur_pkg[: max(0, len(cur_pkg) - up)]
                if mod:
                    target = base + mod.split(".")
                    if target:
                        roots.add(target[0])
                else:
                    for alias in node.names:
                        target = base + [alias.name]
                        if target:
                            roots.add(target[0])
    _ = pkg_depth
    return roots


def _iter_functions(tree: ast.AST) -> list[tuple[str, ast.AST]]:
    found: list[tuple[str, ast.AST]] = []

    def _walk(body: list[ast.stmt], prefix: str) -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                _walk(stmt.body, f"{prefix}{stmt.name}.")
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append((f"{prefix}{stmt.name}", stmt))

    if isinstance(tree, ast.Module):
        _walk(tree.body, "")
    return found


def run_architecture_audit(src_root: Path = SRC_ROOT) -> dict[str, Any]:
    violations: list[str] = []
    broad_except_total = 0
    file_count = 0
    total_lines = 0
    complex_functions: dict[str, int] = {}

    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        text = py_file.read_text(encoding="utf-8")
        lines = text.splitlines()
        line_count = len(lines)
        file_count += 1
        total_lines += line_count

        # 1. File size budget
        cap = SERVICE_FACADE_MAX_LINES if rel == "service.py" else LEGACY_FILE_LINE_CAPS.get(rel, DEFAULT_MAX_FILE_LINES)
        if line_count > cap:
            violations.append(f"FILE_SIZE: {rel} has {line_count} lines (budget <= {cap})")

        # 2. Broad `except Exception` count
        broad_except_total += len(re.findall(r"\bexcept\s+Exception\b", text))

        tree = ast.parse(text, filename=rel)

        # 3. Layer dependency direction checks (skip TYPE_CHECKING-only imports cleanly)
        runtime_tree = ast.Module(
            body=[
                stmt
                for stmt in tree.body
                if not (
                    isinstance(stmt, ast.If)
                    and isinstance(stmt.test, ast.Name)
                    and stmt.test.id == "TYPE_CHECKING"
                )
            ],
            type_ignores=[],
        )
        imported = _resolve_import_roots(runtime_tree, rel)

        if rel.startswith("platform/"):
            bad = sorted(imported & FORBIDDEN_PLATFORM_IMPORTS)
            if bad:
                violations.append(f"LAYER_BOUNDARY: platform/{Path(rel).name} must not import {bad}")
        elif rel.startswith("core/"):
            bad = sorted(imported & FORBIDDEN_CORE_IMPORTS)
            if bad:
                violations.append(f"LAYER_BOUNDARY: {rel} must not import upper layer {bad}")
        elif rel == "command_registry.py":
            bad = sorted(imported & FORBIDDEN_REGISTRY_IMPORTS)
            if bad:
                violations.append(f"LIGHTWEIGHT_REGISTRY: command_registry.py must not import {bad}")
        elif rel == "service.py":
            bad = sorted(imported & FORBIDDEN_SERVICE_FACADE_IMPORTS)
            if bad:
                violations.append(f"SERVICE_FACADE_COUPLING: service.py must delegate instead of importing {bad}")

        # 4. McCabe complexity ratchet
        for qualname, fn_node in _iter_functions(tree):
            score = _mccabe_complexity(fn_node)
            key = f"{rel}:{qualname}"
            if score > DEFAULT_MAX_COMPLEXITY:
                complex_functions[key] = score
                fn_cap = LEGACY_COMPLEXITY_CAPS.get(key, DEFAULT_MAX_COMPLEXITY)
                if score > fn_cap:
                    violations.append(f"COMPLEXITY: {key} has C901={score} (budget <= {fn_cap})")

    if broad_except_total > MAX_BROAD_EXCEPT_COUNT:
        violations.append(
            f"BROAD_EXCEPT: src/oone_browser has {broad_except_total} `except Exception` catches (budget <= {MAX_BROAD_EXCEPT_COUNT})"
        )

    return {
        "ok": len(violations) == 0,
        "files_checked": file_count,
        "total_lines": total_lines,
        "broad_except_count": broad_except_total,
        "broad_except_budget": MAX_BROAD_EXCEPT_COUNT,
        "complex_functions_over_15": len(complex_functions),
        "violations": violations,
    }


def main() -> int:
    result = run_architecture_audit()
    print(
        f"Architecture audit: files={result['files_checked']}, lines={result['total_lines']}, "
        f"broad_except={result['broad_except_count']}/{result['broad_except_budget']}, "
        f"complex_over_15={result['complex_functions_over_15']}, violations={len(result['violations'])}"
    )
    for v in result["violations"]:
        print(f"  FAIL: {v}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
