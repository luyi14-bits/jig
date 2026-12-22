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
| `api_key` | Optional DeepSeek key. The default uses `DEEPSEEK_API_KEY` from the process environment or local `.env`. |
| `default_model` | Use `"flash"`, `"pro"` or a provider model name. Omit it to use task-based routing. |

Both `app.run(prompt)` and `await app.arun(prompt)` return a string. The asynchronous entry point runs the synchronous dispatcher in a worker thread. Cancelling the await does not interrupt work already running in that thread.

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
