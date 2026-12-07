from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote

from .errors import MoodleError
from .models import LocalState
from .util import atomic_json, confined, digest, now, read_json, safe_name


class Workspaces:
    def __init__(self, service, root=None):
        self.service, self.auth, self.store, self.cfg = service, service.auth, service.store, service.cfg
        self.root = Path(root) if root is not None else self.cfg.workspace_root
        service.workspace = self

    def key(self, course_id, cmid):
        return digest(["workspace", self.auth.account, str(self.root), course_id, cmid])

    def private_path(self, path):
        """Bookkeeping is private server data, never coursework in the project."""
        return confined(
            self.store.root, Path("workspaces") / digest([self.auth.account, str(path.resolve())])
        )

    def load_state(self, path):
        private = confined(self.private_path(path), "work.json")
        state = read_json(private, {})
        if not state:
            # Read older bindings for compatibility; do not delete legacy user-visible files.
            state = read_json(confined(path, "work.json"), {})
            if state and state.get("account") == self.auth.account:
                self.save_state(path, state)
        return state

    def save_state(self, path, state):
        atomic_json(
            confined(self.private_path(path), "work.json"),
            {
                **state,
                "project_root": str(self.root.resolve()),
                "relative_path": str(path.relative_to(self.root)),
            },
        )

    def recover(self, workspace_id):
        records = confined(self.store.root, "workspaces")
        for candidate in records.glob("*/work.json") if records.exists() else ():
            state = read_json(candidate, {})
            if (
                state.get("workspace_id") == workspace_id
                and state.get("account") == self.auth.account
                and state.get("project_root") == str(self.root.resolve())
            ):
                record = {"relative_path": state["relative_path"], "root": str(self.root.resolve())}
                self.store.put("workspace:" + workspace_id, record)
                return record
        return None

    def find(self, course_id, cmid):
        key = self.key(course_id, cmid)
        record = self.store.get("workspace:" + key) or self.recover(key)
        if record:
            path = confined(self.root, record["relative_path"])
            data = self.load_state(path)
            if data.get("workspace_id") == key and data.get("account") == self.auth.account:
                return key, path
        # Index is disposable. Recover default layouts from authoritative workspace records.
        courses = confined(self.root, "courses")
        if courses.exists():
            for candidate in courses.glob("*/*/*/work.json"):
                path = confined(self.root, candidate.parent.relative_to(self.root))
                data = read_json(path / "work.json", {})
                if data.get("workspace_id") == key and data.get("account") == self.auth.account:
                    self.store.put(
                        "workspace:" + key,
                        {"relative_path": str(path.relative_to(self.root)), "root": str(self.root.resolve())},
                    )
                    return key, path
        return key, None

    def lookup(self, course_id, cmid):
        key, path = self.find(course_id, cmid)
        return (
            {
                "workspace_id": key,
                "workspace_path": str(path),
                "local": self.load_state(path)["local"],
            }
            if path
            else {}
        )

    def by_id(self, workspace_id):
        record = self.store.get("workspace:" + workspace_id) or self.recover(workspace_id)
        if record and record.get("root") and Path(record["root"]).resolve() != self.root.resolve():
            raise MoodleError("PROJECT_MISMATCH", "This workspace belongs to a different project folder.")
        if not record:
            # Recover a binding after private index removal, without scanning arbitrary user directories.
            courses = confined(self.root, "courses")
            if courses.exists():
                for candidate in courses.glob("*/*/*/work.json"):
                    path = confined(self.root, candidate.parent.relative_to(self.root))
                    state = read_json(path / "work.json", {})
                    if (
                        state.get("workspace_id") == workspace_id
                        and state.get("account") == self.auth.account
                    ):
                        record = {
                            "relative_path": str(path.relative_to(self.root)),
                            "root": str(self.root.resolve()),
                        }
                        self.store.put("workspace:" + workspace_id, record)
                        break
        if not record:
            raise MoodleError("NOT_FOUND", "Unknown workspace handle.")
        path = confined(self.root, record["relative_path"])
        state = self.load_state(path)
        if state.get("account") != self.auth.account or state.get("workspace_id") != workspace_id:
            raise MoodleError(
                "ACCOUNT_MISMATCH", "Workspace belongs to another account or has an invalid binding."
            )
        if workspace_id != self.key(state["course_id"], state["cmid"]):
            raise MoodleError(
                "PROJECT_MISMATCH", "This workspace handle is not bound to the current project."
            )
        return path, state

    def prepare(self, course_id, cmid, related_scope="primary_only", existing_relative_path=None):
        work = self.service.get_work(course_id, cmid, related_scope, refresh=True)
        cache_key = "work:" + digest([self.auth.account, course_id, cmid, related_scope])
        cached = self.store.get(cache_key)
        work["materials"] = cached["materials"]
        key = self.key(course_id, cmid)
        with self.store.lock("workspace:" + key):
            _, path = self.find(course_id, cmid)
            if path and existing_relative_path and path != confined(self.root, existing_relative_path):
                raise MoodleError("STATE_CONFLICT", "This work is already bound to another folder.")
            if path is None:
                relative = existing_relative_path or str(
                    Path(f"course--c{course_id}") / f"{work['kind']}-{work['number'] or 'work'}--cm{cmid}"
                )
                path = confined(self.root, relative)
                existing = self.load_state(path)
                if existing and existing.get("workspace_id") != key:
                    raise MoodleError("STATE_CONFLICT", "Existing folder is bound to another work item.")
                if path.exists() and not existing and any(path.iterdir()) and not existing_relative_path:
                    raise MoodleError("STATE_CONFLICT", "Refusing to adopt a populated unbound folder.")
                path.mkdir(parents=True, exist_ok=True)
                if not existing:
                    self.save_state(
                        path,
                        {
                            "workspace_id": key,
                            "account": self.auth.account,
                            "course_id": course_id,
                            "cmid": cmid,
                            "local": LocalState().model_dump(),
                            "source_revision": None,
                            "remote": work["remote"],
                        },
                    )
                self.store.put(
                    "workspace:" + key,
                    {"relative_path": str(path.relative_to(self.root)), "root": str(self.root.resolve())},
                )
            self._cleanup_staging(self.private_path(path))
            files, deferred, failures, used = {}, [], [], 0
            selected = [m for m in work["materials"] if m["type"] == "file" and m["required"] != "no"]
            for attempt, material in enumerate(selected):
                remaining = self.cfg.max_prepare_mb * 1024**2 - used
                if attempt >= self.cfg.max_prepare_files or remaining <= 0:
                    deferred.append(material["material_id"])
                    continue
                try:
                    result = self._download(
                        material["material_id"], key, path, min(remaining, self.cfg.max_file_mb * 1024**2)
                    )
                    used += result["bytes"]
                    files[material["material_id"]] = result
                except MoodleError as e:
                    used += getattr(e, "transferred_bytes", 0)
                    if e.code in {"AUTH_REQUIRED", "ACCOUNT_MISMATCH", "VAULT_UNAVAILABLE"}:
                        raise
                    failures.append({"material_id": material["material_id"], **e.public()})
                    if e.retryable:
                        # Do not repeat a global transport outage for every remaining file.
                        deferred.extend(item["material_id"] for item in selected[attempt + 1 :])
                        break
            manifest = {
                "workspace_id": key,
                "account": self.auth.account,
                "course_id": course_id,
                "cmid": cmid,
                "title": work["title"],
                "metadata_revision": work["source_revision"],
                "materials": work["materials"],
                "files": files,
                "deferred_files": deferred,
                "missing_materials": failures,
                "unresolved_links": work["unresolved_links"],
                "warnings": work["warnings"],
                "instruction_readiness": work["source_readiness"],
                "source_readiness": "blocked"
                if work["source_readiness"] == "blocked"
                else "partial"
                if failures or deferred
                else work["source_readiness"],
            }
            manifest = self._commit(
                path, manifest, cached.get("full_instructions", ""), cached.get("html", ""), work["remote"]
            )
            return self._response(path, manifest)

    @staticmethod
    def _cleanup_staging(path):
        # Called only while holding this workspace's cross-process lock.
        import shutil

        for directory in ("source/files", "source/revisions"):
            parent = confined(path, directory)
            if not parent.exists():
                continue
            for entry in parent.glob(".pending-*"):
                target = confined(path, entry.relative_to(path))
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()

    def _commit(self, path, manifest, instructions, html, remote):
        revision = digest(manifest)
        manifest = {**manifest, "source_revision": revision, "fetched_at": now()}
        private = self.private_path(path)
        snapshot = confined(private, Path("source/revisions") / revision)
        if not snapshot.exists():
            parent = confined(private, "source/revisions")
            parent.mkdir(parents=True, exist_ok=True)
            stage = Path(tempfile.mkdtemp(prefix=".pending-", dir=parent))
            try:
                (stage / "assignment.md").write_text(instructions, encoding="utf-8")
                (stage / "assignment.html").write_text(html, encoding="utf-8")
                related = stage / "related"
                related.mkdir()
                for material in manifest["materials"]:
                    if material["type"] == "text":
                        record = self.service.get_material(material["material_id"])
                        (related / (material["material_id"] + ".md")).write_text(
                            record["text"], encoding="utf-8"
                        )
                atomic_json(stage / "manifest.json", manifest)
                os.replace(stage, snapshot)
            finally:
                if stage.exists():
                    # Delete only this internally created staging directory, never a caller path.
                    import shutil

                    shutil.rmtree(stage)
        self._publish(path, "instructions", "assignment.md", snapshot / "assignment.md")
        state = self.load_state(path)
        local = state["local"]
        if state.get("source_revision") != revision:
            local["state_revision"] += 1
        local["source_changed"] = local.get("reviewed_source_revision") not in (None, revision)
        self.save_state(
            path,
            {**state, "source_revision": revision, "local": local, "remote": remote, "updated_at": now()},
        )
        # The authoritative work record points at an already committed immutable snapshot.
        atomic_json(confined(private, "source/manifest.json"), manifest)
        return manifest

    def _publish(self, path, identity, name, original):
        """Publish readable names; retain old originals privately and preserve user edits."""
        registry_path = confined(self.private_path(path), "published.json")
        registry = read_json(registry_path, {})
        previous = registry.get(identity)
        name = previous["name"] if previous else safe_name(name)
        target = confined(path, name)
        if previous and target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != previous["sha256"]:
                raise MoodleError(
                    "STATE_CONFLICT", "A downloaded source was edited locally; refusing to overwrite it."
                )
        elif not previous:
            # A matching name is not proof of ownership, even if its bytes happen to match.
            occupied = {value["name"].casefold() for value in registry.values()}
            suffix, stem = Path(name).suffix, Path(name).stem
            counter = 0
            while target.exists() or name.casefold() in occupied:
                counter += 1
                name = safe_name(f"{stem[:65]}--{digest(identity)[:8]}-{counter}{suffix[:15]}")
                target = confined(path, name)
        content_hash = hashlib.sha256(original.read_bytes()).hexdigest()
        if not target.exists() or hashlib.sha256(target.read_bytes()).hexdigest() != content_hash:
            fd, temporary_name = tempfile.mkstemp(prefix=".pending-", dir=path)
            os.close(fd)
            temporary = Path(temporary_name)
            try:
                shutil.copyfile(original, temporary)
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        registry[identity] = {"name": name, "sha256": content_hash}
        atomic_json(registry_path, registry)
        return target

    def _download(self, material_id, workspace_id, path, limit):
        record = self.service.get_material(material_id)
        state = self.load_state(path)
        if record["type"] != "file" or (record["course_id"], record["cmid"]) != (
            state["course_id"],
            state["cmid"],
        ):
            raise MoodleError("FORBIDDEN", "Material is not a discovered file for this workspace.")
        info = self.auth.ensure()
        if not info.get("downloadfiles"):
            raise MoodleError("FORBIDDEN", "The Moodle service does not allow file downloads.")
        private = self.private_path(path)
        directory = confined(private, "source/files")
        directory.mkdir(parents=True, exist_ok=True)
        fd, filename = tempfile.mkstemp(prefix=".pending-", dir=directory)
        os.close(fd)
        temporary = Path(filename)
        try:
            mime = record.get("mime_type") or mimetypes.guess_type(record["name"])[0] or ""
            data = self.auth.download(record["fileurl"], temporary, limit, mime)
            target = confined(
                private,
                Path("source/files")
                / (material_id[:12] + "-" + data["sha256"][:12] + "-" + safe_name(unquote(record["name"]))),
            )
            if target.exists():
                if hashlib.sha256(target.read_bytes()).hexdigest() != data["sha256"]:
                    raise MoodleError(
                        "STATE_CONFLICT", "A stored original was modified; refusing to overwrite it."
                    )
            else:
                os.replace(temporary, target)
            identity = "file:" + digest([record["course_id"], record["cmid"], record["fileurl"]])
            published = self._publish(path, identity, unquote(record["name"]), target)
            return {
                "workspace_id": workspace_id,
                "material_id": material_id,
                "path": str(published),
                "original_name": record["name"],
                **data,
            }
        except MoodleError as error:
            error.transferred_bytes = temporary.stat().st_size if temporary.exists() else 0
            raise
        finally:
            temporary.unlink(missing_ok=True)

    def download(self, material_id, workspace_id):
        with self.store.lock("workspace:" + workspace_id):
            path, state = self.by_id(workspace_id)
            self.service.get_material(material_id)
            if not state.get("source_revision"):
                raise MoodleError(
                    "SOURCE_INCOMPLETE",
                    "Prepare this workspace successfully before downloading additional materials.",
                )
            snapshot = confined(
                self.private_path(path), Path("source/revisions") / str(state["source_revision"])
            )
            if not snapshot.exists():
                # Previously created workspaces may still have snapshots in their legacy layout.
                snapshot = confined(path, Path("source/revisions") / str(state["source_revision"]))
            manifest = read_json(snapshot / "manifest.json")
            if material_id not in {m["material_id"] for m in manifest["materials"]}:
                raise MoodleError(
                    "FORBIDDEN", "Material is not part of this workspace's current source snapshot."
                )
            result = self._download(material_id, workspace_id, path, self.cfg.max_file_mb * 1024**2)
            for field in ("source_revision", "fetched_at"):
                manifest.pop(field, None)
            manifest["files"][material_id] = result
            manifest["deferred_files"] = [x for x in manifest["deferred_files"] if x != material_id]
            manifest["missing_materials"] = [
                x for x in manifest["missing_materials"] if x["material_id"] != material_id
            ]
            manifest["source_readiness"] = (
                "blocked"
                if manifest.get("instruction_readiness") == "blocked"
                else (
                    "partial"
                    if any(manifest[k] for k in ("deferred_files", "missing_materials", "unresolved_links"))
                    else "ready"
                )
            )
            committed = self._commit(
                path,
                manifest,
                (snapshot / "assignment.md").read_text(encoding="utf-8"),
                (snapshot / "assignment.html").read_text(encoding="utf-8"),
                state["remote"],
            )
            return {
                **result,
                "source_revision": committed["source_revision"],
                "state_revision": self.load_state(path)["local"]["state_revision"],
            }

    def _response(self, path, manifest):
        state = self.load_state(path)
        published = read_json(self.private_path(path) / "published.json")
        return {
            "workspace_id": state["workspace_id"],
            "workspace_path": str(path),
            "instructions_path": str(confined(path, published["instructions"]["name"])),
            "source_revision": state["source_revision"],
            "state_revision": state["local"]["state_revision"],
            "local": state["local"],
            "files": list(manifest["files"].values()),
            **{
                k: manifest[k]
                for k in (
                    "source_readiness",
                    "warnings",
                    "missing_materials",
                    "unresolved_links",
                    "deferred_files",
                )
            },
        }

    def update(
        self,
        workspace_id,
        expected_state_revision,
        status,
        reviewed_source_revision,
        summary="",
        missing_inputs=None,
        evidence_paths=None,
    ):
        if len(summary) > 4000 or len(missing_inputs or []) > 100 or len(evidence_paths or []) > 100:
            raise MoodleError("INVALID_ARGUMENT", "Progress summary or evidence collection is too large.")
        with self.store.lock("workspace:" + workspace_id):
            path, state = self.by_id(workspace_id)
            if state["local"]["state_revision"] != expected_state_revision:
                raise MoodleError(
                    "STATE_CONFLICT",
                    f"Current state revision is {state['local']['state_revision']}; reload before updating.",
                )
            if reviewed_source_revision != state["source_revision"]:
                raise MoodleError(
                    "STATE_CONFLICT", "Review the current source revision before recording progress."
                )
            for evidence in evidence_paths or []:
                if not confined(path, evidence).exists():
                    raise MoodleError("NOT_FOUND", "A referenced evidence path does not exist.")
            try:
                local = LocalState(
                    status=status,
                    state_revision=expected_state_revision + 1,
                    reviewed_source_revision=reviewed_source_revision,
                    source_changed=False,
                    summary=self.auth.redact(summary),
                    missing_inputs=self.auth.redact(missing_inputs or []),
                    evidence_paths=evidence_paths or [],
                ).model_dump()
            except ValueError:
                raise MoodleError("INVALID_ARGUMENT", "Invalid progress status or fields.") from None
            self.save_state(path, {**state, "local": local, "updated_at": now()})
            return {"workspace_id": workspace_id, "state_revision": local["state_revision"], "local": local}
