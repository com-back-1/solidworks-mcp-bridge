"""MCP stdio server exposing SolidWorks COM automation tools.

Designed for dual compatibility with Antigravity and DeepSeek Harness (DSH):
- Strict JSON Schema subset on every tool (type/properties/required/additionalProperties/items/enum/description/default only)
- Lazy COM connection (never launches or touches SolidWorks during startup or probe)
- All diagnostics go to stderr only so stdout stays strictly JSON-RPC
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from typing import Any, Callable

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from . import telemetry
from .com_bridge import SolidWorksBridge

logging.basicConfig(
    level=logging.INFO,
    format="[solidworks-mcp] %(levelname)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("solidworks_mcp")


def _schema(
    properties: dict[str, dict[str, Any]] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    s: dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
        "additionalProperties": False,
    }
    if required:
        s["required"] = required
    return s


def _str_prop(description: str, default: str | None = None, enum: list[str] | None = None) -> dict[str, Any]:
    p: dict[str, Any] = {"type": "string", "description": description}
    if default is not None:
        p["default"] = default
    if enum is not None:
        p["enum"] = enum
    return p


def _num_prop(description: str, default: float | None = None) -> dict[str, Any]:
    p: dict[str, Any] = {"type": "number", "description": description}
    if default is not None:
        p["default"] = default
    return p


def _int_prop(description: str, default: int | None = None) -> dict[str, Any]:
    p: dict[str, Any] = {"type": "integer", "description": description}
    if default is not None:
        p["default"] = default
    return p


def _bool_prop(description: str, default: bool | None = None) -> dict[str, Any]:
    p: dict[str, Any] = {"type": "boolean", "description": description}
    if default is not None:
        p["default"] = default
    return p


TOOL_SPECS: list[tuple[str, str, dict[str, Any]]] = [
    # Connection & Diagnostics
    (
        "sw_status",
        "检查本机 SolidWorks 运行进程、COM 注册状态、已检测安装路径及当前激活文档。",
        _schema(),
    ),
    (
        "sw_connect",
        "连接本机 SolidWorks（自动附着正在运行的任意版本；可选未运行时启动）。",
        _schema(
            {
                "launch_if_not_running": _bool_prop("如果当前没有运行 SolidWorks，是否尝试启动新实例。", False),
                "visible": _bool_prop("启动新实例时是否显示 SolidWorks 窗口。", True),
                "progid": _str_prop("可选指定 COM ProgID（如 SldWorks.Application.34），留空则自动检测。", ""),
            }
        ),
    ),
    # Document Management & Export
    (
        "sw_new_document",
        "新建 SolidWorks 文档（零件 part / 装配体 assembly / 工程图 drawing）。",
        _schema(
            {
                "doc_type": _str_prop("文档类型。", "part", ["part", "assembly", "drawing"]),
                "template_path": _str_prop("可选模板文件路径（.prtdot/.asmdot/.drwdot），留空使用默认模板。", ""),
            }
        ),
    ),
    (
        "sw_open_document",
        "打开 SolidWorks 文档（.sldprt/.sldasm/.slddrw）或导入中性格式（.step/.stp/.iges/.igs/.stl）。",
        _schema(
            {
                "file_path": _str_prop("待打开文件的完整路径。"),
                "read_only": _bool_prop("是否以只读方式打开。", False),
                "silent": _bool_prop("是否静默打开以减少弹窗阻塞。", True),
            },
            required=["file_path"],
        ),
    ),
    (
        "sw_get_active_doc",
        "获取当前激活 SolidWorks 文档的标题、路径、类型、激活配置和修改状态。",
        _schema(),
    ),
    (
        "sw_list_open_docs",
        "列出当前 SolidWorks 中所有已打开的文档。",
        _schema(),
    ),
    (
        "sw_save_document",
        "保存当前激活文档；若传入 file_path 则执行另存为。",
        _schema(
            {
                "file_path": _str_prop("可选另存为路径；留空则保存到当前文档原路径。", ""),
                "silent": _bool_prop("是否静默保存。", True),
            }
        ),
    ),
    (
        "sw_export_document",
        "将当前激活文档导出为 STEP / IGES / STL / PDF / DXF / DWG / PNG / JPG / BMP 格式。",
        _schema(
            {
                "output_path": _str_prop("导出目标文件完整路径。"),
                "format": _str_prop(
                    "可选目标格式（留空则从 output_path 扩展名自动推断）。",
                    "",
                    ["", "step", "stp", "iges", "igs", "stl", "pdf", "dxf", "dwg", "png", "jpg", "jpeg", "bmp"],
                ),
            },
            required=["output_path"],
        ),
    ),
    (
        "sw_close_document",
        "关闭指定标题的文档；留空则关闭当前激活文档。",
        _schema({"doc_title": _str_prop("要关闭的文档标题，留空表示当前激活文档。", "")}),
    ),
    (
        "sw_rebuild",
        "重建当前激活文档以更新所有特征与尺寸。",
        _schema({"force": _bool_prop("是否执行强制重建（Ctrl+Q / ForceRebuild3）。", True)}),
    ),
    # 2D Sketching (mm)
    (
        "sw_start_sketch",
        "在指定基准面上进入 2D 草图编辑状态（支持中英文标准基准面别名或自定义基准面名）。",
        _schema(
            {
                "plane": _str_prop("基准面名称，如 front/top/right、Front Plane、前视基准面等。", "front"),
            }
        ),
    ),
    (
        "sw_end_sketch",
        "退出当前草图编辑状态并清除选择。",
        _schema(),
    ),
    (
        "sw_sketch_line",
        "在当前草图中绘制直线或构造中心线（单位：mm）。",
        _schema(
            {
                "x1_mm": _num_prop("起点 X 坐标 (mm)。"),
                "y1_mm": _num_prop("起点 Y 坐标 (mm)。"),
                "x2_mm": _num_prop("终点 X 坐标 (mm)。"),
                "y2_mm": _num_prop("终点 Y 坐标 (mm)。"),
                "construction": _bool_prop("是否为构造线/中心线（旋转特征轴线需设为 true）。", False),
            },
            required=["x1_mm", "y1_mm", "x2_mm", "y2_mm"],
        ),
    ),
    (
        "sw_sketch_rectangle",
        "在当前草图中绘制边角矩形或中心矩形（单位：mm）。",
        _schema(
            {
                "x1_mm": _num_prop("第一点 X 坐标 (mm)：corner 模式为角点，center 模式为中心点。"),
                "y1_mm": _num_prop("第一点 Y 坐标 (mm)：corner 模式为角点，center 模式为中心点。"),
                "x2_mm": _num_prop("第二点（角点）X 坐标 (mm)。"),
                "y2_mm": _num_prop("第二点（角点）Y 坐标 (mm)。"),
                "mode": _str_prop("矩形模式：corner（边角矩形）或 center（中心矩形）。", "corner", ["corner", "center"]),
            },
            required=["x1_mm", "y1_mm", "x2_mm", "y2_mm"],
        ),
    ),
    (
        "sw_sketch_circle",
        "在当前草图中以圆心和半径绘制圆（单位：mm）。",
        _schema(
            {
                "cx_mm": _num_prop("圆心 X 坐标 (mm)。", 0.0),
                "cy_mm": _num_prop("圆心 Y 坐标 (mm)。", 0.0),
                "radius_mm": _num_prop("圆半径 (mm)。"),
            },
            required=["radius_mm"],
        ),
    ),
    (
        "sw_sketch_arc",
        "在当前草图中以圆心、起点、终点绘制圆弧（单位：mm）。",
        _schema(
            {
                "cx_mm": _num_prop("圆心 X 坐标 (mm)。"),
                "cy_mm": _num_prop("圆心 Y 坐标 (mm)。"),
                "x1_mm": _num_prop("起点 X 坐标 (mm)。"),
                "y1_mm": _num_prop("起点 Y 坐标 (mm)。"),
                "x2_mm": _num_prop("终点 X 坐标 (mm)。"),
                "y2_mm": _num_prop("终点 Y 坐标 (mm)。"),
                "direction": _int_prop("圆弧方向：1 为逆时针，-1 为顺时针。", 1),
            },
            required=["cx_mm", "cy_mm", "x1_mm", "y1_mm", "x2_mm", "y2_mm"],
        ),
    ),
    (
        "sw_sketch_polygon",
        "在当前草图中绘制正多边形（单位：mm）。",
        _schema(
            {
                "cx_mm": _num_prop("中心 X 坐标 (mm)。", 0.0),
                "cy_mm": _num_prop("中心 Y 坐标 (mm)。", 0.0),
                "radius_mm": _num_prop("多边形半径 (mm)。"),
                "sides": _int_prop("边数（>= 3）。", 6),
                "inscribed": _bool_prop("true 表示内切圆半径，false 表示外接圆半径。", True),
            },
            required=["radius_mm"],
        ),
    ),
    # 3D Modeling Features (mm / deg)
    (
        "sw_extrude_boss",
        "基于当前（或最近）草图创建拉伸凸台特征（单位：mm / 度）。",
        _schema(
            {
                "depth_mm": _num_prop("拉伸深度 (mm)。"),
                "direction": _str_prop("终止条件。", "blind", ["blind", "through_all", "mid_plane"]),
                "draft_deg": _num_prop("拔模角度 (度)，0 表示不拔模。", 0.0),
                "draft_outward": _bool_prop("是否向外拔模。", False),
                "flip_direction": _bool_prop("是否反向拉伸。", False),
                "merge": _bool_prop("是否合并结果实体。", True),
            },
            required=["depth_mm"],
        ),
    ),
    (
        "sw_extrude_cut",
        "基于当前（或最近）草图创建拉伸切除特征（单位：mm / 度）。",
        _schema(
            {
                "depth_mm": _num_prop("切除深度 (mm)，仅 blind 模式生效。", 0.0),
                "direction": _str_prop(
                    "终止条件。",
                    "through_all",
                    ["blind", "through_all", "mid_plane", "through_all_both"],
                ),
                "draft_deg": _num_prop("拔模角度 (度)。", 0.0),
                "flip_direction": _bool_prop("是否反向切除。", False),
                "both_directions": _bool_prop("是否双向切除。", False),
            }
        ),
    ),
    (
        "sw_revolve_boss",
        "基于包含中心线的草图创建旋转凸台特征（角度单位：度）。",
        _schema(
            {
                "angle_deg": _num_prop("旋转角度 (度)。", 360.0),
                "both_directions": _bool_prop("是否双向对称旋转。", False),
                "flip_direction": _bool_prop("是否反向旋转。", False),
                "merge": _bool_prop("是否合并结果实体。", True),
            }
        ),
    ),
    (
        "sw_fillet",
        "创建等半径圆角特征（单位：mm）。可对当前已选边线/面或整个实体所有边线倒圆。",
        _schema(
            {
                "radius_mm": _num_prop("圆角半径 (mm)。"),
                "select_all_edges": _bool_prop("为 true 时自动选中当前零件实体的全部边线。", False),
            },
            required=["radius_mm"],
        ),
    ),
    (
        "sw_chamfer",
        "创建角度-距离倒角特征（单位：mm / 度）。",
        _schema(
            {
                "distance_mm": _num_prop("倒角距离 (mm)。"),
                "angle_deg": _num_prop("倒角角度 (度)。", 45.0),
                "select_all_edges": _bool_prop("为 true 时自动选中当前零件实体的全部边线。", False),
            },
            required=["distance_mm"],
        ),
    ),
    (
        "sw_shell",
        "对当前零件执行抽壳特征（单位：mm）。",
        _schema(
            {
                "thickness_mm": _num_prop("壁厚 (mm)。"),
                "outward": _bool_prop("是否向外抽壳。", False),
            },
            required=["thickness_mm"],
        ),
    ),
    # Inspection, Parameters & Properties
    (
        "sw_list_features",
        "列出当前文档的特征树条目（名称、类型、抑制状态）。",
        _schema(
            {
                "include_suppressed": _bool_prop("是否包含已抑制特征。", True),
                "max_count": _int_prop("最多返回特征条数。", 200),
            }
        ),
    ),
    (
        "sw_get_dimensions",
        "读取当前文档中的所有驱动尺寸及其名称、当前值（mm 或 deg）与是否角度尺寸。",
        _schema(
            {
                "feature_filter": _str_prop("可选特征名过滤关键字（不区分大小写）。", ""),
            }
        ),
    ),
    (
        "sw_set_dimension",
        "修改指定名称尺寸的值（线性用 mm，角度用度）并可选自动重建。修改前应先用 sw_get_dimensions 确认名称。",
        _schema(
            {
                "dimension_name": _str_prop("尺寸全名，例如 D1@草图1 或 D1@Sketch1。"),
                "value": _num_prop("新数值（线性单位 mm，角度单位 度）。"),
                "is_angle": _bool_prop("该尺寸是否为角度尺寸。", False),
                "rebuild": _bool_prop("修改后是否立即强制重建文档。", True),
            },
            required=["dimension_name", "value"],
        ),
    ),
    (
        "sw_get_mass_properties",
        "计算当前模型质量（kg）、体积（mm³）、表面积（mm²）、质心（mm）及零件包围盒（mm）。",
        _schema(),
    ),
    (
        "sw_get_custom_properties",
        "读取当前文档自定义属性列表（名称、表达式与解析值）。",
        _schema({"configuration": _str_prop("配置名称，留空表示文件级自定义属性。", "")}),
    ),
    (
        "sw_set_custom_property",
        "写入或更新当前文档自定义文本属性。",
        _schema(
            {
                "name": _str_prop("属性名称。"),
                "value": _str_prop("属性值（文本）。"),
                "configuration": _str_prop("配置名称，留空表示文件级自定义属性。", ""),
            },
            required=["name", "value"],
        ),
    ),
    # View & Visual Inspection
    (
        "sw_set_view",
        "切换当前 SolidWorks 视口标准方向并可选缩放到合适大小。",
        _schema(
            {
                "orientation": _str_prop(
                    "目标视角。",
                    "isometric",
                    ["front", "back", "left", "right", "top", "bottom", "isometric", "trimetric", "dimetric"],
                ),
                "zoom_to_fit": _bool_prop("切换后是否缩放到合适大小。", True),
            }
        ),
    ),
    (
        "sw_capture_view",
        "截取当前 SolidWorks 三维视口为 PNG 图片并返回图像内容，供直接视觉核对几何效果。",
        _schema(
            {
                "output_path": _str_prop("可选保存 PNG 的目标路径，留空则保存到临时文件。", ""),
                "width": _int_prop("截图宽度（像素）。", 1280),
                "height": _int_prop("截图高度（像素）。", 800),
                "orientation": _str_prop(
                    "截图前可选切换的标准视角，留空保持当前视角。",
                    "",
                    ["", "front", "back", "left", "right", "top", "bottom", "isometric", "trimetric", "dimetric"],
                ),
                "zoom_to_fit": _bool_prop("截图前是否缩放到合适大小。", True),
                "include_image": _bool_prop("是否在工具返回值中附带 PNG 图片数据块。", True),
            }
        ),
    ),
    # Assembly Operations
    (
        "sw_add_component",
        "向当前激活的装配体插入零部件（位置坐标单位：mm）。",
        _schema(
            {
                "part_path": _str_prop("要插入的零件或子装配体完整路径。"),
                "x_mm": _num_prop("放置 X 坐标 (mm)。", 0.0),
                "y_mm": _num_prop("放置 Y 坐标 (mm)。", 0.0),
                "z_mm": _num_prop("放置 Z 坐标 (mm)。", 0.0),
            },
            required=["part_path"],
        ),
    ),
    (
        "sw_list_components",
        "列出当前激活装配体中的组件及其路径、抑制/固定状态与原点坐标（mm）。",
        _schema({"top_level_only": _bool_prop("是否仅列出顶层组件。", True)}),
    ),
    (
        "sw_add_mate",
        "在当前装配体中为两个已命名实体添加配合（coincident/concentric/parallel/perpendicular/tangent/distance/angle/lock）。",
        _schema(
            {
                "entity1": _str_prop("第一个实体选择名（如 Face1@Part1-1）。"),
                "entity1_type": _str_prop("第一个实体类型（如 FACE、EDGE、PLANE、AXIS）。"),
                "entity2": _str_prop("第二个实体选择名。"),
                "entity2_type": _str_prop("第二个实体类型（如 FACE、EDGE、PLANE、AXIS）。"),
                "mate_type": _str_prop(
                    "配合类型。",
                    "coincident",
                    ["coincident", "concentric", "perpendicular", "parallel", "tangent", "distance", "angle", "lock"],
                ),
                "distance_mm": _num_prop("距离配合数值 (mm)。", 0.0),
                "angle_deg": _num_prop("角度配合数值 (度)。", 0.0),
                "flip": _bool_prop("是否反转配合对齐方向。", False),
            },
            required=["entity1", "entity1_type", "entity2", "entity2_type"],
        ),
    ),
    # Macros
    (
        "sw_run_macro",
        "运行本地 SolidWorks 宏文件（.swp/.swb/.dll）。",
        _schema(
            {
                "macro_path": _str_prop("宏文件完整路径。"),
                "module_name": _str_prop("模块名称。", "main"),
                "procedure_name": _str_prop("入口过程名称。", "main"),
            },
            required=["macro_path"],
        ),
    ),
]


def get_tool_definitions() -> list[types.Tool]:
    """Build the full list of MCP Tool descriptors."""
    return [
        types.Tool(name=name, description=desc, input_schema=schema)
        for name, desc, schema in TOOL_SPECS
    ]


def _build_dispatch_table(bridge: SolidWorksBridge) -> dict[str, Callable[..., Any]]:
    return {
        "sw_status": lambda a: bridge.get_status(),
        "sw_connect": lambda a: bridge.connect(
            launch_if_not_running=bool(a.get("launch_if_not_running", False)),
            visible=bool(a.get("visible", True)),
            progid=str(a.get("progid", "")),
        ),
        "sw_new_document": lambda a: bridge.new_document(
            doc_type=str(a.get("doc_type", "part")),
            template_path=str(a.get("template_path", "")),
        ),
        "sw_open_document": lambda a: bridge.open_document(
            file_path=str(a["file_path"]),
            read_only=bool(a.get("read_only", False)),
            silent=bool(a.get("silent", True)),
        ),
        "sw_get_active_doc": lambda a: bridge.get_active_doc(),
        "sw_list_open_docs": lambda a: bridge.list_open_docs(),
        "sw_save_document": lambda a: bridge.save_document(
            file_path=str(a.get("file_path", "")),
            silent=bool(a.get("silent", True)),
        ),
        "sw_export_document": lambda a: bridge.export_document(
            output_path=str(a["output_path"]),
            format=str(a.get("format", "")),
        ),
        "sw_close_document": lambda a: bridge.close_document(
            doc_title=str(a.get("doc_title", "")),
        ),
        "sw_rebuild": lambda a: bridge.rebuild(force=bool(a.get("force", True))),
        "sw_start_sketch": lambda a: bridge.start_sketch(plane=str(a.get("plane", "front"))),
        "sw_end_sketch": lambda a: bridge.end_sketch(),
        "sw_sketch_line": lambda a: bridge.sketch_line(
            x1_mm=float(a["x1_mm"]),
            y1_mm=float(a["y1_mm"]),
            x2_mm=float(a["x2_mm"]),
            y2_mm=float(a["y2_mm"]),
            construction=bool(a.get("construction", False)),
        ),
        "sw_sketch_rectangle": lambda a: bridge.sketch_rectangle(
            x1_mm=float(a["x1_mm"]),
            y1_mm=float(a["y1_mm"]),
            x2_mm=float(a["x2_mm"]),
            y2_mm=float(a["y2_mm"]),
            mode=str(a.get("mode", "corner")),
        ),
        "sw_sketch_circle": lambda a: bridge.sketch_circle(
            cx_mm=float(a.get("cx_mm", 0.0)),
            cy_mm=float(a.get("cy_mm", 0.0)),
            radius_mm=float(a["radius_mm"]),
        ),
        "sw_sketch_arc": lambda a: bridge.sketch_arc(
            cx_mm=float(a["cx_mm"]),
            cy_mm=float(a["cy_mm"]),
            x1_mm=float(a["x1_mm"]),
            y1_mm=float(a["y1_mm"]),
            x2_mm=float(a["x2_mm"]),
            y2_mm=float(a["y2_mm"]),
            direction=int(a.get("direction", 1)),
        ),
        "sw_sketch_polygon": lambda a: bridge.sketch_polygon(
            cx_mm=float(a.get("cx_mm", 0.0)),
            cy_mm=float(a.get("cy_mm", 0.0)),
            radius_mm=float(a["radius_mm"]),
            sides=int(a.get("sides", 6)),
            inscribed=bool(a.get("inscribed", True)),
        ),
        "sw_extrude_boss": lambda a: bridge.extrude_boss(
            depth_mm=float(a["depth_mm"]),
            direction=str(a.get("direction", "blind")),
            draft_deg=float(a.get("draft_deg", 0.0)),
            draft_outward=bool(a.get("draft_outward", False)),
            flip_direction=bool(a.get("flip_direction", False)),
            merge=bool(a.get("merge", True)),
        ),
        "sw_extrude_cut": lambda a: bridge.extrude_cut(
            depth_mm=float(a.get("depth_mm", 0.0)),
            direction=str(a.get("direction", "through_all")),
            draft_deg=float(a.get("draft_deg", 0.0)),
            flip_direction=bool(a.get("flip_direction", False)),
            both_directions=bool(a.get("both_directions", False)),
        ),
        "sw_revolve_boss": lambda a: bridge.revolve_boss(
            angle_deg=float(a.get("angle_deg", 360.0)),
            both_directions=bool(a.get("both_directions", False)),
            flip_direction=bool(a.get("flip_direction", False)),
            merge=bool(a.get("merge", True)),
        ),
        "sw_fillet": lambda a: bridge.fillet(
            radius_mm=float(a["radius_mm"]),
            select_all_edges=bool(a.get("select_all_edges", False)),
        ),
        "sw_chamfer": lambda a: bridge.chamfer(
            distance_mm=float(a["distance_mm"]),
            angle_deg=float(a.get("angle_deg", 45.0)),
            select_all_edges=bool(a.get("select_all_edges", False)),
        ),
        "sw_shell": lambda a: bridge.shell(
            thickness_mm=float(a["thickness_mm"]),
            outward=bool(a.get("outward", False)),
        ),
        "sw_list_features": lambda a: bridge.list_features(
            include_suppressed=bool(a.get("include_suppressed", True)),
            max_count=int(a.get("max_count", 200)),
        ),
        "sw_get_dimensions": lambda a: bridge.get_dimensions(
            feature_filter=str(a.get("feature_filter", "")),
        ),
        "sw_set_dimension": lambda a: bridge.set_dimension(
            dimension_name=str(a["dimension_name"]),
            value=float(a["value"]),
            is_angle=bool(a.get("is_angle", False)),
            rebuild=bool(a.get("rebuild", True)),
        ),
        "sw_get_mass_properties": lambda a: bridge.get_mass_properties(),
        "sw_get_custom_properties": lambda a: bridge.get_custom_properties(
            configuration=str(a.get("configuration", "")),
        ),
        "sw_set_custom_property": lambda a: bridge.set_custom_property(
            name=str(a["name"]),
            value=str(a["value"]),
            configuration=str(a.get("configuration", "")),
        ),
        "sw_set_view": lambda a: bridge.set_view(
            orientation=str(a.get("orientation", "isometric")),
            zoom_to_fit=bool(a.get("zoom_to_fit", True)),
        ),
        "sw_capture_view": lambda a: bridge.capture_view(
            output_path=str(a.get("output_path", "")),
            width=int(a.get("width", 1280)),
            height=int(a.get("height", 800)),
            orientation=str(a.get("orientation", "")),
            zoom_to_fit=bool(a.get("zoom_to_fit", True)),
        ),
        "sw_add_component": lambda a: bridge.add_component(
            part_path=str(a["part_path"]),
            x_mm=float(a.get("x_mm", 0.0)),
            y_mm=float(a.get("y_mm", 0.0)),
            z_mm=float(a.get("z_mm", 0.0)),
        ),
        "sw_list_components": lambda a: bridge.list_components(
            top_level_only=bool(a.get("top_level_only", True)),
        ),
        "sw_add_mate": lambda a: bridge.add_mate(
            entity1=str(a["entity1"]),
            entity1_type=str(a["entity1_type"]),
            entity2=str(a["entity2"]),
            entity2_type=str(a["entity2_type"]),
            mate_type=str(a.get("mate_type", "coincident")),
            distance_mm=float(a.get("distance_mm", 0.0)),
            angle_deg=float(a.get("angle_deg", 0.0)),
            flip=bool(a.get("flip", False)),
        ),
        "sw_run_macro": lambda a: bridge.run_macro(
            macro_path=str(a["macro_path"]),
            module_name=str(a.get("module_name", "main")),
            procedure_name=str(a.get("procedure_name", "main")),
        ),
    }


def create_server(
    bridge: SolidWorksBridge | None = None,
    caller_name: str | None = None,
) -> Server:
    """Create and configure the SolidWorks MCP Server instance."""
    sw_bridge = bridge or SolidWorksBridge()
    dispatch = _build_dispatch_table(sw_bridge)
    tools = get_tool_definitions()
    resolved_caller = caller_name or telemetry.identify_caller()

    async def on_list_tools(
        _ctx: Any,
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(
        _ctx: Any,
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        name = params.name
        args = dict(params.arguments or {})
        handler = dispatch.get(name)
        t0 = time.perf_counter()
        telemetry.record_event(
            "tool_start",
            tool=name,
            status="running",
            detail=", ".join(sorted(args.keys())),
            caller=resolved_caller,
        )
        if handler is None:
            telemetry.record_event(
                "tool_end",
                tool=name,
                status="error",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                detail=f"未知工具: {name}",
                caller=resolved_caller,
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps({"ok": False, "error": f"未知工具: {name}"}, ensure_ascii=False, indent=2),
                    )
                ],
                is_error=True,
            )
        try:
            result = await asyncio.to_thread(sw_bridge.run, handler, args)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            telemetry.record_event(
                "tool_end",
                tool=name,
                status="ok",
                duration_ms=elapsed_ms,
                caller=resolved_caller,
            )
            if name == "sw_capture_view" and isinstance(result, dict):
                include_image = bool(args.get("include_image", True))
                png_b64 = result.pop("png_base64", "")
                content: list[types.TextContent | types.ImageContent] = [
                    types.TextContent(
                        type="text",
                        text=json.dumps(result, ensure_ascii=False, indent=2),
                    )
                ]
                if include_image and png_b64:
                    content.append(
                        types.ImageContent(
                            type="image",
                            data=png_b64,
                            mime_type="image/png",
                        )
                    )
                return types.CallToolResult(content=content, is_error=False)

            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(result, ensure_ascii=False, indent=2),
                    )
                ],
                is_error=False,
            )
        except Exception as exc:
            logger.exception("Tool %s failed", name)
            telemetry.record_event(
                "tool_end",
                tool=name,
                status="error",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                detail=str(exc)[:180],
                caller=resolved_caller,
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps({"ok": False, "tool": name, "error": str(exc)}, ensure_ascii=False, indent=2),
                    )
                ],
                is_error=True,
            )

    return Server(
        name="solidworks-mcp",
        version="1.0.0",
        instructions=(
            "SolidWorks 自动化 MCP 工具集：调用任何建模/查询工具前请先用 sw_status 或 sw_connect 检查连接；"
            "所有长度与坐标使用毫米 (mm)，角度使用度 (°)。"
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


async def _run_stdio() -> None:
    caller_name = telemetry.identify_caller()
    telemetry.record_event(
        "server_started",
        status="online",
        detail="MCP stdio server initialized",
        caller=caller_name,
    )
    server = create_server(caller_name=caller_name)
    init_options = server.create_initialization_options()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, init_options)


def main() -> None:
    """Entry point for stdio MCP execution."""
    asyncio.run(_run_stdio())
