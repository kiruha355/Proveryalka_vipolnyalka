import pytest
from mcp import Client
from mcp_helpers import running
from test_codegen_api import add_version


@pytest.mark.anyio
async def test_default_challenge_includes_every_prepared_row_and_marks_limited_exploration(tmp_path):
    async with running(tmp_path, real_tlc=True, policy_changes={"model_scope": "all"}) as (url, _, backend, *_):
        _, model, _ = add_version(backend.store, fixture="grid")
        async with Client(url) as client:
            response = await client.call_tool("get_spec_bundle", {
                "model": {"model_id": model["id"], "version_number": 1}, "sections": ["manifest"],
            })
            bundle = response.structured_content["data"]
            coverage = bundle["sections"]["manifest"]["coverage"]
            assert coverage["conformance_cases"] > 500 and not coverage["exhaustive"]
            ref = {"model": bundle["model_ref"], "conformance_sha256": bundle["conformance_sha256"]}
            result = await client.call_tool("verify_conformance", {
                **ref, "request": {"action": "challenge_create", "include_dynamic_cases": 0},
            })
            challenge = result.structured_content["data"]
            assert len(challenge["cases"]) == coverage["conformance_cases"] + coverage["invalid_state_cases"]
            assert challenge["coverage"]["static_total"] == coverage["conformance_cases"]
            assert not challenge["coverage"]["exploration_exhaustive"]
