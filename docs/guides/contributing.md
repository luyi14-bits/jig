# Contributing to Jig

Jig is source-available under [MITNC-1.0 (MIT + NO CLAUDE)](https://github.com/luyi14-bits/jig/blob/sdk/python/LICENSE), identified by `LicenseRef-MITNC-1.0`. Review the license, including section 2, before contributing.

## Set up a checkout

```bash
git clone --branch sdk/python https://github.com/luyi14-bits/jig.git
cd jig
python -m pip install -e ".[server,test]"
python -m pytest -q -m "not network"
```

Use an isolated virtual environment and leave provider credentials unset for offline tests. Live smoke tests require separate setup and may incur charges.

## Prepare a change

- Include regression tests for fixes and new behavior.
- Keep public exports, examples and the changelog in sync with code changes.
- Use Python 3.10-compatible syntax and type annotations.
- Target the `sdk/python` branch and describe the tests you ran.
