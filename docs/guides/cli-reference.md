# CLI reference

Run `jig --help` for all options. You can also use `python -m jig.cli` in the environment where you installed Jig. In a source checkout, `python run.py` opens chat and `python run.py --help` shows the same options. Relative paths start at the directory where you launched the command.

| Command | Behavior |
| --- | --- |
| `jig --list` | List skills in the selected directory. |
| `jig --inspect Luyi14-pm-mentor` | Inspect a named skill. Add `--verbose` to include the assembled prompt. |
| `jig --inspect Luyi14-pm-mentor --attach Luyi14-spec-pipeline` | Preview a combined prompt. The attachment applies to inspection only. |
| `jig --run "Analyze this request"` | Run once. With no API key, the standard pipeline prints a `[Mock]` offline demonstration. |
| `jig --chat` | Read prompts interactively. Use `exit`, `quit` or `q` to leave. |
| `jig --run "Review checkout" --cache-report` | Append local request and hit counters for this run. |
| `jig --chat --cache-responses --cache-report` | Enable in-memory response reuse for this session and print statistics on exit. |
| `jig --approve ID` | Approve one step and continue its saved plan. |
| `jig --reject ID` | Reject a step and stop the workflow. |
| `jig --takeover ID` | Read an operator answer from standard input and resume an eligible failed step. |
| `jig --hitl-status` | Show pending human approvals in the default local checkpoint store. |
| `jig --market-list` | List packages in the local market directory. |
| `jig --market-install PACKAGE` | Download a trusted wheel and import its validated `SKILL.md` definitions. |

## Select a skill directory

Use `--skill-dir DIR` (or `-s DIR`) to override `JIG_SKILLS_DIR` for a command. In the absence of explicit settings, the SDK and CLI load the 11 bundled skills. A custom directory replaces the default selection. The standard pipeline uses the PM, specification, coding and acceptance skills, so keep those definitions in any directory used for `--run` or `--chat`.

## Install and enable third-party skills

Market commands use `-s DIR`, then `JIG_SKILLS_DIR`, then `./skills` under the current directory. The installed wheel's internal `jig/_skills` directory is read-only for market installs. To keep the standard pipeline available, start from a copy of the default skills in a new directory. Run the copy step once with the default directory selected.

```bash
python -c "from shutil import copytree; from jig.skill_paths import resolve_skills_dir; copytree(resolve_skills_dir(), 'my-skills')"
jig -s ./my-skills --market-install PACKAGE
jig -s ./my-skills --market-list
jig -s ./my-skills --list
jig -s ./my-skills --inspect SKILL_NAME --verbose
```

Replace `PACKAGE` with a trusted distribution name or an exact pin such as `package-name==1.0`. Replace `SKILL_NAME` with the definition name shown by `--list`. A package may provide multiple skills. To keep using the directory in a PowerShell session, set `$env:JIG_SKILLS_DIR = (Resolve-Path ./my-skills).Path` and run `jig --list` to check the selection.

The installer uses the current interpreter's pip to download one wheel. It copies only validated Markdown definitions, skips dependencies and Python code, and refuses duplicate names and existing package directories. Review prompts and tool declarations before using them. To preview a new skill alongside a built-in role, run `jig -s ./my-skills --inspect Luyi14-pm-mentor --attach SKILL_NAME --verbose`. Installing a definition does not add a step to the standard pipeline.

## Run a local evaluation

Create `dataset.json` with a non-empty JSON array.

```json
[{"input": "hello", "expected": "hello"}]
```

```bash
jig eval dataset.json --report report.md
```

The equivalent flag is `--eval dataset.json`. This baseline compares each input with the expected value using a local echo function. It makes no model requests. The default output for this example is `dataset-report.md`. The CLI rejects a report path pointing to the source dataset.

For a live evaluation, configure a DeepSeek key and use `jig eval dataset.json --eval-pipeline`. This runs each input through the pipeline, sends data to the provider and may incur charges. Missing credentials stop the command. Keep the echo example separate from model-quality measurements.

## Start an HTTP service

Install the [server extra](installation.md) first. Both services bind to the loopback interface.

| Command | Base URL | Routes |
| --- | --- | --- |
| `jig --server` | `http://127.0.0.1:8000` | Includes `/execute`, `/status/{session_id}`, `/stream`, `/metrics` and `/health`. |
| `jig --server-async` | `http://127.0.0.1:8001` | Offers `/execute` and `/health`. |

Check each service’s `/docs` for its response schema. The compact service accepts only a nonblank `prompt` in the request body and returns `{"result": "..."}`. If execution stops or is pending, the compact service also returns a status and session ID. Configure the skill directory on the server. See [deployment settings](recovery.md).
