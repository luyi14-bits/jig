"""These tests require a real matching JIG_SDK_HOST. Missing binaries fail the run."""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from jig_sdk import Action, Firewall, Grant, JigError, McpAdapter, McpRoute, Tool

ACTION = Action("draft", "posts/first", "hello")
REVIEW = Grant("editor", "draft", "posts/first")
ALLOW = Grant("editor", "draft", "posts/first", "allow")


class Integration(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.validations = []

    def host(self, rule=REVIEW, validate=None, execute=None, **options):
        def check(a):
            self.validations.append(a)
            return isinstance(a.args, str) and bool(a.args.strip())

        def run(a):
            self.calls.append(a.args)
            return a.args

        host = Firewall(roles=["editor", "reader"], grants=[rule],
                        tools={"draft": Tool(validate or check, execute or run)}, **options)
        self.addCleanup(host.close)
        return host

    def code(self, expected, function, *args):
        with self.assertRaises(JigError) as caught:
            function(*args)
        self.assertEqual(caught.exception.code, expected)
        self.assertEqual(str(caught.exception), expected)

    def test_allow_review_approve_once(self):
        h = self.host(ALLOW)
        a = h.bind("editor")
        self.assertEqual(a.submit("direct", ACTION).output, "hello")
        p = a.request_review("check", ACTION)
        self.assertEqual(p.status, "pending")
        review = h.review(p.ticket)
        self.assertEqual((review.role, review.request_id, review.revision, review.action),
                         ("editor", "check", 1, ACTION))
        self.assertEqual(h.pending(), [review])
        self.assertEqual(self.calls, ["hello"])
        self.assertEqual(h.approve(p.ticket).output, "hello")
        self.code("not_pending", h.approve, p.ticket)
        self.code("duplicate_request", a.submit, "check", ACTION)
        self.assertEqual(h.status("editor", "check"), "executed")
        self.assertEqual(len(self.validations), 3)
        self.assertEqual(self.calls, ["hello", "hello"])

    def test_denied_unknown_invalid(self):
        h = self.host()
        a = h.bind("editor")
        self.assertFalse(any(hasattr(a, method) for method in
                             ("approve", "reject", "review", "pending", "bind", "replace_policy")))
        self.code("unknown_role", h.bind, "admin")
        self.code("denied", h.bind("reader").submit, "x", ACTION)
        self.code("denied", a.submit, "x", Action("draft", "posts/first/child", "hi"))
        self.code("invalid_resource", a.submit, "x", Action("draft", "posts/../first", "hi"))
        self.code("unknown_tool", a.submit, "x", Action("other", "posts/first", "hi"))
        self.code("invalid_name", a.submit, "bad id", ACTION)
        self.assertEqual(self.validations, [])
        self.code("invalid_arguments", a.submit, "blank", Action("draft", "posts/first", " "))
        self.assertEqual(h.status("editor", "blank"), "failed")
        self.assertEqual(self.calls, [])

    def test_reject_cancel_and_revocation_have_zero_file_effects(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "post"
            h = self.host(execute=lambda a: path.write_text(a.args, encoding="utf8"))
            a = h.bind("editor")
            reject = a.submit("reject", ACTION)
            cancel = a.submit("cancel", ACTION)
            revoke = a.submit("revoke", ACTION)
            self.assertFalse(path.exists())
            self.assertEqual(h.reject(reject.ticket).status, "rejected")
            self.code("no_such_request", h.bind("reader").cancel, "cancel")
            self.assertEqual(a.cancel("cancel").status, "cancelled")
            h.replace_policy([ALLOW])
            self.assertEqual(h.pending(), [])
            for pending, key, state in [(reject, "reject", "rejected"),
                                        (cancel, "cancel", "cancelled"),
                                        (revoke, "revoke", "revoked")]:
                self.code("not_pending", h.approve, pending.ticket)
                self.assertEqual(h.status("editor", key), state)
            self.assertFalse(path.exists())
            a.submit("write", ACTION)
            self.assertEqual(path.read_text(encoding="utf8"), "hello")

    def test_defensive_snapshots(self):
        h = self.host(validate=lambda _: True)
        obj = {"name": ["🍊", True, None, 123, 0.125]}
        original = {"name": list(obj["name"])}
        result = h.bind("editor").submit("x", Action("draft", "posts/first", obj))
        obj["name"].append("caller")
        h.review(result.ticket).action.args["name"].append("review")
        h.pending()[0].action.args.clear()
        self.assertEqual(h.approve(result.ticket).output, original)
        self.assertEqual(self.calls, [original])

    def test_validator_side_effect_and_non_boolean(self):
        def mutate(action):
            action.args["evil"] = True
            return True

        for check in (mutate, lambda _: 1, lambda _: 1 / 0):
            a = self.host(ALLOW, validate=check).bind("editor")
            self.code("invalid_arguments", a.submit, "x", Action("draft", "posts/first", {}))
        self.assertEqual(self.calls, [])

    def test_revalidate_and_handler_failures(self):
        checks = iter([True, False])
        h = self.host(validate=lambda _: next(checks))
        item = h.bind("editor").submit("x", ACTION)
        self.code("invalid_arguments", h.approve, item.ticket)
        self.code("not_pending", h.approve, item.ticket)
        self.assertEqual(self.calls, [])
        for callback in (lambda _: 1 / 0, lambda _: object(), lambda _: "x" * 1100000):
            h = self.host(ALLOW, execute=callback)
            a = h.bind("editor")
            self.code("tool_failed", a.submit, "x", ACTION)
            self.code("duplicate_request", a.submit, "x", ACTION)
            self.assertEqual(h.status("editor", "x"), "failed")

    def test_receipts_capacity_and_duplicate_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            h = self.host(ALLOW, receipt_dir=directory, capacity=1)
            h.bind("editor").submit("once", ACTION)
            self.code("capacity_exceeded", h.bind("editor").submit, "more", ACTION)
            h.close()
            restored = self.host(ALLOW, receipt_dir=directory)
            self.code("duplicate_request", restored.bind("editor").submit, "once", ACTION)
            self.code("duplicate_grant", restored.replace_policy, [ALLOW, ALLOW])
            restored.bind("editor").submit("another", ACTION)
            self.assertEqual(self.calls, ["hello", "hello"])

    def test_concurrent_submissions_and_approvals(self):
        h = self.host()
        a = h.bind("editor")

        def attempt(fn, *args):
            try:
                return fn(*args).status
            except JigError as error:
                return error.code

        with ThreadPoolExecutor(8) as pool:
            rows = list(pool.map(lambda _: attempt(a.submit, "x", ACTION), range(12)))
            self.assertCountEqual(rows, ["pending"] + ["duplicate_request"] * 11)
            ticket = h.pending()[0].ticket
            rows = list(pool.map(lambda _: attempt(h.approve, ticket), range(12)))
            self.assertCountEqual(rows, ["executed"] + ["not_pending"] * 11)
        self.assertEqual(self.calls, ["hello"])

    def test_no_recursive_dispatch(self):
        def run(action):
            self.calls.append(action.args)
            self.code("unavailable", a.submit, "inner", action)
            return "ok"

        a = self.host(ALLOW, execute=run).bind("editor")
        self.assertEqual(a.submit("outer", ACTION).output, "ok")
        self.assertEqual(self.calls, ["hello"])

    def test_dead_child_never_falls_back_or_restarts(self):
        h = self.host(ALLOW)
        a = h.bind("editor")
        child = h._channel.child
        child.kill()
        child.wait(5)
        self.code("unavailable", a.submit, "x", ACTION)
        self.code("unavailable", a.submit, "retry", ACTION)
        self.assertIs(h._channel.child, child)
        self.assertEqual(self.calls, [])

    def test_disconnect_during_validation(self):
        def validate(action):
            h._channel.child.kill()
            h._channel.child.wait(5)
            return True

        h = self.host(ALLOW, validate=validate)
        self.code("unavailable", h.bind("editor").submit, "x", ACTION)
        self.assertEqual(self.calls, [])

    def test_json_bounds_and_safe_integers(self):
        h = self.host(ALLOW, validate=lambda _: True)
        a = h.bind("editor")
        for invalid in (float("inf"), float("nan"), 2**53, -(2**53), {1: "n"}, (), "\ud800"):
            self.code("invalid_arguments", a.submit, "x", Action("draft", "posts/first", invalid))
        for size in (270000, 1100000):
            self.code("too_large", a.submit, "x", Action("draft", "posts/first", "x" * size))
        self.assertEqual(self.calls, [])
        self.assertEqual(a.submit("x", Action("draft", "posts/first", 2**53 - 1)).output, 2**53 - 1)

    def test_mcp_routes_fixed_resource_no_raw_fallback(self):
        h = self.host(validate=lambda a: set(a.args) == {"text"})
        routes = {"save": McpRoute("draft", "posts/first")}
        adapter = McpAdapter(h.bind("editor"), routes)
        routes.clear()
        data = {"name": "save", "arguments": {"text": "approved"}}
        self.code("unknown_tool", adapter.dispatch, "x", "tools/list", data)
        self.code("unknown_tool", adapter.dispatch, "x", "tools/call", {"name": "delete"})
        self.code("invalid_arguments", adapter.dispatch, "x", "tools/call", dict(data, role="admin"))
        self.code("invalid_arguments", adapter.dispatch, "bad", "tools/call",
                  {"name": "save", "arguments": {"text": "hi", "resource": "other"}})
        p = adapter.dispatch("x", "tools/call", data)
        self.assertEqual(self.calls, [])
        self.assertEqual(h.review(p.ticket).action.resource, "posts/first")
        h.approve(p.ticket)
        self.assertEqual(self.calls, [{"text": "approved"}])

    def test_deep_arguments_can_still_be_reviewed(self):
        h = self.host(validate=lambda _: True)
        a = h.bind("editor")
        nested = "ok"
        for _ in range(98):
            nested = [nested]
        p = a.submit("deep", Action("draft", "posts/first", nested))
        self.assertEqual(h.pending(), [h.review(p.ticket)])
        self.assertEqual(h.approve(p.ticket).output, nested)
        self.code("invalid_arguments", a.submit, "deeper", Action("draft", "posts/first", [nested]))
        self.assertEqual(h.pending(), [])

    def test_explicit_executable_and_bad_paths(self):
        h = self.host(host_path=Path(os.environ["JIG_SDK_HOST"]))
        h.close()
        self.code("unavailable", h.bind, "editor")
        for path in ("jig-sdk-host", "relative/jig-sdk-host.exe"):
            with self.assertRaisesRegex(JigError, "^unavailable$"):
                self.host(host_path=path)


if __name__ == "__main__":
    unittest.main()
