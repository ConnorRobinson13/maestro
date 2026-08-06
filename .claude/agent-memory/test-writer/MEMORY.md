# Memory Index

- [agents.llm import shadowing fix](feedback_agents_llm_import.md) — Root agents/llm.py shadowed by orchestrator/agents/__init__.py; fix with conftest stub injection
- [httpx.HTTPStatusError construction for apply() tests](feedback_httpx_error_construction.md) — Must attach request+response at construction; bare HTTPStatusError won't have .response.status_code
- [pytestmark asyncio propagates into classes (pytest-asyncio 1.4.0)](feedback_pytestmark_asyncio_class.md) — Class-level pytestmark override doesn't work; warnings from sync tests in async-marked files are benign
- [Python bound method identity for reload=load alias](feedback_bound_method_identity.md) — `obj.reload is obj.load` is False even when `reload = load`; check `__func__` identity instead
- [RecordingAgent wrapper intercept scope](feedback_recording_agent_scope.md) — Wrapping a real agent only intercepts calls made on the wrapper; internal calls within real agent bypass the wrapper
