# solidworks-mcp

**通过 Model Context Protocol，让任意 LLM 智能体直接驱动本机 SolidWorks。**

`solidworks-mcp` 是一个 Python MCP 服务，把 SolidWorks 的 COM 自动化接口封装成 35 个工具：画草图、拉伸、旋转、圆角、倒角、抽壳，读取尺寸与质量属性，把三维视口截成 PNG 回传给模型，并导出 STEP / IGES / STL / DXF / DWG / PDF。

不绑定特定客户端，在 **DeepSeek Harness (DSH)** 与 Google Antigravity 上开发测试，任何 MCP stdio 客户端都能用。

> [English README](README.md)

---

## 与同类实现的不同

多数 SolidWorks MCP 服务写死一个带版本号的 ProgID（`SldWorks.Application.32` 之类），一升级就失效。这个不绑版本：

- **版本无关的自动附着**：同时枚举 ROT（Running Object Table）与所有已注册的 `SldWorks.Application*` ProgID，附着到当前正在运行的实例。2025 / 2026 双版本实测可用。
- **给诊断而不是给死路**：缺少 COM 注册时返回 `com_registration_missing: true`，并附带从磁盘实际探测到的安装路径与对应的 `/regserver` 命令。
- **严格 JSON Schema 子集**：工具参数只使用 `type / properties / required / additionalProperties / items / enum / description / default`，不使用 `anyOf`、`$ref`、`$defs`——部分客户端的校验器会直接拒绝这些关键字。
- **对外毫米与度**：所有长度、坐标、半径、深度一律 mm，所有角度一律度，SI 单位（米、弧度）的换算在桥接层内部完成。
- **中英文基准面**：`front` / `Front Plane` / `前视基准面` 都能识别，实现方式是定位 `RefPlane` 特征索引，而不是匹配本地化字符串。
- **单线程 STA 执行器**：所有 COM 调用都经过同一个用 `pythoncom.CoInitialize` 初始化的 `ThreadPoolExecutor` 线程，异步 MCP 请求分发不会触发 `RPC_E_WRONG_THREAD`。
- **模型能看见自己的成果**：`sw_capture_view` 回传真实 PNG，多模态模型可以检查刚建出来的几何，而不是只看一个成功码。

## 环境要求

| | |
|---|---|
| 操作系统 | Windows（基于 COM，无 Linux / macOS 方案） |
| CAD | 已安装 SolidWorks，**且能正常启动**——有效许可是前提，不是细节 |
| Python | 3.10 及以上 |
| 依赖 | `mcp`、`pywin32`、`Pillow`（安装时自动拉取） |

许可必须先解决：如果 `SLDWORKS.exe` 打不开界面，本仓库帮不上忙，见[故障排查](#故障排查)。

## 安装

```powershell
git clone https://github.com/com-back-1/solidworks-mcp-bridge.git
cd solidworks-mcp

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

同时会安装命令行入口：

```powershell
.\.venv\Scripts\solidworks-mcp.exe
```

**请先手动打开 SolidWorks**，再让智能体操作。服务只附着到已运行的实例，除非在 `sw_connect` 里显式传 `launch_if_not_running: true`，否则不会替你启动。

## 配置客户端

### DeepSeek Harness (DSH)

在 Profile 的 `cordis.patch.yml`（例如 `~/.dsh/profiles/desktop/cordis.patch.yml`）里加入下列条目，把路径换成你的：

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

之后模型侧看到的就是 `mcp__solidworks__*` 系列工具。`dsh-plugin-solidworks/` 目录是把同样的配置打包成 DSH bundle 的版本，也可以用 `dsh plugin add link:<path>` 安装。

### Antigravity / 其他 MCP 客户端

同样指向那对 `python.exe` + `server.py`：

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

诊断信息只写 stderr，stdout 保持纯净的 JSON-RPC，对严格的客户端也安全。

## 35 个工具

**连接** — `sw_status`、`sw_connect`

**文档与导出** — `sw_new_document`、`sw_open_document`、`sw_get_active_doc`、`sw_list_open_docs`、`sw_save_document`、`sw_close_document`、`sw_rebuild`、`sw_export_document`（STEP / IGES / STL / PDF / DXF / DWG / PNG / JPG / BMP）

**草图** — `sw_start_sketch`、`sw_end_sketch`、`sw_sketch_line`、`sw_sketch_rectangle`、`sw_sketch_circle`、`sw_sketch_arc`、`sw_sketch_polygon`

**三维特征** — `sw_extrude_boss`、`sw_extrude_cut`、`sw_revolve_boss`、`sw_fillet`、`sw_chamfer`、`sw_shell`

**查询与参数** — `sw_list_features`、`sw_get_dimensions`、`sw_set_dimension`、`sw_get_mass_properties`、`sw_get_custom_properties`、`sw_set_custom_property`

**视图与看图** — `sw_set_view`、`sw_capture_view`

**装配体** — `sw_add_component`、`sw_list_components`、`sw_add_mate`

**宏** — `sw_run_macro`

目前工具**描述**是中文的，参数名与单位是标准英文/公制。欢迎提交英文描述的 PR。

## 一次典型的智能体执行

> "做一个 40 × 25 × 10 mm 的安装支架：底板、四角 M4 通孔、立边 3 mm 圆角。给一个等轴测视图，并导出 STEP 到 `C:\temp\bracket.step`。"

智能体会依次调用 `sw_status` → `sw_connect` → `sw_new_document` → `sw_start_sketch` → `sw_sketch_rectangle` → `sw_end_sketch` → `sw_extrude_boss` → 画孔 → `sw_fillet` → `sw_capture_view`（并**真的去看**那张 PNG）→ `sw_export_document`。

每个建模工具都返回带 `ok` 标志的 JSON，失败时给出人能读懂的 `error`，说明是哪一次 COM 调用出的问题——错误是写给模型读的，不会被吞掉。

## 桌面状态显示器

`monitor_ui.py` 是一个可选的置顶 Tk 小窗，显示哪些客户端挂载了本服务、实时工具调用记录，还能一键发起真实的 `sw_status` 握手来验证链路。

```powershell
.\.venv\Scripts\pythonw.exe monitor_ui.py
```

或双击 `start-monitor.vbs` 无黑框启动。

调用记录写在 `runtime/activity.jsonl`。**这只是本地文件，不发送到任何地方，没有任何网络遥测**，且已被 git 忽略。

## 测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

覆盖 DSH 白名单下的 JSON Schema 合规性、单位换算、基准面别名、调用方识别，以及一次真实的 MCP stdio 握手。

## 故障排查

**`-2147221005 无效的类字符串` / `com_registration_missing: true`**
注册表里没有 `SldWorks.Application` ProgID。用**管理员**终端修一次：

```powershell
"D:\Program Files\SolidWorks Corp26\SOLIDWORKS\SLDWORKS.exe" /regserver
```

然后确认 `HKCR\SldWorks.Application` 存在。只注册你实际在用的那个版本——两次注册会互相覆盖同一个 ProgID。

**`SLDWORKS.exe` 启动即退出，事件日志里是 `swccu.dll`**
这是 SolidWorks 自己的许可/启动环节失败，与本服务无关。此时 `/regserver` 也是空转，因为进程还没走到注册就死了。先修许可或安装；COM 自动化只能跑在一个能启动的 SolidWorks 上。

**直接拷贝程序文件夹当"安装"**
把安装包里的 `SOLIDWORKS Corp26\` 拖到硬盘上，得到的是一棵没有注册表项、没有 `HKLM\SOFTWARE\SolidWorks`、没有许可服务的目录树。`sw_status` 能找到 `.exe` 却报零 ProgID，这个组合的含义就是"文件在，从没装过"。请跑正规安装程序。

**`RPC_E_WRONG_THREAD`**
所有 COM 调用必须留在同一个 STA 线程。扩展桥接层时走 `SolidWorksBridge.run()`，不要在 asyncio 事件循环里直接碰 COM 对象。

**`sw_revolve_boss` 报找不到旋转轴**
草图里需要画一条 `construction: true` 的中心线作为旋转轴。

## 目录结构

```
server.py                     启动入口（把 src/ 加入 sys.path）
src/solidworks_mcp/
  com_bridge.py               COM 自动化桥接：附着、草图、特征、导出
  server.py                   MCP stdio 服务端与 35 个工具定义
  telemetry.py                本地调用日志与调用方识别
monitor_ui.py                 可选 Tk 状态小窗
start-monitor.vbs             状态窗的无黑框启动器
dsh-plugin-solidworks/        DSH bundle 打包
tests/test_server.py          Schema / 单位 / 遥测 / 握手测试
```

## 参与贡献

欢迎提 issue 和 PR，尤其是英文工具描述、更多特征覆盖（放样、扫描、阵列、配合），以及更易移植的抽象。

## 许可

MIT，见 [LICENSE](LICENSE)。
