"""Wrap an existing synchronous MCP client. No network or MCP dependency required."""

from jig_sdk import Firewall, Grant, McpAdapter, McpRoute, Tool


def run(call_tool):
    def validate(action):
        args = action.args
        return (isinstance(args, dict) and set(args) == {"text"}
                and isinstance(args["text"], str) and bool(args["text"].strip()))

    def execute(action):
        # The agent can supply text only. The host selects the target and client.
        return call_tool("save_post", {"id": "first", "text": action.args["text"]})

    with Firewall(roles=["editor"], tools={"draft": Tool(validate, execute)},
                  grants=[Grant("editor", "draft", "posts/first")]) as host:
        mcp = McpAdapter(host.bind("editor"), {"save": McpRoute("draft", "posts/first")})
        pending = mcp.dispatch("post2", "tools/call", {"name": "save", "arguments": {"text": "hi"}})
        review = host.review(pending.ticket)
        # Demo approval. Keep this decision independent of incoming tool arguments.
        if review.action.args == {"text": "hi"}:
            return host.approve(review.ticket)
        return host.reject(review.ticket)


if __name__ == "__main__":
    calls = []

    def local_client(name, arguments):
        calls.append((name, arguments))
        return {"saved": True}

    print(run(local_client))
    assert calls == [("save_post", {"id": "first", "text": "hi"})]
