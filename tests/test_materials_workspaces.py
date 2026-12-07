import json
from pathlib import Path

import httpx
import pytest

from moodle_mcp.auth import Auth
from moodle_mcp.errors import MoodleError
from moodle_mcp.service import Service, html_text
from moodle_mcp.util import confined, safe_name
from moodle_mcp.workspace import Workspaces


def test_course_exact_and_ambiguous_match(system):
    *_, service, ws, vault = system
    assert service.find_courses("ТАД")["match_state"] == "unique"
    assert service.find_courses("Технологии")["match_state"] == "ambiguous"


def test_discovery_ids_pagination_and_stale_cursor(system):
    site, _, _, service, *_ = system
    first = service.list_work(23039, limit=1)
    assert first["work_items"][0]["cmid"] == 701
    assert first["work_items"][0]["instance_id"] == 256129
    assert first["work_items"][0]["remote"]["submission"] == "draft"
    assert service.list_work(23039, limit=1, cursor=first["next_cursor"])["work_items"][0]["cmid"] == 703
    site.sections[1]["modules"][1]["name"] = "Практическая работа №5"
    with pytest.raises(MoodleError, match="Inventory changed"):
        service.list_work(23039, limit=1, cursor=first["next_cursor"], refresh=True)


def test_work_fetches_linked_page_shared_requirements_and_mismatch(system):
    _, cfg, auth, service, *_ = system
    work = service.get_work(23039, 701, related_scope="references_and_section")
    names = {m["name"] for m in work["materials"]}
    assert "Task details" in names
    assert "Требования к выполнению работ" in names
    assert any("attachment number differs" in w for w in work["warnings"])
    assert work["instance_id"] == 256129
    assert "leaky-secret" not in json.dumps(work)
    assert "leaky-secret" not in "".join(p.read_text(encoding="utf-8") for p in cfg.data_dir.glob("*.json"))
    material = next(m for m in work["materials"] if m["type"] == "text")
    assert service.read_material(material["material_id"], max_chars=5)["next_offset"] == 5


def test_prepare_reuses_folder_preserves_user_files_and_updates_source_revision(system):
    site, cfg, auth, service, ws, vault = system
    first = ws.prepare(23039, 701)
    path = Path(first["workspace_path"])
    (path / "solution.py").write_text("user implementation", encoding="utf-8")
    local = ws.update(
        first["workspace_id"],
        first["state_revision"],
        "completed",
        first["source_revision"],
        summary="fixture evidence",
        evidence_paths=["solution.py"],
    )
    second = ws.prepare(23039, 701)
    assert second["workspace_path"] == first["workspace_path"]
    assert second["source_revision"] == first["source_revision"]
    assert second["local"]["status"] == "completed"
    site.file_bytes = b"%PDF-1.7\nChanged task even without changed remote metadata\n"
    third = ws.prepare(23039, 701)
    assert third["source_revision"] != first["source_revision"]
    assert third["local"]["source_changed"] is True
    assert (path / "solution.py").read_text(encoding="utf-8") == "user implementation"
    assert (ws.private_path(path) / "source/revisions" / first["source_revision"] / "manifest.json").exists()
    with pytest.raises(MoodleError, match="Current state revision"):
        ws.update(first["workspace_id"], local["state_revision"], "completed", first["source_revision"])


def test_restart_material_handle_and_workspace_index_recovery(system):
    site, cfg, auth, service, ws, vault = system
    prepared = ws.prepare(23039, 701)
    mat = service.get_work(23039, 701)["instructions_material_id"]
    auth.store.path("workspace:" + prepared["workspace_id"]).unlink()
    peer = Auth(cfg, auth.store, auth.client, vault)
    new_service = Service(peer, auth.store)
    new_ws = Workspaces(new_service)
    assert new_service.read_material(mat)["text"]
    assert new_ws.lookup(23039, 701)["workspace_id"] == prepared["workspace_id"]


def test_optional_source_failure_is_partial(system):
    site, _, _, service, *_ = system
    site.functions.remove("mod_page_get_pages_by_courses")
    work = service.get_work(23039, 701, related_scope="references_only")
    assert work["source_readiness"] == "partial"
    assert work["unresolved_links"]


def test_download_budget_and_false_pdf(system):
    site, cfg, auth, service, ws, vault = system
    site.file_bytes = b"<html>login required</html>"
    result = ws.prepare(23039, 701)
    assert result["source_readiness"] == "partial"
    assert result["missing_materials"][0]["code"] == "UNEXPECTED_CONTENT"
    assert not list(Path(result["workspace_path"]).rglob(".pending-*"))


def test_download_does_not_forward_token_to_external_redirect(system, tmp_path):
    site, cfg, auth, *_ = system
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(
            302, headers={"location": "https://external.test/webservice/pluginfile.php/secret"}
        )

    auth.client.http = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(MoodleError, match="origin"):
        auth.client.download(
            site.url + "/webservice/pluginfile.php/7/file", "old-secret", tmp_path / "test", 100
        )
    assert len(seen) == 1


def test_streamed_download_enforces_actual_byte_limit(system, tmp_path):
    site, cfg, auth, *_ = system
    site.file_bytes = b"%PDF-1.7\n" + b"x" * 1024
    auth.client.http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"content-type": "application/pdf"}, stream=httpx.ByteStream(site.file_bytes)
            )
        )
    )
    target = tmp_path / "limited.pdf"
    with pytest.raises(MoodleError) as error:
        auth.client.download(
            site.url + "/webservice/pluginfile.php/7/file", "old-secret", target, 64, "application/pdf"
        )
    assert error.value.code == "DOWNLOAD_LIMIT"
    assert target.stat().st_size <= 64


@pytest.mark.parametrize("name", ["../escape", "nested/../../escape", "C:/outside"])
def test_path_traversal_rejected(tmp_path, name):
    with pytest.raises(MoodleError):
        confined(tmp_path, name)


def test_windows_names_and_html_sanitization():
    assert safe_name("CON.txt").startswith("_")
    assert safe_name("a:b?.pdf") == "a_b_.pdf"
    text, html = html_text(
        '<script>run()</script><ol><li onclick="bad()">Test</li></ol><a href="javascript:bad()">X</a>'
    )
    assert "1. Test" in text
    assert "script" not in html and "onclick" not in html and "javascript" not in html


def test_material_pagination_and_deferred_download(system):
    site, cfg, auth, service, ws, vault = system
    site.assignment["introattachments"].append(
        {
            "filename": "extra.pdf",
            "mimetype": "application/pdf",
            "fileurl": site.url + "/webservice/pluginfile.php/7/extra.pdf",
        }
    )
    page = service.get_work(23039, 701, material_limit=1)
    assert len(page["materials"]) == 1 and page["materials_next_cursor"]
    next_page = service.get_work(23039, 701, material_limit=1, material_cursor=page["materials_next_cursor"])
    assert next_page["materials"][0]["material_id"] != page["materials"][0]["material_id"]
    cfg.max_prepare_files = 1
    prepared = ws.prepare(23039, 701)
    assert len(prepared["files"]) == 1 and len(prepared["deferred_files"]) == 1
    material = prepared["deferred_files"][0]
    downloaded = ws.download(material, prepared["workspace_id"])
    assert Path(downloaded["path"]).exists()
    assert downloaded["source_revision"] != prepared["source_revision"]


def test_abandoned_staging_cleanup_preserves_user_files(system):
    site, cfg, auth, service, ws, vault = system
    first = ws.prepare(23039, 701)
    path = Path(first["workspace_path"])
    stage = ws.private_path(path) / "source/revisions/.pending-abandoned"
    stage.mkdir()
    (stage / "part").write_text("unfinished", encoding="utf-8")
    (path / "user-result.txt").write_text("keep", encoding="utf-8")
    ws.prepare(23039, 701)
    assert not stage.exists()
    assert (path / "user-result.txt").read_text(encoding="utf-8") == "keep"


def test_batch_can_continue_after_item_source_failure_and_renew_token(renewable):
    site, cfg, auth, service, ws, vault = renewable
    site.file_bytes = b"not a PDF"
    first = ws.prepare(23039, 701)
    assert first["source_readiness"] == "partial"
    site.valid.clear()
    second = ws.prepare(23039, 703)
    assert second["source_readiness"] == "ready"
    assert second["workspace_id"] != first["workspace_id"]
    assert site.login_count == 2


def test_cross_account_material_handle_is_rejected(system):
    site, cfg, auth, service, ws, vault = system
    material = service.get_work(23039, 701)["instructions_material_id"]
    site.userid = 999
    auth.store.path(cfg.profile_key).unlink()
    peer = Auth(cfg, auth.store, auth.client, vault)
    with pytest.raises(MoodleError, match="this account"):
        Service(peer, auth.store).read_material(material)
