# Building agents

A skill consists of a `SKILL.md` file with YAML metadata and Markdown instructions. To define a new role, create `skills/reviewer/SKILL.md`.

```markdown
---
name: reviewer
description: "Checks a requirement for missing details"
model: flash
---

List the missing details in the supplied requirement.
```

Inspect the custom directory without making a model request.

```bash
jig --skill-dir ./skills --inspect reviewer
```

See [Building agents with Jig](guides/building-agents.md) to run the role as a single stage.
