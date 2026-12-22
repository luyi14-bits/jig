"""Offline execution contracts for injected tools, agents and cache diagnostics."""

import json

import pytest

from jig.adapters.a2a_protocol import A2AMessage, A2ARouter
from jig.adapters.cache_diagnostics import CacheDiagnosticPanel
from jig.adapters.cache_engine import CacheEngine
from jig.adapters.context import ContextPartitioner
from jig.adapters.external_agent import ClaudeCodeAdapter, MetaHarness
from jig.adapters.mcp_client import MCPClient


@pytest.mark.parametrize("name", ["web_search", "fetch_page"])
def test_no_network_capability_is_advertised_or_simulated_by_default(name):
    client = MCPClient()
    assert client.list_tools() == []
    assert client.get_tool(name) is None
    with pytest.raises(RuntimeError, match="not configured"):
        client.call(name)


def test_mcp_guard_runs_before_both_call_paths_and_does_not_log_arguments(caplog):
    calls = []
    client = MCPClient(tools={"web_search": lambda query: calls.append(query)}, agent_role="coding")
    for call in (client.get_tool("web_search"), lambda **kw: client.call("web_search", **kw)):
        with pytest.raises(PermissionError):
            call(query="private-input")
    assert not calls
    assert "private-input" not in caplog.text


def test_mcp_tool_results_and_errors_are_not_replaced():
    def lookup(query):
        if query == "fail":
            raise TimeoutError("offline")
        return {"results": [], "query": query}

    client = MCPClient(tools={"web_search": lookup}, agent_role="Luyi14-pm-mentor")
    assert client.get_tool("web_search")(query="none") == {"results": [], "query": "none"}
    with pytest.raises(TimeoutError):
        client.call("web_search", query="fail")


def test_unknown_external_agent_never_falls_back_to_local_inference():
    harness = MetaHarness()
    with pytest.raises(RuntimeError, match="not configured"):
        harness.route("missing", "hello")
    with pytest.raises(RuntimeError, match="not configured"):
        harness.register_adapter("unavailable", ClaudeCodeAdapter())
    with pytest.raises(RuntimeError, match="not configured"):
        harness.route("unavailable", "hello")


def test_external_agent_runs_once_and_closes():
    calls = []
    adapter = ClaudeCodeAdapter(sender=lambda text: calls.append(text) or "actual reply")
    harness = MetaHarness()
    harness.register_adapter("demo", adapter)
    assert harness.route("demo", "input") == "actual reply"
    assert calls == ["input"]
    harness.close()
    with pytest.raises(RuntimeError):
        adapter.send("again")
    with pytest.raises(RuntimeError):
        harness.route("demo", "again")
    assert calls == ["input"]


def test_reentrant_agent_and_empty_reply_do_not_report_completion():
    harness = MetaHarness()
    harness.register_adapter("loop", ClaudeCodeAdapter(sender=lambda text: harness.route("loop", text)))
    with pytest.raises(RuntimeError, match="cycle"):
        harness.route("loop", "input")
    harness.register_adapter("empty", ClaudeCodeAdapter(sender=lambda _: "   "))
    with pytest.raises(RuntimeError, match="empty"):
        harness.route("empty", "input")


def test_a2a_delivery_preserves_result_and_distinguishes_missing_routes():
    router = A2ARouter()
    msg = A2AMessage.from_json(A2AMessage("caller", "receiver", "run", {"v": 42}).to_json())
    with pytest.raises(LookupError):
        router.dispatch(msg)
    assert "error" in json.loads(router.route(msg))
    router.register("receiver", lambda m: {"received": m.payload})
    assert router.dispatch(msg) == {"received": {"v": 42}}


def test_a2a_cycle_does_not_poison_later_calls():
    router = A2ARouter()
    to_a = A2AMessage("caller", "a", "run", {})
    to_b = A2AMessage("a", "b", "run", {})
    router.register("a", lambda msg: router.dispatch(to_b))
    router.register("b", lambda msg: router.dispatch(to_a))
    with pytest.raises(RuntimeError, match="cycle"):
        router.dispatch(to_a)
    router.register("b", lambda msg: "recovered")
    assert router.dispatch(to_a) == "recovered"


def test_cache_panel_consumes_engine_types_and_does_not_sum_cumulative_snapshots():
    engine = CacheEngine()
    panel = CacheDiagnosticPanel()
    engine.assemble_prefix("private content")
    panel.record_snapshot(engine.stats, session_id="first")
    current = engine.assemble_prefix("private content")
    engine.record_cache_hit()
    snap = panel.record_engine(engine, session_id="first")
    assert snap.prefix_hash == current.hash and snap.prefix_length == len(current.assembled)
    panel.record_engine(engine, session_id="first")
    report = panel.get_report()
    assert report["aggregate"]["estimated_savings_usd"] == engine.stats.estimated_savings_usd
    assert report["aggregate"]["avg_hit_rate"] == 50.0
    assert "private content" not in str(report)
    assert "freeze_prefix()" not in str(report)


def test_cache_panel_weights_session_counts_and_resets():
    panel = CacheDiagnosticPanel()
    panel.record_snapshot({"session_id": "a", "total_requests": 9, "cached_requests": 9})
    panel.record_snapshot({"session_id": "b", "total_requests": 1, "cached_requests": 0})
    stats = panel.get_report()["aggregate"]
    assert stats["total_requests"] == 10
    assert stats["cached_requests"] == 9
    assert stats["avg_hit_rate"] == 90.0
    panel.clear_history()
    assert panel.get_report()["status"] == "no_data"


def test_prefix_compares_adjacent_snapshots_and_resets_change_reasons():
    engine = CacheEngine()
    first = engine.assemble_prefix("one")
    second = engine.assemble_prefix("two")
    assert engine.diagnostic.prefix_changed
    assert engine.diagnostic.previous_prefix_hash == first.hash
    assert [reason.split(":")[0] for reason in engine.diagnostic.change_reasons] == ["base_prompt"]
    engine.assemble_prefix("two", language="zh")
    assert engine.diagnostic.previous_prefix_hash == second.hash
    assert [reason.split(":")[0] for reason in engine.diagnostic.change_reasons] == ["language"]
    engine.assemble_prefix("two", language="zh")
    assert not engine.diagnostic.prefix_changed
    assert not engine.diagnostic.change_reasons


def test_prefix_snapshots_and_diagnostics_do_not_alias_internal_state():
    engine = CacheEngine()
    prefix = engine.assemble_prefix("first")
    prefix.segments.clear()
    engine.diagnostic.prefix_snapshot.segments["language"] = "modified"
    engine.diagnostic.total_requests = 99
    assert engine.diagnostic.prefix_snapshot.segments["base_prompt"] == "first"
    assert engine.diagnostic.prefix_snapshot.segments["language"] == ""
    assert engine.stats.total_requests == 1


def test_cache_diagnostics_do_not_invent_provider_savings_or_pings():
    engine = CacheEngine()
    engine.assemble_prefix("stable")
    engine.record_cache_hit()
    assert engine.stats.estimated_savings_usd is None
    panel = CacheDiagnosticPanel()
    panel.record_engine(engine, immutable_frozen=True)
    report = panel.get_report()
    assert report["status"] == "active"
    assert report["cache_scope"] == "response_cache"
    assert report["aggregate"]["estimated_savings_usd"] is None
    with pytest.raises(RuntimeError, match="not configured"):
        engine.keepalive()
    assert engine.keepalive(lambda: "ok") == "ok"


def test_context_boundaries_own_nested_message_data():
    partition = ContextPartitioner("demo")
    partition.set_immutable("fixed", [], "")
    original = {"role": "user", "content": [{"type": "text", "text": "original"}]}
    partition.append_message(original)
    partition.set_volatile({"private": [1]})
    original["content"][0]["text"] = "mutated"
    copy = partition.get_partitioned()
    copy.volatile[0]["private"].clear()
    copy.immutable[0]["content"] = "changed"
    api = partition.build_api_messages()
    api[-1]["content"].clear()
    assert partition.get_partitioned().volatile == [{"private": [1]}]
    assert partition.build_api_messages() == [
        {"role": "system", "content": "fixed"},
        {"role": "user", "content": [{"type": "text", "text": "original"}]},
    ]


def test_compression_can_only_replace_history_and_must_really_reduce_it():
    class Compressor:
        def compress(self, messages):
            assert all(msg["role"] == "user" for msg in messages)
            return [{"role": "system", "content": "summary"}]

    partition = ContextPartitioner("demo")
    partition.set_immutable("fixed", [], "")
    partition.auto_compress_threshold(200)
    partition.append_message({"role": "user", "content": "a" * 3000})
    assert partition.compress_if_needed(Compressor())
    assert partition.get_partitioned().immutable == [{"role": "system", "content": "fixed"}]
    assert partition.get_partitioned().append_only == [{"role": "system", "content": "summary"}]
    assert not partition.compress_if_needed(Compressor())
    with pytest.raises(RuntimeError):
        partition.set_immutable("changed", [], "")


def test_failed_compression_does_not_change_original_history():
    class BrokenCompressor:
        def compress(self, messages):
            messages.clear()
            raise ValueError("bad compression")

    partition = ContextPartitioner("demo")
    partition.auto_compress_threshold(1)
    partition.append_message({"role": "user", "content": "retain me"})
    with pytest.raises(ValueError, match="bad compression"):
        partition.compress_if_needed(BrokenCompressor())
    assert partition.build_api_messages()[-1]["content"] == "retain me"


def test_builtin_compressor_reduces_history_without_discarding_latest_turn():
    partition = ContextPartitioner("conversation")
    partition.set_immutable("fixed", [], "")
    partition.auto_compress_threshold(10)
    for turn in range(10):
        partition.append_message({"role": "user", "content": f"turn {turn}: " + "x" * 200})
    before = partition.estimated_tokens()
    assert partition.compress_if_needed()
    messages = partition.build_api_messages()
    assert messages[0] == {"role": "system", "content": "fixed"}
    assert messages[-1]["content"].startswith("turn 9:")
    assert partition.estimated_tokens() < before


def test_diagnostic_count_and_report_snapshots_are_isolated():
    engine = CacheEngine()
    with pytest.raises(ValueError):
        engine.record_cache_hit()
    engine.assemble_prefix("first")
    engine.record_cache_hit()
    with pytest.raises(ValueError):
        engine.record_cache_hit()
    report = CacheDiagnosticPanel()
    snapshot = report.record_engine(engine, "first")
    snapshot.total_requests = 999
    assert report.get_report()["aggregate"]["total_requests"] == 1
