# Guarded workflow graphs

Use `jig::graph::Graph` to run bundled skills in a directed acyclic graph. Each active node invokes `Engine::run_skill` with its own session. The graph inherits the engine's model settings, workspace, policy and configured peers. This is a Rust library interface.

## Fork, join and choose a path

```rust
use jig::{engine::{Engine, RunOptions}, firewall::Guard, graph::Graph};

fn run() -> Result<(), String> {
    let guard = Guard::open(".")?;
    let engine = Engine::new(guard, RunOptions::default())?;
    let mut graph = Graph::new(engine, 2)?;
    graph.add_node("brief", "Luyi14-pm-mentor")?;
    graph.add_node("plan", "Luyi14-spec-pipeline")?;
    graph.add_node("review", "Luyi14-code-review")?;
    graph.add_node("merge", "Luyi14-acceptance-testing")?;
    graph.add_node("followup", "Luyi14-project-secretary")?;
    graph.add_edge("brief", "plan")?;
    graph.add_edge("brief", "review")?;
    graph.add_edge("plan", "merge")?;
    graph.add_edge("review", "merge")?;
    graph.add_condition("merge", "followup", |run| run.output.contains("follow up"))?;

    let report = graph.run("brief", "Assess readiness to ship")?;
    println!("{} {:?}", report.status, report.stopped_at);
    Ok(())
}
```

The example is offline, so a successful demonstration returns `mock`. For live inference, configure `RunOptions` with a trusted endpoint, model and credentials. A skill name never grants a permission.

* Set concurrency to 1 for serial execution or up to 32 for parallel branches. A plan holds at most 256 nodes. Missing skills, duplicate names, repeated edges and invalid references fail during construction. Check all returned errors. A cycle anywhere in the plan fails before dispatch, even on a dormant path.
* Only the start node is active initially. At a completed node, the first matching condition in edge insertion order selects one target. If no condition matches, all default edges activate. Predicates are trusted local Rust closures. Keep them pure and independent of wall-clock timing.
* Each reachable node runs once. The scheduler waits for all possible predecessors to be resolved before starting a join. The start node receives the original prompt. Later nodes receive a JSON string containing `request` and `handover`, an array of `{"node":"plan","output":"..."}` entries from active predecessors in node declaration order. A combined prompt exceeding 102400 characters fails before that batch starts.
* Within a topological layer, jobs start in bounded batches and results are recorded in declaration order. A failed, rejected or pending job stops subsequent batches. Jobs already started in its batch may finish. Inspect `steps` for every started job, `outputs` for completed or mock text, and `stopped_at` and `session_id` for the first interruption in plan order.
* A pending session can be decided locally with the original engine's `resume_reviewed(session_id, review_id, approve, answer)` method. Obtain the current review ID through the trusted local pending view. A stale review ID is rejected. This resolves the individual skill session. There is no automatic graph resume. Starting another graph run creates new sessions and can repeat earlier actions.

## Explicit timeout fallback

```rust
use jig::{engine::{Engine, RunOptions}, firewall::Guard, graph::Graph};
use std::time::Duration;

fn timed() -> Result<(), String> {
    let options = RunOptions { max_retries: 0, ..RunOptions::default() };
    let engine = Engine::new(Guard::open(".")?, options)?;
    let mut graph = Graph::new(engine, 1)?;
    graph.add_node("primary", "Luyi14-pm-mentor")?;
    graph.add_node("normal", "Luyi14-spec-pipeline")?;
    graph.add_node("fallback", "Luyi14-code-review")?;
    graph.add_edge("primary", "normal")?;
    graph.add_timeout("primary", "fallback", Duration::from_secs(10))?;
    let report = graph.run("primary", "Assess readiness")?;
    println!("{:?}", report.timed_out);
    Ok(())
}
```

One timeout edge per source is allowed, with a duration greater than zero and at most 600 seconds. A timed skill requires zero retries, disabled tools, no automatic reassignment, no approval gate on that source, disabled recall and summary, and no embedding-based handover check. Set the model's HTTP timeout longer than the graph deadline if fallback is desired. An ordinary error returned before the deadline stops execution.

A deadline selects only the fallback edge and passes along the original inputs to the timed node. The graph ignores late output. The original HTTP request can still finish, incur charges and produce an audit entry. The scheduler cannot recall it. At most the configured concurrency number of timed workers may be in flight per graph, including late ones. They keep their slots until they finish. If there is no timed slot, a new timed batch fails. Untimed fallback work can overlap a late request.

## Tests

Run `cargo test --test graph`. The tests launch a loopback HTTP model fixture, require two branches to overlap, force reverse completion order, assert declaration-order joins, and check that failures and approvals block later batches. The timeout test deliberately keeps the original request open until the fallback returns, then verifies the late completion in the audit log and its absence from graph outputs.
