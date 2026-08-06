---
name: feedback-recording-agent-scope
description: Wrapping a real ModuleAgent in a RecordingAgent only intercepts calls made on the wrapper object, not internal calls made within the real agent
metadata:
  type: feedback
---

When you wrap a real `ModuleAgent` in a recording shim (`RecordingAgent`), any method calls made *within* the real agent (e.g., `handle_failure` calling `self._agent.apply` internally) bypass the wrapper. Only calls made directly on the wrapper object are recorded.

Example: `RecordingAgent.handle_failure` delegates to `self._agent.handle_failure`, which internally calls `self._agent.apply`. The wrapper's `apply` method is never called, so `recording.apply_calls` stays empty.

**Why:** Python method dispatch goes through the actual object (`self`), not through the wrapping shim.

**How to apply:** When testing the gate assertion that `approved=False` is used in the webhook path, test the observable output (API response `apply.status == "queued"` and no `write_source` calls) rather than asserting internal method call arguments through the recording wrapper.
