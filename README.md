# solidworks-mcp

**Drive a local SolidWorks installation from any LLM agent through the Model Context Protocol.**

`solidworks-mcp` is a Python MCP server that wraps SolidWorks' COM automation API and exposes it as 35 agent-friendly tools: sketch, extrude, revolve, fillet, chamfer, shell, query dimensions and mass properties, read the viewport back as a PNG, and export STEP / IGES / STL / DXF / DWG / PDF.

It is client-agnostic. It is developed and tested against [DeepSeek Harness (DSH)](https://github.com/deepseek-ai) and Google Antigravity, and works with any MCP stdio client.

> [中文文档 / Chinese README](README.zh-CN.md)

---

## Why this one

Most SolidWorks MCP servers bind to a single versioned ProgID (`SldWorks.Application.32`, …) and break the moment you upgrade. This one does not:

- **Version-agnostic attach.** Enumerates the Running Object Table and every registered `SldWorks.Application*` ProgID, then attaches to whatever SolidWorks is already running — 2025 and 2026 verified side by side.
- **Diagnostics instead of dead ends.** When COM registration is missing it reports `com_registration_missing: true` and hands back the exact `/regserver` command with the real install paths it detected on your disk.
- **Strict JSON Schema subset.** Tool schemas use only `type / properties / required / additionalProperties / items / enum / description / default` — no `anyOf`, `$ref` or `$defs`, which some client validators reject outright.
- **mm and degrees at the surface.** Every length and coordinate you pass is millimetres, every angle is degrees. SI conversion (metres, radians) happens inside the bridge.
- **Bilingual plane names.** `front` / `Front Plane` / `前视基准面` all resolve, by locating the `RefPlane` feature index rather than matching a localised string.
- **Single-threaded STA executor.** All COM calls are funnelled through one `ThreadPoolExecutor` thread initialised with `pythoncom.CoInitialize`, so async MCP request dispatch never trips `RPC_E_WRONG_THREAD`.
- **The model can see its own work.** `sw_capture_view` returns a real PNG, so a multimodal agent can look at the geometry it just built instead of trusting a success code.

## Requirements

| | |
|---|---|
| OS | Windows (COM-based; no Linux/macOS path) |
| CAD | SolidWorks installed **and able to launch normally** — an active licence is a prerequisite, not a detail |
| Python | 3.10 or newer |
| Packages | `mcp`, `pywin32`, `Pillow` (installed automatically) |

A working licence comes first: if `SLDWORKS.exe` cannot open to a running GUI, nothing in this repository can help. See [Troubleshooting](#troubleshooting).

## Install

```powershell
git clone https://github.com/com-back-1/solidworks-mcp-bridge.git
cd solidworks-mcp

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

This also installs a console entry point:

```powershell
.\.venv\Scripts\solidworks-mcp.exe
```

Start SolidWorks manually before asking an agent to do anything — the server attaches to a running instance and does not launch one unless you explicitly pass `launch_if_not_running: true` to `sw_connect`.

## Configure your client

### DeepSeek Harness (DSH)

Add this entry to your profile's `cordis.patch.yml` (for example `~/.dsh/profiles/desktop/cordis.patch.yml`), replacing the paths:

```yaml
- insert:
    - id: mcp-solidworks
      name: "@deepseek-ai/dsh-mcp-client"
      config:
        serverName: solidworks
        transport: stdio
        command: 'C:\path\to\solidworks-mcp\.venv\Scripts\python.exe'
        args:
          - 'C:\path\to\solidworks-mcp\server.py'
        toolCallTimeoutMs: 120000
```

Tools then appear to the model as `mcp__solidworks__*`. The `dsh-plugin-solidworks/` directory contains the same thing packaged as a DSH bundle if you prefer `dsh plugin add link:<path>`.

### Antigravity / any MCP client

Point the client at the same `python.exe` + `server.py` pair:

```json
{
  "mcpServers": {
    "solidworks": {
      "command": "C:\\path\\to\\solidworks-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\solidworks-mcp\\server.py"]
    }
  }
}
```

Diagnostics go to stderr only, so stdout stays clean JSON-RPC — safe for clients that are strict about it.

## The 35 tools

**Connection** — `sw_status`, `sw_connect`

**Documents & export** — `sw_new_document`, `sw_open_document`, `sw_get_active_doc`, `sw_list_open_docs`, `sw_save_document`, `sw_close_document`, `sw_rebuild`, `sw_export_document` (STEP / IGES / STL / PDF / DXF / DWG / PNG / JPG / BMP)

**Sketch** — `sw_start_sketch`, `sw_end_sketch`, `sw_sketch_line`, `sw_sketch_rectangle`, `sw_sketch_circle`, `sw_sketch_arc`, `sw_sketch_polygon`

**Features** — `sw_extrude_boss`, `sw_extrude_cut`, `sw_revolve_boss`, `sw_fillet`, `sw_chamfer`, `sw_shell`

**Query & parameters** — `sw_list_features`, `sw_get_dimensions`, `sw_set_dimension`, `sw_get_mass_properties`, `sw_get_custom_properties`, `sw_set_custom_property`

**View & vision** — `sw_set_view`, `sw_capture_view`

**Assembly** — `sw_add_component`, `sw_list_components`, `sw_add_mate`

**Macros** — `sw_run_macro`

Tool descriptions are currently written in Chinese; the parameter *names* and units are English/standard. English descriptions are a welcome PR.

## A typical agent run

> "Make a 40 × 25 × 10 mm mounting bracket: base plate, four M4 clearance holes in the corners, 3 mm fillets on the vertical edges. Show me an isometric view and export STEP to `C:\temp\bracket.step`."

The agent will call `sw_status` → `sw_connect` → `sw_new_document` → `sw_start_sketch` → `sw_sketch_rectangle` → `sw_end_sketch` → `sw_extrude_boss` → `sw_start_sketch`/`sw_sketch_circle` … → `sw_fillet` → `sw_capture_view` (and *look* at the PNG) → `sw_export_document`.

Every modelling tool returns a JSON object with an `ok` flag and, on failure, a human-readable `error` explaining which COM call failed — errors are meant to be read by the model, not swallowed.

## Desktop status monitor

`monitor_ui.py` is an optional always-on-top Tk window that shows which clients have this server mounted, live tool-call activity, and lets you fire a real `sw_status` handshake to prove the link is alive.

```powershell
.\.venv\Scripts\pythonw.exe monitor_ui.py
```

Or double-click `start-monitor.vbs` for a windowless launch.

Activity is recorded to `runtime/activity.jsonl`. **It is a local file only — nothing is sent anywhere, there is no network telemetry.** It is git-ignored.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The suite covers JSON Schema compliance against the DSH allow-list, unit conversion, plane aliasing, telemetry caller detection, and a real MCP stdio handshake.

## Troubleshooting

**`-2147221005 无效的类字符串` / `com_registration_missing: true`**
No `SldWorks.Application` ProgID is registered. Fix once, from an **administrator** terminal:

```powershell
"D:\Program Files\SolidWorks Corp26\SOLIDWORKS\SLDWORKS.exe" /regserver
```

Then confirm `HKCR\SldWorks.Application` exists. Register only the version you actually use — two registrations overwrite the same ProgID.

**`SLDWORKS.exe` starts and immediately exits, `swccu.dll` in the event log**
That is SolidWorks failing its own licence/startup path, not a problem with this server. `/regserver` is a no-op in that state because the process dies before it can register anything. Fix the licence or the installation first; COM automation can only work on a SolidWorks that launches.

**A copy of the program folder instead of an install**
Dragging `SOLIDWORKS Corp26\` from an installer to disk produces a tree with no registry entries, no `HKLM\SOFTWARE\SolidWorks` and no licence service. `sw_status` will find the `.exe` and still report zero ProgIDs — that combination means "files present, never installed". Run the real installer.

**`RPC_E_WRONG_THREAD`**
Every COM call must stay on the one STA thread. If you extend the bridge, go through `SolidWorksBridge.run()`; do not call COM objects from the asyncio event loop.

**`sw_revolve_boss` returns an error about an axis**
The sketch needs one line drawn with `construction: true` to act as the revolve axis.

## Project layout

```
server.py                     launcher entry point (adds src/ to sys.path)
src/solidworks_mcp/
  com_bridge.py               COM automation bridge: attach, sketch, features, export
  server.py                   MCP stdio server and the 35 tool definitions
  telemetry.py                local call log and caller identification
monitor_ui.py                 optional Tk status window
start-monitor.vbs             windowless launcher for the monitor
dsh-plugin-solidworks/        DSH bundle packaging
tests/test_server.py          schema / units / telemetry / handshake tests
```

## Contributing

Issues and PRs are welcome — especially English tool descriptions, additional feature coverage (loft, sweep, patterns, mates), and non-Windows-friendly abstractions.

## Licence

MIT. See [LICENSE](LICENSE).
