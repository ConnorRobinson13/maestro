---
name: feedback-agents-llm-import-shadowing
description: Root-level agents/llm.py is shadowed by orchestrator/agents/__init__.py when pytest collects; fix by stubbing agents.llm in conftest before any orchestrator imports run.
metadata:
  type: feedback
---

The root-level `agents/` dir has no `__init__.py` (namespace package). When pytest collects `orchestrator/tests/`, the `orchestrator/agents/__init__.py` (empty file) gets registered as `agents` in `sys.modules`, shadowing the namespace package and making `from agents import llm` fail inside `compute.py`.

**Fix applied:** `conftest.py` injects a stub `agents.llm` module into `sys.modules` before any test modules are imported. The stub satisfies all attributes `compute.py` reads at import time (`LOCAL_GENERAL`, `LOCAL_CODER`, `CLAUDE_MODEL`, `OLLAMA_BASE`, `call_local`, `call_claude`).

**Why:** This is a namespace-package vs regular-package collision in the import system. The stub approach is correct for unit tests — it also prevents any live Ollama/Claude calls from tests.

**How to apply:** Always inject `agents.llm` stub in conftest before importing `orchestrator.agents.compute` or `orchestrator.agents.module_agent`.
