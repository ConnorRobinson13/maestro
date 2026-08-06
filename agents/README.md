# agents/

Shared agent toolbox. After the Maestro pivot (DESIGN.md), this directory holds
only `llm.py` — the engine-neutral LLM transport (local Ollama + Claude) that the
per-Module `ComputeProvider` wraps (`orchestrator/agents/compute.py`).

The prior-version HTTP `runner.py` (which shelled out to `/agents/<name>/agent.py`
scripts and the Mahler PM chat) has been retired. The live agent runtime is now
the consolidated host under `orchestrator/host/`, which loads one `ModuleAgent`
per Module (`orchestrator/agents/module_agent.py`).
