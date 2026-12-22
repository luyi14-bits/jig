# Quick start

Use Python 3.10 or later in a virtual environment. To try the version documented here, install the repository’s `sdk/python` branch.

```bash
git clone --branch sdk/python https://github.com/luyi14-bits/jig.git
cd jig
python -m pip install -e .
jig --list
```

The default installation includes 11 skills. You can now run the following from any working directory.

```python
from jig import Jig

app = Jig()
print(app.run("Review a login flow"))
```

To exercise the pipeline locally, leave `DEEPSEEK_API_KEY` unset in your environment and in `.env`. Look for `[Mock]` in the result. The demo checks orchestration without generating a real model response.

For a live run, set `DEEPSEEK_API_KEY` using your environment’s secret manager before starting Python. Requests can incur provider fees.

See [installation options](guides/installation.md), [CLI commands](guides/cli-reference.md) and the [Python API](guides/api-reference.md).
