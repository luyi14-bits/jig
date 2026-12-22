# Cross-session memory and handover checks

By default Jig writes a local execution log to `.jig_memory.db`. It does not search previous sessions, summarize steps with a second model, or run a semantic similarity check. Each feature is enabled independently in the Python SDK.

## Try local recall without a model

Run this example from a writable directory. It uses Python and SQLite only.

```python
from jig.orchestrator.memory import MemoryManager

history = MemoryManager("events.db", scope="org-42:user-5", recall=True)
history.record_step("first", "pm", "plan", "Booking requires a blue ticket.")

reader = MemoryManager("events.db", scope="org-42:user-5", recall=True, read_only=True)
hits = reader.search("pm", "booking ticket", session_id="second")
print(hits[0]["content"])  # Booking requires a blue ticket.
assert reader.search("pm", "booking ticket", session_id="first") == []
```

The built-in `HashEmbedder` compares hashed words and adjacent Chinese characters. It works offline and measures lexical overlap. For paraphrases with few shared words, use a local sentence encoder.

## Set up a local sentence encoder

The `semantic` extra installs the Python libraries. Model files are separate. This combination was tested with CPython 3.12 on Windows x64. Run the commands from the repository root in a virtual environment.

```powershell
python -m pip install -e ".[test,semantic]" "onnxruntime==1.20.1" "tokenizers==0.21.4" "numpy==1.26.4"
```

Create `.venv/models/minilm` and save both files from the same revision of [all-MiniLM-L6-v2](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2). This English encoder uses a quantized CPU model for AVX2 hardware.

| Local file | Upstream file | SHA-256 |
| --- | --- | --- |
| `model.onnx` | [model_quint8_avx2.onnx](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/1110a243fdf4706b3f48f1d95db1a4f5529b4d41/onnx/model_quint8_avx2.onnx) | `b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21` |
| `tokenizer.json` | [tokenizer.json](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/1110a243fdf4706b3f48f1d95db1a4f5529b4d41/tokenizer.json) | `be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037` |

Use `Get-FileHash .venv/models/minilm/* -Algorithm SHA256` to check the files. `OnnxEmbedder` reads only local files and uses the CPU. It truncates input to 256 tokens, mean-pools the token vectors and fingerprints the weights and tokenizer. Changing the encoder leaves old events readable in the log and excludes their vectors from search. For other languages, supply an encoder with `encode(text)` and a stable `model_id` that changes with the model and preprocessing.

## Connect a worker, a summarizer and a quality check

The host supplies authorized provider objects and obtains the scope from the signed-in user's identity. Build one client per scope. This example enables all three features.

```python
from jig import Jig
from jig.adapters.model_gateway import ModelGateway
from jig.orchestrator.circuit_breaker import DriftDetector
from jig.orchestrator.memory import MemoryManager
from jig.orchestrator.semantic import OnnxEmbedder

encoder = OnnxEmbedder(".venv/models/minilm")

def build_client(worker, summarizer, authenticated_scope):
    if worker is None or summarizer is None:
        raise ValueError("Both providers must be explicitly configured")
    history = MemoryManager(
        "events.db",
        scope=authenticated_scope,
        recall=True,
        min_similarity=0.2,
        embedder=encoder,
        auto_summary=True,
        summary_gateway=ModelGateway(summarizer),
    )
    gate = DriftDetector(semantic_threshold=0.3, embedder=encoder)
    return Jig(provider=worker, memory=history, drift=gate)
```

* **Recall.** For each role, the runner searches earlier sessions using the user request. SQLite filters by scope, role and encoder before an exact cosine scan. The default minimum score is 0.2. At most three 500-character notes enter the worker prompt, marked as untrusted JSON. If indexing fails, the event stays in the log. If retrieval fails, the runner omits the notes. Direct `search` callers can handle encoder and database errors themselves.
* **Summaries.** With `auto_summary=True`, a completed non-mock step with nonblank text can trigger an additional provider request and charge. The gateway receives up to 4,096 redacted characters and requests `settings.flash_model`, configurable through `FLASH_MODEL` before startup. A final `stop` reply must contain text and have no tool calls. Errors, truncation, pending calls and blank replies fall back to a redacted excerpt. `history.session(session_id)["source"]` identifies `flash`, `excerpt` or `mock`. Mock events are never summarized or indexed. Omit `auto_summary` and `summary_gateway` to keep indexing local with the supplied local encoder.
* **Drift.** The optional gate compares a handover's summary to the original request. A missing reference, invalid vector, encoder error or score below the configured threshold fails the check. Tune the threshold on representative examples in your language. Similarity alone cannot verify facts or establish authorization.

## Protect saved history

Bind `scope` to a stable, unique tenant and user identifier on the server. Reject unauthorized access before constructing the client. A session ID or a scope supplied by the prompt cannot authenticate a user. The SDK rejects cross-scope checkpoint restoration. A scoped manager never reads historical unscoped rows, and the legacy manager cannot recall scoped events. Use `read_only=True` for retrieval without saving new memory. This setting applies only to the memory manager.

SQLite files contain plaintext. Limit file and directory access, apply your own retention policy, and protect checkpoints and model logs separately. The common-credential filter is best effort. Keep secrets and personal identifiers out of submitted content, scope strings and session IDs. With remote providers, the summarizer can receive step text and the worker can receive recalled notes. Approve both data flows before enabling them.

## Run the local tests

The first command group runs the persistent storage, isolation, error handling and real MiniLM paraphrase checks. The loopback test is skipped until a local endpoint is supplied.

```powershell
$env:JIG_TEST_EMBEDDING_DIR = (Resolve-Path .venv/models/minilm).Path
Remove-Item Env:JIG_TEST_LOCAL_URL -ErrorAction SilentlyContinue
python -m pytest -q tests/test_memory.py tests/test_circuit_breaker.py tests/test_semantic_memory.py
```

For the optional end-to-end inference check, start a trusted local OpenAI-compatible server that accepts an empty key. Keep the encoder directory set and run the following in the same shell.

```powershell
$env:JIG_TEST_LOCAL_URL = "http://127.0.0.1:18927/v1"
$env:JIG_TEST_LOCAL_MODEL = "Qwen2.5-0.5B-Instruct"
python -m pytest -q tests/test_semantic_memory.py::test_explicit_loopback_model_summarizes_and_recalls
```

The test uses local Qwen in the Flash model slot, reopens SQLite for a second session, retrieves the summary with MiniLM and checks the handover. It does not contact DeepSeek or verify the hosted DeepSeek service.
