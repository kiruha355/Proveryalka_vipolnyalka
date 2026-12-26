"""One connection per transaction; no SQLite handles shared across threads."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ..auth.access import principal
from ..contracts import SessionCreate, TextSourceCreate
from ..services import ServiceError, UnavailableBackend


MIGRATIONS = (
    "001_sessions.sql", "002_versions.sql", "003_runs.sql", "004_events.sql",
    "005_documents_explanations.sql", "006_codegen.sql", "007_images.sql",
    "008_repository_snapshots.sql", "009_auth.sql", "010_ownership.sql",
    "011_git_connections.sql", "012_candidate_comparisons.sql", "013_analysis_context.sql",
    "014_document_formats.sql", "015_spec_bundles_and_coding.sql",
    "016_conformance_observations.sql",
)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def now():
    return datetime.now(timezone.utc).isoformat()


def identifier(prefix):
    return f"{prefix}_{uuid4().hex}"


from .versions import VersionStore
from .runs import RunStore


class SQLiteStore(VersionStore, RunStore):
    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        try:
            connection = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        except sqlite3.OperationalError as error:
            raise ServiceError(503, "STORAGE_UNAVAILABLE", "Storage is temporarily unavailable") from error
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise RuntimeError("Database schema is newer than this application")
            if version == 9 and connection.execute("""
                SELECT COUNT(*) FROM sqlite_master WHERE type='table'
                    AND name IN ('users', 'codegen_candidate_comparisons', 'version_reviews')
                HAVING SUM(name='users')=0 AND COUNT(*)>0
            """).fetchone() is not None:
                version = 8
            for target, filename in enumerate(MIGRATIONS, 1):
                if version >= target:
                    continue
                migration = Path(__file__).with_name("migrations") / filename
                for statement in migration.read_text().split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute(f"PRAGMA user_version={target}")
            # Cover the ordered history lookups and keep the live queue independent of its history.
            connection.execute("CREATE INDEX IF NOT EXISTS runs_session_kind ON runs(session_id, kind)")
            connection.execute("CREATE INDEX IF NOT EXISTS runs_version_kind ON runs(version_id, kind)")
            connection.execute("CREATE INDEX IF NOT EXISTS runs_active ON runs(state) "
                               "WHERE state IN ('queued','running','cancelling')")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def transaction(self, write=False):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except sqlite3.OperationalError as error:
            connection.rollback()
            # Do not expose database paths or SQL to clients.
            raise ServiceError(503, "STORAGE_UNAVAILABLE", "Storage is temporarily unavailable") from error
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _session(connection, session_id):
        row = connection.execute("SELECT id,title,mode,created_at FROM sessions WHERE id=?", (session_id,)).fetchone()
        user = principal.get()
        if row is None or user is not None and connection.execute("SELECT owner_id FROM sessions WHERE id=?",(session_id,)).fetchone()[0] != user['id']:
            raise ServiceError(404, "NOT_FOUND", "Session not found")
        return dict(row)

    @staticmethod
    def _idempotent(connection, scope, key, body, action):
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise ServiceError(422, "INVALID_REQUEST", "Idempotency key must contain 1–128 characters")
        request = encode(body)
        previous = connection.execute(
            "SELECT request_json,response_json FROM idempotency WHERE scope=? AND key=?", (scope, key),
        ).fetchone()
        if previous is not None:
            if previous["request_json"] != request:
                raise ServiceError(409, "IDEMPOTENCY_CONFLICT", "Key already used with a different request")
            return json.loads(previous["response_json"])
        result = action()
        connection.execute("INSERT INTO idempotency VALUES (?,?,?,?)", (scope, key, request, encode(result)))
        return result

    @staticmethod
    def _insert_session(connection, body, owner):
        result = {"id": identifier("s"), **body, "created_at": now()}
        connection.execute(
            "INSERT INTO sessions(id,title,mode,created_at,owner_id) VALUES (:id,:title,:mode,:created_at,:owner)",
            {**result, "owner": owner},
        )
        return result

    def create_session(self, body, key):
        body = SessionCreate.model_validate(body).model_dump()
        user = principal.get()
        owner = user['id'] if user else None
        with self.transaction(write=True) as connection:
            return self._idempotent(connection, f"session:create:{owner}" if owner else "session:create", key, body,
                                    lambda: self._insert_session(connection, body, owner))

    @staticmethod
    def _document_request(document, charset):
        # Сохраняем вид запроса для повторов загрузок без объявленной кодировки.
        return {**document, "charset": charset} if charset else document

    def create_session_from_document(self, title, document, text, key, *, charset=None):
        body = SessionCreate(title=title).model_dump()
        user = principal.get()
        owner = user['id'] if user else None
        with self.transaction(write=True) as connection:
            def action():
                session = self._insert_session(connection, body, owner)
                return {"session": session, **self._insert_document(connection, session["id"], document, text)}

            scope = f"session:document:{owner}" if owner else "session:document"
            request = {"session": body, "document": self._document_request(document, charset)}
            return self._idempotent(connection, scope, key, request, action)

    def delete_session(self, session_id, finishing_runs=()):
        """Удаляет чат и возвращает ID проверок и рабочих каталогов для очистки после commit."""
        params = {"session_id": session_id, "finishing_runs": encode(finishing_runs)}
        with self.transaction(write=True) as connection:
            self._session(connection, session_id)
            if connection.execute("""
                SELECT 1 FROM runs WHERE session_id=:session_id
                    AND (state IN ('queued', 'running', 'cancelling')
                         OR run_id IN (SELECT value FROM json_each(:finishing_runs)))
                UNION ALL
                SELECT 1 FROM codegen_test_runs WHERE session_id=:session_id AND status IN ('queued', 'running')
                UNION ALL
                SELECT 1 FROM image_analyses JOIN image_sources ON image_sources.id=image_analyses.source_id
                    WHERE session_id=:session_id AND state='running'
                UNION ALL
                SELECT 1 FROM coding_sessions WHERE session_id=:session_id AND status!='ready'
                LIMIT 1
            """, params).fetchone():
                raise ServiceError(409, "SESSION_DELETE_BUSY", "Wait for work in the chat to finish before deleting it")

            workspaces = [r[0] for r in connection.execute(
                "SELECT coding_session_id FROM coding_sessions WHERE session_id=:session_id", params,
            )]
            checks = [row["run_id"] for row in connection.execute(
                "SELECT run_id FROM runs WHERE session_id=:session_id AND kind='check'", params,
            )]
            connection.execute("""
                DELETE FROM idempotency
                WHERE (scope GLOB 'session:create*' AND json_extract(response_json, '$.id')=:session_id)
                   OR (scope GLOB 'draft:*' AND json_extract(response_json, '$.session_id')=:session_id)
                   OR (scope GLOB 'session:document*' AND json_extract(response_json, '$.session.id')=:session_id)
                   OR (scope GLOB 'session:repository*' AND json_extract(response_json, '$.session.id')=:session_id)
                   OR instr(':' || scope || ':', ':' || :session_id || ':') > 0
                   OR EXISTS (SELECT 1 FROM models WHERE session_id=:session_id
                              AND instr(':' || scope || ':', ':' || models.id || ':') > 0)
                   OR EXISTS (SELECT 1 FROM runs WHERE session_id=:session_id AND scope='explain:' || run_id)
                   OR EXISTS (SELECT 1 FROM codegen_generations WHERE session_id=:session_id
                              AND instr(':' || scope || ':', ':' || generation_id || ':') > 0)
            """, params)
            connection.execute("DELETE FROM image_source_contexts WHERE session_id=:session_id", params)
            # Revoke chat tokens and model tokens losing their last grant. Other grants survive.
            connection.execute("""
                DELETE FROM user_sessions WHERE kind='mcp' AND token_hash IN (
                    SELECT token_hash FROM mcp_token_policies
                    WHERE scope_kind='session' AND session_id=:session_id
                    UNION ALL
                    SELECT g.token_hash FROM mcp_grants g JOIN models m ON m.id=g.model_id
                    GROUP BY g.token_hash HAVING count(*)=sum(m.session_id=:session_id)
                )
            """, params)
            for table, foreign_key, parent, parent_key in (
                ("run_events", "run_id", "runs", "run_id"),
                ("codegen_files", "generation_id", "codegen_generations", "generation_id"),
                ("codegen_candidate_comparisons", "test_run_id", "codegen_test_runs", "test_run_id"),
                ("image_analyses", "source_id", "image_sources", "id"),
                ("repository_files", "snapshot_id", "repository_snapshots", "id"),
                ("mcp_grants", "model_id", "models", "id"),
                ("coding_events", "turn_id", "coding_turns", "turn_id"),
            ):
                connection.execute(
                    f"DELETE FROM {table} WHERE {foreign_key} IN (SELECT {parent_key} FROM {parent} WHERE session_id=:session_id)", params,
                )
            # Ссылки внутри таблицы (родительский запуск, снимок, версия) проверяются в конце каждого DELETE.
            for table in (
                "coding_turns", "judge_runs", "coding_sessions", "conformance_runs", "conformance_challenges",
                "version_reviews", "runs", "codegen_test_runs", "codegen_generations", "image_sources",
                "repository_source_contexts", "repository_snapshots", "source_documents", "requirements", "sources", "agent_messages",
            ):
                connection.execute(f"DELETE FROM {table} WHERE session_id=:session_id", params)
            connection.execute("DELETE FROM model_versions WHERE model_id IN (SELECT id FROM models WHERE session_id=:session_id)", params)
            connection.execute("DELETE FROM models WHERE session_id=:session_id", params)
            connection.execute("DELETE FROM sessions WHERE id=:session_id", params)
            return checks, workspaces

    def list_sessions(self, limit=50, offset=0):
        if not 1 <= limit <= 200 or offset < 0:
            raise ServiceError(422, "INVALID_REQUEST", "Invalid pagination")
        user = principal.get()
        where, params = (" WHERE owner_id=?", (user['id'],limit,offset)) if user else ("",(limit,offset))
        with self.transaction() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT id,title,mode,created_at FROM sessions" + where + " ORDER BY created_at,id LIMIT ? OFFSET ?", params,
            )]

    @staticmethod
    def _messages(connection, session_id, limit=None):
        if limit is not None:
            if limit <= 0:
                return []
            rows = list(connection.execute(
                "SELECT * FROM agent_messages WHERE session_id=? ORDER BY sequence DESC LIMIT ?", (session_id, limit),
            ))[::-1]
        else:
            rows = connection.execute("SELECT * FROM agent_messages WHERE session_id=? ORDER BY sequence", (session_id,))
        return [{**dict(row), "message_data": json.loads(row["message_data"])} for row in rows]

    def get_session(self, session_id):
        with self.transaction() as connection:
            session = self._session(connection, session_id)
            session["messages"] = self._messages(connection, session_id)
            session["sources"] = [dict(row) for row in connection.execute(
                "SELECT id,session_id,kind,text FROM sources WHERE session_id=? ORDER BY created_at,id", (session_id,),
            )]
            session["requirements"] = [dict(row) for row in connection.execute(
                "SELECT id,session_id,source_id,'R'||number AS code,text FROM requirements WHERE session_id=? ORDER BY number", (session_id,),
            )]
            session["documents"] = [{**dict(row), "skipped": json.loads(row["skipped"])} for row in connection.execute(
                "SELECT source_id,filename,format,media_type,size_bytes,sha256,characters,skipped_json AS skipped FROM source_documents WHERE session_id=? ORDER BY created_at,source_id", (session_id,),
            )]
            session["linked_source_ids"] = [row[0] for row in connection.execute("""
                SELECT source_id FROM repository_source_contexts WHERE session_id=?
                UNION SELECT source_id FROM image_source_contexts WHERE session_id=?
            """, (session_id, session_id))]
            return session

    def create_source(self, session_id, body, key):
        body = TextSourceCreate.model_validate(body).model_dump()
        if any(not text.strip() for text in body["requirements"]):
            raise ServiceError(422, "INVALID_REQUEST", "Requirements must not be blank")
        with self.transaction(write=True) as connection:
            self._session(connection, session_id)

            return self._idempotent(connection, f"source:create:{session_id}", key, body,
                                    lambda: self._insert_source(connection, session_id, body))

    @staticmethod
    def _insert_source(connection, session_id, body):
        result = {"id": identifier("src"), "session_id": session_id, "kind": "text", "text": body["text"]}
        connection.execute(
            "INSERT INTO sources(id,session_id,kind,text,created_at) VALUES (:id,:session_id,:kind,:text,:created_at)",
            {**result, "created_at": now()},
        )
        number = connection.execute("SELECT next_requirement FROM sessions WHERE id=?", (session_id,)).fetchone()[0]
        for text in body["requirements"]:
            connection.execute("INSERT INTO requirements VALUES (?,?,?,?,?)", (
                identifier("req"), session_id, result["id"], number, text,
            ))
            number += 1
        connection.execute("UPDATE sessions SET next_requirement=? WHERE id=?", (number, session_id))
        return result

    @staticmethod
    def _insert_document(connection, session_id, document, text):
        result = {"id": identifier("src"), "session_id": session_id, "kind": "text", "text": text}
        created = now()
        connection.execute(
            "INSERT INTO sources(id,session_id,kind,text,created_at) VALUES (:id,:session_id,:kind,:text,:created_at)",
            {**result, "created_at": created},
        )
        info = {"source_id": result["id"], **document}
        connection.execute(
            "INSERT INTO source_documents VALUES (:source_id,:session_id,:filename,:format,:media_type,:size_bytes,:sha256,:characters,:created_at,:skipped_json)",
            {**info, "session_id": session_id, "created_at": created, "skipped_json": encode(document["skipped"])},
        )
        return {"source": result, "document": info}

    def create_document(self, session_id, document, text, key, *, charset=None):
        """Источник из загруженного документа: текст в sources, происхождение в source_documents."""
        with self.transaction(write=True) as connection:
            self._session(connection, session_id)
            return self._idempotent(connection, f"document:create:{session_id}", key, self._document_request(document, charset),
                                    lambda: self._insert_document(connection, session_id, document, text))

    def get_source(self, session_id, source_id):
        with self.transaction() as connection:
            self._session(connection, session_id)
            row = connection.execute(
                "SELECT id,session_id,kind,text FROM sources WHERE id=? AND session_id=?", (source_id, session_id),
            ).fetchone()
            if row is None:
                raise ServiceError(404, "NOT_FOUND", "Source not found in session")
            return dict(row)

    def append_messages(self, session_id, items):
        if any(not isinstance(item, dict) for item in items):
            raise ServiceError(422, "INVALID_REQUEST", "History items must be JSON objects")
        with self.transaction(write=True) as connection:
            self._session(connection, session_id)
            self._append_messages(connection, session_id, items)

    @staticmethod
    def _append_messages(connection, session_id, items):
        number = connection.execute("SELECT next_message FROM sessions WHERE id=?", (session_id,)).fetchone()[0]
        message_id = None
        for item in items:
            message_id = identifier("msg")
            connection.execute("INSERT INTO agent_messages VALUES (?,?,?,?,?)", (
                message_id, session_id, number, encode(item), now(),
            ))
            number += 1
        connection.execute("UPDATE sessions SET next_message=? WHERE id=?", (number, session_id))
        return message_id

    def history_rows(self, session_id):
        """Persisted identity/order for public history projections; no raw mutation."""
        with self.transaction() as connection:
            self._session(connection, session_id)
            return self._messages(connection, session_id)

    def history(self, session_id, limit=None):
        with self.transaction() as connection:
            self._session(connection, session_id)
            return [row["message_data"] for row in self._messages(connection, session_id, limit)]

    def pop_message(self, session_id):
        with self.transaction(write=True) as connection:
            self._session(connection, session_id)
            row = connection.execute(
                "SELECT id,message_data FROM agent_messages WHERE session_id=? ORDER BY sequence DESC LIMIT 1", (session_id,),
            ).fetchone()
            if row is None:
                return None
            connection.execute("DELETE FROM agent_messages WHERE id=? AND session_id=?", (row["id"], session_id))
            return json.loads(row["message_data"])

    def clear_history(self, session_id):
        with self.transaction(write=True) as connection:
            self._session(connection, session_id)
            connection.execute("DELETE FROM agent_messages WHERE session_id=?", (session_id,))


class SQLiteBackend(UnavailableBackend):
    def __init__(self, store):
        self.store = store

    def call(self, operation, **arguments):
        handlers = {
            "create_session": self.store.create_session,
            "list_sessions": self.store.list_sessions,
            "get_session": self.store.get_session,
            "create_source": self.store.create_source,
            **{name: getattr(self.store, name) for name in ("create_model", "list_models", "create_version", "list_versions", "get_version", "approve_version")},
        }
        if operation in handlers:
            return handlers[operation](**arguments)
        return super().call(operation, **arguments)
