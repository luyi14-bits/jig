# Best practices

## Skills

Give each skill a unique name, a short description and a narrow purpose. Keep each definition in its own directory named for the role, with the filename `SKILL.md`. Run `jig --inspect SKILL_NAME` to verify its metadata.

## Execution

Start without provider credentials to exercise the local demo. Check the outcome in `HandoverPackage.decisions` and the `mock` flag in `artifacts` before treating a pipeline as a live success.

Use fresh context dictionaries for new requests. Keep checkpoint stores private. They may contain user input and intermediate model output.

## Tool access

Read the [ToolGuard documentation](../agent-firewall.md) before adding custom tools. Enforce the actual file, network and process permissions in your integration and run external tools with the least privileges required.
