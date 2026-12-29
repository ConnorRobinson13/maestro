"""Tests for orchestrator/host/intake.py.

Covers: from_webhook() field aliases, error extraction, module_id passthrough,
MalformedFailure on bad input.  No I/O — pure unit tests.
"""

from __future__ import annotations

import json

import pytest

from adapters.base import FailureEvent
from orchestrator.host.intake import (
    FailureIntake,
    MalformedFailure,
    NormalizedFailure,
    _extract_error,
    from_webhook,
)

# ============================================================================ #
# from_webhook — happy paths
# ============================================================================ #

class TestFromWebhookHappyPaths:

    def test_canonical_windmill_payload(self):
        payload = {
            "path": "f/ironman/my-script",
            "job_id": "01890-abc",
            "error": {"message": "NameError: x not defined"},
            "started_at": "2026-06-08T10:00:00Z",
            "workspace_id": "ironman",
        }
        result = from_webhook(payload)
        assert isinstance(result, NormalizedFailure)
        assert result.event.runnable_ref == "f/ironman/my-script"
        assert result.event.job_id == "01890-abc"
        assert "NameError" in result.event.error
        assert result.event.occurred_at == "2026-06-08T10:00:00Z"
        assert result.engine == "windmill"
        assert result.module_id is None

    def test_module_id_passthrough(self):
        payload = {
            "path": "u/test/script",
            "job_id": "j1",
            "error": "boom",
            "module_id": 7,
        }
        result = from_webhook(payload)
        assert result.module_id == 7

    def test_module_id_string_coerced_to_int(self):
        payload = {
            "path": "u/test/script",
            "job_id": "j2",
            "error": "boom",
            "module_id": "42",
        }
        result = from_webhook(payload)
        assert result.module_id == 42
        assert isinstance(result.module_id, int)

    def test_script_path_alias(self):
        """script_path is accepted as an alias for path."""
        payload = {
            "script_path": "u/prod/job",
            "job_id": "j3",
            "error": "crash",
        }
        result = from_webhook(payload)
        assert result.event.runnable_ref == "u/prod/job"

    def test_runnable_ref_alias(self):
        """runnable_ref is accepted as an alias for path."""
        payload = {
            "runnable_ref": "u/staging/job",
            "job_id": "j4",
            "error": "err",
        }
        result = from_webhook(payload)
        assert result.event.runnable_ref == "u/staging/job"

    def test_id_alias_for_job_id(self):
        """id is accepted as an alias for job_id."""
        payload = {
            "path": "u/test/script",
            "id": "uuid-1234",
            "error": "fail",
        }
        result = from_webhook(payload)
        assert result.event.job_id == "uuid-1234"

    def test_occurred_at_alias_for_started_at(self):
        """occurred_at is accepted as an alias for started_at."""
        payload = {
            "path": "u/test/script",
            "job_id": "j5",
            "error": "fail",
            "occurred_at": "2026-01-01T00:00:00Z",
        }
        result = from_webhook(payload)
        assert result.event.occurred_at == "2026-01-01T00:00:00Z"

    def test_engine_from_payload(self):
        """engine field in payload overrides the default 'windmill'."""
        payload = {
            "path": "u/test/script",
            "job_id": "j6",
            "error": "fail",
            "engine": "N8N",
        }
        result = from_webhook(payload)
        assert result.engine == "n8n"  # lowercased

    def test_engine_adapter_alias(self):
        payload = {
            "path": "u/test/script",
            "job_id": "j7",
            "error": "fail",
            "engine_adapter": "Temporal",
        }
        result = from_webhook(payload)
        assert result.engine == "temporal"

    def test_default_engine_is_windmill(self):
        payload = {"path": "u/test/script", "job_id": "j8", "error": "err"}
        result = from_webhook(payload)
        assert result.engine == "windmill"

    def test_custom_default_engine(self):
        payload = {"path": "u/test/script", "job_id": "j9", "error": "err"}
        result = from_webhook(payload, default_engine="n8n")
        assert result.engine == "n8n"

    def test_push_source_in_engine_meta(self):
        """engine_meta always contains source=push to distinguish from poll path."""
        payload = {"path": "u/test/script", "job_id": "j10", "error": "err"}
        result = from_webhook(payload)
        assert result.event.engine_meta.get("source") == "push"

    def test_workspace_id_becomes_the_events_workspace(self):
        payload = {
            "path": "u/test/script",
            "job_id": "j11",
            "error": "err",
            "workspace_id": "my-workspace",
        }
        result = from_webhook(payload)
        assert result.event.workspace == "my-workspace"

    def test_module_id_only_no_path(self):
        """module_id alone (no runnable path) is valid — routes by module_id."""
        payload = {"module_id": 3, "job_id": "j12", "error": "err"}
        result = from_webhook(payload)
        assert result.module_id == 3
        assert result.event.runnable_ref == ""  # empty but not None


# ============================================================================ #
# from_webhook — error extraction
# ============================================================================ #

class TestErrorExtraction:

    def test_error_as_string(self):
        payload = {"path": "u/x/y", "job_id": "j", "error": "plain error string"}
        result = from_webhook(payload)
        assert result.event.error == "plain error string"

    def test_error_as_dict_message(self):
        payload = {"path": "u/x/y", "job_id": "j", "error": {"message": "dict message"}}
        result = from_webhook(payload)
        assert result.event.error == "dict message"

    def test_error_as_dict_error_key(self):
        payload = {"path": "u/x/y", "job_id": "j", "error": {"error": "alt error key"}}
        result = from_webhook(payload)
        assert result.event.error == "alt error key"

    def test_error_nested_in_result(self):
        """Windmill sometimes nests error under result.error."""
        payload = {
            "path": "u/x/y",
            "job_id": "j",
            "result": {"error": {"message": "nested message"}},
        }
        result = from_webhook(payload)
        assert result.event.error == "nested message"

    def test_error_nested_in_result_string(self):
        payload = {
            "path": "u/x/y",
            "job_id": "j",
            "result": {"error": "result error string"},
        }
        result = from_webhook(payload)
        assert result.event.error == "result error string"

    def test_no_error_field_defaults_to_job_failed(self):
        payload = {"path": "u/x/y", "job_id": "j"}
        result = from_webhook(payload)
        assert result.event.error == "job failed"


# ============================================================================ #
# from_webhook — MalformedFailure
# ============================================================================ #

class TestMalformedFailure:

    def test_no_path_no_module_id_raises(self):
        """A payload with neither a runnable path nor module_id cannot be routed."""
        with pytest.raises(MalformedFailure):
            from_webhook({"job_id": "j", "error": "boom"})

    def test_empty_path_no_module_id_raises(self):
        with pytest.raises(MalformedFailure):
            from_webhook({"path": "", "job_id": "j", "error": "boom"})

    def test_empty_dict_raises(self):
        with pytest.raises(MalformedFailure):
            from_webhook({})

    def test_malformed_failure_message_useful(self):
        """MalformedFailure message should explain the problem (useful for 4xx body)."""
        with pytest.raises(MalformedFailure) as exc_info:
            from_webhook({"job_id": "j"})
        assert "runnable" in str(exc_info.value).lower() or "route" in str(exc_info.value).lower()


# ============================================================================ #
# _extract_error (internal helper — pure function)
# ============================================================================ #

class TestExtractError:

    def test_string_error(self):
        assert _extract_error({"error": "plain"}) == "plain"

    def test_dict_with_message(self):
        assert _extract_error({"error": {"message": "msg"}}) == "msg"

    def test_dict_with_error_key(self):
        assert _extract_error({"error": {"error": "e"}}) == "e"

    def test_result_error_message(self):
        assert _extract_error({"result": {"error": {"message": "nm"}}}) == "nm"

    def test_result_error_string(self):
        assert _extract_error({"result": {"error": "re"}}) == "re"

    def test_no_error_returns_default(self):
        assert _extract_error({}) == "job failed"

    def test_none_error_value_falls_through(self):
        assert _extract_error({"error": None}) == "job failed"


# ============================================================================ #
# Item 1 — malformed module_id raises MalformedFailure (negative cases)
# ============================================================================ #

class TestMalformedModuleId:
    """Non-numeric module_id must raise MalformedFailure, not propagate a ValueError."""

    def test_alpha_string_module_id_raises(self):
        """module_id='abc' must raise MalformedFailure → 422, not 500."""
        with pytest.raises(MalformedFailure, match="module_id"):
            from_webhook({"path": "u/test/script", "job_id": "j", "module_id": "abc"})

    def test_float_string_module_id_raises(self):
        """module_id='3.14' cannot be coerced to int → MalformedFailure."""
        with pytest.raises(MalformedFailure):
            from_webhook({"path": "u/test/script", "job_id": "j", "module_id": "3.14"})

    def test_empty_string_module_id_raises(self):
        """module_id='' cannot be coerced to int → MalformedFailure."""
        with pytest.raises(MalformedFailure):
            from_webhook({"path": "u/test/script", "job_id": "j", "module_id": ""})

    def test_list_module_id_raises(self):
        """module_id=[7] (wrong type) → MalformedFailure."""
        with pytest.raises(MalformedFailure):
            from_webhook({"path": "u/test/script", "job_id": "j", "module_id": [7]})

    def test_error_message_names_the_bad_value(self):
        """MalformedFailure message must mention 'module_id' for debuggability."""
        with pytest.raises(MalformedFailure) as exc_info:
            from_webhook({"path": "u/test/script", "job_id": "j", "module_id": "bad"})
        assert "module_id" in str(exc_info.value)

    def test_numeric_string_still_accepted(self):
        """Regression guard: a valid numeric string like '7' must still work."""
        result = from_webhook({"path": "u/test/script", "job_id": "j", "module_id": "7"})
        assert result.module_id == 7

    def test_integer_module_id_still_accepted(self):
        """Regression guard: an integer 7 must still work."""
        result = from_webhook({"path": "u/test/script", "job_id": "j", "module_id": 7})
        assert result.module_id == 7


# ============================================================================ #
# FailureIntake — both ways in, one way on
# ============================================================================ #


class MemoryQueue:
    """Keeps rows the way the real queue does: deduplicated, JSON in and out."""

    def __init__(self):
        self.rows: list[dict] = []

    def enqueue_failure(self, **row):
        if any(r["job_id"] == row["job_id"] for r in self.rows):
            return None
        row["raw_payload"] = json.loads(json.dumps(row["raw_payload"]))
        self.rows.append({"id": len(self.rows) + 1, **row})
        return self.rows[-1]


class OwnerOfEverything:
    module_id = 7

    def __init__(self):
        self.handled = []

    async def handle_failure(self, event):
        self.handled.append(event)
        return {"ok": True}

    def get_by_module_id(self, module_id):
        return self if module_id == 7 else None

    def get_by_runnable(self, engine, ref, workspace=None):
        return self if ref == "u/test/s" else None


class TestFailureIntake:
    pytestmark = pytest.mark.asyncio

    async def test_push_and_poll_store_the_same_failure_once(self):
        queue, agent = MemoryQueue(), OwnerOfEverything()
        intake = FailureIntake(agent, queue)

        pushed = await intake.receive_push({"path": "u/test/s", "job_id": "j1"})
        polled = await intake.receive_polled(
            FailureEvent(runnable_ref="u/test/s", job_id="j1", error="e"), "windmill"
        )

        assert pushed.queued and pushed.row_id == 1
        assert polled is False
        assert [r["module_id"] for r in queue.rows] == [7]

    async def test_the_agent_gets_back_what_was_received(self):
        queue, agent = MemoryQueue(), OwnerOfEverything()
        intake = FailureIntake(agent, queue)
        event = FailureEvent(
            runnable_ref="u/test/s", job_id="j1", error="boom",
            occurred_at="2026-01-01T00:00:00Z", engine_meta={"a": 1}, workspace="ws",
        )

        await intake.receive_polled(event, "windmill")
        assert await intake.handle(queue.rows[0]) == {"ok": True}

        assert agent.handled == [event]

    async def test_an_unowned_failure_is_stored_and_handling_it_does_nothing(self):
        queue, agent = MemoryQueue(), OwnerOfEverything()
        intake = FailureIntake(agent, queue)

        assert (await intake.receive_push({"path": "u/nobody", "job_id": "j"})).queued

        assert queue.rows[0]["module_id"] is None
        assert await intake.handle(queue.rows[0]) is None

    async def test_a_module_id_nobody_answers_to_is_not_stored(self):
        """It comes from the body, which anyone holding the secret can write."""
        queue = MemoryQueue()

        await FailureIntake(OwnerOfEverything(), queue).receive_push(
            {"path": "u/nobody", "job_id": "j", "module_id": 999}
        )

        assert queue.rows[0]["module_id"] is None

    async def test_a_body_that_is_not_an_object_is_malformed(self):
        with pytest.raises(MalformedFailure):
            await FailureIntake(OwnerOfEverything(), MemoryQueue()).receive_push([1, 2])
