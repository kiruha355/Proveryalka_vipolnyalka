"""Выгрузка TLA+ и запись в репозиторий: маршруты приложения и порядок запросов к API хостинга."""
import pytest
from fastapi.testclient import TestClient

from proveryalka.behavior import BehavioralModel
from proveryalka.checker.export import export_specification
from proveryalka.services import ServiceError
from proveryalka.sources.repositories import publish as publishing
from proveryalka.sources.repositories.publish import Publisher
from test_codegen_api import MODELS, add_version, build


TOKEN = "fixture-token-value"


class FakeAPI:
    """Ответы API по (метод, путь без префикса репозитория); всё остальное — 404."""

    def __init__(self, prefix, responses):
        self.prefix, self.responses, self.calls = prefix, responses, []

    def send(self, method, url, payload, deadline, authorization):
        assert authorization == f"Bearer {TOKEN}"
        assert url.startswith(self.prefix)
        path = url.removeprefix(self.prefix).split("?")[0]
        self.calls.append((method, path, payload))
        answer = self.responses.get((method, path), (404, None))
        return answer.pop(0) if isinstance(answer, list) else answer


GITHUB = "https://api.github.com/repos/team/shop"
GITLAB = "https://gitlab.com/api/v4/projects/team%2Fshop"


def github(**changes):
    return FakeAPI(GITHUB, {
        ("GET", ""): (200, {"default_branch": "main"}),
        ("GET", "/git/ref/heads/main"): (200, {"object": {"sha": "a" * 40}}),
        ("GET", f"/git/commits/{'a' * 40}"): (200, {"tree": {"sha": "b" * 40}}),
        ("POST", "/git/trees"): (201, {"sha": "c" * 40}),
        ("POST", "/git/commits"): (201, {"sha": "d" * 40}),
        ("POST", "/git/refs"): (201, {}),
        **changes.get("responses", {}),
    })


def publish(http, remote="https://github.com/team/shop", branch="proveryalka/v1"):
    return Publisher(remote, TOKEN, http).publish([("order/tla/Spec.tla", "text"), ("order/tla/README.md", "new")], branch, "message")


def test_github_branch_is_created_on_top_of_default_branch():
    http = github()
    result = publish(http)
    assert result == {"branch": "proveryalka/v1", "commit_sha": "d" * 40,
                      "branch_url": "https://github.com/team/shop/tree/proveryalka/v1",
                      "review_url": "https://github.com/team/shop/compare/main...proveryalka/v1?expand=1"}
    writes = [call for call in http.calls if call[0] == "POST"]
    assert writes[0][2]["base_tree"] == "b" * 40
    assert [item["path"] for item in writes[0][2]["tree"]] == ["order/tla/Spec.tla", "order/tla/README.md"]
    assert writes[1][2] == {"message": "message", "tree": "c" * 40, "parents": ["a" * 40]}
    assert writes[2][2] == {"ref": "refs/heads/proveryalka/v1", "sha": "d" * 40}


@pytest.mark.parametrize("responses,code", [
    ({("GET", ""): (401, None)}, "REPOSITORY_TOKEN_REJECTED"),
    ({("GET", ""): (404, None)}, "REPOSITORY_ACCESS_REQUIRED"),
    ({("GET", "/git/ref/heads/main"): (409, None)}, "REPOSITORY_EMPTY"),
    ({("GET", "/git/ref/heads/proveryalka/v1"): (200, {})}, "BRANCH_EXISTS"),
    ({("POST", "/git/trees"): (403, None)}, "REPOSITORY_WRITE_DENIED"),
    ({("POST", "/git/refs"): (422, None)}, "BRANCH_EXISTS"),
    ({("POST", "/git/commits"): (500, None)}, "REPOSITORY_WRITE_FAILED"),
])
def test_github_refusals_are_explained(responses, code):
    with pytest.raises(ServiceError) as error:
        publish(github(responses=responses))
    assert error.value.code == code
    assert TOKEN not in error.value.message


def test_gitlab_updates_files_that_already_exist():
    http = FakeAPI(GITLAB, {
        ("GET", ""): (200, {"default_branch": "main"}),
        ("GET", "/repository/tree"): [(200, [{"path": "order/tla/Spec.tla"}]), (200, [])],
        ("POST", "/repository/commits"): (201, {"id": "e" * 40}),
    })
    result = publish(http, "https://gitlab.com/team/shop")
    assert result["commit_sha"] == "e" * 40
    body = http.calls[-1][2]
    assert (body["branch"], body["start_branch"]) == ("proveryalka/v1", "main")
    assert [(item["action"], item["file_path"]) for item in body["actions"]] == [
        ("update", "order/tla/Spec.tla"), ("create", "order/tla/README.md")]


def test_unknown_host_is_refused_before_any_request():
    with pytest.raises(ServiceError) as error:
        Publisher("https://example.com/team/shop", TOKEN)
    assert error.value.code == "REPOSITORY_URL_DENIED"


@pytest.mark.parametrize("fixture", ["order_fixed", "tickets"])
def test_export_names_rules_and_requirements(fixture):
    model = BehavioralModel.model_validate_json((MODELS / f"{fixture}.json").read_text(encoding="utf-8"))
    # Клиент MCP может отсортировать ключи JSON в порядке R1, R10, …, R2.
    model.requirements.sort(key=lambda item: item.id)
    files = {item["path"]: item["content"] for item in export_specification(model, 2)}
    assert set(files) >= {"Spec.tla", "Spec.cfg", "README.md"}
    assert "TLCGet" not in files["Spec.tla"] and "LimitStates" not in files["Spec.cfg"]
    used = {i for item in (*model.transitions, *model.properties) for i in item.requirement_ids}
    for requirement in model.requirements:
        assert f"- {requirement.id}. {requirement.text}" in files["README.md"]
        assert (f"\\* {requirement.id}. {requirement.text}" in files["Spec.tla"]) == (requirement.id in used)
    for prop in model.properties:
        assert (f"INVARIANT p_{prop.id}\n" in files["Spec.cfg"]) == (prop.kind != "reachable")
        assert f"`p_{prop.id}`" in files["README.md"]


def test_specification_is_available_before_approval_and_publication_collects_both_parts(tmp_path, monkeypatch):
    app, codegen = build(tmp_path)
    sent = {}

    class Recorder:
        def __init__(self, remote, token):
            sent.update(remote=remote, token=token)

        def publish(self, files, branch, message):
            sent.update(files=dict(files), branch=branch, message=message)
            return {"branch": branch, "commit_sha": "f" * 40, "branch_url": "https://github.com/b", "review_url": "https://github.com/r"}

    monkeypatch.setattr("proveryalka.api.specification.Publisher", Recorder)
    with TestClient(app) as client:
        _, model, _ = add_version(codegen.repo.store, approve=False)
        base = f"/api/models/{model['id']}/versions/1"
        spec = client.get(f"{base}/specification")
        assert spec.status_code == 200
        assert [item["path"] for item in spec.json()["files"]][:2] == ["Spec.tla", "Spec.cfg"]
        assert client.get(f"/api/models/{model['id']}/versions/9/specification").status_code == 404

        body = {"remote_url": "https://github.com/team/shop", "token": TOKEN, "branch": "proveryalka/v1"}
        created = client.post(f"{base}/publications", json=body)
        assert created.status_code == 201, created.text
        directory = created.json()["directory"]
        assert all(path.startswith(f"{directory}/tla/") for path in sent["files"])
        assert sent["token"] == TOKEN and TOKEN not in created.text

        codegen.repo.store.approve_version(model["id"], 1)
        generation = client.post(f"{base}/generations", json={"allow_unverified": True}, headers={"Idempotency-Key": "g"}).json()
        assert client.post(f"{base}/publications", json={**body, "generation_id": generation["generation_id"]}).status_code == 201
        assert f"{directory}/python/app/rules.py" in sent["files"] and f"{directory}/tla/Spec.tla" in sent["files"]

        for wrong in ({"branch": "a..b"}, {"branch": "-x"}, {"branch": "x.lock"}, {"token": "with space token"}):
            refused = client.post(f"{base}/publications", json={**body, **wrong})
            assert refused.status_code == 422
            assert TOKEN not in refused.text and "with space" not in refused.text


def test_write_request_stays_on_api_host():
    http = publishing.SafeHTTPS(publishing.hosting_policy("https://github.com/team/shop"))
    with pytest.raises(ServiceError) as error:
        http.send("POST", "https://github.com/team/shop", {}, publishing.Deadline(1), "Bearer x")
    assert error.value.code == "REPOSITORY_URL_DENIED"


def test_model_text_stays_text_in_exported_files():
    from test_codegen import hostile_model

    files = {item["path"]: item["content"] for item in export_specification(hostile_model(), 1)}
    readme = files["README.md"]
    assert "<script" not in readme and "<b>" not in readme and "\u202e" not in readme
    assert "&lt;script&gt;" in readme
    for line in files["Spec.tla"].splitlines():
        assert not line.lstrip().startswith(("import os", "os.system"))
        assert "\u202e" not in line or not line.startswith("\\*")
