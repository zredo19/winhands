---
name: winhands-silencioso
description: "Control Windows silently without the visual overlay. Trigger ONLY when the user explicitly asks for silent mode, quiet mode, or no overlay (modo silencioso / sin overlay)."
---

# winhands-silencioso

Use the standard `mcp__winhands__*` tools (`observe`, `run`) and follow every rule in the `winhands` skill (speed rules, UIA-first, no `sleep()` for UI, confirmation for risky/chat-Enter actions). There is no separate `winhands-silencioso` MCP server.

1. In your first `run(...)`, disable the overlay before or alongside your batch:
   ```python
   overlay(False)
   ```
   Call `overlay(True)` only if the user explicitly asks to restore the overlay.
2. Do **not** call `done()` to dismiss the overlay — it is already disabled. Still call `release_all()` on abort or if any keys/buttons were held.
