import json
from uuid import uuid4

from pydantic import ValidationError
from ..behavior import BehavioralModel
from ..contracts import SessionCreate
from ..verification import spec_hash
from ..services import ServiceError


class VersionStore:
    @staticmethod
    def _model(connection, model_id):
        row = connection.execute("SELECT * FROM models WHERE id=?", (model_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "NOT_FOUND", "Model not found")
        return dict(row)

    @staticmethod
    def _version(connection, model_id, number):
        row = connection.execute(
            "SELECT v.*,m.session_id FROM model_versions v JOIN models m ON m.id=v.model_id WHERE v.model_id=? AND v.number=?",
            (model_id, number),
        ).fetchone()
        if row is None:
            raise ServiceError(404, "NOT_FOUND", "Version not found in model")
        result = dict(row)
        result["spec"] = json.loads(result["spec"])
        result["approved"] = bool(result["approved"])
        return result

    def create_model(self, session_id, body, key):
        with self.transaction(write=True) as connection:
            self._session(connection, session_id)
            return self._create_model(connection, session_id, body, key)

    def _create_model(self, connection, session_id, body, key):
        def action():
            result = {"id": "m_" + uuid4().hex, "session_id": session_id, "name": body["name"]}
            connection.execute("INSERT INTO models VALUES (:id,:session_id,:name)", result)
            return result
        return self._idempotent(connection, f"model:create:{session_id}", key, body, action)

    def list_models(self, session_id):
        with self.transaction() as connection:
            self._session(connection, session_id)
            return [dict(r) for r in connection.execute("SELECT * FROM models WHERE session_id=? ORDER BY id", (session_id,))]

    def create_version(self, model_id, body, key):
        try:
            spec = BehavioralModel.model_validate(body["spec"])
        except (ValidationError, KeyError) as error:
            raise ServiceError(422, "MODEL_INVALID", "Invalid behavioral model") from error
        with self.transaction(write=True) as connection:
            return self._idempotent(connection, f"version:create:{model_id}", key, body,
                                    lambda: self._insert_version(connection, model_id, spec, body.get("parent_id")))

    def _save_analyst_version(self, connection, session_id, behavior, parent_id):
        if parent_id:
            previous = connection.execute(
                "SELECT v.* FROM model_versions v JOIN models m ON m.id=v.model_id WHERE m.session_id=? AND v.id=?",
                (session_id, parent_id),
            ).fetchone()
            if previous is None:
                raise ServiceError(404, "NOT_FOUND", "Version not found in session")
            model_id = previous["model_id"]
        else:
            model_id = self._create_model(connection, session_id, {"name": "Analyst model"}, "analyst-model")["id"]
            previous = connection.execute(
                "SELECT * FROM model_versions WHERE model_id=? ORDER BY number DESC LIMIT 1", (model_id,),
            ).fetchone()
        if previous is not None and previous["spec_hash"] == spec_hash(behavior):
            return previous, False
        return self._insert_version(connection, model_id, behavior, parent_id), True

    def _insert_version(self, connection, model_id, spec, parent):
        model = self._model(connection, model_id)
        # A valid model's embedded sources must also belong to the durable session.
        for source in spec.sources:
            row = connection.execute("SELECT text FROM sources WHERE id=? AND session_id=?", (source.id, model["session_id"])).fetchone()
            if source.session_id != model["session_id"] or row is None or row["text"] != source.text:
                raise ServiceError(404, "SOURCE_NOT_FOUND", "Model source does not match the session source")
        last = connection.execute("SELECT id,number FROM model_versions WHERE model_id=? ORDER BY number DESC LIMIT 1", (model_id,)).fetchone()
        number = last["number"] + 1 if last else 1
        if parent is not None:
            if connection.execute("SELECT 1 FROM model_versions WHERE id=? AND model_id=?", (parent, model_id)).fetchone() is None:
                raise ServiceError(404, "NOT_FOUND", "Parent version not found in model")
        elif last:
            parent = last["id"]
        connection.execute("INSERT INTO model_versions(id,model_id,number,parent_id,spec,spec_hash) VALUES (?,?,?,?,?,?)", (
            "v_" + uuid4().hex, model_id, number, parent, spec.model_dump_json(), spec_hash(spec),
        ))
        return self._version(connection, model_id, number)

    def save_model_draft(self, body, key, *, owner_id=None, session_id=None):
        """Create a draft and its quoted source atomically, including on retries."""
        parent = body.get("parent")
        scope = f"draft:{owner_id}:{session_id}:{parent['model_id'] if parent else 'new'}"
        with self.transaction(write=True) as conn:
            def save():
                sid = session_id
                if parent:
                    mid = parent["model_id"]
                    latest = conn.execute(
                        "SELECT id,number,spec_hash FROM model_versions WHERE model_id=? ORDER BY number DESC LIMIT 1",
                        (mid,),
                    ).fetchone()
                    if not latest or tuple(latest) != (parent["version_id"], parent["version_number"], parent["spec_hash"]):
                        raise ServiceError(409, "MODEL_REF_MISMATCH", "Fetch the latest version before revising")
                    sid = self._model(conn, mid)["session_id"]
                    if session_id and sid != session_id:
                        raise ServiceError(403, "ACCESS_DENIED", "Model outside session")
                if sid:
                    self._session(conn, sid)
                else:
                    session = SessionCreate(title=body["name"]).model_dump()
                    sid = self._insert_session(conn, session, owner_id)["id"]
                if not parent:
                    mid = "m_" + uuid4().hex
                    conn.execute("INSERT INTO models VALUES (?,?,?)", (mid, sid, body["name"]))
                quotes = body["requirements"]
                text = body["source_text"]
                if any(not quote.strip() or quote not in text for quote in quotes.values()):
                    raise ServiceError(422, "QUOTE_INVALID", "Each requirement must be an exact quote from source_text")
                source = self._insert_source(conn, sid, {"text": text, "requirements": list(quotes.values())})
                requirements = []
                for rid, quote in quotes.items():
                    start = text.index(quote)
                    ref = {"source_id": source["id"], "quote": quote, "start": start, "end": start + len(quote)}
                    requirements.append({"id": rid, "text": quote, "source_refs": [ref]})
                spec = BehavioralModel(
                    schema_version="1.0", name=body["name"], sources=[source], requirements=requirements,
                    variables=body["variables"], transitions=body["transitions"], properties=body["properties"],
                )
                version = self._insert_version(conn, mid, spec, parent["version_id"] if parent else None)
                return {"session_id": sid, "model_id": mid, "version_id": version["id"],
                        "version_number": version["number"], "spec_hash": version["spec_hash"]}

            return self._idempotent(conn, scope, key, body, save)

    def latest_version(self, model_id):
        with self.transaction() as connection:
            row = connection.execute("SELECT number FROM model_versions WHERE model_id=? ORDER BY number DESC LIMIT 1", (model_id,)).fetchone()
            return None if row is None else self._version(connection, model_id, row["number"])

    def get_version(self, model_id, number):
        with self.transaction() as connection:
            return self._version(connection, model_id, number)

    def session_version(self, session_id, version_id):
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT v.model_id,v.number FROM model_versions v JOIN models m ON m.id=v.model_id "
                "WHERE m.session_id=? AND v.id=?", (session_id, version_id),
            ).fetchone()
            if row is None:
                raise ServiceError(404, "NOT_FOUND", "Version not found in session")
            return self._version(connection, row["model_id"], row["number"])

    def list_versions(self, model_id):
        with self.transaction() as connection:
            self._model(connection, model_id)
            numbers = connection.execute("SELECT number FROM model_versions WHERE model_id=? ORDER BY number", (model_id,)).fetchall()
            return [self._version(connection, model_id, row[0]) for row in numbers]

    def approve_version(self, model_id, number):
        with self.transaction(write=True) as connection:
            self._version(connection, model_id, number)
            connection.execute("UPDATE model_versions SET approved=1 WHERE model_id=? AND number=?", (model_id, number))
            return self._version(connection, model_id, number)

    def resolve_version(self, model_id, version_number=None, resolve="latest_approved"):
        """Разрешает версию модели по номеру или по политике latest_approved / latest."""
        with self.transaction() as connection:
            self._model(connection, model_id)
            if version_number is not None:
                return self._version(connection, model_id, version_number)
            if resolve == "latest_approved":
                row = connection.execute(
                    "SELECT number FROM model_versions WHERE model_id=? AND approved=1 ORDER BY number DESC LIMIT 1",
                    (model_id,),
                ).fetchone()
                if row is None:
                    raise ServiceError(404, "APPROVED_VERSION_NOT_FOUND", "No approved version found for model")
                return self._version(connection, model_id, row["number"])
            row = connection.execute(
                "SELECT number FROM model_versions WHERE model_id=? ORDER BY number DESC LIMIT 1",
                (model_id,),
            ).fetchone()
            if row is None:
                raise ServiceError(404, "NOT_FOUND", "Model has no versions")
            return self._version(connection, model_id, row["number"])

    def list_accessible_models(self, *, session_id=None, owner_id=None, allowed_model_ids=None,
                               approved_only=False, limit=20, offset=0):
        """Список моделей с метаданными последней и последней согласованной версий."""
        clauses, params = [], []
        if session_id is not None:
            clauses.append("m.session_id=?")
            params.append(session_id)
        if owner_id is not None:
            clauses.append("s.owner_id=?")
            params.append(owner_id)
        if allowed_model_ids is not None:
            ids = sorted(allowed_model_ids)
            if not ids:
                return [], False
            placeholders = ",".join("?" for _ in ids)
            clauses.append(f"m.id IN ({placeholders})")
            params.extend(ids)
        if approved_only:
            clauses.append("EXISTS (SELECT 1 FROM model_versions mv WHERE mv.model_id=m.id AND mv.approved=1)")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.transaction() as connection:
            rows = connection.execute(
                f"SELECT m.id,m.session_id,m.name,s.title AS session_title FROM models m "
                f"JOIN sessions s ON s.id=m.session_id{where} ORDER BY s.created_at DESC, m.id ASC LIMIT ? OFFSET ?",
                (*params, limit + 1, offset),
            ).fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            from .codegen import verification_snapshot
            models = []
            for row in rows:
                latest_num = connection.execute(
                    "SELECT number FROM model_versions WHERE model_id=? ORDER BY number DESC LIMIT 1", (row["id"],),
                ).fetchone()
                approved_num = connection.execute(
                    "SELECT number FROM model_versions WHERE model_id=? AND approved=1 ORDER BY number DESC LIMIT 1", (row["id"],),
                ).fetchone()
                def summary(num_row):
                    if num_row is None:
                        return None
                    ver = self._version(connection, row["id"], num_row["number"])
                    snap = verification_snapshot(connection, ver)
                    return {
                        "number": ver["number"],
                        "version_id": ver["id"],
                        "spec_hash": ver["spec_hash"],
                        "approved": ver["approved"],
                        "tlc_state": snap["state"],
                    }
                models.append({
                    "model_id": row["id"],
                    "session_id": row["session_id"],
                    "session_title": row["session_title"],
                    "name": row["name"],
                    "latest_version": summary(latest_num),
                    "latest_approved_version": summary(approved_num),
                })
            return models, has_more
