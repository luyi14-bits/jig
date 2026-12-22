# Installation

Use Python 3.10 or later. These instructions target the 0.7.0 source tree. The distribution is named `jig-toolguard` and the import is `jig`.

## Install from the Python branch

```bash
git clone --branch sdk/python https://github.com/luyi14-bits/jig.git
cd jig
python -m venv .venv
```

Activate the environment with `.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` in a POSIX shell. Then choose one installation.

| Use case | Command |
| --- | --- |
| SDK and CLI | `python -m pip install -e .` |
| Local HTTP services | `python -m pip install -e ".[server]"` |
| Development and tests | `python -m pip install -e ".[server,test]"` |

For a published package, use `python -m pip install jig-toolguard`. Check the installed version before using version-specific examples.

## Verify the installation

```bash
python -c "import jig; print(jig.__version__, jig.Jig().skill_count)"
jig --list
```

With the bundled directory selected, 0.7.0 reports 11 skills. If you see a different count, check [skill directory selection](api-reference.md) and the active virtual environment.
