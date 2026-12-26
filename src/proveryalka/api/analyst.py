import json

from ..behavior import BehavioralModel
from ..contracts import Source
from ..services import ServiceError
from ..storage.session import StoredSession
from ..storage.sqlite import identifier


def last_impact_attempt(items, review_id):
    """Find the most recent application of this proposal, including retries of its turn."""
    retry_id, discarded = None, False
    for item in reversed(items):
        content = item.get("content")
        if item.get("role") != "assistant" or not isinstance(content, str):
            continue
        if content.startswith('{"analyst_pending_cancelled":'):
            discarded = True
        elif content.startswith('{"analyst_retry":') and not retry_id:
            retry_id = json.loads(content)["analyst_retry"]["run_id"]
        elif content.startswith('{"analyst_pending":'):
            turn = json.loads(content)["analyst_pending"]
            if (turn.get("impact") or {}).get("id") == review_id:
                return retry_id or turn.get("run_id"), discarded
            retry_id, discarded = None, False
    return None, False


def prepare_turn(store, session_id, body, state, base_version, source):
    """Build the same pending turn for queued and immediately running requests."""
    from ..agent.dialogue import PendingTurn

    impact = None
    if body.get("impact_review_id"):
        with store.transaction() as db:
            row = db.execute("SELECT record_json FROM version_reviews WHERE id=? AND session_id=?",
                             (body["impact_review_id"], session_id)).fetchone()
        if row is None:
            raise ServiceError(404, "NOT_FOUND", "Предложение не найдено")
        impact = json.loads(row[0])
    attachment = Source.model_validate(source) if source else None
    text = body.get("text")
    if text is not None:
        prefix = "answer" if state or base_version or attachment else "src"
        source = Source(id=identifier(prefix), session_id=session_id, text=text)
    return PendingTurn(
        source=source, attached=text is None, attachment=attachment if text is not None else None,
        question_id=body.get("question_id"), max_rounds=state.max_rounds if state else 5,
        base_version_id=body.get("base_version_id"),
        base_model=BehavioralModel.model_validate(base_version["spec"]) if base_version else None,
        impact=impact,
    )


async def run_analyst(store, session_id, body):
    from ..agent.dialogue import analyze_pending
    return await analyze_pending(StoredSession(store, session_id))
