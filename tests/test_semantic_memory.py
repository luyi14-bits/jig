"""Real SQLite sessions, optional local encoder, no external requests."""

from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from jig import Jig, ModelResponse, OpenAIProvider
from jig.adapters.model_gateway import ModelGateway
from jig.orchestrator.circuit_breaker import DriftDetector
from jig.orchestrator.memory import MemoryManager
from jig.settings import settings


def test_persist_scope_role_and_session_boundaries(tmp_path):
    path = tmp_path / "history.db"
    for tenant in ("company-A:user-1", "company-A:user-2", "company-B:user-1"):
        memory = MemoryManager(path, scope=tenant, recall=True)
        memory.record_step("same-id", "pm", "plan", f"退款流程 {tenant}")
        memory.record_step("secret", "other", "plan", "退款流程 unrelated")
    reader = MemoryManager(path, scope="company-A:user-1", recall=True, read_only=True)
    assert reader.scope == "company-A:user-1"
    assert reader.session("same-id")["content"] == "退款流程 company-A:user-1"
    assert len(reader.recent("pm")) == 1
    hits = reader.search("pm", "退款流程", session_id="new")
    assert [item["content"] for item in hits] == ["退款流程 company-A:user-1"]
    assert reader.search("pm", "退款流程", session_id="same-id") == []
    assert reader.retrieval_context("pm", "香蕉价格", session_id="new") == ""
    with pytest.raises(PermissionError):
        reader.record_step("another", "pm", "plan", "not allowed")
    with pytest.raises(AttributeError):
        reader.scope = "company-B:user-1"
    legacy = MemoryManager(path)
    assert legacy.session("same-id") is None
    assert not legacy.recent("pm")
    assert not legacy.search("pm", "退款流程", session_id="new")


def test_legacy_records_never_become_cross_session_context(tmp_path):
    path = tmp_path / "history.db"
    MemoryManager(path).record_step("legacy", "pm", "phase", "private tax history")
    scoped = MemoryManager(path, scope="one", recall=True)
    assert scoped.session("legacy") is None
    assert not scoped.search("pm", "private tax history", session_id="next")
    assert not scoped.recent("pm")


def test_requires_opt_in_and_valid_limits(tmp_path):
    path = tmp_path / "history.db"
    for options in ({"recall": True}, {"scope": " "}, {"scope": "x", "auto_summary": True},
                    {"scope": "x", "auto_summary": "false", "summary_gateway": object()},
                    {"read_only": True, "scope": "x", "auto_summary": True},
                    {"scope": "x", "min_similarity": float("nan")}):
        with pytest.raises(ValueError):
            MemoryManager(path, **options)
    reader = MemoryManager(path, scope="one", recall=True, read_only=True)
    assert not reader.search("pm", "hello", session_id="new")
    assert not path.exists()
    for key in ("", "   "):
        with pytest.raises(ValueError):
            reader.search(key, "hello", session_id="new")
    with pytest.raises(ValueError):
        reader.search("pm", "hello", session_id="new", limit=0)


class SummaryGateway:
    def __init__(self):
        self.calls = []

    def chat(self, role, system, task, **options):
        self.calls.append((role, system, task, options))
        return SimpleNamespace(content="Booking requires a ticket.\npassword=private-output-value",
                               finish_reason="stop")


def test_flash_summary_scrubs_secrets_and_skips_mocks(tmp_path):
    gateway = SummaryGateway()
    path = tmp_path / "history.db"
    writer = MemoryManager(path, scope="org:user", auto_summary=True, recall=True,
                           summary_gateway=gateway)
    writer.record_step("old", "pm", "plan", "Booking requires a ticket.\nAPI_KEY=private-input-value")
    writer.record_step("mock", "pm", "plan", "Booking test", mock=True)
    assert len(gateway.calls) == 1
    assert gateway.calls[0][3]["model"] == settings.flash_model
    assert "private-input-value" not in repr(gateway.calls)
    result = writer.search("pm", "booking ticket", session_id="next")
    assert len(result) == 1 and result[0]["session_id"] == "old"
    assert "Booking requires a ticket" in result[0]["content"]
    assert "private-output-value" not in str(result)
    assert "private-input-value" not in str(writer.recent("pm"))
    assert "private-input-value" not in str(writer.session("old"))
    assert b"private-input-value" not in path.read_bytes()
    assert b"private-output-value" not in path.read_bytes()
    assert "Booking requires a ticket" in writer.retrieval_context("pm", "booking", session_id="new")


def test_provider_failure_falls_back_to_redacted_excerpt(tmp_path, caplog):
    class Failure:
        def chat(self, *args, **kwargs):
            raise RuntimeError("sensitive-provider-details")

    memory = MemoryManager(tmp_path / "history.db", scope="user", auto_summary=True,
                           recall=True, summary_gateway=Failure())
    memory.record_step("old", "pm", "review", "Check booking ticket.\nBearer fake-private-token")
    result = memory.search("pm", "booking ticket", session_id="new")
    assert "Check booking ticket" in result[0]["content"]
    assert "sensitive-provider-details" not in caplog.text + str(result)
    assert "fake-private-token" not in caplog.text + str(result)


@pytest.mark.parametrize("reply", [
    None,
    SimpleNamespace(content="partial", finish_reason="length"),
    SimpleNamespace(content="unsafe intermediate result", finish_reason="tool_calls"),
    SimpleNamespace(content="pending call", finish_reason="stop", tool_calls=[{"id": "x"}]),
    SimpleNamespace(content="unfinished", finish_reason=None),
    SimpleNamespace(content="no terminal state"),
    SimpleNamespace(content="   ", finish_reason="stop"),
])
def test_incomplete_model_output_never_becomes_a_summary(tmp_path, reply):
    gateway = SimpleNamespace(chat=lambda *args, **kwargs: reply)
    memory = MemoryManager(tmp_path / "history.db", scope="user", auto_summary=True,
                           recall=True, summary_gateway=gateway)
    memory.record_step("old", "pm", "plan", "Original booking details")
    event = memory.session("old")
    assert event["source"] == "excerpt" and event["content"] == "Original booking details"


def test_index_failure_has_no_fallback_to_unscoped_or_unrelated_records(tmp_path, caplog):
    class Broken:
        model_id = "unavailable"

        def encode(self, text):
            raise RuntimeError("private-encoder-details")

    path = tmp_path / "history.db"
    memory = MemoryManager(path, scope="team:user", recall=True, embedder=Broken())
    memory.record_step("old", "pm", "review", "Billing policy")
    assert memory.session("old")["content"] == "Billing policy"
    assert memory.retrieval_context("pm", "Billing", session_id="next") == ""
    assert "private-encoder-details" not in caplog.text
    fallback = MemoryManager(path, scope="team:user", recall=True)
    assert not fallback.search("pm", "Billing policy", session_id="next")


def test_concurrent_sessions_are_persistent_and_deduplicated(tmp_path):
    db = tmp_path / "memory.db"
    writer = MemoryManager(db, scope="team:user", recall=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: writer.record_step(f"s{i}", "pm", "plan", f"booking order {i}"), range(8)))
    writer.record_step("s1", "pm", "plan", "booking order revised")
    reader = MemoryManager(db, scope="team:user", recall=True)
    assert len(reader.recent("pm")) == 8
    assert reader.session("s1")["content"] == "booking order revised"
    assert len(reader.search("pm", "booking order", session_id="current", limit=2)) == 2


@pytest.mark.parametrize("mixed", [False, True])
def test_concurrent_cold_start_creates_each_event_once(tmp_path, mixed):
    """Race WAL setup on an empty file, including legacy and scoped writers."""
    workers = 12
    db = tmp_path / "empty" / "history.db"
    start = Barrier(workers)

    def write(i):
        scope = "org:person" if mixed and i % 2 else None
        memory = MemoryManager(db, scope=scope)
        start.wait(timeout=10)
        memory.record_step(f"session-{i}", "pm", "plan", f"event-{i}")
        assert memory.session(f"session-{i}")["content"] == f"event-{i}"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(write, range(workers)))
    for scope in (None, "org:person"):
        events = MemoryManager(db, scope=scope).recent("pm")
        ids = [event["content"]["session_id"] for event in events]
        expected = [f"session-{i}" for i in range(workers) if bool(mixed and i % 2) == bool(scope)]
        assert sorted(ids) == sorted(expected)
    db.rename(db.with_suffix(".done"))  # No failed constructor left a handle open on Windows.


def handover(summary):
    return {"summary": summary, "confidence": 0.95, "source_agent": "pm", "target_agent": "dev"}


def test_semantic_gate_is_optional_and_fails_closed_on_bad_vectors():
    assert DriftDetector().check_handover(handover("Bananas"), reference="Refund")["passed"]
    gate = DriftDetector(semantic_threshold=0.2)
    assert gate.check_handover(handover("Review refund rules"), reference="Refund request")["passed"]
    assert not gate.check_handover(handover("Weather forecast"), reference="Refund request")["passed"]
    assert not gate.check_handover(handover("Weather forecast"))["passed"]

    class Invalid:
        model_id = "bad-encoder"
        def encode(self, text):
            return [float("nan")]

    failed = DriftDetector(semantic_threshold=0.2, embedder=Invalid())
    assert not failed.check_handover(handover("Review"), reference="Review")["passed"]


def test_local_model_paraphrases_and_persists_across_restarts(tmp_path):
    directory = os.getenv("JIG_TEST_EMBEDDING_DIR")
    if not directory:
        pytest.skip("Set JIG_TEST_EMBEDDING_DIR to a local MiniLM ONNX directory")
    from jig.orchestrator.semantic import OnnxEmbedder

    db = tmp_path / "history.db"
    encoder = OnnxEmbedder(directory)
    old = MemoryManager(db, scope="team:user", embedder=encoder, recall=True)
    old.record_step("s1", "pm", "review", "The car needs an engine repair.")
    old.record_step("s2", "pm", "review", "A chef makes delicious soup for dinner.")
    query = "Fixing a broken automobile"
    current = MemoryManager(db, scope="team:user", embedder=OnnxEmbedder(directory), recall=True)
    hits = current.search("pm", query, session_id="s3")
    assert hits[0]["session_id"] == "s1"
    gate = DriftDetector(semantic_threshold=0.3, embedder=encoder)
    assert gate.check_handover(handover(hits[0]["content"]), reference=query)["passed"]
    assert not gate.check_handover(handover("Preparing delicious soup"), reference=query)["passed"]
    assert not MemoryManager(db, scope="team:user", recall=True).search("pm", query, session_id="s3")


class LocalProvider:
    model_name = "local-fixture"

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def chat(self, messages, **options):
        self.calls.append((messages, options))
        return ModelResponse(content=self.reply, model=options["model"], usage={})


def test_sdk_flash_summary_retrieved_only_by_same_role_in_a_new_session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "events.db"
    agent = "Luyi14-code-review"
    worker = LocalProvider("The booking ticket number is blue, with sensitive internal details.")
    flash = LocalProvider("The booking ticket is blue.")
    memory = MemoryManager(db, scope="org:user", recall=True, auto_summary=True,
                           summary_gateway=ModelGateway(flash))
    app = Jig(provider=worker, memory=memory)
    assert app.run_skill(agent, "booking ticket", session_id="old").decisions == ["PIPELINE_COMPLETED"]
    assert len(flash.calls) == 1 and flash.calls[0][1]["model"] == settings.flash_model
    assert memory.session("old")["source"] == "flash"
    for principal, role, eligible in [
        ("org:other", agent, False), ("org:user", "Luyi14-pm-mentor", False),
        ("org:user", agent, True),
    ]:
        reader = MemoryManager(db, scope=principal, recall=True, read_only=True)
        app = Jig(provider=worker, memory=reader)
        assert app.run_skill(role, "booking ticket").decisions == ["PIPELINE_COMPLETED"]
        request = worker.calls[-1][0][-1]["content"]
        assert ("The booking ticket is blue." in request) is eligible
        assert "sensitive internal details" not in request
    assert len(flash.calls) == 1
    assert len(memory.recent(agent)) == 1


def test_sdk_semantic_rejection_stops_before_memory_or_dependent_model_calls(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    provider = LocalProvider("a football match")
    flash = LocalProvider("must never run")
    memory = MemoryManager(tmp_path / "history.db", scope="team:user", recall=True,
                           auto_summary=True, summary_gateway=ModelGateway(flash))
    app = Jig(provider=provider, memory=memory, drift=DriftDetector(semantic_threshold=0.25))
    result = app.run_result("airplane schedule")
    assert result.status == "failed" and result.completed_steps == ()
    assert len(provider.calls) == 1 and not flash.calls
    assert memory.session(result.session_id) is None


def test_explicit_loopback_model_summarizes_and_recalls(tmp_path, monkeypatch):
    """Exercise the Flash slot with a local model only. No DeepSeek requests."""
    directory = os.getenv("JIG_TEST_EMBEDDING_DIR")
    url = os.getenv("JIG_TEST_LOCAL_URL")
    if not directory or not url:
        pytest.skip("Set JIG_TEST_EMBEDDING_DIR and JIG_TEST_LOCAL_URL to run local inference")
    endpoint = urlsplit(url)
    assert endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "::1"}
    assert not endpoint.username and not endpoint.password and not endpoint.query and not endpoint.fragment
    assert endpoint.path.rstrip("/") == "/v1"
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.chdir(tmp_path)
    from jig.orchestrator.semantic import OnnxEmbedder

    model = os.getenv("JIG_TEST_LOCAL_MODEL", "Qwen2.5-0.5B-Instruct")
    monkeypatch.setattr(settings, "flash_model", model)
    backend = OpenAIProvider(api_key="", model=model, base_url=url)
    prompt = "Reply with just one short English sentence about a blue bicycle parked by a lake. No other text."
    response = backend.chat([{"role": "user", "content": prompt}], max_tokens=80, temperature=0)
    assert "bicycle" in response.content.lower() or "bike" in response.content.lower()
    encoder = OnnxEmbedder(directory)
    db = tmp_path / "history.db"
    memory = MemoryManager(db, scope="local:demo", recall=True, embedder=encoder,
                           auto_summary=True, summary_gateway=ModelGateway(backend))
    memory.record_step("first", "writer", "describe", response.content)
    reader = MemoryManager(db, scope="local:demo", recall=True, embedder=encoder, read_only=True)
    event = reader.session("first")
    assert event["source"] == "flash"
    query = "A bicycle near water"
    hits = reader.search("writer", query, session_id="second")
    assert hits and hits[0]["session_id"] == "first"
    assert DriftDetector(semantic_threshold=0.2, embedder=encoder).check_handover(
        handover(event["content"]), reference=query
    )["passed"]
