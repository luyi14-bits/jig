"""Fault injection for the private stdio channel. No real tools are called."""

import io
import json
import os
import unittest
from unittest.mock import Mock, patch

from jig_sdk import Action, Firewall, Grant, JigError, Tool

ACTION = {"tool": "draft", "resource": "posts/first", "args": {"value": 1}}
READY = {"v": 1, "seq": 1, "event": "result", "status": "ready", "version": "0.11.0"}
VALIDATE = {"v": 1, "seq": 2, "event": "validate", "action": ACTION}
EXECUTE = dict(VALIDATE, event="execute")
DONE = {"v": 1, "seq": 2, "event": "result", "status": "executed", "output": "ok"}
RULE = Grant("editor", "draft", "posts/first", "allow")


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

    def test_no_retry_after_dispatch(self):
        for last, expected in [(EXECUTE, "protocol_error"), (dict(DONE, output=42), "protocol_error"),
                               (b"", "unavailable")]:
            self.calls.clear()
            self.fail_closed(VALIDATE, EXECUTE, last, code=expected)
            self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
