from collections import Counter
from copy import deepcopy
from urllib.parse import parse_qs

import httpx
import pytest

from moodle_mcp.auth import Auth
from moodle_mcp.client import READ_FUNCTIONS, MoodleClient
from moodle_mcp.config import Config
from moodle_mcp.service import Service
from moodle_mcp.util import Store
from moodle_mcp.workspace import Workspaces


class FakeVault:
    def __init__(self):
        self.data = {}

    def get(self, name):
        return self.data.get(name)

    def set(self, name, value):
        self.data[name] = value

    def delete(self, name):
        self.data.pop(name, None)


class Site:
    url = "https://moodle.example.test"

    def __init__(self):
        self.calls = Counter()
        self.requests = []
        self.valid = {"old-secret"}
        self.login_count = 0
        self.password_valid = True
        self.file_bytes = b"%PDF-1.7\nSynthetic assignment\n"
        self.functions = set(READ_FUNCTIONS)
        self.userid = 42
        self.assignment = {
            "id": 256129,
            "name": "Практическая работа №3",
            "intro": '<p>Задание в файле Практическая работа 2</p><p><a href="/mod/page/view.php?id=702">Details</a></p>',
            "introattachments": [
                {
                    "filename": "Практическая работа 2.pdf",
                    "filesize": len(self.file_bytes),
                    "mimetype": "application/pdf",
                    "timemodified": 1,
                    "fileurl": self.url
                    + "/webservice/pluginfile.php/7/mod_assign/introattachment/0/task.pdf?token=leaky-secret",
                }
            ],
        }
        self.sections = [
            {
                "id": 1,
                "name": "Общее",
                "modules": [
                    {"id": 700, "instance": 80, "modname": "page", "name": "Требования к выполнению работ"}
                ],
            },
            {
                "id": 2,
                "name": "Module 3",
                "summary": "<p>Section context</p>",
                "modules": [
                    {"id": 701, "instance": 256129, "modname": "assign", "name": "Практическая работа №3"},
                    {"id": 702, "instance": 81, "modname": "page", "name": "Task details"},
                    {"id": 703, "instance": 256130, "modname": "assign", "name": "Практическая работа №4"},
                    {"id": 704, "instance": 1, "modname": "assign", "name": "Экзамен"},
                ],
            },
        ]

    def handle(self, request):
        self.requests.append(request)
        if request.url.path.endswith("/login/token.php"):
            self.login_count += 1
            data = parse_qs(request.content.decode())
            if not self.password_valid or data.get("password") != ["fake-password"]:
                return httpx.Response(
                    200,
                    json={
                        "exception": "moodle_exception",
                        "errorcode": "invalidlogin",
                        "message": "never expose fake-password",
                    },
                )
            token = f"new-secret-{self.login_count}"
            self.valid.add(token)
            return httpx.Response(200, json={"token": token, "privatetoken": "discard-this"})
        if "/pluginfile.php/" in request.url.path:
            if request.url.params.get("token") not in self.valid:
                return httpx.Response(403)
            return httpx.Response(200, content=self.file_bytes, headers={"content-type": "application/pdf"})
        params = parse_qs(request.content.decode())
        fn = params.get("wsfunction", [""])[0]
        self.calls[fn] += 1
        if params.get("wstoken", [""])[0] not in self.valid:
            return httpx.Response(
                200, json={"exception": "webservice_access_exception", "errorcode": "invalidtoken"}
            )
        if fn == "core_webservice_get_site_info":
            result = {
                "userid": self.userid,
                "siteurl": self.url,
                "fullname": "Fixture User",
                "downloadfiles": 1,
                "functions": [{"name": f} for f in self.functions],
                "release": "fixture",
            }
        elif fn == "core_enrol_get_users_courses":
            result = [
                {"id": 23039, "shortname": "ТАД", "fullname": "Технологии анализа данных"},
                {"id": 99, "shortname": "ТАД old", "fullname": "Технологии анализа данных 2025"},
            ]
        elif fn == "core_course_get_contents":
            result = self.sections
        elif fn == "mod_assign_get_assignments":
            assert params["courseids[0]"] == ["23039"]
            result = {
                "courses": [
                    {
                        "id": 23039,
                        "assignments": [
                            self.assignment,
                            {"id": 256130, "intro": "<p>Implement the next exercise.</p>"},
                        ],
                    }
                ],
                "warnings": [],
            }
        elif fn == "mod_page_get_pages_by_courses":
            result = {
                "pages": [
                    {"id": 80, "content": "<ol><li>Include tests and a report.</li></ol>"},
                    {"id": 81, "content": "<p>Actual linked task instructions.</p>"},
                ]
            }
        elif fn == "mod_assign_get_submission_status":
            assert int(params["assignid"][0]) in {256129, 256130, 1}
            result = {"lastattempt": {"submission": {"status": "draft"}}}
        else:
            return httpx.Response(
                200, json={"exception": "moodle_exception", "errorcode": "wsfunctionnotavailable"}
            )
        return httpx.Response(200, json=deepcopy(result))


@pytest.fixture
def system(tmp_path):
    site = Site()
    config = Config(
        url=site.url,
        workspace_root=tmp_path / "work",
        data_dir=tmp_path / "private",
        auth_mode="env_token",
        token="old-secret",
        explicit_fields={"auth_mode", "token"},
    )
    vault = FakeVault()
    store = Store(config.data_dir)
    client = MoodleClient(config, httpx.Client(transport=httpx.MockTransport(site.handle)))
    auth = Auth(config, store, client, vault)
    service = Service(auth, store)
    workspaces = Workspaces(service)
    yield site, config, auth, service, workspaces, vault
    client.close()


@pytest.fixture
def renewable(system):
    site, cfg, auth, service, workspaces, vault = system
    cfg.auth_mode = "env_credentials"
    cfg.auto_reauth = True
    cfg.explicit_fields = {"auth_mode", "auto_reauth"}
    from pydantic import SecretStr

    cfg.username, cfg.password = SecretStr("fixture"), SecretStr("fake-password")
    auth.ensure()
    return system
