"""Floating desktop status monitor for SolidWorks MCP (Antigravity & DeepSeek Harness)."""

from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import ttk
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from solidworks_mcp import telemetry  # noqa: E402

BG_ROOT = "#0f172a"
BG_CARD = "#1e293b"
BG_LOG = "#0b1220"
FG_TEXT = "#f8fafc"
FG_MUTED = "#94a3b8"
ACCENT_BLUE = "#38bdf8"
ACCENT_GREEN = "#22c55e"
ACCENT_YELLOW = "#facc15"
ACCENT_RED = "#f87171"
MUTED_GRAY = "#64748b"
BORDER_COLOR = "#334155"

ACTIVE_WINDOW_SEC = 15.0


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _format_age(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}秒前"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}分{rem}秒前"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}小时{mins}分前"


def _short_time(ts: str) -> str:
    if "T" in ts:
        return ts.split("T", 1)[1][:8]
    return ts[-8:] if len(ts) >= 8 else ts


async def _run_mcp_self_test() -> dict[str, Any]:
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    py_exe = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    env = dict(os.environ)
    env["SW_MCP_CALLER"] = "状态监测器自测"

    params = StdioServerParameters(
        command=str(py_exe),
        args=[str(PROJECT_ROOT / "server.py")],
        env=env,
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            res = await session.call_tool("sw_status", {})
            text = res.content[0].text if res.content else "{}"
            return {"is_error": bool(res.is_error), "payload": text}


class SolidWorksMonitorApp:
    """Compact always-on-top status monitor for SolidWorks MCP."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("SolidWorks MCP 插件状态监测")
        self.root.configure(bg=BG_ROOT)
        self.root.minsize(400, 410)

        screen_w = self.root.winfo_screenwidth()
        win_w, win_h = 440, 450
        pos_x = max(20, screen_w - win_w - 32)
        pos_y = 48
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

        self._topmost_var = tk.BooleanVar(value=True)
        self.root.attributes("-topmost", True)

        self._servers: list[dict[str, Any]] = []
        self._events: list[dict[str, Any]] = []
        self._last_log_sig: tuple[int, str] | None = None
        self._test_in_flight = False
        self._flash_message = ""
        self._flash_until = 0.0

        self._build_ui()
        self._refresh_processes()
        self._refresh_events()
        self._schedule_loops()

    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, bg=BG_ROOT, padx=12, pady=10)
        outer.pack(fill=tk.BOTH, expand=True)

        # Top Status Card
        banner = tk.Frame(
            outer,
            bg=BG_CARD,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        banner.pack(fill=tk.X)

        top_row = tk.Frame(banner, bg=BG_CARD)
        top_row.pack(fill=tk.X)

        self._led_canvas = tk.Canvas(
            top_row, width=22, height=22, bg=BG_CARD, highlightthickness=0
        )
        self._led_canvas.pack(side=tk.LEFT, padx=(0, 10))
        self._led_id = self._led_canvas.create_oval(3, 3, 19, 19, fill=MUTED_GRAY, outline="")

        title_col = tk.Frame(top_row, bg=BG_CARD)
        title_col.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._headline_var = tk.StringVar(value="正在检测插件状态...")
        tk.Label(
            title_col,
            textvariable=self._headline_var,
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
            anchor="w",
        ).pack(fill=tk.X)

        self._subtitle_var = tk.StringVar(value="扫描中...")
        tk.Label(
            title_col,
            textvariable=self._subtitle_var,
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Microsoft YaHei UI", 9),
            anchor="w",
            wraplength=360,
            justify=tk.LEFT,
        ).pack(fill=tk.X, pady=(2, 0))

        # Connected Clients Strip
        clients_row = tk.Frame(outer, bg=BG_ROOT, pady=8)
        clients_row.pack(fill=tk.X)

        self._agy_pill = tk.Label(
            clients_row,
            text="Antigravity: 检测中",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=10,
            pady=5,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        self._agy_pill.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self._dsh_pill = tk.Label(
            clients_row,
            text="DeepSeek Harness: 检测中",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=10,
            pady=5,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        self._dsh_pill.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Primary Check Button
        self._check_btn = tk.Button(
            outer,
            text="点击检测：确认插件是否被调用",
            command=self._on_click_check,
            bg="#0284c7",
            fg="#ffffff",
            activebackground="#0369a1",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 10, "bold"),
            pady=8,
            cursor="hand2",
        )
        self._check_btn.pack(fill=tk.X, pady=(0, 6))

        # Secondary Action Row
        btn_row = tk.Frame(outer, bg=BG_ROOT)
        btn_row.pack(fill=tk.X, pady=(0, 6))

        self._selftest_btn = tk.Button(
            btn_row,
            text="自测调用 sw_status",
            command=self._on_click_self_test,
            bg=BG_CARD,
            fg=FG_TEXT,
            activebackground="#334155",
            activeforeground=FG_TEXT,
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=5,
            cursor="hand2",
        )
        self._selftest_btn.pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            btn_row,
            text="清空记录",
            command=self._on_click_clear,
            bg=BG_CARD,
            fg=FG_MUTED,
            activebackground="#334155",
            activeforeground=FG_TEXT,
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=5,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        tk.Checkbutton(
            btn_row,
            text="窗口置顶",
            variable=self._topmost_var,
            command=self._on_toggle_topmost,
            bg=BG_ROOT,
            fg=FG_MUTED,
            selectcolor=BG_CARD,
            activebackground=BG_ROOT,
            activeforeground=FG_TEXT,
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.RIGHT)

        # Flash confirmation banner
        self._flash_var = tk.StringVar(value="")
        self._flash_label = tk.Label(
            outer,
            textvariable=self._flash_var,
            bg=BG_ROOT,
            fg=ACCENT_GREEN,
            font=("Microsoft YaHei UI", 8, "bold"),
            anchor="w",
            wraplength=410,
            justify=tk.LEFT,
        )
        self._flash_label.pack(fill=tk.X, pady=(0, 4))

        # Live Activity Feed
        feed_header = tk.Frame(outer, bg=BG_ROOT)
        feed_header.pack(fill=tk.X)
        tk.Label(
            feed_header,
            text="实时调用记录（每 0.5 秒自动刷新）",
            bg=BG_ROOT,
            fg=FG_MUTED,
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        ).pack(side=tk.LEFT)

        log_frame = tk.Frame(
            outer,
            bg=BG_LOG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        log_frame.pack(fill=tk.BOTH, expand=True, pady=(3, 0))

        scrollbar = ttk.Scrollbar(log_frame, orient=tk.VERTICAL)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self._log_text = tk.Text(
            log_frame,
            bg=BG_LOG,
            fg=FG_TEXT,
            font=("Consolas", 9),
            wrap=tk.WORD,
            borderwidth=0,
            padx=8,
            pady=6,
            state=tk.DISABLED,
            yscrollcommand=scrollbar.set,
        )
        self._log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.config(command=self._log_text.yview)

        self._log_text.tag_configure("ok", foreground=ACCENT_GREEN)
        self._log_text.tag_configure("running", foreground=ACCENT_YELLOW)
        self._log_text.tag_configure("error", foreground=ACCENT_RED)
        self._log_text.tag_configure("online", foreground=ACCENT_BLUE)
        self._log_text.tag_configure("muted", foreground=FG_MUTED)

    def _on_toggle_topmost(self) -> None:
        self.root.attributes("-topmost", bool(self._topmost_var.get()))

    def _on_click_check(self) -> None:
        self._refresh_processes()
        self._refresh_events(force=True)
        now_str = datetime.now().strftime("%H:%M:%S")
        callers = sorted({s["caller"] for s in self._servers})
        latest_call = self._latest_tool_event()

        if latest_call is not None:
            age = time.time() - float(latest_call.get("epoch", 0.0))
            caller = latest_call.get("caller", "Unknown")
            tool = latest_call.get("tool", "")
            if age <= 60.0:
                self._set_flash(
                    f"已检测 {now_str}：确认有调用！最近一次由 [{caller}] 调用 {tool}（{_format_age(age)}）",
                    ACCENT_GREEN,
                )
                return

        if callers:
            self._set_flash(
                f"已检测 {now_str}：插件在线（已挂载：{', '.join(callers)}），暂无最近调用记录。",
                ACCENT_BLUE,
            )
        else:
            self._set_flash(
                f"已检测 {now_str}：当前未检测到运行中的 SolidWorks MCP 服务进程。",
                ACCENT_YELLOW,
            )

    def _on_click_self_test(self) -> None:
        if self._test_in_flight:
            return
        self._test_in_flight = True
        self._selftest_btn.config(state=tk.DISABLED, text="自测执行中...")
        self._set_flash("正在通过 MCP stdio 协议发起 sw_status 自测调用...", ACCENT_YELLOW)

        def _worker() -> None:
            try:
                res = asyncio.run(_run_mcp_self_test())
                ok = not res["is_error"]
                self.root.after(0, self._on_self_test_done, ok, "")
            except Exception as exc:
                self.root.after(0, self._on_self_test_done, False, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_self_test_done(self, ok: bool, err: str) -> None:
        self._test_in_flight = False
        self._selftest_btn.config(state=tk.NORMAL, text="自测调用 sw_status")
        self._refresh_events(force=True)
        if ok:
            self._set_flash("自测成功：MCP 服务已响应 sw_status，实时调用记录已更新！", ACCENT_GREEN)
        else:
            self._set_flash(f"自测失败：{err}", ACCENT_RED)

    def _on_click_clear(self) -> None:
        telemetry.clear_events()
        self._last_log_sig = None
        self._refresh_events(force=True)
        self._set_flash("已清空历史调用记录。", FG_MUTED)

    def _set_flash(self, msg: str, color: str) -> None:
        self._flash_message = msg
        self._flash_until = time.time() + 12.0
        self._flash_label.config(fg=color)
        self._flash_var.set(msg)

    def _latest_tool_event(self) -> dict[str, Any] | None:
        for ev in reversed(self._events):
            if ev.get("event") in ("tool_start", "tool_end"):
                return ev
        return None

    def _refresh_processes(self) -> None:
        self._servers = telemetry.scan_active_mcp_servers(exclude_pid=os.getpid())
        self._update_status_display()

    def _refresh_events(self, force: bool = False) -> None:
        events = telemetry.load_recent_events(limit=80)
        last_ts = events[-1].get("ts", "") if events else ""
        sig = (len(events), f"{last_ts}:{events[-1].get('event', '') if events else ''}")
        self._events = events
        if force or sig != self._last_log_sig:
            self._last_log_sig = sig
            self._render_log(events)
        self._update_status_display()

    def _render_log(self, events: list[dict[str, Any]]) -> None:
        self._log_text.config(state=tk.NORMAL)
        self._log_text.delete("1.0", tk.END)

        if not events:
            self._log_text.insert(
                tk.END,
                "暂无调用记录。\n当 Antigravity 或 DeepSeek Harness 调用 SolidWorks 工具时，这里会实时显示记录。\n",
                "muted",
            )
        else:
            for ev in events:
                ts = _short_time(str(ev.get("ts", "")))
                caller = ev.get("caller", "Unknown")
                etype = ev.get("event", "")
                tool = ev.get("tool", "")
                status = ev.get("status", "")
                dur = ev.get("duration_ms", 0.0)
                detail = str(ev.get("detail", "")).strip()

                if etype == "server_started":
                    line = f"[{ts}] [{caller}] 服务已上线 (PID {ev.get('pid', '?')})\n"
                    tag = "online"
                elif etype == "tool_start":
                    suffix = f" ({detail})" if detail else ""
                    line = f"[{ts}] [{caller}] 正在调用 {tool}{suffix}...\n"
                    tag = "running"
                elif etype == "tool_end":
                    if status == "ok":
                        line = f"[{ts}] [{caller}] {tool} -> 成功 ({dur}ms)\n"
                        tag = "ok"
                    else:
                        err_txt = f": {detail}" if detail else ""
                        line = f"[{ts}] [{caller}] {tool} -> 失败 ({dur}ms){err_txt}\n"
                        tag = "error"
                else:
                    line = f"[{ts}] [{caller}] {etype} {tool}\n"
                    tag = "muted"

                self._log_text.insert(tk.END, line, tag)

        self._log_text.see(tk.END)
        self._log_text.config(state=tk.DISABLED)

    def _update_status_display(self) -> None:
        if self._flash_message and time.time() > self._flash_until:
            self._flash_message = ""
            self._flash_var.set("")

        # Client pills
        agy_pids = [s["pid"] for s in self._servers if s["caller"] == "Antigravity"]
        dsh_pids = [s["pid"] for s in self._servers if s["caller"] == "DeepSeek Harness"]

        if agy_pids:
            self._agy_pill.config(
                text=f"Antigravity: 已连接 (PID {agy_pids[0]})",
                fg=ACCENT_GREEN,
            )
        else:
            self._agy_pill.config(text="Antigravity: 未连接", fg=FG_MUTED)

        if dsh_pids:
            self._dsh_pill.config(
                text=f"DeepSeek Harness: 已连接 (PID {dsh_pids[0]})",
                fg=ACCENT_GREEN,
            )
        else:
            self._dsh_pill.config(text="DeepSeek Harness: 未连接", fg=FG_MUTED)

        # Banner LED + headline
        latest = self._latest_tool_event()
        now = time.time()
        if latest is not None:
            age = now - float(latest.get("epoch", 0.0))
            is_running = latest.get("event") == "tool_start" and age <= 30.0
            if is_running or age <= ACTIVE_WINDOW_SEC:
                self._led_canvas.itemconfig(self._led_id, fill=ACCENT_GREEN)
                caller = latest.get("caller", "Unknown")
                tool = latest.get("tool", "")
                if is_running:
                    self._headline_var.set("确认正在调用 SolidWorks 插件！")
                    self._subtitle_var.set(f"来源: {caller} | 正在执行: {tool}")
                else:
                    dur = latest.get("duration_ms", 0.0)
                    self._headline_var.set("确认刚刚调用过 SolidWorks 插件！")
                    self._subtitle_var.set(
                        f"来源: {caller} | 工具: {tool} | 耗时 {dur}ms ({_format_age(age)})"
                    )
                return

        if self._servers:
            self._led_canvas.itemconfig(self._led_id, fill=ACCENT_BLUE)
            summary = ", ".join(f"{s['caller']} (PID {s['pid']})" for s in self._servers[:3])
            self._headline_var.set("插件在线待命（已挂载）")
            self._subtitle_var.set(f"已连接客户端: {summary}")
            return

        self._led_canvas.itemconfig(self._led_id, fill=MUTED_GRAY)
        self._headline_var.set("未检测到活跃插件连接")
        self._subtitle_var.set("当前无客户端挂载 SolidWorks MCP，可点击下方自测按钮验证。")

    def _schedule_loops(self) -> None:
        self.root.after(500, self._tick_events)
        self.root.after(2000, self._tick_processes)

    def _tick_events(self) -> None:
        self._refresh_events()
        self.root.after(500, self._tick_events)

    def _tick_processes(self) -> None:
        self._refresh_processes()
        self.root.after(2000, self._tick_processes)


def main() -> None:
    _enable_dpi_awareness()
    root = tk.Tk()
    SolidWorksMonitorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
