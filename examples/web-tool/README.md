# Offline review API

This example runs the bundled `Luyi14-code-review` role. It explicitly selects offline mode even if a provider key is configured. The `[Mock]` output confirms the workflow ran. A model has not reviewed the submitted code.

## Run the terminal demo

From the repository root, use Python 3.10 or later.

```bash
python -m pip install -e ".[server]"
python examples/web-tool/app.py
```

The script prints a sample response and exits. To expose the same operation as a local API, start the ASGI factory separately.

```bash
python -m uvicorn app:create_app --factory --app-dir examples/web-tool --host 127.0.0.1 --port 8010
```

Open [the local API docs](http://127.0.0.1:8010/docs) and try `POST /review` with a JSON object.

```json
{"code": "def add(a, b): return a + b"}
```

The endpoint accepts only a nonblank `code` field up to 2,000 characters. It returns `mock` and `output`. The snippet is treated as text. The demo does not execute it, read a supplied path, or contact a model provider.

Keep this unauthenticated example on loopback and use sample code. Jig stores local execution history and may write checkpoints in the working directory.
