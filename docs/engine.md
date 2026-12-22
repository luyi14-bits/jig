# Native Rust workflows

Jig runs a sequence of roles inside one process. The binary embeds the 11 checked-in skill definitions. Every model request and every dispatched tool crosses the same host-owned `Guard`. The skill text supplies role instructions. Only guard policy grants permissions.

## Run an offline demonstration

From a workspace containing the Rust checkout, run these commands in PowerShell.

```powershell
cargo run --locked -- list
cargo run --locked -- --stream run "Plan a release checklist"
cargo run --locked -- --five-stage --pause review run "Plan a release checklist"
cargo run --locked -- pending
```

The first workflow reports `mock`. Offline stages run without model calls, tool calls, summaries or history indexing. The last workflow pauses before review. Inspect the current role, prompt and any matching tool action in the local `pending` output. Take both identifiers from that same workflow entry.

```powershell
$sessionId = Read-Host "Session UUID"
$reviewId = Read-Host "Review ID"
cargo run --locked -- resume $sessionId $reviewId approve
```

Use `reject` instead of `approve` to stop the workflow. The original plan and later approval requirements survive a restart. Each decision is bound to one checkpoint. If another operator advances the workflow, inspect the new entry before making another decision.

| Position | Default stage | Five-stage name | Skill |
| --- | --- | --- | --- |
| 1 | `pm-analysis` | `brainstorm` | `Luyi14-pm-mentor` |
| 2 | `spec-breakdown` | `plan` | `Luyi14-spec-pipeline` |
| 3 | `coding` | `code` | `Luyi14-coding-ethics` |
| 4 | Omitted | `test` | `Luyi14-test-driven-development` |
| 5 | `acceptance` | `review` | `Luyi14-acceptance-testing` |

Each stage receives the original request, the last completed handover and any permitted historical notes as JSON. `run_with_progress` reports completed stage names. The final `output` contains the last handover. An acceptance-stage reply by itself does not prove the work passed an independent test.

## Connect a model

The CLI uses live inference only with `--live`. To use a trusted OpenAI-compatible server on the same machine, supply its API root and model name. These examples assume the server is already running.

```powershell
$env:JIG_MODEL_URL = "http://127.0.0.1:18927/v1"
$env:JIG_MODEL = "Qwen2.5-0.5B-Instruct"
Remove-Item Env:JIG_MODEL_KEY -ErrorAction SilentlyContinue
cargo run --locked -- --live skill Luyi14-pm-mentor "List two milestones for a release."
```

The engine appends `/chat/completions` to the API root. HTTP is limited to `127.0.0.1`, `localhost` and `[::1]`. Remote providers require HTTPS and a key supplied by the host. Requests disable redirects and system proxies. The timeout defaults to 60 seconds and accepts 1 through 600 via `JIG_TIMEOUT`.

The default root is `https://api.deepseek.com` and the default model is `deepseek-flash`. With no explicit root, the CLI checks `JIG_MODEL_KEY` then `DEEPSEEK_API_KEY`. With `JIG_MODEL_URL` set, only `JIG_MODEL_KEY` applies. Use credentials authorized for that exact destination. Do not place keys in prompts, tool arguments or command-line flags. The Rust library reads no model credentials from the environment.

## Embed the engine

```rust
use jig::engine::{Engine, RunOptions};
use jig::firewall::Guard;

fn main() -> Result<(), String> {
    let guard = Guard::open(".")?;
    let options = RunOptions {
        approval_steps: vec!["coding".into()],
        scope: "org-42:user-5".into(),
        ..RunOptions::default()
    };
    let app = Engine::new(guard, options)?;
    let result = app.run_with_progress("Plan a small change", |name| println!("{name}"))?;
    assert_eq!(result.status, "pending");
    assert_eq!(result.pending_step.as_deref(), Some("coding"));
    // Ask a trusted operator to review this checkpoint before resuming.
    Ok(())
}
```

`Engine` is cloneable and thread-safe. Use its blocking API on a worker thread in asynchronous hosts. Every `run` or `run_skill` creates a fresh UUID. `Engine::pending` lists paused workflows for the current workspace and binding. Resume with the same trusted scope, model root, model names, live mode, recovery, tools, memory options and drift threshold. You may rotate the key. Existing gates still apply if the host changes its stage list.

Inspect `RunResult.status` for `completed`, `mock`, `pending`, `rejected` or `failed`. Configuration, invalid resume and local state errors can return `Err`. The trusted approval UI can read `review_role` and the bounded, redacted `review_prompt` on pending results. General JSON serialization omits these fields. Keep them out of browser storage. Only a trusted host may authorize a decision. A review ID identifies a specific snapshot and does not authenticate the operator.

## Tool approval and recovery

Enable tool requests with `--tools` or `RunOptions.tools`. Jig advertises the current role's permitted tools. `Read` and `List` operate on workspace files. `Write` creates a new file after approval for eligible roles. `MCP` and `A2A` require a peer registered by the host. A model can request one function per turn for at most eight turns per stage. An unavailable tool produces a denial audit entry and no dispatch.

* A stage approval uses `engine.resume_reviewed(session_id, review_id, true, None)`. A rejection uses `false`.
* A tool approval also uses `engine.resume_reviewed` with both identifiers. The associated `pending_id` identifies the bound guard ticket. Independent tool approval cannot consume that ticket. Check the exact action, arguments, destination and role before approving.
* Enable reassignment with `--recovery`. Connection failures, timeouts and HTTP 408, 429 or server errors are retried once by default. `max_retries` accepts 0 through 5. After exhaustion, eligible stages try one alternate role with tools disabled. If the backend remains unavailable, a human must supply a nonblank answer via `engine.resume_reviewed(session_id, review_id, true, Some(answer))` or pipe the answer into `jig resume SESSION REVIEW_ID answer`.
* Guard refusals, malformed replies and unfinished text stop the run. A tool continuation failure never triggers automatic replay or reassignment. After an interrupted effect, verify the target before starting a new workflow.

The engine saves completed progress and pending approvals in `.jig/engine/checkpoints`. It consumes authorization before dispatching an effect. A process failure during the effect can leave its outcome unknown. There is no distributed exactly-once guarantee.

## Optional memory and similarity checks

Bind `scope` to a trusted, stable tenant and user identity. Never accept it from the prompt. Sharing one scope across independent users shares their history. For stronger isolation use separate workspaces and operating-system permissions.

| Setting | Behavior |
| --- | --- |
| `--scope NAME --recall` | Store local vectors and retrieve at most three earlier notes for the same scope, role and encoder. The current session is excluded. |
| `--scope NAME --summarize` | Request an additional summary after each completed live role. `JIG_SUMMARY_MODEL` selects the model and defaults to the worker model. |
| `--threshold SCORE` | Require a cosine score from 0 through 1 between the request and handover. An invalid vector or an unavailable encoder fails the gate. |
| `JIG_EMBEDDING_MODEL` | Send embedding requests to `/embeddings` at the configured model root. This is optional and can incur charges. |

The default local encoder hashes words and Chinese character pairs. It measures lexical overlap. Set an embedding model to compare paraphrases semantically. Tune thresholds on representative examples. A passing score does not establish factual accuracy. Indexing errors leave the excerpt unindexed, and a failed query embedding omits recalled notes. The engine accepts a summary only with a final `stop`, nonblank text and no outstanding calls. Otherwise it uses a redacted excerpt.

History in `.jig/engine/history` is plaintext. The common-credential filter is best effort. The checkpoint can contain the original request, prior output and pending tool messages. Restrict access to `.jig`, keep credentials out of content and set a retention policy. Review data flows before enabling remote inference, summaries or embeddings. The model can receive historical notes and tool results.

## Verify the integration

```powershell
cargo test --locked --test engine
```

These tests use a loopback HTTP fixture, temporary workspaces and real filesystem operations. They cover stage order, fallback, human takeover, approval races, policy refusals, tool continuation, redaction, isolated recall and the embedding gate. They require no provider key. On Windows, the directory boundary test creates temporary NTFS junctions using a hidden PowerShell process.
