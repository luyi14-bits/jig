"""Run with JIG_SDK_HOST set to the absolute path of jig-sdk-host."""

from jig_sdk import Action, Firewall, Grant, JigError, Tool


def main() -> None:
    calls = []

    def execute(action):
        calls.append(action.args)
        return action.args

    draft = Tool(lambda a: isinstance(a.args, str) and bool(a.args.strip()), execute)
    with Firewall(roles=["editor"], tools={"draft": draft},
                  grants=[Grant("editor", "draft", "posts/first")]) as host:
        agent = host.bind("editor")
        try:
            agent.submit("denied1", Action("draft", "posts/other", "no"))
        except JigError as error:
            assert error.code == "denied"
        else:
            raise AssertionError("ungranted resource accepted")

        result = agent.submit("post1", Action("draft", "posts/first", "hello"))
        assert result.status == "pending" and not calls
        review = host.review(result.ticket)
        print(review)
        # Demo decision only. A real app uses a separate, authenticated reviewer.
        if review.action == Action("draft", "posts/first", "hello"):
            done = host.approve(review.ticket)
            assert done.output == "hello" and calls == ["hello"]
            print(done)
        else:
            host.reject(review.ticket)


if __name__ == "__main__":
    main()
