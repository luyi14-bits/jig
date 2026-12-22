# Run Jig

After [installing Jig](installation.md), use the default skills to try one request.

```bash
jig --list
jig --run "Summarize a booking request"
```

Leave `DEEPSEEK_API_KEY` unset to run the local `[Mock]` demo. With a key configured, requests go to DeepSeek and may incur charges.

For a complete example, see the [Python quick start](../quickstart.md). For interactive use, run `jig --chat` and type `exit` to leave.

- [CLI reference](cli-reference.md)
- [API reference](api-reference.md)
- [Best practices](best-practices.md)
