# Scripts

Utility scripts for Jig development.

| Script | Purpose |
|--------|---------|
| `auto_test.py` | Seven groups of offline checks for skills, agents, provider requests, context and SOP execution |
| `audit_modules.py` | Inspect production import reachability and public exports. Use `--edges` for dependencies or `--revision 4931595` for the historical baseline. |
| `verify_local_pipeline.py` | Run two four-stage workflows with a loopback language model, summaries and an ONNX encoder. See the [integration report](../docs/reports/integration-0.7.0.md). |
| `AgentHarness.spec` | PyInstaller build config (legacy name, kept for reference) |
