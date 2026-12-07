from __future__ import annotations

import re
import time
import unicodedata
from datetime import datetime, timezone
from difflib import SequenceMatcher
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
from markdownify import markdownify

from .auth import Auth
from .errors import MoodleError
from .models import WorkIdentity
from .util import Store, clean_url, digest, now


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е").split())


def classify(title, modname):
    title = normalized(title)
    if re.search(r"экзамен|реферат|essay|exam|quiz|контрольн.*тест", title):
        return "other", None, "Assessment outside lab/practical scope"
    kind = (
        "lab"
        if re.search(r"лабораторн|\blabs?\b|\bлр\b", title)
        else ("practical" if re.search(r"практическ|\bpracticals?\b|\bпр\b", title) else "uncertain")
    )
    match = re.search(r"(?:№\s*|\b(?:lab|practical|лр|пр)\s*|работ[аы]\s*)(\d+(?:[.-]\d+)*)", title)
    if match is None and kind != "uncertain":
        match = re.search(r"(\d+(?:[.-]\d+)*)", title)
    return (
        kind,
        match[1] if match else None,
        (
            "Title identifies work kind"
            if kind != "uncertain"
            else f"Unclassified {modname}; inspect before selecting"
        ),
    )


def html_text(raw: str):
    soup = BeautifulSoup(raw or "", "html.parser")
    for tag in soup(["script", "style", "iframe", "object", "embed", "form", "input", "button"]):
        tag.decompose()
    for tag in soup.find_all(True):
        for attr in list(tag.attrs):
            if attr.startswith("on") or attr not in {"href", "src", "alt", "title", "colspan", "rowspan"}:
                del tag[attr]
        for attr in ("href", "src"):
            if attr in tag.attrs:
                value = str(tag[attr])
                if value.lower().startswith(("javascript:", "data:", "file:")):
                    del tag[attr]
                else:
                    tag[attr] = clean_url(value) if value.startswith(("https:", "http:")) else value
    clean = str(soup)
    return markdownify(clean, heading_style="ATX").strip(), clean


class Service:
    def __init__(self, auth: Auth, store: Store):
        self.auth, self.store, self.cfg = auth, store, auth.cfg
        self.workspace = None

    def api(self, name, refresh=False, **params):
        key = "api:" + digest([self.auth.account, name, params])
        cached = self.store.get(key)
        if not refresh and cached and time.time() - cached["time"] < 300:
            return cached["data"]
        data = self.auth.redact(self.auth.call(name, **params))
        self.store.put(key, {"time": time.time(), "fetched_at": now(), "data": data})
        return data

    def page(self, rows, query, limit, cursor):
        if not 1 <= limit <= 100:
            raise MoodleError("INVALID_ARGUMENT", "Limit must be between 1 and 100.")
        signature = digest([self.auth.account, query])
        revision = digest(rows)
        offset = 0
        if cursor:
            record = self.store.get("cursor:" + cursor)
            if not record or record["signature"] != signature or record["revision"] != revision:
                raise MoodleError(
                    "STALE_CURSOR",
                    "Inventory changed or cursor belongs to a different query; restart pagination.",
                )
            offset = record["offset"]
        next_cursor = None
        if offset + limit < len(rows):
            next_cursor = digest([signature, revision, offset + limit])
            self.store.put(
                "cursor:" + next_cursor,
                {"signature": signature, "revision": revision, "offset": offset + limit},
            )
        return rows[offset : offset + limit], next_cursor

    def find_courses(self, query=None, refresh=False, limit=50, cursor=None):
        info = self.auth.ensure()
        courses = self.api("core_enrol_get_users_courses", refresh, userid=info["userid"])
        if not isinstance(courses, list):
            raise MoodleError("UNEXPECTED_CONTENT", "Course list response has an unsupported shape.")
        rows = [
            {
                "course_id": c["id"],
                "fullname": c.get("fullname", ""),
                "shortname": c.get("shortname", ""),
                "visible": c.get("visible"),
            }
            for c in courses
        ]
        if query:
            q = normalized(query)
            alias = next((v for k, v in self.cfg.aliases.items() if normalized(k) == q), None)
            exact = [
                r
                for r in rows
                if str(r["course_id"]) == q
                or alias == r["course_id"]
                or q in {normalized(r["fullname"]), normalized(r["shortname"])}
            ]
            if exact:
                rows = [{**r, "matching_reason": "exact ID, alias, or course name"} for r in exact]
            else:
                rows = [
                    {**r, "matching_reason": "approximate course name"}
                    for r in rows
                    if any(
                        q in normalized(r[k]) or SequenceMatcher(None, q, normalized(r[k])).ratio() >= 0.65
                        for k in ("fullname", "shortname")
                    )
                ]
        state = "none" if not rows else "unique" if query and len(rows) == 1 else "ambiguous"
        selected, next_cursor = self.page(rows, ["courses", query], limit, cursor)
        return {"courses": selected, "match_state": state, "total": len(rows), "next_cursor": next_cursor}

    def contents(self, course_id, refresh=False):
        # Verify enrollment first; arbitrary course IDs do not broaden account scope.
        courses = self.api("core_enrol_get_users_courses", refresh, userid=self.auth.ensure()["userid"])
        if not any(c["id"] == course_id for c in courses):
            raise MoodleError("FORBIDDEN", "Course is not in this account's enrolled-course list.")
        sections = self.api("core_course_get_contents", refresh, courseid=course_id)
        if not isinstance(sections, list):
            raise MoodleError("UNEXPECTED_CONTENT", "Course content response has an unsupported shape.")
        return sections

    def inventory(self, course_id, refresh=False):
        sections = self.contents(course_id, refresh)
        rows = []
        for section in sections:
            for module in section.get("modules", []):
                if not module.get("id"):
                    continue
                kind, number, reason = classify(module.get("name", ""), module.get("modname", ""))
                if module.get("modname") not in {
                    "assign",
                    "page",
                    "resource",
                    "folder",
                    "label",
                    "url",
                    "book",
                }:
                    continue
                rows.append(
                    {
                        **WorkIdentity(
                            course_id=course_id,
                            cmid=module["id"],
                            instance_id=module.get("instance"),
                            modname=module.get("modname", ""),
                            title=module.get("name", ""),
                            section_id=section["id"],
                            section_title=section.get("name", ""),
                            kind=kind,
                            number=number,
                            classification_reason=reason,
                        ).model_dump(),
                        "availability": {
                            k: module.get(k)
                            for k in ("uservisible", "visible", "availabilityinfo")
                            if k in module
                        },
                    }
                )
        return rows, sections

    def list_work(self, course_id, kinds=None, include_state=True, refresh=False, limit=50, cursor=None):
        kinds = kinds or ["lab", "practical"]
        if not set(kinds) <= {"lab", "practical", "other", "uncertain"}:
            raise MoodleError("INVALID_ARGUMENT", "Unsupported work kind.")
        rows, _ = self.inventory(course_id, refresh)
        rows = [r for r in rows if r["kind"] in kinds]
        warnings = []
        if any(r["modname"] == "assign" for r in rows):
            try:
                details = self.api("mod_assign_get_assignments", refresh, courseids=[course_id])
                assignments = {
                    a["id"]: a for c in details.get("courses", []) for a in c.get("assignments", [])
                }
                for row in rows:
                    assignment = assignments.get(row["instance_id"], {}) if row["modname"] == "assign" else {}
                    row["dates"] = {
                        key: assignment[key]
                        for key in ("duedate", "cutoffdate", "allowsubmissionsfromdate")
                        if key in assignment
                    }
            except MoodleError as e:
                if e.code not in {"FORBIDDEN", "FUNCTION_UNAVAILABLE"}:
                    raise
                warnings.append("Assignment details/deadlines are unavailable.")
        selected, next_cursor = self.page(rows, ["work", course_id, sorted(kinds)], limit, cursor)
        selected = [dict(row) for row in selected]
        if include_state:
            for row in selected:
                if self.workspace:
                    row.update(self.workspace.lookup(row["course_id"], row["cmid"]))
                row["remote"] = self.remote(row, warnings)
        return {"work_items": selected, "next_cursor": next_cursor, "total": len(rows), "warnings": warnings}

    def remote(self, row, warnings):
        result = {"submission": "unknown", "completion": "unknown", "grade": None, "observed_at": None}
        try:
            data = self.api(
                "core_completion_get_activities_completion_status",
                courseid=row["course_id"],
                userid=self.auth.ensure()["userid"],
            )
            match = next((x for x in data.get("statuses", []) if x.get("cmid") == row["cmid"]), None)
            if match:
                result["completion"] = match.get("state", "unknown")
            else:
                result["completion_reason"] = "not_available"
        except MoodleError as e:
            if e.code not in {"FORBIDDEN", "FUNCTION_UNAVAILABLE"}:
                raise
            result["completion_reason"] = e.code
        if row["modname"] != "assign":
            return {**result, "submission_reason": "not_applicable"}
        try:
            data = self.api("mod_assign_get_submission_status", assignid=row["instance_id"])
            submission = data.get("lastattempt", {}).get("submission", {})
            cached = self.store.get(
                "api:"
                + digest(
                    [self.auth.account, "mod_assign_get_submission_status", {"assignid": row["instance_id"]}]
                ),
                {},
            )
            observed = (
                cached.get("fetched_at")
                or datetime.fromtimestamp(cached.get("time", time.time()), timezone.utc).isoformat()
            )
            result.update(
                submission=submission.get("status", "unknown"),
                observed_at=observed,
                submission_reason=None if submission else "not_available",
            )
        except MoodleError as e:
            if e.code not in {"FORBIDDEN", "FUNCTION_UNAVAILABLE"}:
                raise
            result["submission_reason"] = e.code
            warnings.append("Own submission state is unavailable for one or more assignments.")
        return result

    def material(self, course_id, cmid, *, type, name, role, reason, required="unknown", **data):
        account = self.auth.account
        data = self.auth.redact(data)
        handle = digest([account, course_id, cmid, type, name, data])
        record = {
            "material_id": handle,
            "account": account,
            "course_id": course_id,
            "cmid": cmid,
            "type": type,
            "name": name,
            "role": role,
            "inclusion_reason": reason,
            "required": required,
            **data,
        }
        self.store.put("material:" + handle, record)
        return self.public_material(record)

    @staticmethod
    def public_material(record):
        return {
            k: record.get(k)
            for k in (
                "material_id",
                "type",
                "name",
                "role",
                "required",
                "inclusion_reason",
                "mime_type",
                "size_bytes",
                "timemodified",
                "source_url",
            )
            if record.get(k) is not None
        }

    def get_material(self, handle):
        record = self.store.get("material:" + handle)
        if not record or record["account"] != self.auth.account:
            raise MoodleError(
                "NOT_FOUND", "Material handle does not belong to this account or no longer exists."
            )
        return record

    def read_material(self, material_id, offset=0, max_chars=20000):
        if offset < 0 or not 1 <= max_chars <= 40000:
            raise MoodleError("INVALID_ARGUMENT", "Invalid text offset or chunk length.")
        record = self.get_material(material_id)
        if record["type"] != "text":
            return {
                "material": self.public_material(record),
                "text": None,
                "next_action": "Use moodle_download_material and inspect the original file with appropriate tools.",
            }
        text = record["text"]
        return {
            "material_id": material_id,
            "text": text[offset : offset + max_chars],
            "format": "markdown",
            "total_chars": len(text),
            "next_offset": offset + max_chars if offset + max_chars < len(text) else None,
        }

    def module_data(self, module, course_id, refresh, warnings):
        modname = module.get("modname")
        if modname == "assign":
            function, collection = "mod_assign_get_assignments", "assignments"
        elif modname == "page":
            function, collection = "mod_page_get_pages_by_courses", "pages"
        elif modname == "url":
            function, collection = "mod_url_get_urls_by_courses", "urls"
        else:
            return {}
        try:
            data = self.api(function, refresh, courseids=[course_id])
            if modname == "assign":
                items = [a for c in data.get("courses", []) for a in c.get(collection, [])]
            else:
                items = data.get(collection, [])
            if data.get("warnings"):
                warnings.append("Moodle reported warnings while retrieving module details.")
            result = next((a for a in items if a.get("id") == module.get("instance")), None)
            if result is None:
                warnings.append("Detailed instructions are unavailable for a selected module.")
            return result or {}
        except MoodleError as e:
            if e.code not in {"FORBIDDEN", "FUNCTION_UNAVAILABLE"}:
                raise
            warnings.append("A detailed instruction source is unavailable: " + function)
            return {}

    def get_work(
        self,
        course_id,
        cmid,
        related_scope="primary_only",
        refresh=False,
        material_limit=100,
        material_cursor=None,
    ):
        if related_scope not in {"primary_only", "references_only", "references_and_section"}:
            raise MoodleError("INVALID_ARGUMENT", "Unsupported related-material scope.")
        rows, sections = self.inventory(course_id, refresh)
        row = next((r for r in rows if r["cmid"] == cmid), None)
        if row is None:
            raise MoodleError("NOT_FOUND", "No accessible work module with that ID exists in this course.")
        modules = {m["id"]: m for sec in sections for m in sec.get("modules", [])}
        materials, warnings, unresolved = [], [], []
        seen, queue, primary_text, primary_html = set(), [(cmid, "primary", 0)], [], []
        primary_detail_missing = False
        primary_detail = {}
        for module_id, module in modules.items():
            if (
                related_scope != "primary_only"
                and module_id != cmid
                and re.search(
                    r"требован.*(?:работ|выполн)|методик.*выполн|requirements",
                    normalized(module.get("name", "")),
                )
            ):
                queue.append((module_id, "course_requirements", 0))
        if related_scope == "references_and_section":
            sec = next(s for s in sections if s["id"] == row["section_id"])
            if sec.get("summary"):
                text, html = html_text(self.auth.redact(sec["summary"]))
                materials.append(
                    self.material(
                        course_id,
                        cmid,
                        type="text",
                        name="Section context",
                        role="section_context",
                        reason="same_section",
                        required="unknown",
                        text=text,
                        html=html,
                    )
                )
            for module in sec.get("modules", []):
                if module["id"] != cmid and module.get("modname") in {
                    "resource",
                    "folder",
                    "page",
                    "url",
                    "label",
                }:
                    queue.append((module["id"], "same_section", 0))
        while queue and len(seen) < 24:
            module_id, reason, depth = queue.pop(0)
            if module_id in seen:
                continue
            seen.add(module_id)
            module = modules[module_id]
            before_warnings = len(warnings)
            detail = self.module_data(module, course_id, refresh, warnings)
            if reason == "primary":
                primary_detail = detail
            if reason == "primary" and module.get("modname") in {"assign", "page"} and not detail:
                primary_detail_missing = True
            raw = "\n".join(
                str(x)
                for x in (
                    module.get("description"),
                    detail.get("intro"),
                    detail.get("activity"),
                    detail.get("content"),
                )
                if x
            )
            raw = self.auth.redact(raw)
            text, html = html_text(raw)
            role = "instructions" if reason == "primary" else reason
            required = "yes" if reason in {"primary", "explicit_reference", "course_requirements"} else "no"
            if text:
                materials.append(
                    self.material(
                        course_id,
                        cmid,
                        type="text",
                        name=module.get("name", "Instructions"),
                        role=role,
                        reason=reason,
                        required=required,
                        text=text,
                        html=html,
                        source_url=clean_url(module.get("url", self.cfg.url)),
                    )
                )
            if reason == "primary":
                primary_text.append(text)
                primary_html.append(html)
            files = [
                *module.get("contents", []),
                *detail.get("introfiles", []),
                *detail.get("introattachments", []),
                *detail.get("activityattachments", []),
            ]
            for file in files:
                fileurl = file.get("fileurl")
                if fileurl:
                    materials.append(
                        self.material(
                            course_id,
                            cmid,
                            type="file",
                            name=file.get("filename", "material"),
                            role="task_attachment" if reason == "primary" else role,
                            reason=reason,
                            required=required,
                            fileurl=clean_url(fileurl),
                            mime_type=file.get("mimetype", ""),
                            size_bytes=file.get("filesize"),
                            timemodified=file.get("timemodified"),
                        )
                    )
                elif file.get("content"):
                    txt, markup = html_text(self.auth.redact(file["content"]))
                    materials.append(
                        self.material(
                            course_id,
                            cmid,
                            type="text",
                            name=file.get("filename", "Content"),
                            role=role,
                            reason=reason,
                            required=required,
                            text=txt,
                            html=markup,
                        )
                    )
                    if reason == "primary":
                        primary_text.append(txt)
                        primary_html.append(markup)
            soup = BeautifulSoup(raw, "html.parser")
            links = [
                (t.get("href") or t.get("src"), t.get_text(" ", strip=True))
                for t in soup.find_all(["a", "img"])
            ]
            if detail.get("externalurl"):
                links.append((detail["externalurl"], module.get("name", "External reference")))
            for link, label in links:
                if not link or link.startswith("#"):
                    continue
                if "@@PLUGINFILE@@" in link:
                    from urllib.parse import unquote

                    filename = unquote(urlsplit(link).path.rsplit("/", 1)[-1])
                    if not any(f.get("filename") == filename for f in files):
                        unresolved.append("An embedded Moodle file reference has no downloadable descriptor.")
                    continue
                url = clean_url(urljoin(self.cfg.url + "/", link))
                u, base = urlsplit(url), urlsplit(self.cfg.url)
                same = (u.scheme, u.netloc) == (base.scheme, base.netloc)
                if same and "/pluginfile.php/" in u.path:
                    if any(clean_url(f.get("fileurl", "")) == url for f in files):
                        continue
                    materials.append(
                        self.material(
                            course_id,
                            cmid,
                            type="file",
                            name=u.path.rsplit("/", 1)[-1],
                            role="embedded_file",
                            reason="explicit_reference",
                            required=required,
                            fileurl=url,
                        )
                    )
                elif same and re.search(r"/mod/\w+/view\.php$", u.path):
                    target = parse_qs(u.query).get("id", [""])[0]
                    if related_scope == "primary_only":
                        materials.append(
                            self.material(
                                course_id,
                                cmid,
                                type="external_link",
                                name=label or url,
                                role="reference",
                                reason="explicit_reference",
                                required="unknown",
                                source_url=url,
                            )
                        )
                    elif target.isdigit() and int(target) in modules and depth < 3:
                        queue.insert(0, (int(target), "explicit_reference", depth + 1))
                    else:
                        unresolved.append("Linked Moodle activity could not be resolved within this course.")
                elif u.scheme in {"http", "https"}:
                    materials.append(
                        self.material(
                            course_id,
                            cmid,
                            type="external_link",
                            name=label or url,
                            role="reference",
                            reason="explicit_reference",
                            required="unknown",
                            source_url=url,
                        )
                    )
                    if reason == "primary" and related_scope != "primary_only":
                        unresolved.append("An external reference needs agent-side inspection: " + url)
            if (
                reason in {"primary", "explicit_reference", "course_requirements"}
                and len(warnings) > before_warnings
            ):
                unresolved.append("A selected detailed instruction source is missing or incomplete.")
        if queue:
            unresolved.append("Related-material traversal reached its module/depth limit.")
        materials = list({m["material_id"]: m for m in materials}.values())
        instructions = "\n\n".join(primary_text).strip()
        named_files = re.findall(r"(?i)файл[еа]?\s+[«\"]?([^\n<>.!?]{4,100})", instructions)
        for ref in named_files:
            if not any(
                normalized(ref.strip(' »"')) in normalized(m["name"])
                for m in materials
                if m["type"] == "file"
            ):
                unresolved.append("Named file reference needs verification: " + ref.strip())
        for m in materials:
            _, n, _ = classify(m["name"], "resource")
            if row["number"] and n and n != row["number"] and m["role"] == "task_attachment":
                warnings.append(
                    "Task attachment number differs from selected work number; inspect its actual contents."
                )
        blocked = not instructions and not any(
            m["type"] == "file" and m["required"] == "yes" for m in materials
        )
        revision = digest([row, instructions, [m["material_id"] for m in materials]])
        primary_material = next((m["material_id"] for m in materials if m["role"] == "instructions"), None)
        result = {
            **row,
            "instructions": instructions[:30000],
            "instructions_material_id": primary_material,
            "instructions_truncated": len(instructions) > 30000,
            "materials": materials,
            "source_revision": revision,
            "source_readiness": "blocked"
            if blocked
            else "partial"
            if unresolved or primary_detail_missing
            else "ready",
            "warnings": sorted(set(warnings)),
            "unresolved_links": list(dict.fromkeys(unresolved)),
            "missing_materials": [],
            "dates": {
                key: primary_detail.get(key)
                for key in ("duedate", "cutoffdate", "allowsubmissionsfromdate")
                if row["modname"] == "assign"
            },
            "remote": self.remote(row, warnings),
        }
        result["warnings"] = sorted(set(warnings))
        self.store.put(
            "work:" + digest([self.auth.account, course_id, cmid, related_scope]),
            {**result, "full_instructions": instructions, "html": "\n".join(primary_html)},
        )
        selected, next_cursor = self.page(
            materials, ["materials", course_id, cmid, related_scope], material_limit, material_cursor
        )
        return {
            **result,
            "materials": selected,
            "materials_total": len(materials),
            "materials_next_cursor": next_cursor,
        }
