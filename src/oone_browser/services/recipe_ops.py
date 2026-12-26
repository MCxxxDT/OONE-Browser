"""Recipe CRUD, semantic recording, and replay domain service mixin."""

from __future__ import annotations

from typing import Any

from ..errors import OoneBrowserError
from ..models import (
    AfterTakeoverPolicy,
    CommandResponse,
    ConfirmationPolicy,
    DialogPolicy,
    OwnershipMode,
    PauseBehavior,
    RecipeAnchor,
    RecipeDefinition,
    WindowVisibilityState,
)
from ..recipe_recorder import get_recording_status, start_recipe_recording, stop_recipe_recording
from ..recipe_runner import run_recipe_workflow
from ..session_manager import read_sanitized_page_info
from ..snapshot import capture_ax_snapshot


class RecipeServiceMixin:
    """Fixed-workflow recipe persistence, semantic recording, self-healing, and 0-token replay."""

    async def recipe_save(
        self: Any,
        recipe: RecipeDefinition | dict[str, Any] | str,
        *,
        profile: str = "default",
    ) -> CommandResponse:
        """Validate and persist a reusable fixed-workflow Stage 3 recipe."""
        async def _op():
            saved = self._recipes.save(recipe)
            return (
                {
                    "saved": True,
                    "recipe": saved.model_dump(),
                    "path": str(self._paths.recipe_path(saved.name)),
                },
                "unknown",
                "none",
                0.0,
                None,
            )

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_list(self: Any, *, profile: str = "default") -> CommandResponse:
        """List saved Stage 3 recipes with preconditions and variable names."""
        async def _op():
            items = self._recipes.list_recipes()
            return {"count": len(items), "recipes": items}, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_show(self: Any, name: str, *, profile: str = "default") -> CommandResponse:
        """Read full definition of a saved Stage 3 recipe."""
        async def _op():
            rec = self._recipes.load(name)
            return {"recipe": rec.model_dump()}, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_delete(self: Any, name: str, *, profile: str = "default") -> CommandResponse:
        """Delete a saved Stage 3 recipe by name."""
        async def _op():
            deleted = self._recipes.delete(name)
            return {"name": name, "deleted": deleted}, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_patch_step(
        self: Any,
        name: str,
        step_index: int,
        *,
        anchor: RecipeAnchor | dict[str, Any] | None = None,
        label: str | None = None,
        text_template: str | None = None,
        url_pattern: str | None = None,
        irreversible: bool | None = None,
        profile: str = "default",
    ) -> CommandResponse:
        """Self-heal a single broken step in a saved recipe and increment version."""
        async def _op():
            patched = self._recipes.patch_step(
                name,
                step_index,
                anchor=anchor,
                label=label,
                text_template=text_template,
                url_pattern=url_pattern,
                irreversible=irreversible,
            )
            return {"patched": True, "recipe": patched.model_dump()}, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_record_start(
        self: Any,
        name: str,
        *,
        url_pattern: str | None = None,
        description: str = "",
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
    ) -> CommandResponse:
        """Start semantic recipe recording from the current page URL and visible AX preconditions."""
        async def _op():
            start_url = ""
            pre_elements = []
            vis: WindowVisibilityState = "unknown"
            own: OwnershipMode = "none"
            try:
                async with self._sessions.attached_session(
                    profile=profile,
                    cdp_http=cdp_http,
                    port=port,
                    preserve_dialog_policy=True,
                ) as (store, _state, host, session, attached_own):
                    own = attached_own
                    vis = await host.async_get_window_visibility_state(session=session)
                    info = await read_sanitized_page_info(session)
                    start_url = str(info.get("url") or "")
                    snap = await capture_ax_snapshot(
                        session,
                        interactive_only=True,
                        page_tab_count=len(await session.get_page_targets()),
                        clock=self._clock,
                    )
                    store.save_snapshot(snap)
                    pre_elements = list(snap.elements)
            except OoneBrowserError:
                if not url_pattern:
                    raise
            data = start_recipe_recording(
                self._paths,
                profile,
                name=name,
                start_url=start_url,
                precondition_elements=pre_elements,
                url_pattern=url_pattern,
                description=description,
                clock=self._clock,
            )
            return data, vis, own, 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=True, fn=_op)

    async def recipe_record_status(self: Any, *, profile: str = "default") -> CommandResponse:
        """Inspect active semantic recipe recording status for this profile."""
        async def _op():
            return get_recording_status(self._paths, profile), "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_record_stop(
        self: Any,
        *,
        save: bool = True,
        discard: bool = False,
        profile: str = "default",
    ) -> CommandResponse:
        """Finish semantic recipe recording and validate/save the generated RecipeDefinition."""
        async def _op():
            data = stop_recipe_recording(
                self._paths,
                self._recipes,
                profile,
                save=save,
                discard=discard,
            )
            return data, "unknown", "none", 0.0, None

        return await self._run_command(command="recipe", profile=profile, use_lock=False, fn=_op)

    async def recipe_run(
        self: Any,
        name: str,
        *,
        variables: dict[str, str] | None = None,
        start_step: int = 0,
        after_takeover: AfterTakeoverPolicy = "handoff",
        stop_before_irreversible: bool = True,
        confirmation_policy: ConfirmationPolicy = "by_risk",
        skip_gates: bool = False,
        dry_run: bool = False,
        fast: bool | None = None,
        profile: str = "default",
        cdp_http: str | None = None,
        port: int | None = None,
        on_pause: PauseBehavior = "wait",
        pause_wait_timeout: float = 600.0,
        dialog_policy: DialogPolicy | None = None,
    ) -> CommandResponse:
        """Execute a validated fixed-workflow recipe with 0 LLM tokens and safe takeover handling."""
        return await run_recipe_workflow(
            self,
            name,
            variables=variables,
            start_step=start_step,
            after_takeover=after_takeover,
            stop_before_irreversible=stop_before_irreversible,
            confirmation_policy=confirmation_policy,
            skip_gates=skip_gates,
            dry_run=dry_run,
            fast=fast,
            profile=profile,
            cdp_http=cdp_http,
            port=port,
            on_pause=on_pause,
            pause_wait_timeout=pause_wait_timeout,
            dialog_policy=dialog_policy,
        )
