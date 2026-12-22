# ToolGuard

Use `ToolGuard.check` to decide whether a named role may request a tool. The method returns a boolean and never executes the tool.

```python
from jig.adapters.mcp_client import ToolGuard

assert ToolGuard.check("coding", "Write", "src/app.py")
assert not ToolGuard.check("pm", "Write", "src/app.py")
```

## What the check covers

The guard normalizes known skill names to role aliases and checks the tool name and argument string against a global denylist. A configured role must also match its allowlist. Roles without an allowlist receive only the global checks.

In the SOP runner, the preflight check examines declared tool names. A denylist match stops the stage. An unexpected declaration for a role with an allowlist produces a warning.

## Integrating a tool

Call the guard before dispatching the actual tool and stop when it returns `False`. Validate structured arguments, file paths and permissions inside the integration. Keep tool execution within an appropriately restricted environment. A text match alone cannot enforce file-system isolation or control processes launched outside Jig.
