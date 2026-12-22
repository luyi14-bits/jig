"""Fault injection for the private stdio channel. No real tools are called."""

import io
import json
import os
import unittest
from unittest.mock import Mock, patch

from jig_sdk import Action, Capabilities, Firewall, Grant, JigError, Tool

ACTION = {"tool": "draft", "resource": "posts/first", "args": {"value": 1}}
READY = {"v": 1, "seq": 1, "event": "result", "status": "ready", "version": "0.12.0"}
VALIDATE = {"v": 1, "seq": 2, "event": "validate", "action": ACTION}
EXECUTE = dict(VALIDATE, event="execute")
DONE = {"v": 1, "seq": 2, "event": "result", "status": "executed", "output": "ok"}
RULE = Grant("editor", "draft", "posts/first", "allow")
SCRIPT = os.path.abspath("example.py")
ITEM = {"role": "editor", "request_id": "one", "ticket": "t", "revision": 1, "action": ACTION}
ISOLATED = {"v": 1, "seq": 2, "event": "result", "status": "isolated",
            "isolation": "windows-lpac", "requests": 1, "exit_code": 0, "reviews": [ITEM]}


def line(frame):
    return frame if isinstance(frame, bytes) else json.dumps(frame).encode() + b"\n"


class Protocol(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def make(self, *frames, rule=RULE, ready=READY, validate=lambda _: True, output="ok"):
        proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b"".join(map(line, [ready, *frames]))))
        proc.poll.return_value = None

        def execute(action):
            self.calls.append(action)
            return output

        with patch("jig_sdk._wire.subprocess.Popen", return_value=proc):
            host = Firewall(roles=["editor"], tools={"draft": Tool(validate, execute)},
                            grants=[rule], host_path=os.path.abspath("host.exe"))
        self.addCleanup(host.close)
        return host

    def fail_closed(self, *frames, code="protocol_error", **options):
        h = self.make(*frames, **options)
        a = h.bind("editor")
        with self.assertRaisesRegex(JigError, "^" + code + "$"):
            a.submit("once", Action(**ACTION))
        with self.assertRaisesRegex(JigError, "^unavailable$"):
            a.submit("again", Action(**ACTION))

    def test_handshake_version(self):
        for invalid in (dict(READY, version="0.10.0"), dict(READY, seq=True), dict(READY, extra=1)):
            with self.assertRaisesRegex(JigError, "^protocol_error$"):
                self.make(ready=invalid)

    def test_frame_integrity(self):
        for malformed in (
            b"\xff\n", b"{", b'{"seq":2,"seq":2}\n', b'{"number":NaN}\n',
            b'{"number":1e500}\n', dict(VALIDATE, seq=1), dict(VALIDATE, v=True),
            dict(VALIDATE, event="run"), dict(VALIDATE, context={}), DONE,
            {"v": 1, "seq": 2, "event": "error", "code": "echo_raw_secret"},
        ):
            with self.subTest(frame=malformed):
                self.fail_closed(malformed)
        self.fail_closed(b"", code="unavailable")
        with patch("jig_sdk._wire.MAX_RECV", 200):
            self.fail_closed(b" " * 200 + b"\n")
        self.assertEqual(self.calls, [])

    def test_missing_or_changed_validation(self):
        self.fail_closed(EXECUTE)
        self.fail_closed(VALIDATE, VALIDATE)
        self.fail_closed(VALIDATE, EXECUTE, validate=lambda _: False)
        for change in ({"tool": "other"}, {"resource": "posts/other"},
                       {"args": {"value": True}}, {"args": {"value": 1.0}}):
            altered = dict(ACTION, **change)
            self.fail_closed(dict(VALIDATE, action=altered))
            self.fail_closed(VALIDATE, dict(EXECUTE, action=altered))
        self.assertEqual(self.calls, [])

    def test_unapproved_or_ungranted_callback(self):
        self.fail_closed(VALIDATE, EXECUTE, rule=Grant("editor", "draft", "posts/first"))
        self.fail_closed(VALIDATE, EXECUTE, rule=Grant("editor", "draft", "posts/other", "allow"))
        self.assertEqual(self.calls, [])

    def test_changed_approval_payload(self):
        changed = dict(ACTION, args={"value": 42})
        h = self.make(VALIDATE, {"v": 1, "seq": 2, "event": "result", "status": "pending",
                                 "ticket": "ticket"}, dict(VALIDATE, seq=3, action=changed),
                      rule=Grant("editor", "draft", "posts/first"))
        pending = h.bind("editor").submit("x", Action(**ACTION))
        with self.assertRaisesRegex(JigError, "^protocol_error$"):
            h.approve(pending.ticket)
        self.assertEqual(self.calls, [])

    def test_stale_revision_or_expired_ticket(self):
        pending = {"v": 1, "seq": 2, "event": "result", "status": "pending", "ticket": "t"}
        item = {"role": "editor", "request_id": "x", "action": ACTION, "ticket": "t", "revision": 2}
        listing = {"v": 1, "seq": 3, "event": "result", "status": "pending_list", "reviews": [item]}
        rule = Grant("editor", "draft", "posts/first")
        h = self.make(VALIDATE, pending, listing, rule=rule)
        h.bind("editor").submit("x", Action(**ACTION))
        with self.assertRaisesRegex(JigError, "^protocol_error$"):
            h.pending()
        h = self.make(VALIDATE, pending, dict(listing, reviews=[]), dict(VALIDATE, seq=4), rule=rule)
        h.bind("editor").submit("x", Action(**ACTION))
        self.assertEqual(h.pending(), [])
        with self.assertRaisesRegex(JigError, "^protocol_error$"):
            h.approve("t")
        self.assertEqual(self.calls, [])

    def test_error_after_dispatch_must_match_callback_failure(self):
        error = {"v": 1, "seq": 2, "event": "error", "code": "denied"}
        for output, code in [("ok", "denied"), ("ok", "tool_failed"),
                             (None, "denied"), (None, "tool_failed"), (object(), "denied")]:
            with self.subTest(output=output, code=code):
                self.calls.clear()
                self.fail_closed(VALIDATE, EXECUTE, dict(error, code=code), output=output)
                self.assertEqual(len(self.calls), 1)

        self.fail_closed(dict(error, code="tool_failed"))
        failed = self.make(VALIDATE, EXECUTE, dict(error, code="tool_failed"), output=object())
        with self.assertRaisesRegex(JigError, "^tool_failed$"):
            failed.bind("editor").submit("x", Action(**ACTION))
        success = self.make(VALIDATE, EXECUTE, dict(DONE, output=None), output=None)
        done = success.bind("editor").submit("x", Action(**ACTION))
        self.assertEqual(done.status, "executed")
        self.assertIsNone(done.output)

    def test_capabilities_never_accept_unsupported_claims(self):
        response = {"v": 1, "seq": 2, "event": "result", "status": "capabilities",
                    "backend": "unsupported", "runtimes": []}
        self.assertEqual(self.make(response).capabilities(), Capabilities("unsupported", ()))
        for frame in (dict(response, runtimes=["python"]), dict(response, backend="windows-lpac"),
                      dict(response, backend="unknown"), dict(response, extra=True), EXECUTE):
            with self.subTest(frame=frame), self.assertRaisesRegex(JigError, "^protocol_error$"):
                self.make(frame).capabilities()

    def test_guests_never_dispatch_and_cannot_invent_a_ticket(self):
        second = dict(ITEM, request_id="two", ticket="s")
        for frames in (
            [EXECUTE], [VALIDATE, EXECUTE], [VALIDATE, DONE], [ISOLATED],
            [dict(VALIDATE, action=dict(ACTION, resource="wrong"))],
            [dict(VALIDATE, action=dict(ACTION, extra="x"))],
            [VALIDATE, dict(ISOLATED, exit_code=True)],
            [VALIDATE, dict(ISOLATED, exit_code=2**32)],
            [VALIDATE, dict(ISOLATED, requests=0)],
            [VALIDATE, dict(ISOLATED, requests=129)],
            [VALIDATE, dict(ISOLATED, isolation="unsandboxed")],
            [VALIDATE, dict(ISOLATED, extra=True)],
            [VALIDATE, dict(ISOLATED, requests=2, reviews=[ITEM, second])],
            [VALIDATE, VALIDATE, dict(ISOLATED, requests=2, reviews=[ITEM, dict(second, ticket="t")])],
            [VALIDATE, VALIDATE, dict(ISOLATED, requests=2, reviews=[ITEM, dict(second, request_id="one")])],
            [VALIDATE] * 129,
        ):
            with self.subTest(last=frames[-1]):
                h = self.make(*frames)
                with self.assertRaisesRegex(JigError, "^protocol_error$"):
                    h.run_isolated("editor", SCRIPT)
                with self.assertRaisesRegex(JigError, "^unavailable$"):
                    h.pending()
        self.assertEqual(self.calls, [])

    def test_substituted_guest_review_closes_channel(self):
        for changes in (
            {"role": "reader"}, {"request_id": "../bad"}, {"ticket": ""}, {"revision": 2},
            {"revision": True}, {"extra": "x"}, {"action": dict(ACTION, args={"value": True})},
            {"action": dict(ACTION, resource="posts/other")},
        ):
            with self.subTest(changes=changes):
                h = self.make(VALIDATE, dict(ISOLATED, reviews=[dict(ITEM, **changes)]))
                with self.assertRaisesRegex(JigError, "^protocol_error$"):
                    h.run_isolated("editor", SCRIPT)
        self.assertEqual(self.calls, [])

    def test_multiple_proposals_require_independent_successful_validation(self):
        item2 = dict(ITEM, request_id="two", ticket="s", action=dict(ACTION, args="other"))
        validate2 = dict(VALIDATE, action=item2["action"])
        batch = dict(ISOLATED, requests=2, reviews=[item2, ITEM])
        h = self.make(VALIDATE, validate2, batch,
                      dict(VALIDATE, seq=3), dict(EXECUTE, seq=3), dict(DONE, seq=3))
        report = h.run_isolated("editor", SCRIPT)
        self.assertEqual([r.ticket for r in report.reviews], ["s", "t"])
        self.assertFalse(self.calls)
        self.assertEqual(h.approve("t").output, "ok")
        self.assertEqual(len(self.calls), 1)
        for validator in (lambda a: False, lambda a: a.args.update(value=2) or True):
            h = self.make(VALIDATE, ISOLATED, validate=validator)
            with self.assertRaisesRegex(JigError, "^protocol_error$"):
                h.run_isolated("editor", SCRIPT)

    def test_new_batch_must_not_overwrite_pending_review(self):
        prior = {"v": 1, "seq": 2, "event": "result", "status": "pending", "ticket": "t"}
        for changes in ({"ticket": "t", "request_id": "fresh"},
                        {"ticket": "new", "request_id": "one"}):
            h = self.make(VALIDATE, prior, dict(VALIDATE, seq=3),
                          dict(ISOLATED, seq=3, reviews=[dict(ITEM, **changes)]))
            h.bind("editor").request_review("one", Action(**ACTION))
            with self.assertRaisesRegex(JigError, "^protocol_error$"):
                h.run_isolated("editor", SCRIPT)
        self.assertFalse(self.calls)

    def test_launch_timeout_budget_is_local_to_one_operation(self):
        h = self.make(dict(ISOLATED, requests=0, reviews=[]),
                      {"v": 1, "seq": 3, "event": "result", "status": "pending_list", "reviews": []})
        with patch("jig_sdk._wire.threading.Timer") as timer:
            h.run_isolated("editor", SCRIPT, timeout_secs=600)
            h.pending()
            self.assertGreater(timer.call_args_list[0].args[0], 600)
            self.assertEqual(timer.call_args_list[1].args[0], 30)

    def test_no_retry_after_dispatch(self):
        for last, expected in [(EXECUTE, "protocol_error"), (dict(DONE, output=42), "protocol_error"),
                               (b"", "unavailable")]:
            self.calls.clear()
            self.fail_closed(VALIDATE, EXECUTE, last, code=expected)
            self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
