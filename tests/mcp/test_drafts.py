import json

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from mcp_helpers import running
from test_codegen_api import MODELS


def order_draft():
    spec = json.loads((MODELS / "order_fixed.json").read_text(encoding="utf-8"))
    return {
        "request_id": "first", "source_text": spec["sources"][0]["text"],
        "requirements": {r["id"]: r["source_refs"][0]["quote"] for r in spec["requirements"]},
        **{k: spec[k] for k in ("name", "variables", "transitions", "properties")},
    }


@pytest.mark.anyio
async def test_mcp_draft_is_atomic_retryable_and_versioned(tmp_path):
    async with running(tmp_path, real_tlc=True, policy_changes={"model_scope": "all"}) as (url, _, backend, *_):
        async with streamable_http_client(url) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()

                async def create(**args):
                    return (await client.call_tool("create_model", args)).structured_content

                before = backend.store.list_sessions()
                body = order_draft()
                invalid = order_draft()
                invalid["variables"][0]["requirement_ids"] = ["missing"]
                assert (await create(**invalid))["error"]["code"] == "MODEL_INVALID"
                unquoted = dict(body, requirements={"R1": "Missing from the submitted text"})
                assert (await create(**unquoted))["error"]["code"] == "QUOTE_INVALID"
                assert backend.store.list_sessions() == before
                result = await create(**body)
                ref = result["model_ref"]
                assert ref and result["data"]["approved"] is False
                assert (await create(**body))["model_ref"] == ref
                changed = dict(body, parent=ref, request_id="revision")
                revision = (await create(**changed))["model_ref"]
                assert revision["version_number"] == 2 and revision["model_id"] == ref["model_id"]
                stale = await create(**{**changed, "request_id": "stale"})
                assert stale["error"]["code"] == "MODEL_REF_MISMATCH"
                assert len(backend.store.get_session(result["data"]["session_id"])["sources"]) == 2
                backend.store.delete_session(result["data"]["session_id"])
                assert (await create(**body))["model_ref"]["model_id"] != ref["model_id"]


@pytest.mark.anyio
async def test_mcp_warns_when_an_unchanging_flag_hides_a_forbidden_state(tmp_path):
    body = order_draft()
    for action in body["transitions"]:
        action["effects"] = [effect for effect in action["effects"] if effect["variable"] != "cancelled"]
    async with (
        running(tmp_path, real_tlc=True, policy_changes={"model_scope": "all"}) as (url, *_),
        streamable_http_client(url) as (read, write),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        draft = (await client.call_tool("create_model", body)).structured_content
        result = (await client.call_tool("check_behavior", {"model": draft["model_ref"]})).structured_content
        assert result["data"]["check"]["results"][0]["status"] == "PROPERTY_HOLDS"
        for response in (draft, result):
            assert any("cancelled" in warning and "NoCancelledExecution" in warning
                       for warning in response["data"]["model_warnings"])


@pytest.mark.anyio
async def test_allowlisted_reader_cannot_create_unscoped_model(tmp_path):
    async with running(tmp_path, real_tlc=True) as (url, *_):
        async with streamable_http_client(url) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                result = await client.call_tool("create_model", order_draft())
                assert result.structured_content["error"]["code"] == "ACCESS_DENIED"
