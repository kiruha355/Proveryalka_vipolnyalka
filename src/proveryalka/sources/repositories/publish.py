"""Запись файлов и PR/MR в GitHub или GitLab (v1 + PR Publisher v2). Токен живёт только в рамках одного запроса."""
from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote

from pydantic import Field, StrictBool, StrictStr, model_validator

from ...contracts import Contract
from ...services import ServiceError
from .policy import SECRET, hosting_policy, remote_parts, safe_path
from .transport import Deadline, SafeHTTPS


SECONDS = 60
TREE_PAGES = 20
INLINE_BLOB_LIMIT = 100 * 1024
FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore")


class FileChange(Contract):
    action: Literal["create", "update", "delete"]
    path: StrictStr = Field(min_length=1, max_length=1000)
    content: StrictStr | None = None
    encoding: Literal["utf-8", "base64"] = "utf-8"
    executable: StrictBool = False

    @model_validator(mode="after")
    def validate_action_content(self):
        if self.action == "delete" and self.content is not None:
            raise ValueError("Delete action must not include content")
        if self.action in ("create", "update") and self.content is None:
            raise ValueError("Create/update action requires content")
        return self


class PullRequestSpec(Contract):
    create_pr: StrictBool = True
    title: StrictStr = Field(min_length=1, max_length=256)
    body: StrictStr = Field(min_length=1, max_length=64_000)
    draft: StrictBool = False


def refuse(status, code, message):
    raise ServiceError(status, code, message)


def validate_changes_preflight(changes: list[FileChange]) -> list[FileChange]:
    """Предполётная проверка путей, дубликатов и утечек секретов до сетевых вызовов."""
    seen_casefold: set[str] = set()
    for change in changes:
        path = safe_path(change.path)
        parts = path.split("/")
        lower_parts = [p.lower() for p in parts]
        if ".git" in lower_parts:
            refuse(422, "UNSAFE_CHANGE_PATH", f"Нельзя изменять путь внутри .git: {path}")
        if any(p.startswith(".env") for p in lower_parts) or lower_parts[-1].endswith(FORBIDDEN_SUFFIXES):
            refuse(422, "SECRET_DETECTED_IN_CHANGES", f"Запрещена публикация потенциально секретного файла: {path}")
        key = path.casefold()
        if key in seen_casefold:
            refuse(422, "DUPLICATE_CHANGE_PATH", f"Повторяющийся или конфликтующий по регистру путь: {path}")
        seen_casefold.add(key)
        if change.action in ("create", "update") and change.encoding == "utf-8" and change.content:
            if SECRET.search(change.content):
                refuse(422, "SECRET_DETECTED_IN_CHANGES", f"В файле {path} обнаружен возможный секрет/токен; публикация заблокирована.")
    return changes


def render_verification_pr_body(
    *,
    model_name: str,
    model_ref: dict[str, Any],
    bundle_hash: str,
    base_commit: str | None,
    stack: str,
    tlc_summary: dict[str, Any],
    conformance_run: dict[str, Any] | None,
    receipts: list[dict[str, Any]],
    limitations: list[dict[str, Any]],
    judge_report: dict[str, Any] | None,
    requirements: list[dict[str, Any]] | None = None,
    changed_files: list[str] | None = None,
) -> str:
    """Формирует честное описание PR/MR из серверных артефактов верификации."""
    lines = [
        "## Summary & Provenance",
        f"- **Model:** {model_name} (`{model_ref['model_id']}`, v{model_ref['version_number']}, `version_id: {model_ref['version_id']}`)",
        f"- **Spec Hash:** `{model_ref['spec_hash']}` | **Bundle Hash:** `{bundle_hash}`",
        f"- **Base Commit:** `{base_commit or 'new-project'}` | **Stack:** `{stack}`",
        "",
        "## 1. Formal Verification (TLC)",
        f"- **Overall TLC State:** `{tlc_summary.get('state', 'not_checked')}`",
    ]
    props = tlc_summary.get("properties") or []
    if props:
        lines.extend(["", "| Property | Kind | Status | Check Run |", "|---|---|---|---|"])
        for p in props:
            lines.append(f"| `{p.get('property_id')}` | `{p.get('kind') or '-'}` | `{p.get('status') or 'not_checked'}` | `{p.get('check_run_id') or '-'}` |")

    lines.extend(["", "## 2. Conformance Oracle (`proveryalka-conformance/1.0`)"])
    if conformance_run:
        counts = conformance_run.get("counts") or {}
        lines.extend([
            f"- **Verdict:** `{conformance_run['verdict']}` | **Trust Level:** `{conformance_run['trust_level']}`",
            f"- **Transport:** `{conformance_run['transport']}` | **Driver:** `{conformance_run['driver_entry']}` (`{conformance_run['driver_language']}`)",
            f"- **Conformance SHA-256:** `{conformance_run['conformance_sha256']}`",
        ])
        if conformance_run["verdict"] in ("execution_error", "incompatible_driver"):
            lines.append("- **Coverage:** unavailable because the driver did not complete verification.")
        else:
            lines.append(
                f"- **Coverage:** {counts.get('passed_cases', 0)}/{counts.get('total_cases', 0)} cases passed "
                f"(static {counts.get('static_passed', 0)}/{counts.get('static_total', 0)}, "
                f"dynamic {counts.get('dynamic_passed', 0)}/{counts.get('dynamic_total', 0)}, "
                f"regressions {counts.get('regressions_passed', 0)}/{counts.get('regressions_total', 0)})"
            )
            if counts.get("tlc_traces_available"):
                lines.append(
                    f"- **TLC traces in the suite:** {counts.get('tlc_traces_total', 0)} of {counts['tlc_traces_available']}."
                )
            if conformance_run["verdict"] == "partial":
                exhaustive = counts.get("exploration_exhaustive")
                reason = ""
                if exhaustive == 0:
                    reason = "The state exploration limit was reached. "
                elif exhaustive is None:
                    reason = "State exploration completeness is unknown. "
                lines.append(
                    f"- **Partial coverage:** checked {counts.get('static_total', 0)} of {counts.get('static_available', '?')} "
                    f"static cases and {counts.get('regressions_total', 0)} of {counts.get('regressions_available', '?')} regressions. "
                    f"{reason}Full conformance has not been established."
                )
    else:
        lines.append("- **NOT EXECUTED** (`unverified_runtime`) — conformance oracle не запускался для текущего состояния.")

    lines.extend(["", "## 3. Empirical Checks (Sandbox Receipts)"])
    if receipts:
        lines.extend(["| Purpose | Command | Exit | Duration | Stale | Status |", "|---|---|---:|---:|---|---|"])
        for r in receipts:
            cmd = str(r.get("command", "")).replace("|", "\\|")[:120]
            stale = "yes" if r.get("stale") else "no"
            st = r.get("verification_status") or ("verified_empirically" if r.get("exit_code") == 0 and not r.get("stale") else "failed")
            lines.append(f"| `{r.get('purpose')}` | `{cmd}` | `{r.get('exit_code')}` | {r.get('duration_ms', 0)}ms | {stale} | `{st}` |")
    else:
        lines.append("- Эмпирические команды в песочнице не выполнялись.")

    if limitations:
        lines.extend(["", "### Environment Limitations (`unverified_due_to_env_limit`)", "| Category | Scope | Reason |", "|---|---|---|"])
        for lim in limitations:
            lines.append(f"| `{lim.get('category')}` | `{lim.get('scope')}` | {str(lim.get('reason', '')).replace('|', '/')} |")

    lines.extend(["", "## 4. Independent Judge Verdict"])
    if judge_report:
        lines.append(f"- **Verdict:** `{judge_report['verdict']}` | **Receipt Trust:** `{judge_report.get('receipt_trust', 'server_sandbox')}`")
        anti = judge_report.get("anti_cheat_checks") or {}
        if anti:
            summary_bits = [f"`{k}={v.get('status') if isinstance(v, dict) else v}`" for k, v in anti.items()]
            lines.append("- **Anti-Cheat Audit:** " + ", ".join(summary_bits))
        findings = judge_report.get("findings") or []
        lines.append(f"- **Findings:** {len(findings)} total")
        for f in findings[:15]:
            lines.append(f"  - [{f.get('severity')}] `{f.get('file')}:{f.get('start_line')}` ({f.get('category')}): {f.get('mechanism')}")
    else:
        lines.append("- Независимый `CodeJudge` ещё не запускался.")

    if requirements or changed_files:
        lines.extend(["", "## 5. Traceability & Changed Files"])
        if requirements:
            req_ids = ", ".join(f"`{r['id']}`" for r in requirements[:20])
            lines.append(f"- **Model Requirements:** {req_ids}")
        if changed_files:
            lines.append("- **Changed Files:** " + ", ".join(f"`{p}`" for p in changed_files[:30]))

    return "\n".join(lines) + "\n"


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
        """Обратная совместимость v1: записывает [(path, content)] в новую ветку."""
        return (self.gitlab if self.policy.provider == "gitlab" else self.github)(files, branch, message)

    def publish_changeset(
        self,
        changes: list[FileChange],
        branch: str,
        message: str,
        *,
        base_branch: str | None = None,
        expected_base_sha: str | None = None,
        update_existing_branch: bool = False,
        pull_request: PullRequestSpec | None = None,
    ) -> dict[str, Any]:
        """PR Publisher v2: create/update/delete, допуш в существующую ветку, создание/обновление PR/MR."""
        validated = validate_changes_preflight(changes)
        publish = self._gitlab_changeset if self.policy.provider == "gitlab" else self._github_changeset
        return publish(validated, branch, message, base_branch=base_branch, expected_base_sha=expected_base_sha,
                       update_existing_branch=update_existing_branch, pull_request=pull_request)

    @staticmethod
    def _check_head(branch, exists, head, update, expected, base_sha):
        if update:
            if not head or not expected or head != expected:
                refuse(409, "BRANCH_MOVED", f"Ветка {branch} изменилась после публикации. Проверьте изменения.")
        elif exists:
            Publisher.taken(branch)
        elif expected and expected != base_sha:
            refuse(409, "BASE_COMMIT_MOVED", "Базовая ветка уже сдвинулась. Обновите снимок.")

    def github(self, files, branch, message):
        result = self._github_changeset(
            [FileChange(action="create", path=path, content=content) for path, content in files],
            branch, message, base_branch=None, expected_base_sha=None,
            update_existing_branch=False, pull_request=None,
        )
        return {key: result[key] for key in ("branch", "commit_sha", "branch_url", "review_url")}

    def _github_changeset(
        self,
        changes: list[FileChange],
        branch: str,
        message: str,
        *,
        base_branch: str | None,
        expected_base_sha: str | None,
        update_existing_branch: bool,
        pull_request: PullRequestSpec | None,
    ) -> dict[str, Any]:
        api = f"/repos/{self.owner}/{self.name}"
        base = base_branch or self.call("GET", api)[1].get("default_branch")
        empty = "В репозитории нет ни одного коммита. Создайте в нём файл README и повторите."
        status, base_ref = self.call("GET", f"{api}/git/ref/heads/{quote(str(base), safe='/')}", expected=(404, 409))
        if status in (404, 409):
            refuse(422, "REPOSITORY_EMPTY", empty)
        base_sha = base_ref["object"]["sha"]

        branch_status, branch_ref = self.call("GET", f"{api}/git/ref/heads/{quote(branch, safe='/')}", expected=(404,))
        branch_exists = branch_status != 404
        head = branch_ref.get("object", {}).get("sha") if branch_exists else None
        self._check_head(branch, branch_exists, head, update_existing_branch, expected_base_sha, base_sha)
        parent = head or base_sha
        denied = "У токена нет права записи в этот репозиторий."
        root = self.call("GET", f"{api}/git/commits/{parent}")[1]["tree"]["sha"]

        tree_entries = []
        summary = {"created": 0, "updated": 0, "deleted": 0}
        for change in changes:
            mode = "100755" if change.executable else "100644"
            if change.action == "delete":
                summary["deleted"] += 1
                tree_entries.append({"path": change.path, "mode": "100644", "type": "blob", "sha": None})
            else:
                summary["created" if change.action == "create" else "updated"] += 1
                content = change.content or ""
                if change.encoding == "base64" or len(content.encode("utf-8")) > INLINE_BLOB_LIMIT:
                    blob = self.call(
                        "POST",
                        f"{api}/git/blobs",
                        {"content": content, "encoding": change.encoding},
                        missing=denied,
                    )[1]["sha"]
                    tree_entries.append({"path": change.path, "mode": mode, "type": "blob", "sha": blob})
                else:
                    tree_entries.append({"path": change.path, "mode": mode, "type": "blob", "content": content})

        tree = self.call("POST", f"{api}/git/trees", {"base_tree": root, "tree": tree_entries}, missing=denied)[1]["sha"]
        commit = self.call("POST", f"{api}/git/commits", {"message": message, "tree": tree, "parents": [parent]}, missing=denied)[1]["sha"]

        if branch_exists:
            patch_status, _ = self.call(
                "PATCH",
                f"{api}/git/refs/heads/{quote(branch, safe='/')}",
                {"sha": commit, "force": False},
                expected=(422,),
                missing=denied,
            )
            if patch_status == 422:
                refuse(409, "BRANCH_MOVED", f"Ветка {branch} изменилась во время публикации; повторите попытку.")
        else:
            if self.call("POST", f"{api}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit}, expected=(422,), missing=denied)[0] == 422:
                self.taken(branch)

        q_branch = quote(branch, safe="/")
        compare_url = f"{self.remote}/compare/{quote(str(base), safe='/')}...{q_branch}?expand=1"
        return self._result(api, base, base_sha, branch, commit, compare_url, summary, pull_request)

    def _gitlab_existing_paths(self, api: str, ref: str, paths: list[str]) -> set[str]:
        """Собирает существующие пути по всем затронутым верхнеуровневым директориям и корню (фикс бага одной директории)."""
        existing: set[str] = set()
        top_dirs: set[str] = set()
        needs_root = False
        for path in paths:
            if "/" in path:
                top_dirs.add(path.split("/", 1)[0])
            else:
                needs_root = True

        queries: list[tuple[str, bool]] = [(d, True) for d in sorted(top_dirs)]
        if needs_root:
            queries.append(("", False))

        for directory, recursive in queries:
            for page in range(1, TREE_PAGES + 1):
                path_param = f"&path={quote(directory, safe='')}" if directory else ""
                rec_param = "&recursive=true" if recursive else ""
                status, items = self.call(
                    "GET",
                    f"{api}/repository/tree?ref={quote(ref, safe='')}{path_param}{rec_param}&per_page=100&page={page}",
                    expected=(404,),
                )
                if status == 404 or not items:
                    break
                existing.update(item["path"] for item in items if isinstance(item, dict) and "path" in item)
                if len(items) < 100:
                    break
        return existing

    def gitlab(self, files, branch, message):
        api = f"/api/v4/projects/{quote(self.owner + '/' + self.name, safe='')}"
        base = self.call("GET", api)[1].get("default_branch")
        if not base:
            refuse(422, "REPOSITORY_EMPTY", "В репозитории нет ни одного коммита. Создайте в нём файл README и повторите.")
        target = f"{api}/repository/branches/{quote(branch, safe='')}"
        if self.call("GET", target, expected=(404,))[0] != 404:
            self.taken(branch)
        existing = self._gitlab_existing_paths(api, base, [path for path, _ in files])
        actions = [{"action": "update" if path in existing else "create", "file_path": path, "content": content} for path, content in files]
        status, commit = self.call("POST", f"{api}/repository/commits", {
            "branch": branch, "start_branch": base, "commit_message": message, "actions": actions}, expected=(400,))
        if status == 400:
            if self.call("GET", target, expected=(404,))[0] != 404:
                self.taken(branch)
            refuse(502, "REPOSITORY_WRITE_FAILED", "Сервис репозиториев отклонил запись (HTTP 400).")
        return {"branch": branch, "commit_sha": commit["id"], "branch_url": f"{self.remote}/-/tree/{quote(branch, safe='/')}",
                "review_url": f"{self.remote}/-/merge_requests/new?merge_request%5Bsource_branch%5D={quote(branch, safe='')}"}

    def _gitlab_changeset(
        self,
        changes: list[FileChange],
        branch: str,
        message: str,
        *,
        base_branch: str | None,
        expected_base_sha: str | None,
        update_existing_branch: bool,
        pull_request: PullRequestSpec | None,
    ) -> dict[str, Any]:
        api = f"/api/v4/projects/{quote(self.owner + '/' + self.name, safe='')}"
        base = base_branch or self.call("GET", api)[1].get("default_branch")
        if not base:
            refuse(422, "REPOSITORY_EMPTY", "В репозитории нет ни одного коммита. Создайте в нём файл README и повторите.")
        base_status, base_info = self.call("GET", f"{api}/repository/branches/{quote(base, safe='')}", expected=(404,))
        if base_status == 404:
            refuse(422, "REPOSITORY_EMPTY", f"Базовая ветка {base} не найдена.")
        base_sha = (base_info.get("commit") or {}).get("id", "")

        branch_status, branch_ref = self.call("GET", f"{api}/repository/branches/{quote(branch, safe='')}", expected=(404,))
        branch_exists = branch_status != 404
        head = branch_ref.get("commit", {}).get("id") if branch_exists else None
        self._check_head(branch, branch_exists, head, update_existing_branch, expected_base_sha, base_sha)

        target_ref = head or base_sha
        existing = self._gitlab_existing_paths(api, target_ref, [c.path for c in changes])

        actions = []
        summary = {"created": 0, "updated": 0, "deleted": 0}
        for change in changes:
            if change.action == "delete":
                if change.path in existing:
                    summary["deleted"] += 1
                    actions.append({"action": "delete", "file_path": change.path})
            else:
                gl_action = "update" if change.path in existing else "create"
                summary["updated" if gl_action == "update" else "created"] += 1
                entry: dict[str, Any] = {
                    "action": gl_action,
                    "file_path": change.path,
                    "content": change.content or "",
                    "encoding": "base64" if change.encoding == "base64" else "text",
                }
                if change.executable:
                    entry["execute_filemode"] = True
                actions.append(entry)

        if not actions:
            refuse(422, "EMPTY_CHANGESET", "Нет изменений для коммита в целевой ветке.")

        commit_payload: dict[str, Any] = {
            "branch": branch,
            "commit_message": message,
            "actions": actions,
        }
        if not branch_exists:
            commit_payload["start_sha"] = base_sha
        else:
            # Чтение дерева может занять несколько запросов. Перед записью сверяем HEAD снова.
            status, latest = self.call("GET", f"{api}/repository/branches/{quote(branch, safe='')}", expected=(404,))
            self._check_head(branch, status != 404, (latest or {}).get("commit", {}).get("id"), True, head, base_sha)
        commit = self.call("POST", f"{api}/repository/commits", commit_payload)[1]["id"]

        compare_url = f"{self.remote}/-/merge_requests/new?merge_request%5Bsource_branch%5D={quote(branch, safe='')}"
        return self._result(api, base, base_sha, branch, commit, compare_url, summary, pull_request)

    def _result(self, api, base, base_sha, branch, commit, compare_url, summary, spec):
        # Коммит уже записан. Даже при сбое создания PR клиенту нужен SHA для следующей публикации.
        gitlab = self.policy.provider == "gitlab"
        tree = "/-/tree/" if gitlab else "/tree/"
        result = {
            "provider": self.policy.provider, "base_branch": base, "base_sha": base_sha,
            "branch": branch, "commit_sha": commit, "summary": summary,
            "branch_url": self.remote + tree + quote(branch, safe="/"), "review_url": compare_url,
            "pr_created": False, "pr_number": None, "pr_url": None, "pr_error_code": None,
        }
        if not spec or not spec.create_pr:
            return result
        if gitlab:
            endpoint = f"{api}/merge_requests"
            query = f"source_branch={quote(branch, safe='')}&state=opened"
            title = f"Draft: {spec.title}" if spec.draft and not spec.title.startswith("Draft:") else spec.title
            fields = {"title": title, "description": spec.body}
            create = {"source_branch": branch, "target_branch": base}
            number, url, method = "iid", "web_url", "PUT"
        else:
            endpoint = f"{api}/pulls"
            query = f"head={quote(self.owner + ':' + branch, safe='')}&state=open"
            fields = {"title": spec.title, "body": spec.body}
            create = {"head": branch, "base": base, "draft": spec.draft}
            number, url, method = "number", "html_url", "PATCH"
        try:
            _, existing = self.call("GET", f"{endpoint}?{query}")
            if existing:
                current = existing[0]
                result.update(pr_number=current[number], pr_url=current.get(url), review_url=current.get(url) or compare_url)
                status, review = self.call(method, f"{endpoint}/{current[number]}", fields, expected=(409, 422))
            else:
                status, review = self.call("POST", endpoint, {**fields, **create}, expected=(409, 422))
            if status in (409, 422):
                result["pr_error_code"] = "PULL_REQUEST_REJECTED"
            else:
                result.update(pr_created=True, pr_number=review[number], pr_url=review[url],
                              review_url=review[url], draft=review.get("draft", spec.draft))
                if result["draft"] != spec.draft:
                    result["pr_error_code"] = "DRAFT_STATE_UNCHANGED"
        except ServiceError as err:
            result["pr_error_code"] = ("PULL_REQUEST_PERMISSION_DENIED" if err.status == 403 else err.code)
        return result

    @staticmethod
    def taken(branch):
        refuse(409, "BRANCH_EXISTS", f"Ветка {branch} уже есть в репозитории. Укажите другое имя.")
