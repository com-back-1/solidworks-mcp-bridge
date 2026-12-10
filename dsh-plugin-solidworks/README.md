# dsh-plugin-solidworks

DeepSeek Harness (DSH) bundle that mounts [`solidworks-mcp`](../README.md) and exposes its
35 CAD tools to the model as `mcp__solidworks__*`.

## Prerequisite

A working clone of this repository with an installed virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

## Install

Link the bundle into a profile:

```powershell
dsh plugin --profile <profile> add link:<path-to>\solidworks-mcp\dsh-plugin-solidworks
```

Or paste `cordis.patch.yml` into `~/.dsh/profiles/<profile>/cordis.patch.yml`.

**Edit `cordis.patch.yml` first**: it ships with `<REPO>` placeholders that must be replaced
by the absolute path of your clone (keep the single quotes). DSH does not expand environment
variables inside these values.

Restart DeepSeek Harness afterwards. The model can then call `mcp__solidworks__*`.
