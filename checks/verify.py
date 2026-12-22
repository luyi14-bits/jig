"""Run after installing both SDK packages next to a copy of checks/. No network calls."""
import json
import subprocess
import tempfile
from pathlib import Path

from jig_sdk import Action, Firewall, Grant, JigError, McpAdapter, McpRoute, Tool

HERE = Path(__file__).resolve().parent
CASES = json.loads((HERE / "decisions.json").read_text("utf-8"))
GRANTS = [Grant("editor", "draft", "posts/first", "review"),
          Grant("editor", "draft", "posts/local", "allow")]


def check(root: Path) -> None:
    log = root / "python.txt"
    log.touch()

    def writes():
        return log.read_text("utf-8").splitlines()

    def execute(action):
        text = action.args["text"]
        with log.open("a", encoding="utf-8") as stream:
            print(text, file=stream)
        return text

    tools = {"draft": Tool(lambda a: bool(a.args["text"].strip()), execute)}
    with Firewall(roles=["editor"], tools=tools, grants=GRANTS) as host:
        agent = host.bind("editor")
        for case in CASES:
            before = writes()
            action = Action("draft", case["resource"], case["args"])
            send = agent.request_review if case.get("force") else agent.submit
            try:
                result = send(case["id"], action)
                if "decide" in case:
                    assert result.status == "pending" and writes() == before
                    assert host.review(result.ticket).action == action
                    match case["decide"]:
                        case "approve":
                            result = host.approve(result.ticket)
                        case "reject":
                            result = host.reject(result.ticket)
                        case "cancel":
                            result = agent.cancel(case["id"])
                        case "revoke":
                            host.replace_policy([])
                            result = host.approve(result.ticket)
                code = result.status
                if code == "executed":
                    assert result.output == case["args"]["text"]
            except JigError as exc:
                code = exc.code
            assert code == case["expect"] and len(writes()) == case["writes"], (case, code)
        assert writes() == ["审批 ✓", "local"] and not host.pending()

    claims = root / "claims"
    claims.mkdir()
    with Firewall(roles=["editor"], tools=tools, grants=GRANTS, receipt_dir=claims) as host:
        mcp = McpAdapter(host.bind("editor"), {"compose": McpRoute("draft", "posts/first")})
        result = mcp.dispatch("shared", "tools/call",
                              {"name": "compose", "arguments": {"text": "shared"}})
        assert result.status == "pending" and len(writes()) == 2
        assert host.approve(result.ticket).output == "shared"
        assert writes() == ["审批 ✓", "local", "shared"]
    print(f"Python: {len(CASES)} decisions, MCP approval and receipt verified", flush=True)
    subprocess.run(["node", str(HERE / "verify.mjs"), str(claims)], check=True, timeout=60)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable Python assertions before running these checks")
    with tempfile.TemporaryDirectory(prefix="jig-bindings-") as directory:
        check(Path(directory).resolve())
