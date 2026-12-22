"""This Windows example uses a disposable folder and a preconfigured Jig host."""
import tempfile
from pathlib import Path

from jig_sdk import Action, Firewall, Grant, ReadOnlyFile, Tool

# The guest has no SDK, operator credentials or execution callbacks.
GUEST = """
import json
import sys
with open('data/title.txt', encoding='utf8') as source:
    title = source.read()
try:
    with open(sys.argv[1], 'w', encoding='utf8') as f:
        f.write('unapproved')
except PermissionError:
    pass
else:
    sys.exit(2)
print(json.dumps({'request_id': 'draft-1', 'tool': 'draft',
                  'resource': 'posts/first', 'args': title}), flush=True)
if json.loads(sys.stdin.readline()) != {'status': 'pending'}:
    sys.exit(3)
"""


def main():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        guest = root / "guest.py"
        guest.write_text(GUEST, encoding="utf8")
        title = root / "title.txt"
        title.write_text("My first draft", encoding="utf8")
        output = root / "post.txt"

        def save(action):
            output.write_text(action.args, encoding="utf8")
            return {"saved": True}

        with Firewall(
            roles=["editor"],
            tools={"draft": Tool(lambda a: type(a.args) is str and 0 < len(a.args) <= 80, save)},
            grants=[Grant("editor", "draft", "posts/first", "allow")],
        ) as host:
            if "python" not in host.capabilities().runtimes:
                raise SystemExit("Python process isolation is unavailable")
            report = host.run_isolated(
                "editor", guest, args=[str(output)],
                files=[ReadOnlyFile(title, "data/title.txt")],
            )
            if report.exit_code or output.exists() or len(report.reviews) != 1:
                raise SystemExit(f"Unexpected guest exit or effect, exit code {report.exit_code}")
            review, = report.reviews
            print("Direct write blocked, waiting for review", review.request_id)
            # Demo decision. In production authenticate a separate operator.
            if review.action != Action("draft", "posts/first", "My first draft"):
                host.reject(review.ticket)
                raise SystemExit("Unexpected proposal")
            done = host.approve(review.ticket)
            assert done.output == {"saved": True} and output.read_text("utf8") == "My first draft"
            print("Approved by the host, one draft written")


if __name__ == "__main__":
    main()
