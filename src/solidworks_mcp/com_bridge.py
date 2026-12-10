"""Version-agnostic SolidWorks COM automation bridge.

All SolidWorks COM calls are dispatched onto a dedicated single-threaded
apartment (STA) worker thread so callers (including asyncio MCP servers)
never hit RPC_E_WRONG_THREAD or block the event loop.

Units convention across this bridge:
- Linear dimensions and coordinates: millimeters (mm)
- Angles: degrees (deg)
- Mass: kilograms (kg), Volume: mm^3, Surface area: mm^2
"""

from __future__ import annotations

import base64
import csv
import ctypes
import io
import math
import os
import subprocess
import tempfile
import winreg
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

MM_TO_M = 0.001
M_TO_MM = 1000.0
DEG_TO_RAD = math.pi / 180.0
RAD_TO_DEG = 180.0 / math.pi

DOC_TYPE_NAMES = {
    1: "part",
    2: "assembly",
    3: "drawing",
}

DOC_EXT_TO_TYPE = {
    ".sldprt": 1,
    ".sldasm": 2,
    ".slddrw": 3,
}

TEMPLATE_PREF_IDS = {
    "part": 8,      # swDefaultTemplatePart
    "assembly": 9,  # swDefaultTemplateAssembly
    "drawing": 10,  # swDefaultTemplateDrawing
}

TEMPLATE_EXTS = {
    "part": ".prtdot",
    "assembly": ".asmdot",
    "drawing": ".drwdot",
}

STANDARD_PLANE_ALIASES = {
    "front": 0,
    "front plane": 0,
    "front_plane": 0,
    "前视": 0,
    "前视基准面": 0,
    "top": 1,
    "top plane": 1,
    "top_plane": 1,
    "上视": 1,
    "上视基准面": 1,
    "right": 2,
    "right plane": 2,
    "right_plane": 2,
    "右视": 2,
    "右视基准面": 2,
}

VIEW_ORIENTATION_IDS = {
    "front": 1,
    "back": 2,
    "left": 3,
    "right": 4,
    "top": 5,
    "bottom": 6,
    "isometric": 7,
    "iso": 7,
    "trimetric": 8,
    "dimetric": 9,
}

MATE_TYPE_MAP = {
    "coincident": 0,
    "concentric": 1,
    "perpendicular": 2,
    "parallel": 3,
    "tangent": 4,
    "distance": 5,
    "angle": 6,
    "lock": 12,
}

END_CONDITION_MAP = {
    "blind": 0,
    "through_all": 1,
    "mid_plane": 6,
    "through_all_both": 9,
}


def normalize_plane_alias(plane: str) -> int | str:
    """Resolve standard Chinese/English plane aliases to RefPlane index 0..2,
    or return the trimmed custom plane name.
    """
    cleaned = (plane or "").strip()
    key = cleaned.lower()
    if key in STANDARD_PLANE_ALIASES:
        return STANDARD_PLANE_ALIASES[key]
    return cleaned


def _vt_byref_i4(initial: int = 0) -> Any:
    import pythoncom
    import win32com.client

    return win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, initial)


def _vt_byref_bstr(initial: str = "") -> Any:
    import pythoncom
    import win32com.client

    return win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_BSTR, initial)


def _vt_null_dispatch() -> Any:
    import pythoncom
    import win32com.client

    return win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)


def _query_process_image_path(pid: int) -> str | None:
    """Query full executable path for a running PID via Win32 API."""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf_len = ctypes.c_ulong(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(handle)


def find_running_solidworks_processes() -> list[dict[str, Any]]:
    """Detect currently running SLDWORKS.exe processes without spawning PowerShell."""
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError:
        return []

    results: list[dict[str, Any]] = []
    reader = csv.reader(io.StringIO(proc.stdout or ""))
    for row in reader:
        if len(row) >= 2 and row[0].lower() == "sldworks.exe":
            try:
                pid = int(row[1])
            except ValueError:
                continue
            results.append(
                {
                    "name": row[0],
                    "pid": pid,
                    "path": _query_process_image_path(pid),
                }
            )
    return results


def _find_registered_progids() -> list[str]:
    """List SolidWorks Application ProgIDs currently registered under HKCR."""
    candidates = ["SldWorks.Application"] + [
        f"SldWorks.Application.{ver}" for ver in range(38, 24, -1)
    ]
    found: list[str] = []
    for progid in candidates:
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid):
                found.append(progid)
        except OSError:
            continue
    return found


def discover_installed_solidworks() -> dict[str, Any]:
    """Discover SolidWorks installations on disk and COM ProgIDs in Registry."""
    registered_progids = _find_registered_progids()
    exe_paths: list[str] = []
    seen_lower: set[str] = set()

    def _add_exe(p: Path) -> None:
        if p.is_file():
            norm = str(p)
            low = norm.lower()
            if low not in seen_lower:
                seen_lower.add(low)
                exe_paths.append(norm)

    # 1. Registry HKLM\SOFTWARE\SolidWorks\*
    for reg_path in (
        r"SOFTWARE\SolidWorks",
        r"SOFTWARE\WOW6432Node\SolidWorks",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as base:
                idx = 0
                while True:
                    try:
                        subname = winreg.EnumKey(base, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(base, subname) as sub:
                            val, _ = winreg.QueryValueEx(sub, "InstallDir")
                            _add_exe(Path(val) / "SOLIDWORKS" / "SLDWORKS.exe")
                            _add_exe(Path(val) / "SLDWORKS.exe")
                    except OSError:
                        continue
        except OSError:
            continue

    # 2. Common install roots on C:, D:, E:
    roots = [
        Path("C:/Program Files"),
        Path("D:/Program Files"),
        Path("D:/"),
        Path("E:/Program Files"),
        Path("E:/"),
    ]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for entry in root.iterdir():
                if not entry.is_dir():
                    continue
                low_name = entry.name.lower()
                if "solidworks" in low_name or low_name.startswith("sw20"):
                    _add_exe(entry / "SOLIDWORKS" / "SLDWORKS.exe")
                    _add_exe(entry / "SLDWORKS.exe")
        except OSError:
            continue

    return {
        "registered_progids": registered_progids,
        "installations": exe_paths,
    }


def _com_call_or_prop(obj: Any, attr: str) -> Any:
    """Invoke a zero-arg COM method or return property value if not callable."""
    val = getattr(obj, attr)
    return val() if callable(val) else val


def _unwrap_com_scalar(val: Any) -> Any:
    if isinstance(val, (tuple, list)) and len(val) > 0:
        return val[0]
    return val


class SolidWorksBridge:
    """Thread-safe STA COM bridge to SolidWorks."""

    def __init__(self) -> None:
        self._sw: Any = None
        self._executor: ThreadPoolExecutor | None = None

    def _ensure_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            import pythoncom

            self._executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="solidworks-sta",
                initializer=pythoncom.CoInitialize,
            )
        return self._executor

    def run(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Execute a callable on the dedicated STA COM thread."""
        executor = self._ensure_executor()
        future = executor.submit(fn, *args, **kwargs)
        return future.result()

    # ------------------------------------------------------------------
    # Connection & Diagnostics
    # ------------------------------------------------------------------
    def _is_connected(self) -> bool:
        if self._sw is None:
            return False
        try:
            _ = self._sw.RevisionNumber()
            return True
        except Exception:
            self._sw = None
            return False

    def _attach_via_rot(self) -> Any:
        import pythoncom
        import win32com.client

        rot = pythoncom.GetRunningObjectTable()
        enum = rot.EnumRunning()
        ctx = pythoncom.CreateBindCtx(0)
        while True:
            monikers = enum.Next(1)
            if not monikers:
                break
            moniker = monikers[0]
            try:
                display = moniker.GetDisplayName(ctx, None)
            except Exception:
                continue
            low = (display or "").lower()
            if "sldworks" in low or "solidworks" in low:
                try:
                    unk = rot.GetObject(moniker)
                    disp = unk.QueryInterface(pythoncom.IID_IDispatch)
                    sw = win32com.client.Dispatch(disp)
                    if hasattr(sw, "RevisionNumber"):
                        return sw
                except Exception:
                    continue
        return None

    def _format_com_error(self, detail: str = "") -> str:
        discovery = discover_installed_solidworks()
        running = find_running_solidworks_processes()
        installs = discovery["installations"]
        progids = discovery["registered_progids"]

        lines = ["无法连接到 SolidWorks COM 接口。"]
        if detail:
            lines.append(f"原因: {detail}")
        if not progids:
            lines.append("诊断: 当前 Windows 注册表中未检测到任何 SldWorks.Application COM 注册项。")
            if installs:
                lines.append("请使用【管理员权限】打开终端并执行以下命令之一进行 COM 注册（仅需一次）：")
                for exe in installs:
                    lines.append(f'  "{exe}" /regserver')
            else:
                lines.append("请以管理员权限运行一次您的 SLDWORKS.exe，或执行: \"<SolidWorks目录>\\SLDWORKS.exe\" /regserver")
        elif not running:
            lines.append("诊断: COM 已注册，但未检测到正在运行的 SLDWORKS.exe。请先启动 SolidWorks 或传 launch_if_not_running=true。")
        return "\n".join(lines)

    def _require_sw(self) -> Any:
        if not self._is_connected():
            self.connect(launch_if_not_running=False)
        return self._sw

    def _require_doc(self, expected_type: int | None = None) -> Any:
        sw = self._require_sw()
        doc = sw.ActiveDoc
        if doc is None:
            raise RuntimeError("当前没有打开的 SolidWorks 文档。请先调用 sw_new_document 或 sw_open_document。")
        if expected_type is not None:
            dtype = int(doc.GetType())
            if dtype != expected_type:
                want = DOC_TYPE_NAMES.get(expected_type, str(expected_type))
                got = DOC_TYPE_NAMES.get(dtype, str(dtype))
                raise RuntimeError(f"当前激活文档类型为 {got}，但此操作需要 {want} 文档。")
        return doc

    def get_status(self) -> dict[str, Any]:
        running = find_running_solidworks_processes()
        discovery = discover_installed_solidworks()
        connected = self._is_connected()
        revision = None
        active_doc = None
        if connected:
            try:
                revision = str(self._sw.RevisionNumber())
            except Exception:
                revision = None
            try:
                if self._sw.ActiveDoc is not None:
                    active_doc = self._summarize_doc(self._sw.ActiveDoc)
            except Exception:
                active_doc = None

        reg_commands = [f'"{exe}" /regserver' for exe in discovery["installations"]]
        return {
            "connected": connected,
            "revision": revision,
            "running_processes": running,
            "registered_progids": discovery["registered_progids"],
            "installations": discovery["installations"],
            "active_doc": active_doc,
            "com_registration_missing": len(discovery["registered_progids"]) == 0,
            "regserver_commands": reg_commands if not discovery["registered_progids"] else [],
        }

    def connect(
        self,
        launch_if_not_running: bool = False,
        visible: bool = True,
        progid: str = "",
    ) -> dict[str, Any]:
        import win32com.client

        if self._is_connected():
            return {
                "connected": True,
                "source": "cached",
                "revision": str(self._sw.RevisionNumber()),
                "active_doc": self._summarize_doc(self._sw.ActiveDoc) if self._sw.ActiveDoc is not None else None,
            }

        # 1. Try Running Object Table (version-agnostic attachment to any running SolidWorks)
        rot_sw = self._attach_via_rot()
        if rot_sw is not None:
            self._sw = rot_sw
            return {
                "connected": True,
                "source": "rot",
                "revision": str(self._sw.RevisionNumber()),
                "active_doc": self._summarize_doc(self._sw.ActiveDoc) if self._sw.ActiveDoc is not None else None,
            }

        # 2. Try GetActiveObject across user progid + SldWorks.Application + .36..26
        candidates: list[str] = []
        if progid.strip():
            candidates.append(progid.strip())
        candidates.append("SldWorks.Application")
        candidates.extend(f"SldWorks.Application.{ver}" for ver in range(36, 25, -1))

        last_err = ""
        for pid_str in candidates:
            try:
                sw = win32com.client.GetActiveObject(pid_str)
                self._sw = sw
                return {
                    "connected": True,
                    "source": f"GetActiveObject({pid_str})",
                    "revision": str(sw.RevisionNumber()),
                    "active_doc": self._summarize_doc(sw.ActiveDoc) if sw.ActiveDoc is not None else None,
                }
            except Exception as exc:
                last_err = str(exc)

        # 3. Optionally launch a new instance via Dispatch
        if launch_if_not_running:
            for pid_str in candidates:
                try:
                    sw = win32com.client.Dispatch(pid_str)
                    sw.Visible = bool(visible)
                    self._sw = sw
                    return {
                        "connected": True,
                        "source": f"Dispatch({pid_str})",
                        "revision": str(sw.RevisionNumber()),
                        "active_doc": None,
                    }
                except Exception as exc:
                    last_err = str(exc)

        raise RuntimeError(self._format_com_error(last_err))

    # ------------------------------------------------------------------
    # Document Management & Export
    # ------------------------------------------------------------------
    def _summarize_doc(self, doc: Any) -> dict[str, Any]:
        dtype = int(doc.GetType())
        config_name = ""
        try:
            cfg = doc.ConfigurationManager.ActiveConfiguration
            if cfg is not None:
                config_name = str(cfg.Name)
        except Exception:
            pass
        return {
            "title": str(doc.GetTitle()),
            "path": str(doc.GetPathName()),
            "type": DOC_TYPE_NAMES.get(dtype, str(dtype)),
            "active_configuration": config_name,
            "modified": bool(doc.GetSaveFlag()),
        }

    def _resolve_template(self, sw: Any, doc_type: str, template_path: str) -> str:
        if template_path.strip():
            p = Path(template_path.strip())
            if not p.is_file():
                raise FileNotFoundError(f"指定的模板文件不存在: {template_path}")
            return str(p)

        pref_id = TEMPLATE_PREF_IDS[doc_type]
        tpl = str(sw.GetUserPreferenceStringValue(pref_id) or "").strip()
        if tpl and Path(tpl).is_file():
            return tpl

        ext = TEMPLATE_EXTS[doc_type]
        discovery = discover_installed_solidworks()
        for exe in discovery["installations"]:
            sw_root = Path(exe).parent.parent
            for search_sub in (
                sw_root / "SOLIDWORKS" / "lang" / "chinese-simplified" / "Tutorial",
                sw_root / "SOLIDWORKS" / "lang" / "english" / "Tutorial",
                sw_root / "SOLIDWORKS" / "data" / "templates",
                sw_root / "data" / "templates",
            ):
                if search_sub.is_dir():
                    matches = sorted(search_sub.rglob(f"*{ext}"))
                    if matches:
                        return str(matches[0])

        raise RuntimeError(
            f"未找到默认的 {doc_type} 模板 ({ext})。请在 SolidWorks 选项中设置默认模板，或通过 template_path 指定。"
        )

    def new_document(self, doc_type: str = "part", template_path: str = "") -> dict[str, Any]:
        dt = doc_type.strip().lower()
        if dt not in TEMPLATE_PREF_IDS:
            raise ValueError(f"不支持的文档类型: {doc_type}，可选 part / assembly / drawing")
        sw = self._require_sw()
        tpl = self._resolve_template(sw, dt, template_path)
        doc = sw.NewDocument(tpl, 0, 0.0, 0.0)
        if doc is None:
            raise RuntimeError(f"使用模板 {tpl} 创建 {dt} 文档失败。")
        return {"template": tpl, "doc": self._summarize_doc(doc)}

    def open_document(
        self,
        file_path: str,
        read_only: bool = False,
        silent: bool = True,
    ) -> dict[str, Any]:
        p = Path(file_path)
        if not p.is_file():
            raise FileNotFoundError(f"文件不存在: {file_path}")
        sw = self._require_sw()
        ext = p.suffix.lower()

        if ext in DOC_EXT_TO_TYPE:
            dtype = DOC_EXT_TO_TYPE[ext]
            opts = 0
            if silent:
                opts |= 1   # swOpenDocOptions_Silent
            if read_only:
                opts |= 2   # swOpenDocOptions_ReadOnly
            err = _vt_byref_i4(0)
            warn = _vt_byref_i4(0)
            doc = sw.OpenDoc6(str(p), dtype, opts, "", err, warn)
            if doc is None:
                raise RuntimeError(f"打开文档失败: {file_path} (error={err.value}, warning={warn.value})")
            return {"doc": self._summarize_doc(doc), "warnings": int(warn.value)}

        if ext in (".step", ".stp", ".iges", ".igs", ".stl"):
            err = _vt_byref_i4(0)
            doc = sw.LoadFile4(str(p), "", None, err)
            if doc is None:
                raise RuntimeError(f"导入中性格式失败: {file_path} (error={err.value})")
            return {"doc": self._summarize_doc(doc), "imported_from": str(p)}

        raise ValueError(f"不支持的文件扩展名: {ext}")

    def get_active_doc(self) -> dict[str, Any]:
        doc = self._require_doc()
        return self._summarize_doc(doc)

    def list_open_docs(self) -> list[dict[str, Any]]:
        sw = self._require_sw()
        docs = sw.GetDocuments()
        if not docs:
            return []
        return [self._summarize_doc(d) for d in docs if d is not None]

    def save_document(self, file_path: str = "", silent: bool = True) -> dict[str, Any]:
        doc = self._require_doc()
        err = _vt_byref_i4(0)
        warn = _vt_byref_i4(0)
        opts = 1 if silent else 0  # swSaveAsOptions_Silent

        target = file_path.strip()
        if not target:
            existing = str(doc.GetPathName() or "").strip()
            if not existing:
                raise RuntimeError("文档尚未保存过路径，请传入 file_path 指定保存位置。")
            ok = bool(doc.Save3(opts, err, warn))
            if not ok:
                raise RuntimeError(f"保存失败 (error={err.value}, warning={warn.value})")
            return {"saved": True, "path": existing, "warnings": int(warn.value)}

        out = Path(target)
        out.parent.mkdir(parents=True, exist_ok=True)
        ok = bool(doc.Extension.SaveAs3(str(out), 0, opts, None, None, err, warn))
        if not ok:
            raise RuntimeError(f"另存为失败: {out} (error={err.value}, warning={warn.value})")
        return {"saved": True, "path": str(out), "warnings": int(warn.value)}

    def export_document(self, output_path: str, format: str = "") -> dict[str, Any]:
        doc = self._require_doc()
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        fmt = format.strip().lower().lstrip(".") or out.suffix.lower().lstrip(".")
        if not fmt:
            raise ValueError("无法推断导出格式，请提供带扩展名的 output_path 或明确指定 format。")

        if fmt in ("png", "jpg", "jpeg", "bmp"):
            if fmt == "bmp":
                ok = bool(doc.SaveBMP(str(out), 1280, 800))
                if not ok:
                    raise RuntimeError(f"导出 BMP 失败: {out}")
            else:
                from PIL import Image

                with tempfile.NamedTemporaryFile(suffix=".bmp", delete=False) as tf:
                    tmp_bmp = tf.name
                try:
                    ok = bool(doc.SaveBMP(tmp_bmp, 1280, 800))
                    if not ok:
                        raise RuntimeError("SolidWorks SaveBMP 失败")
                    with Image.open(tmp_bmp) as img:
                        if fmt in ("jpg", "jpeg") and img.mode != "RGB":
                            img = img.convert("RGB")
                        img.save(str(out))
                finally:
                    if os.path.exists(tmp_bmp):
                        os.remove(tmp_bmp)
            return {"exported": True, "format": fmt, "path": str(out)}

        if fmt in ("step", "stp", "iges", "igs", "stl", "pdf", "dxf", "dwg"):
            err = _vt_byref_i4(0)
            warn = _vt_byref_i4(0)
            ok = bool(doc.Extension.SaveAs3(str(out), 0, 1, None, None, err, warn))
            if not ok:
                raise RuntimeError(f"导出 {fmt.upper()} 失败: {out} (error={err.value}, warning={warn.value})")
            return {"exported": True, "format": fmt, "path": str(out), "warnings": int(warn.value)}

        raise ValueError(f"不支持的导出格式: {fmt}")

    def close_document(self, doc_title: str = "") -> dict[str, Any]:
        sw = self._require_sw()
        title = doc_title.strip()
        if not title:
            doc = self._require_doc()
            title = str(doc.GetTitle())
        sw.CloseDoc(title)
        return {"closed": title}

    def rebuild(self, force: bool = True) -> dict[str, Any]:
        doc = self._require_doc()
        ok = bool(doc.ForceRebuild3(False)) if force else bool(doc.EditRebuild3())
        return {"rebuilt": ok, "force": force, "title": str(doc.GetTitle())}

    # ------------------------------------------------------------------
    # 2D Sketching (mm)
    # ------------------------------------------------------------------
    def _select_plane(self, doc: Any, plane: str) -> str:
        resolved = normalize_plane_alias(plane)
        if isinstance(resolved, int):
            ref_planes: list[Any] = []
            feat = _com_call_or_prop(doc, "FirstFeature")
            while feat is not None:
                try:
                    ftype = str(feat.GetTypeName2() or "")
                except Exception:
                    ftype = ""
                if ftype == "RefPlane":
                    ref_planes.append(feat)
                    if len(ref_planes) > resolved:
                        break
                feat = feat.GetNextFeature()
            if len(ref_planes) <= resolved:
                raise RuntimeError(f"未在文档中找到第 {resolved + 1} 个基准面 (RefPlane)。")
            target = ref_planes[resolved]
            ok = bool(target.Select2(False, 0))
            if not ok:
                raise RuntimeError(f"选择基准面 '{target.Name}' 失败。")
            return str(target.Name)

        ok = bool(
            doc.Extension.SelectByID2(
                resolved,
                "PLANE",
                0.0,
                0.0,
                0.0,
                False,
                0,
                _vt_null_dispatch(),
                0,
            )
        )
        if not ok:
            raise RuntimeError(f"未找到或无法选中基准面: {resolved}")
        return resolved

    def _in_sketch_mode(self, doc: Any) -> bool:
        try:
            return doc.SketchManager.ActiveSketch is not None
        except Exception:
            return False

    def start_sketch(self, plane: str = "front") -> dict[str, Any]:
        doc = self._require_doc()
        doc.ClearSelection2(True)
        plane_name = self._select_plane(doc, plane)
        doc.SketchManager.InsertSketch(True)
        return {"sketch_started": True, "plane": plane_name}

    def end_sketch(self) -> dict[str, Any]:
        doc = self._require_doc()
        if self._in_sketch_mode(doc):
            doc.SketchManager.InsertSketch(True)
        doc.ClearSelection2(True)
        return {"sketch_closed": True}

    def _require_sketch(self) -> Any:
        doc = self._require_doc()
        if not self._in_sketch_mode(doc):
            raise RuntimeError("当前未处于草图编辑状态，请先调用 sw_start_sketch。")
        return doc.SketchManager

    def sketch_line(
        self,
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        construction: bool = False,
    ) -> dict[str, Any]:
        sm = self._require_sketch()
        p1 = (x1_mm * MM_TO_M, y1_mm * MM_TO_M, 0.0)
        p2 = (x2_mm * MM_TO_M, y2_mm * MM_TO_M, 0.0)
        seg = sm.CreateCenterLine(*p1, *p2) if construction else sm.CreateLine(*p1, *p2)
        if seg is None:
            raise RuntimeError("创建草图线段失败。")
        return {"created": "centerline" if construction else "line", "from_mm": [x1_mm, y1_mm], "to_mm": [x2_mm, y2_mm]}

    def sketch_rectangle(
        self,
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        mode: str = "corner",
    ) -> dict[str, Any]:
        sm = self._require_sketch()
        m = mode.strip().lower()
        p1 = (x1_mm * MM_TO_M, y1_mm * MM_TO_M, 0.0)
        p2 = (x2_mm * MM_TO_M, y2_mm * MM_TO_M, 0.0)
        if m == "center":
            segs = sm.CreateCenterRectangle(*p1, *p2)
        elif m == "corner":
            segs = sm.CreateCornerRectangle(*p1, *p2)
        else:
            raise ValueError(f"不支持的矩形模式: {mode}，可选 corner / center")
        if segs is None:
            raise RuntimeError("创建草图矩形失败。")
        return {"created": f"rectangle_{m}", "p1_mm": [x1_mm, y1_mm], "p2_mm": [x2_mm, y2_mm]}

    def sketch_circle(self, cx_mm: float, cy_mm: float, radius_mm: float) -> dict[str, Any]:
        if radius_mm <= 0:
            raise ValueError("圆半径必须大于 0。")
        sm = self._require_sketch()
        seg = sm.CreateCircleByRadius(cx_mm * MM_TO_M, cy_mm * MM_TO_M, 0.0, radius_mm * MM_TO_M)
        if seg is None:
            raise RuntimeError("创建草图圆失败。")
        return {"created": "circle", "center_mm": [cx_mm, cy_mm], "radius_mm": radius_mm}

    def sketch_arc(
        self,
        cx_mm: float,
        cy_mm: float,
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        direction: int = 1,
    ) -> dict[str, Any]:
        sm = self._require_sketch()
        dir_val = 1 if int(direction) >= 0 else -1
        seg = sm.CreateArc(
            cx_mm * MM_TO_M,
            cy_mm * MM_TO_M,
            0.0,
            x1_mm * MM_TO_M,
            y1_mm * MM_TO_M,
            0.0,
            x2_mm * MM_TO_M,
            y2_mm * MM_TO_M,
            0.0,
            dir_val,
        )
        if seg is None:
            raise RuntimeError("创建草图圆弧失败。")
        return {
            "created": "arc",
            "center_mm": [cx_mm, cy_mm],
            "start_mm": [x1_mm, y1_mm],
            "end_mm": [x2_mm, y2_mm],
            "direction": dir_val,
        }

    def sketch_polygon(
        self,
        cx_mm: float,
        cy_mm: float,
        radius_mm: float,
        sides: int = 6,
        inscribed: bool = True,
    ) -> dict[str, Any]:
        if radius_mm <= 0:
            raise ValueError("多边形半径必须大于 0。")
        if sides < 3:
            raise ValueError("多边形边数必须 >= 3。")
        sm = self._require_sketch()
        segs = sm.CreatePolygon(
            cx_mm * MM_TO_M,
            cy_mm * MM_TO_M,
            0.0,
            (cx_mm + radius_mm) * MM_TO_M,
            cy_mm * MM_TO_M,
            0.0,
            int(sides),
            bool(inscribed),
        )
        if segs is None:
            raise RuntimeError("创建草图多边形失败。")
        return {
            "created": "polygon",
            "center_mm": [cx_mm, cy_mm],
            "radius_mm": radius_mm,
            "sides": int(sides),
            "inscribed": bool(inscribed),
        }

    # ------------------------------------------------------------------
    # 3D Modeling Features (mm / degrees)
    # ------------------------------------------------------------------
    def _ensure_sketch_selected_if_needed(self, doc: Any) -> None:
        if self._in_sketch_mode(doc):
            return
        # Check if anything is already selected; if not, select the latest sketch.
        sel_mgr = doc.SelectionManager
        if int(sel_mgr.GetSelectedObjectCount2(-1)) > 0:
            return
        feat = _com_call_or_prop(doc, "FirstFeature")
        last_sketch = None
        while feat is not None:
            try:
                if str(feat.GetTypeName2() or "") == "ProfileFeature":
                    last_sketch = feat
            except Exception:
                pass
            feat = feat.GetNextFeature()
        if last_sketch is not None:
            last_sketch.Select2(False, 0)

    def extrude_boss(
        self,
        depth_mm: float,
        direction: str = "blind",
        draft_deg: float = 0.0,
        draft_outward: bool = False,
        flip_direction: bool = False,
        merge: bool = True,
    ) -> dict[str, Any]:
        doc = self._require_doc(1)
        self._ensure_sketch_selected_if_needed(doc)
        dir_key = direction.strip().lower()
        if dir_key not in ("blind", "through_all", "mid_plane"):
            raise ValueError(f"不支持的拉伸方向: {direction}")
        t1 = END_CONDITION_MAP[dir_key]
        d1 = max(float(depth_mm), 0.0) * MM_TO_M
        has_draft = abs(draft_deg) > 1e-9
        feat = doc.FeatureManager.FeatureExtrusion2(
            True,                       # Sd: single-ended
            bool(flip_direction),       # Flip
            bool(flip_direction),       # Dir
            t1,                         # T1
            0,                          # T2
            d1,                         # D1
            0.0,                        # D2
            has_draft,                  # Dchk1
            False,                      # Dchk2
            bool(draft_outward),        # Ddir1
            False,                      # Ddir2
            abs(draft_deg) * DEG_TO_RAD,# Dang1
            0.0,                        # Dang2
            False,                      # OffsetReverse1
            False,                      # OffsetReverse2
            False,                      # TranslateSurface1
            False,                      # TranslateSurface2
            bool(merge),                # Merge
            True,                       # UseFeatScope
            True,                       # UseAutoSelect
            0,                          # T0 (sketch plane)
            0.0,                        # StartOffset
            False,                      # FlipStartOffset
        )
        if feat is None:
            raise RuntimeError("拉伸凸台特征创建失败，请确认草图闭合且无自交。")
        return {"feature": str(feat.Name), "type": "extrude_boss", "depth_mm": depth_mm, "direction": dir_key}

    def extrude_cut(
        self,
        depth_mm: float = 0.0,
        direction: str = "through_all",
        draft_deg: float = 0.0,
        flip_direction: bool = False,
        both_directions: bool = False,
    ) -> dict[str, Any]:
        doc = self._require_doc(1)
        self._ensure_sketch_selected_if_needed(doc)
        dir_key = direction.strip().lower()
        if dir_key not in END_CONDITION_MAP:
            raise ValueError(f"不支持的切除方向: {direction}")
        t1 = END_CONDITION_MAP[dir_key]
        d1 = max(float(depth_mm), 0.0) * MM_TO_M
        has_draft = abs(draft_deg) > 1e-9
        feat = doc.FeatureManager.FeatureCut3(
            not bool(both_directions),  # Sd
            bool(flip_direction),       # Flip
            bool(flip_direction),       # Dir
            t1,                         # T1
            t1 if both_directions else 0,  # T2
            d1,                         # D1
            d1 if both_directions else 0.0,  # D2
            has_draft,                  # Dchk1
            False,                      # Dchk2
            False,                      # Ddir1
            False,                      # Ddir2
            abs(draft_deg) * DEG_TO_RAD,# Dang1
            0.0,                        # Dang2
            False,                      # OffsetReverse1
            False,                      # OffsetReverse2
            False,                      # TranslateSurface1
            False,                      # TranslateSurface2
            False,                      # NormalCut
            True,                       # UseFeatScope
            True,                       # UseAutoSelect
            False,                      # AssemblyFeatureScope
            False,                      # AutoSelectComponents
            False,                      # PropagateFeatureToParts
            0,                          # T0
            0.0,                        # StartOffset
            False,                      # FlipStartOffset
        )
        if feat is None:
            raise RuntimeError("拉伸切除特征创建失败，请确认草图及实体相交有效。")
        return {"feature": str(feat.Name), "type": "extrude_cut", "depth_mm": depth_mm, "direction": dir_key}

    def revolve_boss(
        self,
        angle_deg: float = 360.0,
        both_directions: bool = False,
        flip_direction: bool = False,
        merge: bool = True,
    ) -> dict[str, Any]:
        doc = self._require_doc(1)
        self._ensure_sketch_selected_if_needed(doc)
        ang_rad = float(angle_deg) * DEG_TO_RAD
        feat = doc.FeatureManager.FeatureRevolve2(
            not bool(both_directions),  # SingleDir
            True,                       # IsSolid
            False,                      # IsThin
            False,                      # IsCut
            bool(flip_direction),       # ReverseDir
            False,                      # BothDirectionUpToSameEntity
            0,                          # Dir1Type (Blind)
            0,                          # Dir2Type
            ang_rad,                    # Dir1Angle
            ang_rad if both_directions else 0.0,  # Dir2Angle
            False,                      # OffsetReverse1
            False,                      # OffsetReverse2
            0.0,                        # OffsetDistance1
            0.0,                        # OffsetDistance2
            0,                          # ThinType
            0.0,                        # ThinThickness1
            0.0,                        # ThinThickness2
            bool(merge),                # Merge
            True,                       # UseFeatScope
            True,                       # UseAutoSelect
        )
        if feat is None:
            raise RuntimeError("旋转凸台创建失败，请确认草图包含中心线（旋转轴）和闭合轮廓。")
        return {"feature": str(feat.Name), "type": "revolve_boss", "angle_deg": angle_deg}

    def _select_all_solid_edges(self, doc: Any) -> int:
        doc.ClearSelection2(True)
        bodies = doc.GetBodies2(0, True)  # swSolidBody=0
        count = 0
        if bodies:
            for body in bodies:
                edges = body.GetEdges()
                if edges:
                    for edge in edges:
                        if edge.Select4(True, _vt_null_dispatch()):
                            count += 1
        return count

    def fillet(self, radius_mm: float, select_all_edges: bool = False) -> dict[str, Any]:
        if radius_mm <= 0:
            raise ValueError("圆角半径必须大于 0。")
        doc = self._require_doc(1)
        edge_count = 0
        if select_all_edges:
            edge_count = self._select_all_solid_edges(doc)
            if edge_count == 0:
                raise RuntimeError("未在当前零件实体上找到可选边线。")

        r_m = float(radius_mm) * MM_TO_M
        feat = doc.FeatureManager.FeatureFillet3(
            1,      # Options: uniform radius
            r_m,    # R1
            0.0,    # R2
            0.0,    # Rho
            0,      # Ftyp: simple
            0,      # OverflowType: default
            0,      # ConicRhoType
            (), (), (), (), (), (), (),
        )
        if feat is None:
            raise RuntimeError("圆角特征创建失败（半径可能过大，或未选中有效边线/面）。")
        return {"feature": str(feat.Name), "type": "fillet", "radius_mm": radius_mm, "selected_edges": edge_count}

    def chamfer(
        self,
        distance_mm: float,
        angle_deg: float = 45.0,
        select_all_edges: bool = False,
    ) -> dict[str, Any]:
        if distance_mm <= 0:
            raise ValueError("倒角距离必须大于 0。")
        doc = self._require_doc(1)
        edge_count = 0
        if select_all_edges:
            edge_count = self._select_all_solid_edges(doc)
            if edge_count == 0:
                raise RuntimeError("未在当前零件实体上找到可选边线。")

        feat = doc.FeatureManager.InsertFeatureChamfer(
            4,                              # Options: propagate along tangent
            1,                              # ChamferType: Angle-Distance
            float(distance_mm) * MM_TO_M,   # Width
            float(angle_deg) * DEG_TO_RAD,  # Angle
            0.0,                            # OtherDist
            0.0, 0.0, 0.0,
        )
        if feat is None:
            raise RuntimeError("倒角特征创建失败（倒角尺寸可能过大，或未选中有效边线）。")
        return {
            "feature": str(feat.Name),
            "type": "chamfer",
            "distance_mm": distance_mm,
            "angle_deg": angle_deg,
            "selected_edges": edge_count,
        }

    def shell(self, thickness_mm: float, outward: bool = False) -> dict[str, Any]:
        if thickness_mm <= 0:
            raise ValueError("抽壳壁厚必须大于 0。")
        doc = self._require_doc(1)
        doc.InsertFeatureShell(float(thickness_mm) * MM_TO_M, bool(outward))
        return {"type": "shell", "thickness_mm": thickness_mm, "outward": bool(outward)}

    # ------------------------------------------------------------------
    # Inspection, Parameters & Properties
    # ------------------------------------------------------------------
    def _is_feature_suppressed(self, feat: Any) -> bool:
        try:
            res = feat.IsSuppressed2(1, None)
            if isinstance(res, (tuple, list)):
                return bool(res[0])
            return bool(res)
        except Exception:
            try:
                return bool(feat.IsSuppressed())
            except Exception:
                return False

    def list_features(self, include_suppressed: bool = True, max_count: int = 200) -> list[dict[str, Any]]:
        doc = self._require_doc()
        features: list[dict[str, Any]] = []
        feat = _com_call_or_prop(doc, "FirstFeature")
        while feat is not None and len(features) < max_count:
            sup = self._is_feature_suppressed(feat)
            if include_suppressed or not sup:
                features.append(
                    {
                        "name": str(feat.Name),
                        "type": str(feat.GetTypeName2()),
                        "suppressed": sup,
                    }
                )
            feat = feat.GetNextFeature()
        return features

    def get_dimensions(self, feature_filter: str = "") -> list[dict[str, Any]]:
        doc = self._require_doc()
        filt = feature_filter.strip().lower()
        dims: list[dict[str, Any]] = []
        seen: set[str] = set()

        feat = _com_call_or_prop(doc, "FirstFeature")
        while feat is not None:
            fname = str(feat.Name)
            if not filt or filt in fname.lower():
                disp_dim = feat.GetFirstDisplayDimension()
                while disp_dim is not None:
                    try:
                        dim = disp_dim.GetDimension2(0)
                        if dim is not None:
                            full_name = str(dim.FullName)
                            if full_name not in seen:
                                seen.add(full_name)
                                raw_val = float(_unwrap_com_scalar(dim.GetSystemValue3(1, None)))
                                dim_type = int(dim.GetType())
                                # swAngularDimension = 1
                                is_angle = dim_type == 1
                                value = raw_val * RAD_TO_DEG if is_angle else raw_val * M_TO_MM
                                dims.append(
                                    {
                                        "name": full_name,
                                        "feature": fname,
                                        "value": round(value, 6),
                                        "unit": "deg" if is_angle else "mm",
                                        "is_angle": is_angle,
                                    }
                                )
                    except Exception:
                        pass
                    disp_dim = feat.GetNextDisplayDimension(disp_dim)
            feat = feat.GetNextFeature()
        return dims

    def set_dimension(
        self,
        dimension_name: str,
        value: float,
        is_angle: bool = False,
        rebuild: bool = True,
    ) -> dict[str, Any]:
        doc = self._require_doc()
        param = doc.Parameter(dimension_name)
        if param is None:
            raise RuntimeError(f"未找到尺寸参数: {dimension_name}。请先用 sw_get_dimensions 查看完整尺寸名称。")

        si_val = float(value) * DEG_TO_RAD if is_angle else float(value) * MM_TO_M
        param.SetSystemValue3(si_val, 1, None)
        rebuilt = False
        if rebuild:
            rebuilt = bool(doc.ForceRebuild3(False))
        return {
            "dimension": dimension_name,
            "value": value,
            "unit": "deg" if is_angle else "mm",
            "rebuilt": rebuilt,
        }

    def get_mass_properties(self) -> dict[str, Any]:
        doc = self._require_doc()
        mp = doc.Extension.CreateMassProperty()
        if mp is None:
            raise RuntimeError("无法创建质量属性对象（当前文档可能为空或处于工程图模式）。")

        com = list(mp.CenterOfMass)
        moments = list(mp.PrincipalMomentsOfInertia)
        result: dict[str, Any] = {
            "mass_kg": round(float(mp.Mass), 6),
            "volume_mm3": round(float(mp.Volume) * (M_TO_MM ** 3), 4),
            "surface_area_mm2": round(float(mp.SurfaceArea) * (M_TO_MM ** 2), 4),
            "center_of_mass_mm": [round(float(c) * M_TO_MM, 4) for c in com[:3]],
            "principal_moments_kg_m2": [round(float(m), 8) for m in moments[:3]],
        }
        if int(doc.GetType()) == 1:
            try:
                box = doc.GetPartBox(True)
                if box and len(box) >= 6:
                    result["bounding_box_mm"] = {
                        "min": [round(float(box[i]) * M_TO_MM, 4) for i in range(3)],
                        "max": [round(float(box[i]) * M_TO_MM, 4) for i in range(3, 6)],
                        "size": [round((float(box[i + 3]) - float(box[i])) * M_TO_MM, 4) for i in range(3)],
                    }
            except Exception:
                pass
        return result

    def get_custom_properties(self, configuration: str = "") -> list[dict[str, Any]]:
        doc = self._require_doc()
        mgr = doc.Extension.CustomPropertyManager(configuration)
        names = mgr.GetNames()
        if not names:
            return []
        items: list[dict[str, Any]] = []
        for pname in names:
            val_out = _vt_byref_bstr("")
            resolved_out = _vt_byref_bstr("")
            mgr.Get4(str(pname), False, val_out, resolved_out)
            items.append(
                {
                    "name": str(pname),
                    "value": str(val_out.value or ""),
                    "resolved_value": str(resolved_out.value or ""),
                    "configuration": configuration,
                }
            )
        return items

    def set_custom_property(
        self,
        name: str,
        value: str,
        configuration: str = "",
    ) -> dict[str, Any]:
        doc = self._require_doc()
        mgr = doc.Extension.CustomPropertyManager(configuration)
        # swCustomInfoText = 30, swCustomPropertyDeleteAndAdd = 2
        res = int(mgr.Add3(name, 30, str(value), 2))
        return {
            "name": name,
            "value": value,
            "configuration": configuration,
            "result_code": res,
        }

    # ------------------------------------------------------------------
    # View & Visual Inspection
    # ------------------------------------------------------------------
    def set_view(self, orientation: str = "isometric", zoom_to_fit: bool = True) -> dict[str, Any]:
        doc = self._require_doc()
        key = orientation.strip().lower()
        if key not in VIEW_ORIENTATION_IDS:
            raise ValueError(f"不支持的视角名称: {orientation}")
        doc.ShowNamedView2("", VIEW_ORIENTATION_IDS[key])
        if zoom_to_fit:
            doc.ViewZoomtofit2()
        return {"orientation": key, "zoom_to_fit": zoom_to_fit}

    def capture_view(
        self,
        output_path: str = "",
        width: int = 1280,
        height: int = 800,
        orientation: str = "",
        zoom_to_fit: bool = True,
    ) -> dict[str, Any]:
        from PIL import Image

        doc = self._require_doc()
        if orientation.strip():
            self.set_view(orientation, zoom_to_fit=zoom_to_fit)
        elif zoom_to_fit:
            doc.ViewZoomtofit2()

        if output_path.strip():
            out_png = Path(output_path.strip())
            out_png.parent.mkdir(parents=True, exist_ok=True)
        else:
            fd, tmp_name = tempfile.mkstemp(prefix="sw_view_", suffix=".png")
            os.close(fd)
            out_png = Path(tmp_name)

        fd_bmp, tmp_bmp = tempfile.mkstemp(prefix="sw_raw_", suffix=".bmp")
        os.close(fd_bmp)
        try:
            ok = bool(doc.SaveBMP(tmp_bmp, int(width), int(height)))
            if not ok:
                raise RuntimeError("SolidWorks 视图截图 SaveBMP 失败。")
            with Image.open(tmp_bmp) as img:
                img.save(str(out_png), format="PNG")
                actual_w, actual_h = img.size
            png_bytes = out_png.read_bytes()
        finally:
            if os.path.exists(tmp_bmp):
                os.remove(tmp_bmp)

        return {
            "path": str(out_png),
            "width": actual_w,
            "height": actual_h,
            "png_base64": base64.b64encode(png_bytes).decode("ascii"),
        }

    # ------------------------------------------------------------------
    # Assembly Operations
    # ------------------------------------------------------------------
    def add_component(
        self,
        part_path: str,
        x_mm: float = 0.0,
        y_mm: float = 0.0,
        z_mm: float = 0.0,
    ) -> dict[str, Any]:
        p = Path(part_path)
        if not p.is_file():
            raise FileNotFoundError(f"组件文件不存在: {part_path}")
        sw = self._require_sw()
        doc = self._require_doc(2)
        dtype = DOC_EXT_TO_TYPE.get(p.suffix.lower(), 1)
        err = _vt_byref_i4(0)
        warn = _vt_byref_i4(0)
        # Ensure component document is loaded silently before AddComponent5
        sw.OpenDoc6(str(p), dtype, 1, "", err, warn)
        # Re-activate assembly doc if OpenDoc6 switched focus
        sw.ActivateDoc3(str(doc.GetTitle()), False, 0, err)

        comp = doc.AddComponent5(
            str(p),
            0,      # swAddComponentConfigOptions_CurrentSelectedConfig
            "",
            False,
            "",
            float(x_mm) * MM_TO_M,
            float(y_mm) * MM_TO_M,
            float(z_mm) * MM_TO_M,
        )
        if comp is None:
            raise RuntimeError(f"向装配体插入组件失败: {part_path}")
        return {"component": str(comp.Name2), "path": str(p), "position_mm": [x_mm, y_mm, z_mm]}

    def list_components(self, top_level_only: bool = True) -> list[dict[str, Any]]:
        doc = self._require_doc(2)
        comps = doc.GetComponents(bool(top_level_only))
        if not comps:
            return []
        result: list[dict[str, Any]] = []
        for comp in comps:
            if comp is None:
                continue
            origin_mm = [0.0, 0.0, 0.0]
            try:
                xf = comp.Transform2
                if xf is not None:
                    arr = xf.ArrayData
                    if arr and len(arr) >= 12:
                        origin_mm = [round(float(arr[9 + i]) * M_TO_MM, 4) for i in range(3)]
            except Exception:
                pass
            result.append(
                {
                    "name": str(comp.Name2),
                    "path": str(comp.GetPathName()),
                    "suppressed": bool(comp.IsSuppressed()),
                    "fixed": bool(comp.IsFixed()),
                    "origin_mm": origin_mm,
                }
            )
        return result

    def add_mate(
        self,
        entity1: str,
        entity1_type: str,
        entity2: str,
        entity2_type: str,
        mate_type: str = "coincident",
        distance_mm: float = 0.0,
        angle_deg: float = 0.0,
        flip: bool = False,
    ) -> dict[str, Any]:
        doc = self._require_doc(2)
        mkey = mate_type.strip().lower()
        if mkey not in MATE_TYPE_MAP:
            raise ValueError(f"不支持的配合类型: {mate_type}")
        doc.ClearSelection2(True)

        ok1 = bool(
            doc.Extension.SelectByID2(
                entity1, entity1_type.upper(), 0.0, 0.0, 0.0, False, 1, _vt_null_dispatch(), 0
            )
        )
        if not ok1:
            raise RuntimeError(f"未能选中第一个配合实体: {entity1} ({entity1_type})")

        ok2 = bool(
            doc.Extension.SelectByID2(
                entity2, entity2_type.upper(), 0.0, 0.0, 0.0, True, 1, _vt_null_dispatch(), 0
            )
        )
        if not ok2:
            raise RuntimeError(f"未能选中第二个配合实体: {entity2} ({entity2_type})")

        err = _vt_byref_i4(0)
        mate = doc.AddMate5(
            MATE_TYPE_MAP[mkey],
            2,  # swMateAlignCLOSEST
            bool(flip),
            float(distance_mm) * MM_TO_M,
            0.0,
            0.0,
            1.0,
            1.0,
            float(angle_deg) * DEG_TO_RAD,
            0.0,
            0.0,
            False,
            False,
            0,
            err,
        )
        if mate is None or int(err.value) != 1 and int(err.value) != 0:
            # swAddMateError_NoError = 1
            if mate is None:
                raise RuntimeError(f"添加配合失败 (error={err.value})")
        return {"mate_type": mkey, "entity1": entity1, "entity2": entity2, "error_status": int(err.value)}

    # ------------------------------------------------------------------
    # Macros
    # ------------------------------------------------------------------
    def run_macro(
        self,
        macro_path: str,
        module_name: str = "main",
        procedure_name: str = "main",
    ) -> dict[str, Any]:
        p = Path(macro_path)
        if not p.is_file():
            raise FileNotFoundError(f"宏文件不存在: {macro_path}")
        sw = self._require_sw()
        err = _vt_byref_i4(0)
        ok = bool(sw.RunMacro2(str(p), module_name, procedure_name, 0, err))
        if not ok:
            raise RuntimeError(f"运行宏失败: {macro_path} (error={err.value})")
        return {"ran": True, "macro": str(p), "module": module_name, "procedure": procedure_name}
