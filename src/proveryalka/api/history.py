"""Read-only public projection of persisted analyst turns, not SDK tool traffic."""
import json

from ..agent.clarification import DialogueState
from ..services import ServiceError


def dialogue_entries(rows, render_turn):
    entries = []
    pending = None
    last_user = None
    for row in rows:
        data = row["message_data"]
        role, content = data.get("role"), data.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        payload = None
        if content.startswith('{"'):
            try:
                candidate = json.loads(content)
                if isinstance(candidate, dict):
                    payload = candidate
            except ValueError:
                pass
        base = {"id": row["id"], "sequence": row["sequence"], "created_at": row["created_at"]}
        if role == "assistant" and payload and "file_discussion" in payload:
            item = payload["file_discussion"]
            if item["kind"] == "user":
                entries.append({**base, "id": item["turn_id"], "kind": "user", "text": item["text"], "file_context": item["file_context"], "status": "pending"})
            else:
                original = next((e for e in entries if e["id"] == item["turn_id"]), None)
                if item["kind"] == "assistant":
                    if original: original["status"] = "processed"
                    entries.append({**base, "kind": "assistant", "text": item["text"], "file_context": item["file_context"]})
                elif item["kind"] == "discarded" and original: original["status"] = "discarded"
            continue
        if role == "user":
            # Legacy verify_and_explain records an internal request as a user item.
            last_user = {**base, "kind": "user", "text": content, "status": "processed"}
            if payload is not None and set(payload) == {"verification_request"}:
                continue
            entries.append(last_user)
            continue
        if payload is None:
            entries.append({**base, "kind": "assistant", "text": content})
        elif "analyst_pending" in payload:
            turn = payload["analyst_pending"]
            source = turn.get("source", {})
            # A retry resumes the same pending turn and writes no second user item.
            if last_user is not None and last_user["text"] == source.get("text"):
                if last_user not in entries:
                    # Actual user text can itself look like the legacy wrapper;
                    # its persisted pending marker proves this was a real input.
                    entries.append(last_user)
                pending = last_user
                pending.update(source_id=source.get("id"), question_id=turn.get("question_id"), status="pending")
                attachment = turn.get("attachment")
                if isinstance(attachment, dict) and isinstance(attachment.get("id"), str):
                    pending["attachment_source_id"] = attachment["id"]
        elif "analyst_pending_cancelled" in payload:
            if pending is not None:
                pending["status"] = "discarded"
            pending = None
        elif "analyst_dialogue" in payload:
            try:
                state = DialogueState.model_validate(payload["analyst_dialogue"])
            except ValueError as error:
                raise ServiceError(409, "DIALOGUE_FORMAT", "Saved dialogue cannot be projected") from error
            if pending is not None:
                pending["status"] = "processed"
                pending = None
            entries.append({**base, "kind": "assistant", "text": state.reply or render_turn(state),
                            "questions": [q.model_dump(mode="json") for q in state.pending_questions]})
        # Other wrappers (verification, provider/tool data) have no chat entry.
    return entries
