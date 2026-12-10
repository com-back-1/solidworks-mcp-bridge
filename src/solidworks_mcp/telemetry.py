"""Lightweight MCP call telemetry and caller identification for SolidWorks MCP."""

from __future__ import annotations

import ctypes
import json
import os
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
RUNTIME_DIR = PROJECT_ROOT / "runtime"
ACTIVITY_LOG_PATH = RUNTIME_DIR / "activity.jsonl"

_MAX_LOG_BYTES = 256 * 1024
_TRIM_KEEP_LINES = 200
_TH32CS_SNAPPROCESS = 0x00000002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def snapshot_processes() -> dict[int, tuple[int, str]]:
    """Return a map of pid -> (parent_pid, exe_name) using Win32 Toolhelp32."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return {}

    result: dict[int, tuple[int, str]] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return result
        while True:
            result[int(entry.th32ProcessID)] = (
                int(entry.th32ParentProcessID),
                str(entry.szExeFile),
            )
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snap)
    return result


def query_image_path(pid: int) -> str:
    """Return full executable path for a PID, or empty string if inaccessible."""
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _match_client_label(text: str) -> str | None:
    low = text.lower()
    if any(tok in low for tok in ("antigravity", "language_server", "codeium")):
        return "Antigravity"
    if any(tok in low for tok in ("deepseek", "\\.dsh\\", "/.dsh/", "dsh-runtimes", "dsh.exe")):
        return "DeepSeek Harness"
    return None


def identify_caller(
    pid: int | None = None,
    proc_map: dict[int, tuple[int, str]] | None = None,
) -> str:
    """Identify whether a process was launched by Antigravity or DeepSeek Harness."""
    if pid is None:
        env_caller = os.environ.get("SW_MCP_CALLER", "").strip()
        if env_caller:
            return env_caller

    try:
        if proc_map is None:
            proc_map = snapshot_processes()
        cur = os.getpid() if pid is None else pid
        immediate_parent_name = ""
        visited: set[int] = set()

        for depth in range(6):
            if cur in visited or cur not in proc_map:
                break
            visited.add(cur)
            ppid, exe_name = proc_map[cur]
            if depth == 1 and exe_name:
                immediate_parent_name = exe_name
            if depth >= 1:
                img_path = query_image_path(cur)
                label = _match_client_label(f"{exe_name} {img_path}")
                if label:
                    return label
            if ppid <= 0 or ppid == cur:
                break
            cur = ppid

        return immediate_parent_name or "Unknown"
    except Exception:
        return "Unknown"


def scan_active_mcp_servers(exclude_pid: int | None = None) -> list[dict[str, Any]]:
    """Find running solidworks-mcp Python server processes and their host clients."""
    try:
        proc_map = snapshot_processes()
    except Exception:
        return []

    target_suffix = os.path.normcase(str(PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"))
    servers: list[dict[str, Any]] = []
    for pid, (_ppid, exe_name) in proc_map.items():
        if exclude_pid is not None and pid == exclude_pid:
            continue
        if exe_name.lower() not in ("python.exe", "python3.exe"):
            continue
        img = query_image_path(pid)
        if not img:
            continue
        if os.path.normcase(img) == target_suffix:
            servers.append(
                {
                    "pid": pid,
                    "caller": identify_caller(pid=pid, proc_map=proc_map),
                    "exe": img,
                }
            )
    return servers


def _trim_log_if_needed(path: Path) -> None:
    try:
        if not path.is_file() or path.stat().st_size <= _MAX_LOG_BYTES:
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        kept = lines[-_TRIM_KEEP_LINES:]
        path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    except Exception:
        pass


def record_event(
    event_type: str,
    tool: str = "",
    status: str = "ok",
    duration_ms: float = 0.0,
    detail: str = "",
    caller: str = "",
) -> None:
    """Append a single telemetry event to runtime/activity.jsonl safely."""
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "epoch": round(time.time(), 3),
            "pid": os.getpid(),
            "caller": caller or identify_caller(),
            "event": event_type,
            "tool": tool,
            "status": status,
            "duration_ms": round(float(duration_ms), 1),
            "detail": detail,
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with ACTIVITY_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line)
        _trim_log_if_needed(ACTIVITY_LOG_PATH)
    except Exception:
        pass


def load_recent_events(limit: int = 80) -> list[dict[str, Any]]:
    """Read and parse the most recent telemetry events from activity.jsonl."""
    try:
        if not ACTIVITY_LOG_PATH.is_file():
            return []
        lines = ACTIVITY_LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        events: list[dict[str, Any]] = []
        for raw in lines[-limit:]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    events.append(obj)
            except json.JSONDecodeError:
                continue
        return events
    except Exception:
        return []


def clear_events() -> None:
    """Clear all recorded telemetry events."""
    try:
        if ACTIVITY_LOG_PATH.is_file():
            ACTIVITY_LOG_PATH.write_text("", encoding="utf-8")
    except Exception:
        pass
