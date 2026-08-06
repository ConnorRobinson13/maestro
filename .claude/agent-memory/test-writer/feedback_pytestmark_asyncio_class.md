---
name: feedback-pytestmark-asyncio-class
description: Module-level pytestmark = pytest.mark.asyncio propagates into classes even with class-level override in pytest-asyncio 1.4.0
metadata:
  type: feedback
---

In pytest-asyncio 1.4.0 + pytest 9.0.3, setting `pytestmark: list = []` on a class does NOT override a module-level `pytestmark = pytest.mark.asyncio`. Sync test functions in that class still receive the asyncio mark and emit a `PytestWarning`.

**Why:** pytest-asyncio 1.4.0 merges pytestmarks differently than later versions. The class-level override approach that works in newer pytest versions is silently ignored here.

**How to apply:** When adding synchronous tests to a file that has `pytestmark = pytest.mark.asyncio` at module level, the warnings are benign (tests still pass). Accept them or suppress with `filterwarnings` in `pytest.ini`/`pyproject.toml`. Do not spend time trying to fix this via class-level pytestmark — it won't work at this version.
