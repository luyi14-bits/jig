# Building agents with Jig

[Install the SDK](installation.md), then create `skills/translator/SKILL.md` under your project directory.

```markdown
---
name: translator
description: "Translates text between languages"
agent_name: Translator
model: flash
tags: [utility, translation]
---

Translate the user's input to the requested language.
Preserve the formatting and return only the translation.
```

## Inspect the role

```bash
jig --skill-dir ./skills --inspect translator --verbose
```

The filename must be `SKILL.md`. Each definition needs a unique `name` and a `description`. Optional fields include `agent_name`, `model`, `tags` and `tools`. The Markdown after the closing delimiter supplies the role instructions.

```python
from jig import Jig

app = Jig(skills_dir="./skills")
print(app.list_agents())
```

An explicit directory replaces the default selection. The default `Jig.run()` pipeline expects four skills named `Luyi14-pm-mentor`, `Luyi14-spec-pipeline`, `Luyi14-coding-ethics` and `Luyi14-acceptance-testing`.

## Run just the translator

Use a single `SOPNode` to choose the role directly.

```python
from jig.core.skill_def import SOPNode
from jig.orchestrator.sop_runner import SOPRunner

runner = SOPRunner(skill_dir="./skills")
node = SOPNode(name="translate", skill_ref="translator")
result = runner.run(node, {"user_request": "Translate 'Good morning' into French"})
print(result.decisions, result.artifacts.get("output"))
```

Without a configured provider, expect a `[Mock]` demo rather than a translation. With a configured key, the task and role instructions go to the model provider.

## Extend the plan

List nodes in `SOPNode(name="pipeline", sub_steps=[...])` to execute a sequence. Give each node a unique name and point `skill_ref` at the appropriate skill. See [Python API](api-reference.md) for approval and resume behavior.

Tool declarations describe the role’s expected tools. Your integration must implement the tools and enforce access restrictions. See [ToolGuard](../agent-firewall.md).
