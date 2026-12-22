# FAQ

## Why does Python report a missing module?

Install the distribution `jig-toolguard` in the same environment that runs your script. In a checkout, use `python -m pip install -e .`. See [Installation](installation.md).

## Why do I see [Mock]?

No provider key is configured. Set `DEEPSEEK_API_KEY` before starting Jig for a live run. Requests may incur charges.

## Why is my new agent missing?

Use `jig --skill-dir ./skills --list` to select a local directory explicitly. Check its frontmatter against the [skill guide](building-agents.md).

## How do I choose a model?

Pass `default_model="pro"`, `default_model="flash"` or a model identifier to `Jig()`. Omit the argument for automatic routing.

## How do I pause for human approval?

Set `requires_approval=True` on the relevant `SOPNode`. Follow the [approval and resume flow](api-reference.md) to continue.

## Where are the metrics?

Run `jig --server` and request `http://127.0.0.1:8000/metrics`. The compact service on port 8001 only provides execution and health endpoints.
