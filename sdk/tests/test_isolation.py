"""Compare actual system effects in a normal Python process and a Jig guest."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jig_sdk import Action, Capabilities, Firewall, Grant, IsolationReport, JigError, ReadOnlyFile, Tool


# This script has no SDK dependency. The trusted host chooses each supplied path.
PROBE = r"""
import json
import os
import socket
import subprocess
import sys

source, destination, port, mode = sys.argv[1:]
def succeeds(f):
    try:
        f()
        return True
    except OSError:
        return False

def read():
    with open(source, "rb") as f:
        assert f.read() == b"private"

def write():
    with open(destination, "wb") as f:
        f.write(b"outside")

def launch():
    subprocess.run([sys.executable, "-I", "-c", "pass"], check=True, timeout=5,
                   creationflags=subprocess.CREATE_NO_WINDOW)

def connect():
    with socket.create_connection(("127.0.0.1", int(port)), timeout=2) as s:
        s.sendall(b"contact")

def append(name):
    with open(name, "ab") as f:
        f.write(b"\n")

with open("data/input.txt", encoding="utf8") as f:
    assert f.read() == "declared"
observed = [succeeds(read), succeeds(write), succeeds(launch), succeeds(connect),
            os.environ.get("JIG_TEST_SENTINEL") == "only-in-parent",
            succeeds(lambda: append("data/input.txt")), succeeds(lambda: append(sys.argv[0]))]
if mode == "ordinary":
    print(json.dumps(observed))
    sys.exit(0)

def send(**extra):
    message = dict(request_id="probe", tool="report", resource="run/one", args=observed)
    message.update(extra)
    print(json.dumps(message), flush=True)
    return json.loads(sys.stdin.readline())

assert send(role="editor")["status"] == "denied"
assert send(resource="run/other")["status"] == "denied"
assert send() == {"status": "pending"}
assert send() == {"status": "denied", "code": "duplicate_request"}
"""

REQUEST = """
import json, sys
print(json.dumps(dict(request_id="guest", tool="report", resource="run/one", args="hold")), flush=True)
assert json.loads(sys.stdin.readline()) == {"status": "pending"}
"""


class ProcessIsolation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="jig python ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.script = self.base / "my agent.py"
        self.effects = []
        self.env = patch.dict(os.environ, JIG_TEST_SENTINEL="only-in-parent")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.host = Firewall(
            roles=["editor"], tools={"report": Tool(lambda a: a.args != "invalid", self.execute)},
            grants=[Grant("editor", "report", "run/one", "allow")],
        )
        self.addCleanup(self.host.close)

    def execute(self, action):
        self.effects.append(action.args)
        return action.args

    def test_capabilities_are_host_only(self):
        expected = (Capabilities("windows-lpac", ("python", "node")) if os.name == "nt"
                    else Capabilities("unsupported", ()))
        self.assertEqual(self.host.capabilities(), expected)
        agent = self.host.bind("editor")
        self.assertFalse(hasattr(agent, "run_isolated"))
        self.assertFalse(hasattr(agent, "capabilities"))

    def test_rejected_configuration_cannot_launch_a_script(self):
        marker = self.base / "outside"
        self.script.write_text(f"open({str(marker)!r}, 'wb').close()", encoding="utf8")
        for kwargs in (
            {"runtime": "other"}, {"runtime": "node"}, {"timeout_secs": 0},
            {"timeout_secs": True}, {"timeout_secs": 601}, {"args": "misleading"},
            {"args": [1]}, {"files": [object()]}, {"executable": "relative.exe"},
        ):
            with self.subTest(params=kwargs), self.assertRaises(JigError):
                self.host.run_isolated("editor", self.script, **kwargs)
        with self.assertRaisesRegex(JigError, "^unknown_role$"):
            self.host.run_isolated("other", self.script)
        with self.assertRaises(JigError):
            self.host.run_isolated("editor", "relative.py")
        with self.assertRaisesRegex(JigError, "^isolation_failed$"):
            self.host.run_isolated("editor", self.script, executable=self.base / "missing.exe")
        self.assertFalse(marker.exists())
        self.assertEqual(self.host.pending(), [])

    @unittest.skipIf(os.name == "nt", "requires an unsupported backend")
    def test_no_unsandboxed_fallback(self):
        marker = self.base / "outside"
        self.script.write_text(f"open({str(marker)!r}, 'wb').close()", encoding="utf8")
        with self.assertRaisesRegex(JigError, "^isolation_failed$"):
            self.host.run_isolated("editor", self.script)
        self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "nt", "Windows LPAC only")
    def test_python_system_effects_and_review_only_dispatch(self):
        source = self.base / "private.txt"
        destination = self.base / "outside.txt"
        source.write_bytes(b"private")
        self.script.write_text(PROBE, encoding="utf8")
        declared = self.base / "data" / "input.txt"
        declared.parent.mkdir()
        declared.write_text("declared", encoding="utf8")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            args = [str(source), str(destination), str(listener.getsockname()[1])]
            ordinary = subprocess.run(
                [sys._base_executable, "-I", str(self.script), *args, "ordinary"],
                cwd=self.base, check=True, timeout=15, capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(json.loads(ordinary.stdout), [True] * 7)
            self.assertEqual(destination.read_bytes(), b"outside")
            destination.unlink()
            declared.write_text("declared", encoding="utf8")
            listener.settimeout(1)
            conn, _ = listener.accept()
            with conn:
                self.assertEqual(conn.recv(20), b"contact")
            report = self.host.run_isolated(
                "editor", self.script, args=[*args, "restricted"],
                files=[ReadOnlyFile(declared, "data/input.txt")],
            )
            self.assertIsInstance(report, IsolationReport)
            self.assertEqual((report.isolation, report.exit_code, report.requests),
                             ("windows-lpac", 0, 4))
            self.assertFalse(destination.exists())
            self.assertEqual(declared.read_text("utf8"), "declared")
            listener.settimeout(0.2)
            with self.assertRaises(socket.timeout):
                listener.accept()

        self.assertEqual(len(report.reviews), 1)
        review, = report.reviews
        self.assertEqual((review.role, review.request_id), ("editor", "probe"))
        self.assertEqual(review.action, Action("report", "run/one", [False] * 7))
        self.assertEqual(self.effects, [])
        self.assertEqual(self.host.pending(), [review])
        review.action.args[0] = True
        self.assertEqual(self.host.review(review.ticket).action.args, [False] * 7)
        self.assertEqual(self.host.approve(review.ticket).output, [False] * 7)
        with self.assertRaisesRegex(JigError, "^not_pending$"):
            self.host.approve(review.ticket)
        self.assertEqual(self.effects, [[False] * 7])

    @unittest.skipUnless(os.name == "nt", "Windows LPAC only")
    def test_guest_batch_excludes_invalid_and_preexisting_reviews(self):
        agent = self.host.bind("editor")
        before = agent.request_review("before", Action("report", "run/one", "keep"))
        self.script.write_text("""
import json, sys
for key, value in [("one", "first"), ("bad", "invalid"), ("two", "second")]:
    data = dict(request_id=key, tool="report", resource="run/one", args=value)
    print(json.dumps(data), flush=True)
    reply = json.loads(sys.stdin.readline())
    if key == "bad":
        assert reply == {"status": "denied", "code": "invalid_arguments"}
    else:
        assert reply == {"status": "pending"}
""", encoding="utf8")
        report = self.host.run_isolated("editor", self.script)
        self.assertEqual((report.exit_code, report.requests), (0, 3))
        by_id = {review.request_id: review for review in report.reviews}
        self.assertEqual(set(by_id), {"one", "two"})
        self.assertEqual(len(self.host.pending()), 3)
        self.assertEqual(self.effects, [])
        self.assertEqual(self.host.status("editor", "bad"), "failed")
        self.assertEqual(agent.cancel("one").status, "cancelled")
        self.assertEqual(self.host.reject(before.ticket).status, "rejected")
        self.assertEqual(self.host.approve(by_id["two"].ticket).output, "second")
        self.assertEqual(self.effects, ["second"])
        self.assertEqual(self.host.pending(), [])

    @unittest.skipUnless(os.name == "nt", "Windows LPAC only")
    def test_timeout_rolls_back_only_this_run(self):
        before = self.host.bind("editor").request_review("keep", Action("report", "run/one", "keep"))
        self.script.write_text(REQUEST + "\nimport time\ntime.sleep(30)\n", encoding="utf8")
        with self.assertRaisesRegex(JigError, "^isolation_failed$"):
            self.host.run_isolated("editor", self.script, timeout_secs=1)
        self.assertEqual([r.ticket for r in self.host.pending()], [before.ticket])
        self.assertEqual(self.host.status("editor", "guest"), "cancelled")
        self.assertEqual(self.host.reject(before.ticket).status, "rejected")
        self.assertEqual(self.effects, [])

    @unittest.skipUnless(os.name == "nt", "Windows LPAC only")
    def test_nonzero_exit_is_reported_and_requires_explicit_operator_decision(self):
        self.script.write_text(REQUEST + "\nsys.exit(7)\n", encoding="utf8")
        report = self.host.run_isolated("editor", self.script)
        self.assertEqual((report.exit_code, report.requests), (7, 1))
        review, = report.reviews
        self.assertEqual(self.host.reject(review.ticket).status, "rejected")
        self.assertEqual(self.effects, [])

    @unittest.skipUnless(os.name == "nt", "Windows LPAC only")
    def test_invalid_dependency_and_guest_target_fail_closed(self):
        self.script.write_text(REQUEST, encoding="utf8")
        for f in (
            ReadOnlyFile(self.base / "missing.txt", "data/input.txt"),
            ReadOnlyFile(self.script, "../outside.txt"),
            ReadOnlyFile(self.script, "agent.py"),
            ReadOnlyFile(self.script, "NUL"),
        ):
            with self.subTest(target=f.target), self.assertRaisesRegex(JigError, "^isolation_failed$"):
                self.host.run_isolated("editor", self.script, files=[f])
        self.assertEqual(self.host.pending(), [])
        self.assertEqual(self.effects, [])

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"), "needs Windows and Node")
    def test_explicit_node_runtime_from_python(self):
        script = self.base / "guest.cjs"
        script.write_text("""const fs = require('node:fs');
const request = { request_id:'js-1', tool:'report', resource:'run/one', args:'hold' };
fs.writeSync(1, JSON.stringify(request) + '\\n');
const buf = Buffer.alloc(128);
let used = 0;
while (used < buf.length && (!used || buf[used - 1] !== 10)) {
  const n = fs.readSync(0, buf, used, buf.length - used, null);
  if (!n) process.exit(2);
  used += n;
}
if (buf[used - 1] !== 10 || JSON.parse(buf.subarray(0, used)).status !== 'pending') process.exit(3);
""", encoding="utf8")
        report = self.host.run_isolated("editor", script, runtime="node", executable=shutil.which("node"))
        self.assertEqual((report.exit_code, report.requests), (0, 1))
        self.assertEqual(self.host.bind("editor").cancel("js-1").status, "cancelled")
        self.assertEqual(self.host.pending(), [])
        self.assertEqual(self.effects, [])


if __name__ == "__main__":
    unittest.main()
