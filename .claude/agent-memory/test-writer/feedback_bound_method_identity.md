---
name: feedback-bound-method-identity
description: Python bound method identity — `obj.reload is obj.load` is False even when `reload = load` was set at the class level
metadata:
  type: feedback
---

When a class uses `reload = load` as a class-level alias, accessing `obj.reload` and `obj.load` creates two distinct bound method objects on each access — even though they wrap the same underlying function.

`obj.reload is obj.load` → False (wrong assertion)
`obj.reload.__func__ is obj.load.__func__` → True (correct way to assert they're the same function)

**Why:** Python creates a new bound method object each time you access a method through attribute lookup on an instance. The `is` comparison checks object identity, not functional equivalence.

**How to apply:** When testing that two method names are aliases, compare `.__func__` not the bound method objects directly.
