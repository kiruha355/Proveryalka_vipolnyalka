"""Добавочное хранилище: не меняет SQLiteStore и его user_version до интеграции."""
import json
from pathlib import Path

from ..services import ServiceError
from .sqlite import encode, identifier, now


class RepositoryStore:
    def __init__(self, store):
        self.store = store

    def initialize(self):
        migration = Path(__file__).with_name("migrations") / "008_repository_snapshots.sql"
        with self.store.transaction(write=True) as connection:
            for statement in migration.read_text().split(";"):
                if statement.strip():
                    connection.execute(statement)
            if not any(row["name"] == "branch" for row in connection.execute("PRAGMA table_info(repository_snapshots)")):
                connection.execute("ALTER TABLE repository_snapshots ADD COLUMN branch TEXT")

    def get(self, session_id, snapshot_id):
        with self.store.transaction() as connection:
            self.store._session(connection, session_id)
            return self._get(connection, session_id, snapshot_id)

    def code_findings(self, session_id, version_id, snapshot_id):
        """Only cited code issues from the latest review of this exact model and snapshot."""
        if not snapshot_id:
            return []
        with self.store.transaction() as db:
            row = db.execute("""
                SELECT r.record_json FROM version_reviews r
                JOIN repository_source_contexts c
                    ON c.session_id=r.session_id AND c.source_id=json_extract(r.record_json, '$.source_id')
                WHERE r.session_id=? AND r.version_id=? AND c.snapshot_id=?
                    AND json_extract(r.record_json, '$.mode')='review'
                ORDER BY r.created_at DESC, r.id DESC LIMIT 1
            """, (session_id, version_id, snapshot_id)).fetchone()
        if not row:
            return []
        issues = []
        for item in json.loads(row[0])["findings"]:
            loc = item.get("location")
            if loc and loc["snapshot_id"] == snapshot_id and item["kind"] not in ("preserved", "impact"):
                issues.append({"file": loc["path"], "line": loc["start_line"], "element": item.get("element_id"),
                               "finding": item["text"][:800]})
        return issues

    @staticmethod
    def _get(connection, session_id, snapshot_id):
        row = connection.execute("SELECT * FROM repository_snapshots WHERE id=? AND session_id=?",
                                 (snapshot_id, session_id)).fetchone()
        if row is None:
            raise ServiceError(404, "NOT_FOUND", "Repository snapshot not found")
        result = dict(row)
        result["files"] = json.loads(result.pop("files_json"))
        result["excluded"] = json.loads(result.pop("excluded_json"))
        return result

    def list(self, session_id, limit=50, offset=0):
        with self.store.transaction() as connection:
            self.store._session(connection, session_id)
            ids = connection.execute("SELECT id FROM repository_snapshots WHERE session_id=? ORDER BY created_at,id LIMIT ? OFFSET ?",
                                     (session_id, limit, offset))
            return [self._get(connection, session_id, row[0]) for row in ids]

    def save(self, session_id, request, key, snapshot, contents):
        with self.store.transaction(write=True) as connection:
            self.store._session(connection, session_id)

            def action():
                result = {"id": identifier("repo"), "session_id": session_id, "created_at": now(), **snapshot}
                if result["parent_snapshot_id"]:
                    self._get(connection, session_id, result["parent_snapshot_id"])
                connection.execute(
                    "INSERT INTO repository_snapshots (id,session_id,remote_url,commit_sha,manifest_sha256,"
                    "parent_snapshot_id,created_at,files_json,excluded_json,policy_version) "
                    "VALUES (:id,:session_id,:remote_url,:commit_sha,:manifest_sha256,"
                    ":parent_snapshot_id,:created_at,:files_json,:excluded_json,:policy_version)",
                    {**result, "files_json": encode(result["files"]), "excluded_json": encode(result["excluded"])})
                if result.get("branch"):
                    connection.execute("UPDATE repository_snapshots SET branch=:branch WHERE id=:id", result)
                connection.executemany("INSERT INTO repository_files VALUES (?,?,?)",
                                       [(result["id"], path, text) for path, text in contents.items()])
                return result

            return self.store._idempotent(connection, f"repository:import:{session_id}", key, request, action)

    def read_file(self, session_id, snapshot_id, path):
        with self.store.transaction() as connection:
            self.store._session(connection, session_id)
            snapshot = self._get(connection, session_id, snapshot_id)
            item = next((file for file in snapshot["files"] if file["path"] == path), None)
            row = connection.execute(
                "SELECT content FROM repository_files WHERE snapshot_id=? AND path=?", (snapshot_id, path),
            ).fetchone()
            if item is None or row is None:
                raise ServiceError(404, "NOT_FOUND", "Repository file not found in snapshot")
            return snapshot, item, row["content"]

    def latest_context(self, session_id, snapshot_id):
        with self.store.transaction() as connection:
            self.store._session(connection, session_id)
            self._get(connection, session_id, snapshot_id)
            row = connection.execute("""
                SELECT c.source_id, c.selection_json, length(CAST(s.text AS BLOB)) AS size_bytes
                FROM repository_source_contexts c JOIN sources s ON s.id=c.source_id AND s.session_id=c.session_id
                WHERE c.session_id=? AND c.snapshot_id=? ORDER BY c.rowid DESC LIMIT 1
            """, (session_id, snapshot_id)).fetchone()
            if row is None:
                return None
            return {"source_id": row["source_id"], "size_bytes": row["size_bytes"],
                    "ranges": json.loads(row["selection_json"])["files"]}

    def read_contents(self, session_id, snapshot_id):
        with self.store.transaction() as connection:
            snapshot = self._get(connection, session_id, snapshot_id)
            contents = dict(connection.execute("SELECT path,content FROM repository_files WHERE snapshot_id=?", (snapshot_id,)))
            return snapshot, contents

    def save_context(self, session_id, snapshot_id, selection, key, source_text, excerpts, context_hash):
        with self.store.transaction(write=True) as connection:
            self._get(connection, session_id, snapshot_id)

            def action():
                source = {"id": identifier("src"), "session_id": session_id, "kind": "text", "text": source_text}
                connection.execute("INSERT INTO sources VALUES (:id,:session_id,:kind,:text,:created_at)",
                                   {**source, "created_at": now()})
                connection.execute("INSERT INTO repository_source_contexts VALUES (?,?,?,?,?,?)",
                                   (source["id"], session_id, snapshot_id, encode(selection), context_hash, encode(excerpts)))
                snapshot = self._get(connection, session_id, snapshot_id)
                return {"snapshot_id": snapshot_id, "commit_sha": snapshot["commit_sha"],
                        "manifest_sha256": snapshot["manifest_sha256"], "excerpts": excerpts, "source": source}

            return self.store._idempotent(connection, f"repository:context:{session_id}:{snapshot_id}", key, selection, action)

    def context(self, session_id, source_id):
        with self.store.transaction() as connection:
            row = connection.execute("SELECT * FROM repository_source_contexts WHERE source_id=? AND session_id=?",
                                     (source_id, session_id)).fetchone()
            if row is None:
                raise ServiceError(404, "NOT_FOUND", "Repository source context not found")
            return dict(row)

    def has_context(self, session_id, source_id):
        with self.store.transaction() as connection:
            return connection.execute("SELECT 1 FROM repository_source_contexts WHERE source_id=? AND session_id=?",
                                      (source_id, session_id)).fetchone() is not None

    def selected_paths(self, session_id, snapshot_id, source_ids):
        with self.store.transaction() as db:
            return {item[0] for item in db.execute("""
                SELECT json_extract(file.value, '$.path') FROM repository_source_contexts c,
                    json_each(c.selection_json, '$.files') file
                WHERE c.session_id=? AND c.snapshot_id=? AND c.source_id IN (SELECT value FROM json_each(?))
            """, (session_id, snapshot_id, encode(source_ids)))}
