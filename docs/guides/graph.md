# Directed acyclic workflows

`Jig.graph()` runs one ready node at a time by default. Use `max_concurrency` to allow independent nodes to run together. A node runs at most once per graph invocation. Cycles anywhere reachable from the start, including fallback paths, are rejected before the first provider call.

## Branches and joins

```python
from jig import Jig
from jig.orchestrator.graph_engine import GraphEdge, GraphNode

app = Jig(api_key="")  # Explicit offline demonstration
graph = app.graph(max_concurrency=2)
graph.add_node(GraphNode("start"))
graph.add_node(GraphNode("requirements", skill_ref="Luyi14-pm-mentor"))
graph.add_node(GraphNode("review", skill_ref="Luyi14-code-review"))
graph.add_node(GraphNode("accept", skill_ref="Luyi14-acceptance-testing"))
for source, target in [
    ("start", "requirements"), ("start", "review"),
    ("requirements", "accept"), ("review", "accept"),
]:
    graph.add_edge(GraphEdge(source, target))
result = graph.run("start", {"user_request": "Review the rollout plan"})
print(result["accept"], result.get("_mock", False))
```

The scheduler validates the topology and processes ready nodes in bounded batches. Each worker receives an isolated copy of the request context. At a join, only the active predecessors contribute summaries, separated by blank lines in `_prev_summary`. Results merge by topological level and then node declaration order, independent of completion timing. The first matching conditional edge wins. If none matches, every default edge is activated. A failed step or pending approval stops the graph before its dependents are submitted. Already started independent branches may finish.

A custom provider or callback used concurrently must be thread-safe. Callers building `GraphOrchestrator` directly should pass `runner_factory` for parallel or timed work. The factory creates one runner for each executed skill. A single shared `runner` remains available for serial execution.

## Timeout edges

```python
from jig.orchestrator.graph_engine import EdgeType

graph = app.graph(enable_timeouts=True)
graph.add_node(GraphNode("review", skill_ref="Luyi14-code-review"))
graph.add_node(GraphNode("publish_check", skill_ref="Luyi14-acceptance-testing"))
graph.add_node(GraphNode("manual_review"))
graph.add_edge(GraphEdge("review", "publish_check"))
graph.add_edge(GraphEdge("review", "manual_review", EdgeType.TIMEOUT, timeout_seconds=20))
result = graph.run("review", {"user_request": "Review this change"})
if result.get("_timed_out"):
    print("Manual review required", result["_timed_out"])
```

Each skill node may have one explicit timeout edge with a positive finite duration in seconds. It fires only when the local wait expires. A normal response activates the regular route. A provider error, failed validation or pending approval cannot select the timeout fallback. A late result is excluded from the graph and never triggers the normal successors. The fallback receives the previous inputs, without a fabricated result.

The SDK rejects timeout edges on roles bound to external tools or peers before starting their work. Timed nodes have zero retries and automatic reassignment is disabled. Custom runner factories must accept the keyword argument `recovery=False`. Their optional `validate_timed_node(skill_ref)` hook is called before a timed worker starts. Custom runners must enforce equivalent restrictions on external side effects.

A deadline bounds the scheduler's wait. Python cannot forcibly terminate an in-flight thread, undo an external side effect or cancel a provider request that has already been sent. A late call may still consume quota or finish logging after the graph returns. Configure a transport timeout as well. Never use the fallback to retry an operation whose effects may already have occurred. Once the outstanding timed calls reach the configured concurrency limit, another timed call fails until a slot becomes available.

## Verification

```sh
python -m pytest -q tests/test_graph_engine.py tests/test_graph_scheduling.py
```

The tests synchronize actual worker threads to check concurrent execution, independent inputs, deterministic joins and the late-result path. They use a local provider and do not require a model account.
