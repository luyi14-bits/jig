# Python API

## Jig

```python
from jig import Jig

app = Jig()
print(app.skill_count)
print(app.list_agents())
print(app.run("Review a feature request"))
```

| Argument | Meaning |
| --- | --- |
| `skills_dir` | Directory containing skill definitions. An explicit directory overrides `JIG_SKILLS_DIR` and replaces the bundled selection. |
| `api_key` | Pass an empty string to force offline pipeline execution. Optional DeepSeek key. The default uses `DEEPSEEK_API_KEY` from the process environment or local `.env`. |
| `default_model` | Use `"flash"`, `"pro"` or a provider model name. Omit it to use task-based routing. |
| `provider` | Inject a model provider. Omit `api_key` when passing a provider. |
| `config` | Explicit `ConfigManager` for display names, model overrides and tool restrictions. |
| `cache_responses` | Defaults to `False`. Enable exact response reuse within this instance. |

Both `app.run(prompt)` and `await app.arun(prompt)` return a string. The asynchronous entry point runs the synchronous dispatcher in a worker thread. Cancelling the await does not interrupt work already running in that thread.

## Structured results and integrations

```python
from jig import Jig

app = Jig(api_key="")
result = app.run_result("Review checkout", include_repo=False)
print(result.status, result.session_id, result.completed_steps)
print(app.cache_report())
```

- `run_result` exposes `status`, `output` and `summary` separately. Check for `completed`, `mock`, `pending` or `failed`. `run_stream(prompt)` yields SSE frames for the same plan. Each call starts a new execution.
- `run_skill(name, prompt)` returns a handover for the named skill, including any declared approval gate. `create_runner()` and `graph()` share the application's provider and policy. See [plan examples](../architecture.md).
- `memory.session(session_id)` returns the latest recorded session event. `memory.recent(agent, limit=20)` reads recent local events for a role. Treat these files as private.
- `call_tool(skill, name, handlers, **arguments)` checks policy and calls a supplied handler. Register a synchronous external role with `register_adapter(name, adapter)`, invoke `run_external(name, prompt)` and call `close()` when done.
- `read_image(path, provider=vision_provider)` sends the selected local file to that provider. For the HTTP route `image.read`, configure both `JIG_IMAGE_ROOT` and `app.state.vision_provider` on the server.

## SOPRunner

Use the runner when you need a structured result or a custom set of stages.

```python
from jig.core.skill_def import SOPNode
from jig.orchestrator.sop_runner import SOPRunner

runner = SOPRunner()
plan = SOPNode(name="review", skill_ref="Luyi14-acceptance-testing")
result = runner.run(plan, {"user_request": "Review these acceptance criteria"})
print(result.decisions, result.summary)
print(result.artifacts.get("output"))
```

- `run(plan, context)` and `await arun(plan, context)` return a `HandoverPackage`. Use a fresh context dictionary for each task.
- `run_stream(plan, context)` yields server-sent event strings. A final event reports completion, pending or rejected approval, or failure.
- Inspect `result.decisions` for the outcome. Check `result.artifacts.get("mock")` to distinguish a local demo from a model response.
- Set `requires_approval=True` on a node to pause before execution. Read `sid = result.artifacts["session_id"]`. After a human decision, call `runner.approve(sid)` or `runner.reject(sid)`, then `runner.resume(sid, plan, {})` with the same plan and checkpoint directory. A rejection stops the dependent steps.

## Lower-level interfaces

`Dispatcher.handle(prompt)` returns a text summary. `Dispatcher.handle_stream(prompt)` yields pipeline events. Import `Dispatcher` from `jig.orchestrator.dispatcher`.

For local metrics, import `get_collector` from `jig.adapters.metrics` and call `get_collector().metrics_text()`.
