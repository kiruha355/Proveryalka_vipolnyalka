"""Запись файлов в новую ветку GitHub или GitLab. Токен живёт только в рамках одного запроса."""
from urllib.parse import quote

from ...services import ServiceError
from .policy import hosting_policy, remote_parts
from .transport import Deadline, SafeHTTPS


SECONDS = 60
TREE_PAGES = 20


def refuse(status, code, message):
    raise ServiceError(status, code, message)


class Publisher:
    def __init__(self, remote_url, token, http=None):
        self.policy = hosting_policy(remote_url)
        self.remote, self.owner, self.name = remote_parts(remote_url, self.policy)
        self.http = http or SafeHTTPS(self.policy)
        self.authorization = f"Bearer {token}"
        self.deadline = Deadline(SECONDS)

    def call(self, method, path, payload=None, expected=(), missing="Репозиторий не найден, или у токена нет к нему доступа."):
        status, data = self.http.send(method, f"https://{self.policy.api_host}{path}", payload, self.deadline, self.authorization)
        if status in expected or 200 <= status < 300:
            return status, data
        if status == 401:
            refuse(403, "REPOSITORY_TOKEN_REJECTED", "Токен не принят: проверьте, что он скопирован полностью и не истёк.")
        if status == 403:
            refuse(403, "REPOSITORY_WRITE_DENIED", "У токена нет права записи в этот репозиторий.")
        if status == 404:
            refuse(403, "REPOSITORY_ACCESS_REQUIRED", missing)
        if status == 429:
            refuse(429, "REPOSITORY_RATE_LIMIT", "Сервис репозиториев ограничил частоту запросов. Повторите позже.")
        refuse(502, "REPOSITORY_WRITE_FAILED", f"Сервис репозиториев отклонил запись (HTTP {status}).")

    def publish(self, files, branch, message):
        return (self.gitlab if self.policy.provider == "gitlab" else self.github)(files, branch, message)

    def github(self, files, branch, message):
        api = f"/repos/{self.owner}/{self.name}"
        base = self.call("GET", api)[1].get("default_branch")
        empty = "В репозитории нет ни одного коммита. Создайте в нём файл README и повторите."
        status, ref = self.call("GET", f"{api}/git/ref/heads/{quote(str(base), safe='/')}", expected=(404, 409))
        if status in (404, 409):
            refuse(422, "REPOSITORY_EMPTY", empty)
        parent = ref["object"]["sha"]
        # Занятое имя проверяется до создания объектов, чтобы не оставлять в репозитории лишний коммит.
        if self.call("GET", f"{api}/git/ref/heads/{quote(branch, safe='/')}", expected=(404,))[0] != 404:
            self.taken(branch)
        denied = "У токена нет права записи в этот репозиторий."
        root = self.call("GET", f"{api}/git/commits/{parent}")[1]["tree"]["sha"]
        tree = self.call("POST", f"{api}/git/trees", {"base_tree": root, "tree": [
            {"path": path, "mode": "100644", "type": "blob", "content": content} for path, content in files]}, missing=denied)[1]["sha"]
        commit = self.call("POST", f"{api}/git/commits", {"message": message, "tree": tree, "parents": [parent]}, missing=denied)[1]["sha"]
        if self.call("POST", f"{api}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit}, expected=(422,), missing=denied)[0] == 422:
            self.taken(branch)
        path = quote(branch, safe="/")
        return {"branch": branch, "commit_sha": commit, "branch_url": f"{self.remote}/tree/{path}",
                "review_url": f"{self.remote}/compare/{quote(str(base), safe='/')}...{path}?expand=1"}

    def gitlab(self, files, branch, message):
        api = f"/api/v4/projects/{quote(self.owner + '/' + self.name, safe='')}"
        base = self.call("GET", api)[1].get("default_branch")
        if not base:
            refuse(422, "REPOSITORY_EMPTY", "В репозитории нет ни одного коммита. Создайте в нём файл README и повторите.")
        if self.call("GET", f"{api}/repository/branches/{quote(branch, safe='')}", expected=(404,))[0] != 404:
            self.taken(branch)
        directory = files[0][0].split("/")[0]
        existing = set()
        for page in range(1, TREE_PAGES + 1):
            status, items = self.call("GET", f"{api}/repository/tree?ref={quote(base, safe='')}&path={quote(directory, safe='')}"
                                             f"&recursive=true&per_page=100&page={page}", expected=(404,))
            if status == 404 or not items:
                break
            existing.update(item["path"] for item in items)
        actions = [{"action": "update" if path in existing else "create", "file_path": path, "content": content} for path, content in files]
        commit = self.call("POST", f"{api}/repository/commits", {
            "branch": branch, "start_branch": base, "commit_message": message, "actions": actions})[1]["id"]
        return {"branch": branch, "commit_sha": commit, "branch_url": f"{self.remote}/-/tree/{quote(branch, safe='/')}",
                "review_url": f"{self.remote}/-/merge_requests/new?merge_request%5Bsource_branch%5D={quote(branch, safe='')}"}

    @staticmethod
    def taken(branch):
        refuse(409, "BRANCH_EXISTS", f"Ветка {branch} уже есть в репозитории. Укажите другое имя.")
