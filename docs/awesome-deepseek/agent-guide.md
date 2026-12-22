# Use Jig with DeepSeek

[简体中文](agent-guide.zh-CN.md) · [Installation](../guides/installation.md)

Install the Python SDK and try the bundled roles without credentials first.

```bash
git clone --branch sdk/python https://github.com/luyi14-bits/jig.git
cd jig
python -m pip install -e .
jig --list
jig --run "Review a booking flow"
```

A result marked `[Mock]` confirms a local demo. To use DeepSeek, provide `DEEPSEEK_API_KEY` through your process environment or an untracked local `.env` before starting Jig. Live requests send context to the provider and may incur fees.

## Select a model

```python
from jig import Jig

app = Jig(default_model="flash")
print(app.run("Review a booking flow"))
```

Pass `"pro"` for the configured Pro model, or omit `default_model` for automatic routing. The `FLASH_MODEL`, `PRO_MODEL` and `DEEPSEEK_BASE_URL` settings can be set before launch. Use only a trusted API endpoint because it receives the credential.

## Inspect a stable prompt prefix locally

```python
from jig.adapters.cache_engine import CacheEngine

engine = CacheEngine()
engine.assemble_prefix(base_prompt="Review requirements", language="English")
print(engine.stats.total_requests)
```

The local diagnostic describes Jig’s own prefix handling. Check provider usage records for billed tokens and actual cache discounts.

For custom skills, see [Building agents](../guides/building-agents.md).
