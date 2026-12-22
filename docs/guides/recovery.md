# Reassignment and human takeover

The default pipeline stops on a provider failure after bounded retries. Set `recovery=True` to let a replacement role try once after those retries. A second failure saves the current step for human takeover. Missing skills, blocked tools and incomplete responses cannot gain a new permission through reassignment.

## Try a restart offline

Run these lines from a private writable directory.

```python
from jig import Jig

first = Jig(api_key="", recovery=True, approval_steps=("coding",))
paused = first.run_result("Review a booking workflow")
assert paused.status == "pending"
assert paused.completed_steps == ("pm-analysis", "spec-breakdown")

restarted = Jig(api_key="", recovery=True)
assert restarted.pending()[paused.session_id] == "coding"
done = restarted.decide(paused.session_id, approve=True)
assert done.status == "mock" and len(done.completed_steps) == 4
```

A regular gate accepts approval or rejection. A takeover can also accept `app.decide(sid, approve=True, answer="Reviewed result")`. That answer must pass the same handoff checks. `approve=False` stops dependent steps. A decision can be consumed once. A differently scoped caller or a switch between offline and online mode cannot resume the session.

The default replacements are Trinity for product or implementation work, PM for specification, and code review for testing or acceptance. Pass a mapping such as `recovery={"Luyi14-coding-ethics": "Luyi14-code-review"}` to choose a different replacement. The substitute receives the original task without inheriting external tools or peer bindings. `result.reassignments` records completed replacements, including human intervention.

Review the remote service before acting on a lost acknowledgment. Jig saves an intent before invoking a bound tool or peer. If the outcome is unknown, an operator must supply the verified answer or reject the step. A simple approval cannot resubmit the operation.

## CLI and service configuration

Set these values in the host environment. Omitted flags are disabled. Keep the same application settings, skills and private working directory across restarts.

| Setting | Effect |
| --- | --- |
| `JIG_RECOVERY=1` | Enable automatic reassignment and operator escalation. |
| `JIG_APPROVAL_STEPS=coding,acceptance` | Pause before named default stages. Available names are `pm-analysis`, `spec-breakdown`, `coding` and `acceptance`. |
| `JIG_MEMORY_SCOPE` | Bind one trusted identity to the deployment, for example `org42:user5`. |
| `JIG_MEMORY_RECALL=1` | Retrieve earlier notes for the same scope and role. Requires a scope. |
| `JIG_AUTO_SUMMARY=1` | Request one model summary for each completed live step. Requires a scope and configured provider. It sends redacted output to that provider and can incur fees. |
| `JIG_EMBEDDING_DIR` | Load an installed [ONNX encoder](memory.md). Without a model the portable encoder measures lexical overlap. |
| `JIG_SEMANTIC_THRESHOLD` | Require a minimum cosine similarity to the original request. Calibrate it against the selected encoder and domain. |
| `JIG_PROTOCOL_TOKEN` | Bearer credential for remote protocol calls. Required on the HTTP services when a memory scope is configured. |
| `JIG_APPROVAL_TOKEN` | Separate operator credential for the approval endpoints. Missing credentials disable remote decisions. |

Use `jig --hitl-status`, then `jig --approve ID` or `jig --reject ID`. For a takeover, pipe the verified text into `jig --takeover ID`. On the full HTTP service, use `GET /pending` and `POST /decision` with the operator credential and a JSON body containing `session_id`, `approve` and an optional `answer`. The original `/approve` and `/reject` endpoints record a decision only. Use `/decision` when the service should immediately resume.

The token identifies the deployment, not an individual in a shared group. Use separate deployments with separate working directories and credentials for separate principals. Keep the local service off public networks. The original REST endpoints have no default authentication outside scoped mode.
