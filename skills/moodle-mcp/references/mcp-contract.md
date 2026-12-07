# Moodle MCP contract — implementation v1, project-scoped workspaces

These nine tools are implemented in the packaged local server. The runtime must be installed and registered in the host before use. Discover actual schemas when connecting. Live SFU permissions and the desktop setup UI remain integration checks; the fixture suite does not establish access to a real account.

## Shared rules

- A server process binds one profile/account. The installer defaults to project mode: pass the chat's current absolute working directory as `project_root` for local workspace/state operations. Each call is scoped independently; the process cwd is the plugin directory and is not project context. An explicit fixed-root CLI/installer option remains available. No tool accepts credentials, arbitrary upstream function names, caller-selected user IDs, or arbitrary URLs.
- The canonical Moodle work identity is `(site, userid, course_id, cmid)`; local workspace bindings additionally include the project root. `instance_id` is separate; it is the assignment ID only for `modname=assign`.
- Return `structuredContent` with the declared output schema and the same compact JSON in a text content block. Text fields inside that object contain readable instructions. These are internal normalized fields, not promises about raw Moodle response names.
- Every result includes `schema_version`, `fetched_at` (UTC ISO 8601), `from_cache`, `warnings[]`, and `outcome=ok|partial|error`. Preserve source timestamps and remote observation times separately.
- Course/work collections support opaque, account/query-bound `cursor` values and return `next_cursor` until exhausted. Default limit 50, maximum 100. Materials use `material_cursor`, `material_limit` (default/maximum 100), and `materials_next_cursor`. A changed inventory/query/account produces `STALE_CURSOR`. Results are assembled at call time; underlying safe reads may be cached privately for five minutes. Use `refresh` for current discovery.
- Large instruction text returns a `material_id` and continuation information for `moodle_read_material`. A file handle does not imply the file's text has been extracted.
- `source_readiness=ready|partial|blocked` describes retrieval of discovered sources. It does not certify semantic completeness; an intro can contain an unresolved reference.
- `ready`: all selected required sources were retrieved, with no known essential source missing. `partial`: a source failed, was deferred, or an unresolved reference could affect the task. `blocked`: the primary instructions cannot be obtained. Include `missing_materials[]`, `unresolved_links[]`, `deferred_files[]`, and extraction warnings as applicable.
- Secret-bearing URL parameters are never returned, stored in source snapshots, or logged. Normalize/redact authenticated URLs inside text and HTML too. Material handles map to private source descriptors inside the server.

## Tools

### moodle_status

Input: `{ "refresh": false, "connection_id": null }`.

Also returns `workspace_mode=project|fixed` and `requires_project_root`. In project mode the agent uses its current working directory for workspace tools; it does not ask the user to configure a global folder.

Return `auth_state=ready|missing|invalid|unverified`, `profile`, normalized `site_url`, `userid` and account display name if validated, `release` if available, `last_validated_at`, `features`, `missing_functions`, and `login_action` when needed. No secret values, secret-file contents, full environment dumps, or token fragments. `unverified` may mean a stored credential could not be checked due to a transient network failure. `refresh=true` forces validation; initial startup validation is required before network tools proceed. A cached `ready` includes its validation timestamp and is not a promise that the next call will succeed.

Also return `remember_login`, `auto_reauth_enabled`, `reauth_blocked`, and nullable `token_expires_at`. Expiry remains null when unknown; configuration flags are returned independently. Never invent an expiry timestamp or disclose stored secret values. In remembered-credential modes, internal bounded reauthentication may restore a token before a read result is returned. A failed password/challenge disables further automatic attempts until explicit reconnection; report an actionable authentication requirement without exposing the upstream body.

With `connection_id`, also return a nested `connection` object containing the profile-bound attempt's `connection_id`, `connection_state=connecting|connected|limited|failed|cancelled|expired`, `started_at`, `expires_at`, sanitized `error`, and `next_poll_after_ms` while pending. Token expiry and this attempt timeout are separate. A `limited` connection has a validated token and explicit unavailable features. Connection metadata is local state, separate from the Moodle credential itself.

MCP initialization and status must work with missing credentials. Authentication failures must not prevent discovery of the connection tool. Do not launch a terminal from initialization or from status polling.

### moodle_connect

Input: `{ "mode": "login", "force": false }`. Allowed `mode=login|import_token`; no credentials, shell commands, executable paths, or terminal titles accepted from the caller.

On explicit setup/connect, open the fixed authentication helper in a separate, user-interactive terminal with no model-visible capture of console input/output. The helper prompts for username and hidden password (or hidden token), calls the configured Moodle login endpoint, validates site/account identity through site info, probes course listing, and saves a validated token directly in the OS vault.

Return immediately with `connection_id`, `connection_state=connecting`, `expires_at`, `next_poll_after_ms` (start with 2000), and a nonsecret explanation that the user should complete the terminal prompt. Reuse a pending same-profile attempt across processes. If already validated and `force=false`, return `connected` or `limited` without launching anything. `force=true` is for an explicit reconnect/account-change request. It does not bypass account-switch checks inside the terminal.

Track cancellation, failure, and a 15-minute expiry. Do not retry bad credentials or reopen a terminal automatically. When no suitable terminal/runtime is available, return `AUTH_INTERACTION_UNAVAILABLE` and a verified manual CLI instruction if possible. Tool/status responses never include token fragments, passwords, authenticated URLs, or raw login response bodies. Failed attempts preserve prior stored credentials. Use a private per-user status channel and locking; the token goes straight from the helper to the vault.

Inside the terminal, let the user choose Remember login. An affirmative choice stores username/password in a separate OS-vault entry and enables automatic reconnection in the profile, subject to explicit configuration overrides. This choice is not a model-supplied tool parameter. A user-selected `env_credentials` configuration with `MOODLE_AUTO_REAUTH=true` provides the same token replacement behavior using the explicit private env file. Automatic reconnection reuses the private client/credential layer; it does not launch another terminal or return credentials to Codex. Logout must remove remembered credentials and disable reconnection.

This action changes local connection state and may cause Moodle to issue a token. It is separate from the private allowlist of read-only coursework REST functions. It must not trigger submission, message, grade, completion, or view-tracking operations.

### moodle_find_courses

Input: `{ "query": "ТАД", "refresh": false, "limit": 50, "cursor": null }`. `query` is optional; an omitted query lists enrolled courses.

Return `courses[]` with `course_id`, full/short names, visibility where known, matching reason, and `match_state=unique|ambiguous|none`. Determine uniqueness over the complete matching set, not just the current page. User-configured aliases take precedence over approximate matching. Calls use the authenticated user's ID obtained from site info.

### moodle_list_work

Input: `{ "course_id": 23039, "kinds": ["lab", "practical"], "include_state": true, "refresh": false, "limit": 50, "cursor": null, "project_root": "M:/labs/my-project" }`.

`project_root` is required in project mode when `include_state=true`; an inventory-only request (`include_state=false`) needs no local folder. Local status is read only from the specified project. The tool does not change a process-wide active-project setting.

Return candidates with `cmid`, `instance_id`, `modname`, `title`, `number` as a nullable string, `kind=lab|practical|other|uncertain`, `section_id`, `section_title`, `classification_reason`, availability, deadlines if known, workspace binding if any, local status, and separately observed remote status. Optional `kinds` can include `uncertain`; never silently classify all assignments/resources as labs. Preserve site order as the default ordering. Unsupported/missing status capability yields `unknown`, not `not_submitted`.

### moodle_get_work

Input: `{ "course_id": 23039, "cmid": 123456, "related_scope": "primary_only", "refresh": false, "material_limit": 100, "material_cursor": null }`.

Here and below, **123456 is an illustrative cmid, not an ID from the user's example**. Discover the real value through course contents.

Return the work identity, bounded Markdown instruction text and `instructions_material_id`, source revision, known availability and deadline fields, remote observations, and materials with:

```json
{
  "material_id": "opaque-account-scoped-handle",
  "type": "file",
  "role": "task_attachment",
  "name": "Практическая работа 2.pdf",
  "mime_type": "application/pdf",
  "size_bytes": null,
  "required": "unknown",
  "inclusion_reason": "explicit_reference",
  "download_state": "not_downloaded"
}
```

`type=text|file|external_link`; `required=yes|no|unknown`. Include file hashes and modification metadata when known. `related_scope=primary_only|references_only|references_and_section` controls discovery depth. The default `primary_only` returns just the selected activity and its own attachments/embedded files; links remain references. Only on an explicit user request, `references_only` adds linked activities/shared requirements and `references_and_section` also enumerates section context. Optional section files require individual selection. Retrieval traversal must be bounded and unresolved references disclosed.

The implementation returns normalized instruction text as Markdown, `instructions_truncated`, `dates` using the upstream timestamp names, `materials_total`, and `materials_next_cursor`. Source hashes describe retrieved normalized metadata; preparation computes an additional immutable workspace revision that also includes actual downloaded file hashes. Use the revision returned by preparation for progress updates. `grade` stays null in v1; optional grade retrieval is deferred.

For assignment modules, filter `mod_assign_get_assignments(courseids[0]=course_id)` by **instance_id**, not cmid. Fetch self submission state only, via `mod_assign_get_submission_status(assignid=instance_id)` and the API's supported self-user semantics. Never query classmates' submissions or a grading table. Do not automatically invoke `*_view_*` or mark-completion functions.

### moodle_read_material

Input: `{ "material_id": "handle", "offset": 0, "max_chars": 20000 }`.

Return `material_id`, `text`, `format`, `total_chars`, and `next_offset` when more remains. Offsets count Unicode code points, not bytes; maximum chunk 40000. Source descriptors/provenance are available through work discovery and source manifests. This tool reads normalized instructions, pages, and labels already discovered. For PDF/DOCX/ZIP/image files, return the material descriptor and file-download route; binary extraction is outside the MVP.

### moodle_prepare_workspace

Input: `{ "course_id": 23039, "cmid": 123456, "related_scope": "primary_only", "existing_relative_path": null, "project_root": "M:/labs/my-project" }`.

Create or reuse a canonical workspace under this call's project root. It must be an existing absolute directory taken from the chat context. `existing_relative_path` is optional and remains confined to that project; bind an existing folder only after identity checks/user direction and reject a folder bound to a different work/account. Missing project context in project mode returns `PROJECT_REQUIRED` without creating files in the old global folder.

Publish one `assignment.md` and the selected activity's own attachments/embedded files by default. Keep original filenames with collision handling. Store snapshots, manifests, progress, and revision history in private per-user server storage outside the project. Do not export tool-response JSON or other bookkeeping into the lab. Broader scopes are used only when the user explicitly requests additional course materials. Download same-section contextual files only when selected as relevant or through `moodle_download_material`. Do not follow external references with Moodle credentials. Preserve ambiguous requiredness and expose anything deferred, failed, or unresolved.

Return `workspace_id`, absolute `workspace_path`, public `instructions_path`, attachment paths, `source_revision`, `state_revision`, current local state, `source_readiness`, and missing/deferred sources. A successful folder creation can still produce `outcome=partial`.

Use one stable binding and a per-workspace lock. New source revisions preserve previous snapshots and all agent-owned work. Private durable workspace records track stable identity even if the activity title/number changes; the disposable index is recoverable from those private records. Check root containment through Windows junctions/reparse points and enforce filename/size rules. Stage and atomically commit snapshots; a failed call must not present an incomplete snapshot as ready.

### moodle_download_material

Input: `{ "material_id": "handle", "workspace_id": "workspace-handle", "project_root": "M:/labs/my-project" }`.

Fetch a previously discovered Moodle file into its bound workspace, within the same profile and course context. Its handle must be listed in the workspace's current source manifest. Return absolute `path`, `original_name`, `mime_type`, `bytes`, `sha256`, updated `source_revision`, and `state_revision`. Reuse a verified identical file. A changed source gets a new private original/snapshot; update its published copy only after verifying that the prior published content was not edited locally. Never overwrite agent-created content. No caller-chosen destination path, URL, credentials, or archive extraction. Download limits, permission failures, and unexpected login HTML are distinct results.

### moodle_update_work

Input:

```json
{
  "workspace_id": "workspace-handle",
  "project_root": "M:/labs/my-project",
  "expected_state_revision": 2,
  "status": "in_progress",
  "reviewed_source_revision": "source-revision-handle",
  "summary": "Requirements reviewed; implementation underway.",
  "missing_inputs": [],
  "evidence_paths": []
}
```

Allow `status=not_started|in_progress|blocked|completed`, bounded summary text, missing-input descriptions, and relative evidence paths confined to the workspace. Validate that cited evidence paths exist. Return the new `state_revision` and updated local record. On revision conflict return `STATE_CONFLICT` with current revision, without discarding another writer's changes.

Download/update calls validate that the workspace handle belongs to the supplied project root as well as the current account. A handle from another project returns `PROJECT_MISMATCH`. Explicit fixed-root mode can omit `project_root`; providing it still scopes the call to that project.

The agent determines whether evidence establishes completion; the server cannot prove correctness from path existence. Completion records the reviewed source revision, verification summary, and evidence. When sources change, mark `source_changed` separately so an old completion claim cannot silently apply to new requirements. This tool never changes remote submission, completion, or grade fields.

## Local and remote state

```json
{
  "local": {
    "status": "in_progress",
    "reviewed_source_revision": "source-revision-handle",
    "source_changed": false,
    "state_revision": 2
  },
  "remote": {
    "submission": "unknown",
    "completion": "unknown",
    "grade": null,
    "observed_at": null
  }
}
```

Preserve remote states such as new, draft, submitted, and reopened rather than compressing them to a local boolean. Whether an upstream field is unknown, unsupported, unavailable, or not applicable should remain distinguishable with a reason. Timestamps from Moodle remain UTC internally with an optional user-timezone display.

## Errors and tool annotations

Return tool execution failures with MCP `isError=true` and a sanitized structured error: `code`, human-readable `message`, `retryable`, and a nonsecret `next_action`. `outcome=partial` is usable data with missing sources, not automatically a total tool failure. Invalid JSON-RPC/tool arguments use the SDK's protocol error path.

Use distinct codes: `AUTH_REQUIRED`, `AUTH_UNSUPPORTED`, `AUTH_INTERACTION_UNAVAILABLE`, `FORBIDDEN`, `FUNCTION_UNAVAILABLE`, `NOT_FOUND`, `AMBIGUOUS_MATCH`, `NETWORK_ERROR`, `RATE_LIMITED`, `MOODLE_ERROR`, `SOURCE_INCOMPLETE`, `DOWNLOAD_LIMIT`, `UNEXPECTED_CONTENT`, `PATH_REJECTED`, and `STATE_CONFLICT`. Retain the upstream error code only after sanitization. Never relogin because a function/activity is forbidden.

`moodle_status`, `moodle_find_courses`, `moodle_list_work`, `moodle_get_work`, and `moodle_read_material` advertise read-only behavior to the user, with incidental private-cache updates. `moodle_connect`, `moodle_prepare_workspace`, `moodle_download_material`, and `moodle_update_work` mutate local state and set `readOnlyHint=false`. All tools have `destructiveHint=false`; network-backed tools (including connection) have `openWorldHint=true`. Set idempotency hints only where verified. These hints cannot replace actual authorization, path, account, and upstream-function checks.

Do not expose Moodle submission, upload, messaging, grading, completion writes, or view-tracking operations through this contract.
