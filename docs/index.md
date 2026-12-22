# Jig ToolGuard

Jig is a Python framework for running a sequence of agents. Each stage uses a skill from a Markdown file, receives the previous stage’s summary, and passes its output to the next stage.

[Quick start](quickstart.md) · [Python API](guides/api-reference.md) · [中文指南](guides/user-guide.md)

## Try the default pipeline

```python
from jig import Jig

app = Jig()
print(app.skill_count)
print(app.run("Review a login flow"))
```

Version 0.7.0 bundles 11 skills. The default workflow uses four of them for requirements, specification, implementation and acceptance. With no DeepSeek key configured, a local demo produces output marked `[Mock]`. Configure `DEEPSEEK_API_KEY` only when you want to send prompts to the provider.

## Explore the framework

- [Define a skill](guides/building-agents.md) and inspect its prompt.
- [Run the CLI or a local HTTP service](guides/cli-reference.md).
- [Review the scope of ToolGuard checks](agent-firewall.md) before integrating tools.

## License

The current source is available under [MITNC-1.0 (MIT + NO CLAUDE)](https://github.com/luyi14-bits/jig/blob/sdk/python/LICENSE). The package license expression is `LicenseRef-MITNC-1.0`. See section 2 for exclusions.
