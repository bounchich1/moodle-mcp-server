import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from moodle_mcp.errors import MoodleError
from moodle_mcp.service import Service
from moodle_mcp.util import atomic_json
from moodle_mcp.workspace import Workspaces


def add_lecture(site):
    site.sections[1]["modules"].append(
        {
            "id": 705,
            "instance": 90,
            "modname": "resource",
            "name": "Лекция 2",
            "contents": [
                {
                    "filename": "Лекция 2.pdf",
                    "mimetype": "application/pdf",
                    "fileurl": site.url + "/webservice/pluginfile.php/7/lecture.pdf",
                }
            ],
        }
    )


def test_default_exports_only_task_text_and_own_attachment(system):
    site, cfg, auth, service, ws, _ = system
    add_lecture(site)
    site.assignment["intro"] += '<p><a href="https://dataset.example.test/data">Dataset</a></p>'
    work = service.get_work(23039, 701)
    assert {m["name"] for m in work["materials"] if m["type"] != "external_link"} == {
        site.assignment["name"],
        "Практическая работа 2.pdf",
    }
    assert not site.calls["mod_page_get_pages_by_courses"]
    first = ws.prepare(23039, 701)
    folder = Path(first["workspace_path"])
    assert {p.name for p in folder.iterdir()} == {"assignment.md", "Практическая работа 2.pdf"}
    assert "https://dataset.example.test/data" in Path(first["instructions_path"]).read_text(encoding="utf-8")
    assert len(first["files"]) == 1
    assert Path(first["files"][0]["path"]).read_bytes() == site.file_bytes
    assert ws.private_path(folder).is_relative_to(cfg.data_dir)
    assert not ws.private_path(folder).is_relative_to(cfg.workspace_root)
    second = ws.prepare(23039, 701)
    assert second["source_revision"] == first["source_revision"]
    assert {p.name for p in folder.iterdir()} == {"assignment.md", "Практическая работа 2.pdf"}


def test_broader_sources_require_scope_and_optional_lecture_download(system):
    site, _, _, service, ws, _ = system
    add_lecture(site)
    broader = service.get_work(23039, 701, related_scope="references_and_section")
    assert {"Лекция 2.pdf", "Требования к выполнению работ", "Task details"} <= {
        m["name"] for m in broader["materials"]
    }
    primary = ws.prepare(23039, 701)
    lecture = next(m for m in broader["materials"] if m["name"] == "Лекция 2.pdf")
    with pytest.raises(MoodleError, match="current source snapshot"):
        ws.download(lecture["material_id"], primary["workspace_id"])
    expanded = ws.prepare(23039, 701, related_scope="references_and_section")
    assert not (Path(expanded["workspace_path"]) / "Лекция 2.pdf").exists()
    downloaded = ws.download(lecture["material_id"], expanded["workspace_id"])
    assert Path(downloaded["path"]).name == "Лекция 2.pdf"


def test_changed_remote_metadata_keeps_one_readable_attachment(system):
    site, _, _, _, ws, _ = system
    first = ws.prepare(23039, 701)
    site.assignment["introattachments"][0]["timemodified"] += 1
    site.file_bytes = b"%PDF-1.7\nNew task revision\n"
    second = ws.prepare(23039, 701)
    folder = Path(first["workspace_path"])
    assert first["source_revision"] != second["source_revision"]
    assert {p.name for p in folder.iterdir()} == {"assignment.md", "Практическая работа 2.pdf"}
    assert (folder / "Практическая работа 2.pdf").read_bytes() == site.file_bytes
    assert len(list((ws.private_path(folder) / "source/revisions").iterdir())) == 2


def test_local_source_edits_are_preserved(system):
    _, _, _, _, ws, _ = system
    first = ws.prepare(23039, 701)
    attachment = Path(first["files"][0]["path"])
    attachment.write_bytes(b"my own edits")
    again = ws.prepare(23039, 701)
    assert attachment.read_bytes() == b"my own edits"
    assert again["missing_materials"][0]["code"] == "STATE_CONFLICT"


def test_existing_user_filenames_and_duplicate_attachment_names_are_preserved(system):
    site, cfg, _, _, ws, _ = system
    folder = cfg.workspace_root / "my-lab"
    folder.mkdir(parents=True)
    (folder / "assignment.md").write_text("My notes", encoding="utf-8")
    site.assignment["introattachments"].append(
        {
            "filename": "Практическая работа 2.pdf",
            "mimetype": "application/pdf",
            "fileurl": site.url + "/webservice/pluginfile.php/8/other.pdf",
        }
    )
    first = ws.prepare(23039, 701, existing_relative_path="my-lab")
    assert (folder / "assignment.md").read_text(encoding="utf-8") == "My notes"
    assert Path(first["instructions_path"]).name != "assignment.md"
    assert len({f["path"] for f in first["files"]}) == 2
    second = ws.prepare(23039, 701)
    assert {f["path"] for f in first["files"]} == {f["path"] for f in second["files"]}
    assert len(list(folder.iterdir())) == 4


def test_legacy_binding_migrates_progress_privately_without_deleting_old_files(system):
    _, cfg, auth, _, ws, _ = system
    folder = cfg.workspace_root / "legacy"
    first = ws.prepare(23039, 701, existing_relative_path="legacy")
    state = ws.load_state(folder)
    atomic_json(folder / "work.json", state)
    (ws.private_path(folder) / "work.json").unlink()
    assert ws.by_id(first["workspace_id"])[1]["local"] == state["local"]
    assert (ws.private_path(folder) / "work.json").is_file()
    assert (folder / "work.json").is_file()
    auth.store.path("workspace:" + first["workspace_id"]).unlink()
    assert ws.by_id(first["workspace_id"])[0] == folder


def test_concurrent_scopes_keep_project_sources_independent(system, tmp_path):
    site, _, auth, _, _, _ = system
    add_lecture(site)
    roots = [tmp_path / "primary", tmp_path / "broader", tmp_path / "primary B"]
    workspaces = [Workspaces(Service(auth, auth.store), root) for root in roots]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for _ in range(8):
            futures = [
                pool.submit(workspaces[0].prepare, 23039, 701),
                pool.submit(workspaces[1].prepare, 23039, 701, "references_and_section"),
                pool.submit(workspaces[2].prepare, 23039, 701),
            ]
            first, second, third = [future.result() for future in futures]
            assert "Actual linked" not in Path(first["instructions_path"]).read_text(encoding="utf-8")
            primary_manifest = (
                workspaces[0].private_path(Path(first["workspace_path"])) / "source/manifest.json"
            )
            broader_manifest = (
                workspaces[1].private_path(Path(second["workspace_path"])) / "source/manifest.json"
            )
            assert "Лекция 2.pdf" not in primary_manifest.read_text(encoding="utf-8")
            assert "Лекция 2.pdf" in broader_manifest.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="Windows open-file replacement semantics")
def test_private_record_replacement_survives_a_brief_windows_reader(tmp_path, monkeypatch):
    from moodle_mcp import util

    record = tmp_path / "record.json"
    atomic_json(record, {"version": 1})
    blocked = Event()
    replace = util.os.replace

    def observe_replacement(source, target):
        try:
            return replace(source, target)
        except PermissionError:
            blocked.set()
            raise

    monkeypatch.setattr(util.os, "replace", observe_replacement)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with record.open("rb") as reader:
            pending = pool.submit(atomic_json, record, {"version": 2})
            assert blocked.wait(5), "The test reader must hold a real Windows replacement lock."
            assert b'"version": 1' in reader.read()
        pending.result(timeout=5)
    assert util.read_json(record) == {"version": 2}
    assert not list(tmp_path.glob(".pending-*"))
