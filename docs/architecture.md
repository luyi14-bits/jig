# Execution architecture

The default request has four stages. Product analysis passes its output to specification, then implementation, then acceptance. The last answer and the execution status are separate fields. See the [module and delivery audit](reports/architecture-audit-2026-12-22.md) for gaps in earlier releases.

```text
Python SDK / CLI / HTTP / desktop JSON bridge
                    |
                Dispatcher
          prepare request and plan
                    |
                SOPRunner  ---- checkpoints, approvals, session history
                    |
              AgentFactory ---- registry, overrides, declared tool checks
                    |
              AgentRuntime ---- bounded retries
                    |
              ModelGateway ---- context, local response cache, diagnostics
                    |
               ModelRouter ---- configured provider
```

A dispatcher owns the registry, model gateway, circuit breaker and memory manager. Each request gets a runner and a separate execution ID. The same preparation step feeds normal and streaming requests. Rule-based intent splitting supplies retrieval hints and preserves the user's original request. Only an explicitly constructed graph changes the topology.

## Choose a plan

```python
from jig import Jig
from jig.orchestrator.orchestrator import create_dev_workflow

app = Jig(api_key="")
result = app.run_result("Review a booking flow")
print(result.status, result.completed_steps)  # mock, four stages

runner = app.create_runner()
package = runner.run(create_dev_workflow(), {"user_request": "Review a booking flow"})
print(package.decisions, package.artifacts["completed_steps"])  # includes testing
```

For one skill, `app.run_skill(name, prompt)` selects its declared SOP when available. Supply a custom `SOPNode` to the runner for explicit approval gates. The checkpointed runner supports sequential plans. It rejects unknown or parallel modes, missing roles and duplicate step names. A validation failure stops downstream work. Read the [approval and resume instructions](guides/recovery.md) before retrying a paused plan.

## Define a graph

```python
from jig import Jig
from jig.orchestrator.graph_engine import GraphNode, GraphEdge

graph = Jig(api_key="").graph()
graph.add_node(GraphNode("plan", skill_ref="Luyi14-spec-pipeline"))
graph.add_node(GraphNode("review", skill_ref="Luyi14-acceptance-testing"))
graph.add_edge(GraphEdge("plan", "review"))
answers = graph.run("plan", {"user_request": "Review a booking flow"})
print(answers["review"])
```

The graph validates reachable nodes before the first call and executes them in topological order. The first matching conditional edge wins. If no condition matches, all default edges are followed. A join receives results from its active predecessors once. Cycles and custom graph node configuration are rejected. Enable parallel branches and timeout edges explicitly with [graph options](guides/graph.md).

## State and external effects

- SQLite records checkpoints and local role history. Session summaries may contain user or model content. Keep the working directory private. Earlier results can enter a later request only through opted-in, scoped [memory retrieval](guides/memory.md).
- Response caching is opt-in and local to the router. Use one Jig instance per trust boundary. Diagnostics count local requests and exact response hits. Provider billing is outside their scope.
- External roles and tool handlers require explicit registration or injection. The host owns their network access and side effects. The [protocol endpoints](guides/protocols.md) share the skill runner with the original REST wrapper.
- `api_key=""` disables the default model provider. A separate, explicitly supplied vision provider or tool handler can still perform external operations.
