"""Добавочное хранилище: не меняет SQLiteStore и его user_version до интеграции."""
import json
from pathlib import Path

from ..auth.access import principal
from ..contracts import SessionCreate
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
            if not any(row["name"] == "for_review" for row in connection.execute("PRAGMA table_info(repository_source_contexts)")):
                # Legacy previews and failed reviews had no purpose label. Prefer a
                # confirmed analysis, retaining unclassified contexts as a fallback.
                connection.execute("ALTER TABLE repository_source_contexts ADD COLUMN for_review INTEGER")
                connection.execute("""
                    UPDATE repository_source_contexts SET for_review=0
                    WHERE source_id IN (SELECT json_extract(request_json, '$.source_id') FROM runs WHERE kind='agent')
                """)
                connection.execute("""
                    UPDATE repository_source_contexts SET for_review=1
                    WHERE source_id IN (SELECT json_extract(record_json, '$.source_id') FROM version_reviews)
                """)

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

    @staticmethod
    def import_scope(session_id):
        if session_id is not None:
            return f"repository:import:{session_id}"
        user = principal.get()
        return f"session:repository:{user['id']}" if user else "session:repository"

    def save(self, session_id, request, key, snapshot, contents):
        with self.store.transaction(write=True) as connection:
            if session_id is not None:
                self.store._session(connection, session_id)

            def action():
                session = None
                if session_id is None:
                    user = principal.get()
                    title = snapshot["remote_url"].rsplit("/", 1)[-1][:200]
                    session = self.store._insert_session(connection, SessionCreate(title=title).model_dump(),
                                                         user["id"] if user else None)
                result = {"id": identifier("repo"), "session_id": session["id"] if session else session_id,
                          "created_at": now(), **snapshot}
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
                return {"session": session, "snapshot": result} if session else result

            return self.store._idempotent(connection, self.import_scope(session_id), key, request, action)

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
                WHERE c.session_id=? AND c.snapshot_id=? AND c.for_review IS NOT 1
                ORDER BY c.for_review IS NULL, c.rowid DESC LIMIT 1
            """, (session_id, snapshot_id)).fetchone()
            if row is None:
                return None
            selection = json.loads(row["selection_json"])
            return {"source_id": row["source_id"], "size_bytes": row["size_bytes"],
                    "ranges": selection["files"], "query": selection.get("query")}

    def read_contents(self, session_id, snapshot_id):
        with self.store.transaction() as connection:
            snapshot = self._get(connection, session_id, snapshot_id)
            contents = dict(connection.execute("SELECT path,content FROM repository_files WHERE snapshot_id=?", (snapshot_id,)))
            return snapshot, contents

    def save_context(self, session_id, snapshot_id, selection, key, source_text, excerpts, context_hash,
                     *, scope, request, for_review):
        with self.store.transaction(write=True) as connection:
            snapshot = self._get(connection, session_id, snapshot_id)

            def action():
                source = {"id": identifier("src"), "session_id": session_id, "kind": "text", "text": source_text}
                connection.execute("INSERT INTO sources VALUES (:id,:session_id,:kind,:text,:created_at)",
                                   {**source, "created_at": now()})
                connection.execute("""
                    INSERT INTO repository_source_contexts
                        (source_id,session_id,snapshot_id,selection_json,context_sha256,excerpts_json,for_review)
                    VALUES (?,?,?,?,?,?,?)
                """, (source["id"], session_id, snapshot_id, encode(selection), context_hash, encode(excerpts), for_review))
                return {"snapshot_id": snapshot_id, "commit_sha": snapshot["commit_sha"],
                        "manifest_sha256": snapshot["manifest_sha256"], "excerpts": excerpts, "source": source}

            return self.store._idempotent(connection, scope, key, request, action)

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

    def excerpt_ranges(self, session_id, source_ids):
        """Only file bodies are quotable. Ordinary text sources have no repository ranges."""
        with self.store.transaction() as connection:
            rows = connection.execute("""
                SELECT source_id, excerpts_json FROM repository_source_contexts
                WHERE session_id=? AND source_id IN (SELECT value FROM json_each(?))
            """, (session_id, encode(source_ids))).fetchall()
        return {key: [(item["source_start"], item["source_end"]) for item in json.loads(excerpts)]
                for key, excerpts in rows}

    def selected_paths(self, session_id, snapshot_id, source_ids):
        with self.store.transaction() as db:
            return {item[0] for item in db.execute("""
                SELECT json_extract(file.value, '$.path') FROM repository_source_contexts c,
                    json_each(c.selection_json, '$.files') file
                WHERE c.session_id=? AND c.snapshot_id=? AND c.source_id IN (SELECT value FROM json_each(?))
            """, (session_id, snapshot_id, encode(source_ids)))}
