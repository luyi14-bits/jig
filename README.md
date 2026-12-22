# Jig-ToolGuard

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![License MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![Version 0.6.6](https://img.shields.io/badge/version-0.6.6-orange)](CHANGELOG.md)

Jig runs role-based AI workflows from Python, a terminal or a local HTTP service. The default workflow passes a request through product analysis, specification, implementation and acceptance review. Each stage receives the preceding output. The SDK returns the last answer and the workflow status.

[架构审计与未完成项](docs/reports/architecture-audit-2026-12-22.md) · [中文使用指南](docs/guides/user-guide.md) · [Python API](docs/guides/api-reference.md) · [CLI](docs/guides/cli-reference.md) · [Building an agent](docs/guides/building-agents.md)

## Quick start

Use Python 3.10 or later. These commands install the current GitHub version.

```bash
git clone --branch python https://github.com/luyi14-bits/jig.git
cd jig
python -m venv .venv
# Activate with .venv\Scripts\Activate.ps1 in PowerShell or source .venv/bin/activate on POSIX.
python -m pip install -e .
jig --list
jig --run "Review a booking flow"
```

Without a provider key, the bundled workflow runs offline and prints `[Mock]`. It checks the wiring and generates no model output. For a live request, configure `DEEPSEEK_API_KEY` in the environment or a private `.env` file before starting Jig. Live requests can incur charges and send prompts, role instructions and context to your provider. For code-related SDK and CLI prompts, context can include local repository symbols.

```python
from jig import Jig

app = Jig()
print(app.skill_count)  # 11 bundled roles
print(app.run("Review a booking flow"))
# In async code use await app.arun("Review a booking flow").
```

Pass `skills_dir` to Jig or set `JIG_SKILLS_DIR` to select a different skill directory. This replaces the default selection. To run a single role, follow the [standalone agent example](docs/guides/building-agents.md).

## Execution and safety

- Synchronous, asynchronous and streaming SOPs use one execution path. SQLite checkpoints preserve completed stages and the preceding answer across restarts.
- A node with `requires_approval=True` pauses before execution. Approve or reject the pending step and resume the same plan. Rejection stops dependent steps. See the [approval API](docs/guides/api-reference.md).
- Configured provider errors, incomplete responses and missing roles stop the pipeline. A retry never turns a provider failure into a simulated success.
- ToolGuard checks role permissions and denylisted operations. Jig checks declared tools before a role runs. Integrations must also call the guard before executing external tools and honor a denial. See [ToolGuard's scope](docs/agent-firewall.md).
- DeepSeek and OpenAI-compatible Chat Completions providers support synchronous and streaming requests. Use only trusted provider URLs and skill bundles.

## Local service

```bash
python -m pip install -e ".[server]"
jig --server
```

The main service listens on 127.0.0.1:8000. See [the local API reference](http://127.0.0.1:8000/docs) while it is running. Keep this service on a trusted local machine. The execution and history endpoints do not provide multi-user access control.

| Request | Result |
| --- | --- |
| POST /execute | Send a JSON object containing a prompt and optional context. Returns a session ID, status and summary. |
| POST /stream | Same JSON body or the prompt query parameter. Returns `node_done` events and a single terminal event. |
| GET /status/{session_id} | Look up a recent request in this process. |
| GET /mcp/tools and POST /mcp/call | List skills or invoke one named skill with `arguments.prompt`. |
| GET /health and GET /metrics | Check active sessions and aggregate request timings. |

The approval endpoints require `JIG_APPROVAL_TOKEN` and a matching Bearer header. Local image tools are disabled by default. Set `JIG_IMAGE_ROOT` to enable local image descriptions for relative image paths under that directory. The lightweight service (`jig --server-async`) accepts only a prompt. Both services select skill directories on the server.

### 🤖 11 Preset Agents
| Role | Skill | Function |
|------|-------|----------|
| PM | `Luyi14-pm-mentor` | Requirements analysis, PRD writing, RICE scoring |
| Spec | `Luyi14-spec-pipeline` | Specifications, task breakdown, checklist |
| Coding | `Luyi14-coding-ethics` | Code implementation with 24 self-checks |
| Review | `Luyi14-code-review` | 4-dimensional code audit |
| TDD | `Luyi14-test-driven-development` | Test-driven development |
| Acceptance | `Luyi14-acceptance-testing` | Acceptance testing |
| Security | `Luyi14-security-academy` | 5-stage security audit |
| DevOps | `Luyi14-devops` | Deployment, build, CI/CD |
| Secretary | `Luyi14-project-secretary` | Documentation, versioning, kanban |
| Trinity | `Luyi14-trinity-mentors` | Architecture/requirements/code triage |
| LOOP SOP | `Luyi14-loop-sop` | Pipeline orchestration, gates, escalation |

## Development

```bash
python -m pip install -e ".[test,server]"
python -m pytest -m "not network"
python scripts/auto_test.py
python scripts/audit_modules.py
```

The network tests require credentials and can incur model charges. See [CONTRIBUTING.md](CONTRIBUTING.md) and the [changelog](CHANGELOG.md).

## License

Copyright (c) 2026 Jig Contributors. This version is source-available under [MITNC-1.0 (MIT + NO CLAUDE)](LICENSE), identified by `LicenseRef-MITNC-1.0`. Section 2 excludes Anthropic and the parties defined there. [Upstream license guidance](https://github.com/the-shop/mitnc) explains the restrictions. Third-party dependencies retain their own licenses. Earlier releases retain their original terms.
