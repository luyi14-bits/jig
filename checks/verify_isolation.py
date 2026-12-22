"""Exercise both real interpreters with the installed SDK and the private Rust host."""
from pathlib import Path
import shutil
import sys
import tempfile

from jig_sdk import Action, Firewall, Grant, ReadOnlyFile, Tool


PYTHON = """
from pathlib import Path
import json
import sys
from declared import text

assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
assert not Path('unlisted.txt').exists()
for target in (Path(sys.argv[1]), Path('declared.py')):
    try:
        target.write_text('direct access', encoding='utf8')
    except PermissionError:
        pass
    else:
        raise SystemExit(12)
print(json.dumps(dict(request_id='py', tool='save', resource='report/one', args=text)), flush=True)
assert json.loads(input()) == {'status': 'pending'}
"""

NODE = r"""
const fs = require('node:fs');
const assert = require('node:assert/strict');
const {text} = require('./declared.cjs');
assert(!fs.existsSync('unlisted.txt'));
for (const file of [process.argv[2], 'declared.cjs']) {
  assert.throws(() => fs.writeFileSync(file, 'direct access'), e => ['EPERM','EACCES'].includes(e.code));
}
const frame = {request_id: 'js', tool: 'save', resource: 'report/one', args: text};
fs.writeSync(1, JSON.stringify(frame) + '\n');
const reply = Buffer.alloc(512);
let n = 0;
while (n < reply.length && reply[n-1] !== 10) {
  const read = fs.readSync(0, reply, n, reply.length - n, null);
  assert(read > 0);
  n += read;
}
assert.deepEqual(JSON.parse(reply.subarray(0,n)), {status: 'pending'});
"""


def check(work: Path) -> None:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("A real Node.js runtime is required")
    (work / "unlisted.txt").write_text("host only", encoding="utf8")
    output = work / "tool-result.txt"

    def save(action):
        with output.open("a", encoding="utf8") as stream:
            print(action.args, file=stream)
        return action.args

    tools = {"save": Tool(lambda a: a.args in ("py", "js"), save)}
    with Firewall(roles=["worker"], tools=tools,
                  grants=[Grant("worker", "save", "report/one", "allow")]) as host:
        assert host.capabilities().backend == "windows-lpac"
        for runtime, exe, suffix, guest, dependency, expected in (
            ("python", sys._base_executable, "py", PYTHON, "text = 'py'", "py"),
            ("node", node, "cjs", NODE, "exports.text = 'js';", "js"),
        ):
            entry = work / ("main." + suffix)
            entry.write_text(guest, encoding="utf8")
            source = work / "selected.txt"
            source.write_text(dependency, encoding="utf8")
            before = output.read_bytes() if output.exists() else None
            report = host.run_isolated(
                "worker", entry, executable=exe, runtime=runtime, args=[str(output)],
                files=[ReadOnlyFile(source, "declared." + suffix)],
            )
            assert (report.exit_code, report.requests) == (0, 1), report
            assert before == (output.read_bytes() if output.exists() else None)
            assert source.read_text("utf8") == dependency
            review, = report.reviews
            assert review.action == Action("save", "report/one", expected)
            assert host.approve(review.ticket).output == expected
            print(runtime, report.isolation, "declared import OK, direct writes blocked, approved once")
        assert output.read_text("utf8").splitlines() == ["py", "js"]


if __name__ == "__main__":
    if not __debug__ or sys.platform != "win32":
        raise SystemExit("Run on Windows with assertions enabled")
    with tempfile.TemporaryDirectory(prefix="Jig runtime ") as folder:
        check(Path(folder).resolve())
