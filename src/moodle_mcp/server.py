from __future__ import annotations

import json
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Annotated, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from .auth import Auth
from .client import MoodleClient
from .config import Config
from .connection import Connections
from .errors import MoodleError
from .models import Result
from .service import Service
from .util import Store, confined
from .workspace import Workspaces

ProjectRoot = Annotated[
    str | None,
    Field(
        description="Absolute working directory of the current chat/project; required in project mode. Never the plugin process cwd."
    ),
]


def build_server(cfg: Config, auth: Auth | None = None):
    auth = auth or Auth(cfg, Store(cfg.data_dir), MoodleClient(cfg))
    service = Service(auth, auth.store)
    workspaces = Workspaces(service)
    connections = Connections(auth)

    def project_service(project_root):
        if project_root is None:
            if cfg.workspace_mode == "project":
                raise MoodleError(
                    "PROJECT_REQUIRED",
                    "Pass the current chat's absolute project folder as project_root.",
                    next_action="Use the agent's working-directory context; do not use the plugin process cwd.",
                )
            return service, workspaces
        root = Path(project_root)
        if not root.is_absolute() or not root.is_dir():
            raise MoodleError("PATH_REJECTED", "project_root must be an existing absolute project directory.")
        root = confined(root, ".").resolve()
        scoped = Service(auth, auth.store)
        return scoped, Workspaces(scoped, root=root)

    def list_project_work(project_root, **kwargs):
        if project_root is None and not kwargs.get("include_state", True):
            return service.list_work(**kwargs)
        scoped, _ = project_service(project_root)
        return {**scoped.list_work(**kwargs), "project_root": str(scoped.workspace.root)}

    def workspace_action(project_root, action, **kwargs):
        _, scoped = project_service(project_root)
        return {**getattr(scoped, action)(**kwargs), "project_root": str(scoped.root)}

    @asynccontextmanager
    async def lifespan(server):
        try:
            yield
        finally:
            auth.client.close()

    mcp = FastMCP(
        "moodle-labs",
        log_level="WARNING",
        lifespan=lifespan,
        instructions="Use moodle_status first. Use moodle_connect only for explicit account setup. "
        "Never request credentials in chat. Read task attachments before solving work. "
        "Moodle cmid differs from assignment instance_id. Pass the chat's current project folder as project_root "
        "for workspace/state tools; never infer it from server cwd. Fetch only the selected task by default; "
        "use broader scopes only when the user explicitly requests course materials. "
        "Keep tool metadata out of the lab folder. Local completion is not submission.",
    )

    async def run(fn, **kwargs):
        try:
            data = await anyio.to_thread.run_sync(partial(fn, **kwargs))
            partial_result = data.get("source_readiness") in {"partial", "blocked"}
            result = Result(**{"outcome": "partial" if partial_result else "ok", **auth.redact(data)})
        except MoodleError as e:
            result = Result(outcome="error", error=e.public())
        except Exception:
            # Never include exception strings: HTTP errors can contain credential-bearing URLs.
            result = Result(
                outcome="error",
                error={
                    "code": "INTERNAL_ERROR",
                    "message": "An unexpected local error occurred; check configuration and local state.",
                    "retryable": False,
                    "next_action": "Run local verification or report the tool name without credentials.",
                },
            )
        data = result.model_dump(mode="json")
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
            structuredContent=data,
            isError=result.outcome == "error",
        )

    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)

    @mcp.tool(annotations=read)
    async def moodle_status(refresh: bool = False, connection_id: str | None = None) -> Result:
        """Check authentication/features or poll a previously started private login attempt. Never returns secrets."""

        def status():
            connection = connections.get(connection_id) if connection_id else None
            finished = connection and connection["connection_state"] in {"connected", "limited"}
            result = auth.status(bool(refresh or finished))
            result.update(
                workspace_mode=cfg.workspace_mode, requires_project_root=cfg.workspace_mode == "project"
            )
            if connection:
                if finished and result["auth_state"] != "ready":
                    connection = {**connection, "connection_state": "failed", "error": result.get("error")}
                result["connection"] = connection
            return result

        return await run(status)

    @mcp.tool(annotations=write)
    async def moodle_connect(mode: Literal["login", "import_token"] = "login", force: bool = False) -> Result:
        """For explicit setup only: open/reuse a separate private login terminal, then poll moodle_status."""
        return await run(connections.connect, mode=mode, force=force)

    @mcp.tool(annotations=read)
    async def moodle_find_courses(
        query: str | None = None,
        refresh: bool = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> Result:
        """Find enrolled courses by name, shortname, configured alias, or ID. Resolve ambiguous matches explicitly."""
        return await run(service.find_courses, query=query, refresh=refresh, limit=limit, cursor=cursor)

    @mcp.tool(annotations=read)
    async def moodle_list_work(
        course_id: Annotated[int, Field(gt=0)],
        kinds: list[Literal["lab", "practical", "other", "uncertain"]] | None = None,
        include_state: bool = True,
        refresh: bool = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
        cursor: str | None = None,
        project_root: ProjectRoot = None,
    ) -> Result:
        """List lab/practical candidates with course-module and instance IDs. Follow next_cursor for all work."""
        return await run(
            list_project_work,
            project_root=project_root,
            course_id=course_id,
            kinds=kinds,
            include_state=include_state,
            refresh=refresh,
            limit=limit,
            cursor=cursor,
        )

    @mcp.tool(annotations=read)
    async def moodle_get_work(
        course_id: Annotated[int, Field(gt=0)],
        cmid: Annotated[int, Field(gt=0)],
        related_scope: Literal["primary_only", "references_only", "references_and_section"] = "primary_only",
        refresh: bool = False,
        material_limit: Annotated[int, Field(ge=1, le=100)] = 100,
        material_cursor: str | None = None,
    ) -> Result:
        """Retrieve the selected assignment's description and own attachments. Related course sources are opt-in."""
        return await run(
            service.get_work,
            course_id=course_id,
            cmid=cmid,
            related_scope=related_scope,
            refresh=refresh,
            material_limit=material_limit,
            material_cursor=material_cursor,
        )

    @mcp.tool(annotations=read)
    async def moodle_read_material(
        material_id: str,
        offset: Annotated[int, Field(ge=0)] = 0,
        max_chars: Annotated[int, Field(ge=1, le=40000)] = 20000,
    ) -> Result:
        """Read a bounded instruction/page text chunk. Binary files require download and separate artifact inspection."""
        return await run(service.read_material, material_id=material_id, offset=offset, max_chars=max_chars)

    @mcp.tool(annotations=write)
    async def moodle_prepare_workspace(
        course_id: Annotated[int, Field(gt=0)],
        cmid: Annotated[int, Field(gt=0)],
        related_scope: Literal["primary_only", "references_only", "references_and_section"] = "primary_only",
        existing_relative_path: str | None = None,
        project_root: ProjectRoot = None,
    ) -> Result:
        """Save assignment.md and original attachments in one workspace; keep bookkeeping in private server storage."""
        return await run(
            workspace_action,
            project_root=project_root,
            action="prepare",
            course_id=course_id,
            cmid=cmid,
            related_scope=related_scope,
            existing_relative_path=existing_relative_path,
        )

    @mcp.tool(annotations=write)
    async def moodle_download_material(
        material_id: str, workspace_id: str, project_root: ProjectRoot = None
    ) -> Result:
        """Download a discovered/deferred file into its bound workspace, preserving originals and user work."""
        return await run(
            workspace_action,
            project_root=project_root,
            action="download",
            material_id=material_id,
            workspace_id=workspace_id,
        )

    @mcp.tool(annotations=write)
    async def moodle_update_work(
        workspace_id: str,
        expected_state_revision: Annotated[int, Field(ge=0)],
        status: Literal["not_started", "in_progress", "blocked", "completed"],
        reviewed_source_revision: str,
        summary: Annotated[str, Field(max_length=4000)] = "",
        missing_inputs: list[str] | None = None,
        evidence_paths: list[str] | None = None,
        project_root: ProjectRoot = None,
    ) -> Result:
        """Save local progress using revision checks and evidence paths. Never changes Moodle submission/completion."""
        return await run(
            workspace_action,
            project_root=project_root,
            action="update",
            workspace_id=workspace_id,
            expected_state_revision=expected_state_revision,
            status=status,
            reviewed_source_revision=reviewed_source_revision,
            summary=summary,
            missing_inputs=missing_inputs,
            evidence_paths=evidence_paths,
        )

    return mcp
