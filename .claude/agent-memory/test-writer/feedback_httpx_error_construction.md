---
name: feedback-httpx-error-construction
description: How to construct a realistic httpx.HTTPStatusError for testing apply() conflict/failure paths
metadata:
  type: feedback
---

When testing code that calls `exc.response.status_code` on an `httpx.HTTPStatusError`, the response must be attached at construction time:

```python
def _make_http_error(status_code: int, body: str = "") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://fake/endpoint")
    response = httpx.Response(status_code=status_code, text=body, request=request)
    return httpx.HTTPStatusError(f"HTTP {status_code}", request=request, response=response)
```

**Why:** `apply()` in `module_agent.py` does `exc.response.status_code` directly. A bare `HTTPStatusError("msg")` without a response will cause an AttributeError. The `request=` kwarg on `httpx.Response` is also required.

**How to apply:** Any test exercising the 409-conflict or 5xx-failure paths in `apply()` needs this factory. Reuse `_make_http_error()` from `orchestrator/tests/test_module_agent.py`.
