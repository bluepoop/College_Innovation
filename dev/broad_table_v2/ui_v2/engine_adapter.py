"""BroadTable v2 引擎的线程安全适配层（不修改原算法模块）。"""

from __future__ import annotations

import copy
import csv
import importlib.util
import io
import json
import math
import numbers
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .history_store import HistoryStore


UI_DIR = Path(__file__).resolve().parent
BASE_DIR = UI_DIR.parent
# 兼容两种目录布局：
#   仓库：  dev/broad_table_v2/{broad_table_v2.py, ui_v2/}
#   开发机：.../caiyuan-dc/{scripts/broad_table_v2.py, ui_v2/}
ENGINE_PATH = next(
    (
        p
        for p in (BASE_DIR / "scripts" / "broad_table_v2.py", BASE_DIR / "broad_table_v2.py")
        if p.is_file()
    ),
    BASE_DIR / "broad_table_v2.py",
)
if os.environ.get("BROADTABLE_UI_DATA_DIR"):
    # 显式指定运行时数据目录（便携使用、测试隔离）。
    DATA_DIR = Path(os.environ["BROADTABLE_UI_DATA_DIR"]).expanduser().resolve()
elif getattr(sys, "frozen", False):
    # PyInstaller onefile 每次启动都会解压到新的临时目录，数据必须放在临时目录之外，
    # 否则历史记录与上传原图会在退出后丢失。
    DATA_DIR = (
        Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        / "BroadTableV2"
        / "ui_data"
    )
else:
    DATA_DIR = UI_DIR / "data"
UPLOADS_DIR = DATA_DIR / "uploads"

_EDITABLE_FIELDS = ("label", "typ", "metal", "ph", "conc", "add", "blank_ref")
_WELL_RE = re.compile(r"^[A-H](?:[1-9]|1[0-2])$")
_CSV_HEADER = [
    "板号", "试剂", "缩写", "孔位", "行", "列", "金属", "pH", "浓度档", "样品类型",
    "R", "G", "B", "H(°)", "S(%)", "L(%)", "推算",
    "空洞ΔRGB", "空洞ΔE", "空洞ΔE00", "空白基准", "质控标记", "标签", "加样",
]


def _load_engine():
    name = "_broad_table_v2_engine_original"
    if name in sys.modules:
        return sys.modules[name]
    if not ENGINE_PATH.is_file():
        raise FileNotFoundError(f"找不到引擎源码: {ENGINE_PATH}")
    spec = importlib.util.spec_from_file_location(name, str(ENGINE_PATH))
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载引擎源码: {ENGINE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _plain(value: Any) -> Any:
    """递归转为纯 JSON 类型，避免返回 numpy 标量或 tuple-key 字典。"""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("结果中存在非有限数值")
        return result
    if hasattr(value, "item"):
        return _plain(value.item())
    return value


class EngineAdapter:
    """包装原引擎：单板会话、人工纠偏、轻改标签、导出、批处理与自检。"""

    def __init__(
        self,
        history: HistoryStore | None = None,
        data_dir: os.PathLike[str] | str | None = None,
        max_sessions: int = 6,
    ):
        self.engine = _load_engine()
        self.data_dir = Path(data_dir).expanduser().resolve() if data_dir else DATA_DIR
        self.uploads_dir = self.data_dir / "uploads"
        self.history = history or HistoryStore(self.data_dir / "history.db")
        self.max_sessions = max(1, int(max_sessions))
        self.sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.current_template_path: str | None = None
        self._lock = threading.RLock()
        self._self_test_lock = threading.Lock()
        self.batch = BatchManager(self)

    # ------------------------------------------------------------------ meta / templates
    def get_meta(self) -> dict[str, Any]:
        meta = {}
        for pid, row in self.engine.PLATE_META.items():
            meta[pid] = {
                "reagent": row[0],
                "abbr": row[1],
                "target": row[2],
                "color": row[3],
                "window": row[4],
            }
        with self._lock:
            builtin = list(self.engine.generate_builtin_templates().keys())
            return {
                "version": self.engine.VERSION,
                "plate_meta": meta,
                "rows": list(self.engine.ROWS),
                "current_template_path": self.current_template_path,
                "builtin_plate_ids": builtin,
            }

    def load_template(self, template_xlsx: os.PathLike[str] | str) -> dict[str, Any]:
        if not template_xlsx or not isinstance(template_xlsx, (str, os.PathLike)):
            raise ValueError("请提供模板 xlsx 路径")
        path = Path(template_xlsx).expanduser().resolve()
        if path.suffix.lower() != ".xlsx":
            raise ValueError("模板必须是 .xlsx 文件")
        if not path.is_file():
            raise FileNotFoundError(f"找不到模板文件: {path}")
        engine = self.engine
        wb = None
        try:
            wb = engine.load_workbook(str(path), read_only=True, data_only=True)
            recognized = []
            for sheet in wb.sheetnames:
                up = str(sheet).upper()
                if sheet in engine.PLATE_META or any(
                    up.startswith(str(pid).upper() + " ") for pid in engine.PLATE_META
                ):
                    recognized.append(sheet)
        except Exception as exc:
            raise ValueError(f"模板 xlsx 不合法或已损坏: {exc}") from exc
        finally:
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass
        if not recognized:
            raise ValueError("模板中未找到可识别的板号工作表（P1~P8 / M1 / B2 / B34）")
        with self._lock:
            self.current_template_path = str(path)
        return {"current_template_path": str(path), "sheets": recognized}

    def clear_template(self) -> dict[str, Any]:
        with self._lock:
            self.current_template_path = None
        return {"current_template_path": None}

    def export_builtin_template(self, out_path: os.PathLike[str] | str) -> dict[str, Any]:
        if not out_path or not isinstance(out_path, (str, os.PathLike)):
            raise ValueError("请提供内置模板输出路径")
        path = Path(out_path).expanduser().resolve()
        if path.suffix.lower() != ".xlsx":
            raise ValueError("内置模板输出路径必须以 .xlsx 结尾")
        if path.exists() and path.is_dir():
            raise ValueError("模板输出路径不能是目录")
        result = self.engine.save_templates_xlsx(str(path))
        return {"template_xlsx": os.path.abspath(str(result))}

    def _resolve_template_locked(self, template_xlsx: Any) -> str | None:
        candidate = template_xlsx if template_xlsx else self.current_template_path
        if not candidate:
            return None
        path = Path(candidate).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"找不到模板文件: {path}")
        if path.suffix.lower() != ".xlsx":
            raise ValueError("模板必须是 .xlsx 文件")
        return str(path)

    # ------------------------------------------------------------------ sessions
    def _store_session_locked(self, session: dict[str, Any]) -> None:
        self.sessions[session["session_id"]] = session
        self.sessions.move_to_end(session["session_id"])
        while len(self.sessions) > self.max_sessions:
            self.sessions.popitem(last=False)

    def _get_session_locked(self, session_id: Any) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id:
            raise KeyError("缺少 session_id")
        session = self.sessions.get(session_id)
        if session is None:
            raise KeyError(f"会话不存在或已被淘汰: {session_id}")
        self.sessions.move_to_end(session_id)
        return session

    def _well_ij(self, well: Any) -> tuple[int, int]:
        if not isinstance(well, str):
            raise ValueError(f"非法孔位: {well!r}")
        name = well.strip().upper()
        if not _WELL_RE.fullmatch(name):
            raise ValueError(f"非法孔位: {well!r}")
        return self.engine.ROWS.index(name[0]), int(name[1:]) - 1

    def _well_name(self, well: Any) -> str:
        name = str(well).strip().upper()
        if not _WELL_RE.fullmatch(name):
            raise ValueError(f"非法孔位: {well!r}")
        return name

    @staticmethod
    def _ordered_wells(wells: set[str]) -> list[str]:
        return sorted(wells, key=lambda w: (w[0], int(w[1:])))

    @staticmethod
    def _public_centers(centers: dict[tuple[int, int], tuple[float, float]]) -> dict[str, list[float]]:
        result: dict[str, list[float]] = {}
        for i, row in enumerate("ABCDEFGH"):
            for j in range(12):
                x, y = centers[(i, j)]
                result[f"{row}{j + 1}"] = [float(x), float(y)]
        return result

    def _apply_annotations(self, session: dict[str, Any]) -> None:
        detected = session["detected"]
        verified = session["verified_wells"]
        geometry_changed = session["geometry_modified_wells"]
        meta_changed = session["meta_modified_wells"]
        for well, record in session["records"].items():
            is_verified = well in verified
            is_detected = (record["i"], record["j"]) in detected
            record["confidence"] = 1.0 if is_verified else (0.95 if is_detected else 0.60)
            record["verified"] = is_verified
            record["modified"] = well in geometry_changed or well in meta_changed

    def _diagnostics(self, session: dict[str, Any], elapsed: float) -> tuple[dict[str, Any], list[str]]:
        records = session["records"]
        engine = self.engine
        warnings: list[str] = []
        file_bytes = int(session["image_bytes"])
        if file_bytes < 2_000_000:
            warnings.append(
                f"IMAGE_SMALL({file_bytes} bytes < 2MB，疑似聊天重编码压缩副本，存在G/B冷偏风险)"
            )
        valid_samples = [
            r for r in records.values()
            if r["typ"] == "样品"
            and r["d_rgb"] is not None
            and "EMPTY" not in r["flag"]
            and "GLARE" not in r["flag"]
        ]
        d_list = sorted(r["d_rgb"] for r in valid_samples)
        med_drgb = float(engine.np.median(d_list)) if d_list else 0.0
        max_rec = max(valid_samples, key=lambda x: x["d_rgb"]) if valid_samples else None

        qcs = [r for r in records.values() if "质控" in r["typ"] and "EMPTY" not in r["flag"]]
        qc_spread = 0.0
        if len(qcs) >= 2:
            pts_q = [(q["R"], q["G"], q["B"]) for q in qcs]
            qc_spread = float(max(math.dist(a, b) for a in pts_q for b in pts_q))

        glare_wells = [r["well"] for r in records.values() if "GLARE" in r["flag"]]
        empty_wells = [r["well"] for r in records.values() if "EMPTY" in r["flag"]]
        if glare_wells:
            warnings.append(f"GLARE_WELLS({','.join(glare_wells)})")
        if qc_spread > 40.0:
            warnings.append(f"QC_SPREAD_HIGH({qc_spread:.1f}>40)")
        summary = {
            "valid_sample_count": len(valid_samples),
            "sample_drgb_median": round(med_drgb, 1),
            "strongest_sample": f"{max_rec['well']}({max_rec['d_rgb']:.1f})" if max_rec else "-",
            "qc_count": len(qcs),
            "qc_max_spread_drgb": round(qc_spread, 1),
            "empty_wells": empty_wells,
            "glare_wells": glare_wells,
            "elapsed_sec": round(float(elapsed), 3),
        }
        return summary, warnings

    def _refresh_locked(self, session: dict[str, Any], elapsed: float) -> None:
        self._apply_annotations(session)
        summary, warnings = self._diagnostics(session, elapsed)
        session["summary"] = summary
        session["warnings"] = warnings
        session["label_png_bytes"] = None

    def _public_session_locked(self, session: dict[str, Any]) -> dict[str, Any]:
        detected_list = [
            f"{self.engine.ROWS[i]}{j + 1}" for i, j in sorted(session["detected"])
        ]
        spacing = session["spacing"]
        return _plain(
            {
                "session_id": session["session_id"],
                "plate_id": session["plate_id"],
                "reagent": session["reagent"],
                "abbr": session["abbr"],
                "image_path": session["img_path"],
                "image_name": session["image_name"],
                "image_bytes": session["image_bytes"],
                "image_width": session["image_width"],
                "image_height": session["image_height"],
                "route": session["route"],
                "spacing_px": [round(float(spacing[0]), 1), round(float(spacing[1]), 1)],
                "sample_radius_px": session["sample_radius_px"],
                "detected_wells": len(session["detected"]),
                "inferred_wells": 96 - len(session["detected"]),
                "detected_wells_list": detected_list,
                "centers": self._public_centers(session["centers"]),
                "orig_centers": self._public_centers(session["orig_centers"]),
                "verified_wells": self._ordered_wells(session["verified_wells"]),
                "warnings": list(session["warnings"]),
                "summary": session["summary"],
                "records": session["records"],
            }
        )

    def _history_payload_locked(self, session: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
        payload = self._public_session_locked(session)
        payload["tpl"] = copy.deepcopy(session["tpl"])
        payload["frac"] = float(session["frac"])
        payload["detected_pairs"] = [[i, j] for i, j in sorted(session["detected"])]
        payload["geometry_modified_wells"] = self._ordered_wells(session["geometry_modified_wells"])
        payload["meta_modified_wells"] = self._ordered_wells(session["meta_modified_wells"])
        payload["outputs"] = copy.deepcopy(outputs)
        return payload

    # ------------------------------------------------------------------ single plate
    def analyze_single(
        self,
        img_path: os.PathLike[str] | str,
        plate_id: str | None = None,
        template_xlsx: os.PathLike[str] | str | None = None,
        frac: float = 0.28,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not img_path or not isinstance(img_path, (str, os.PathLike)):
            raise ValueError("请提供图片路径")
        path = Path(img_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"找不到图片: {path}")
        try:
            frac_f = float(frac)
        except (TypeError, ValueError) as exc:
            raise ValueError("frac 必须是 (0, 1] 内的数字") from exc
        if not math.isfinite(frac_f) or not 0.0 < frac_f <= 1.0:
            raise ValueError("frac 必须是 (0, 1] 内的数字")
        with self._lock:
            tpl_path = self._resolve_template_locked(template_xlsx)
        pid = str(plate_id).strip() if plate_id is not None else ""
        if not pid:
            pid = self.engine.infer_plate_id(str(path))
        reag, abbr, _target, _color, _window = self.engine.PLATE_META.get(
            pid, ("自定义板", pid, "-", "-", "-")
        )
        file_bytes = int(os.path.getsize(path))
        engine = self.engine
        img = engine.imread_unicode(str(path))
        if img is None:
            raise RuntimeError(f"无法解码图像: {path}")
        height, width = img.shape[:2]
        centers, spacing, detected, route = engine.find_lattice(img, 8, 12, verbose=False)
        norm_img = engine.normalize_lighting(img, clip=2.0, tile=8)
        vals = engine.sample_well_colors(norm_img, centers, spacing, frac=frac_f)
        tpl = engine.load_plate_template(tpl_path, pid)
        records = engine.compute_plate_metrics(vals, detected, tpl)
        radius = max(3, int(min(spacing[0], spacing[1]) * frac_f))
        session_id = uuid.uuid4().hex
        orig_centers = {key: (float(value[0]), float(value[1])) for key, value in centers.items()}
        session: dict[str, Any] = {
            "session_id": session_id,
            "img": img,
            "norm_img": norm_img,
            "centers": centers,
            "orig_centers": orig_centers,
            "spacing": (float(spacing[0]), float(spacing[1])),
            "detected": set(detected),
            "route": route,
            "plate_id": pid,
            "reagent": reag,
            "abbr": abbr,
            "tpl": tpl,
            "records": records,
            "vals": vals,
            "verified_wells": set(),
            "geometry_modified_wells": set(),
            "meta_modified_wells": set(),
            "img_path": str(path),
            "image_name": path.name,
            "image_bytes": file_bytes,
            "image_width": int(width),
            "image_height": int(height),
            "sample_radius_px": int(radius),
            "frac": frac_f,
            "warnings": [],
            "summary": {},
            "label_png_bytes": None,
        }
        self._refresh_locked(session, time.perf_counter() - t0)
        with self._lock:
            self._store_session_locked(session)
            result = self._public_session_locked(session)
        result["ok"] = True
        return result

    @staticmethod
    def _parse_xy(value: Any, width: int, height: int) -> tuple[float, float]:
        if isinstance(value, dict):
            if "x" not in value or "y" not in value:
                raise ValueError("坐标对象必须包含 x、y")
            raw_x, raw_y = value["x"], value["y"]
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            raw_x, raw_y = value
        else:
            raise ValueError("孔心坐标必须是 [x, y] 或 {x, y}")
        if isinstance(raw_x, bool) or isinstance(raw_y, bool):
            raise ValueError("孔心坐标必须是有限数字")
        if not isinstance(raw_x, numbers.Real) or not isinstance(raw_y, numbers.Real):
            raise ValueError("孔心坐标必须是有限数字")
        x, y = float(raw_x), float(raw_y)
        if not math.isfinite(x) or not math.isfinite(y):
            raise ValueError("孔心坐标必须是有限数字")
        if not (0.0 <= x <= max(0, width - 1) and 0.0 <= y <= max(0, height - 1)):
            raise ValueError("孔心坐标超出原图范围")
        return x, y

    def _parse_verified_updates(self, verified_updates: Any) -> dict[str, bool]:
        changes: dict[str, bool] = {}
        if verified_updates is None:
            return changes
        if isinstance(verified_updates, dict):
            for raw_well, flag in verified_updates.items():
                well = self._well_name(raw_well)
                if not isinstance(flag, bool):
                    raise ValueError(f"核验标记必须是布尔值: {well}")
                changes[well] = flag
        elif isinstance(verified_updates, (list, tuple, set)):
            for raw_well in verified_updates:
                changes[self._well_name(raw_well)] = True
        elif isinstance(verified_updates, str):
            changes[self._well_name(verified_updates)] = True
        else:
            raise ValueError("verified_updates 类型不支持")
        return changes

    def recompute_single(
        self,
        session_id: str,
        center_updates: dict[str, Any] | None = None,
        reset_wells: list[str] | None = None,
        verified_updates: Any = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if center_updates is None:
            center_updates = {}
        if not isinstance(center_updates, dict):
            raise ValueError("center_updates 必须是孔位到坐标的字典")
        if reset_wells is None:
            reset_list: list[Any] = []
        elif isinstance(reset_wells, str):
            reset_list = [reset_wells]
        elif isinstance(reset_wells, (list, tuple, set)):
            reset_list = list(reset_wells)
        else:
            raise ValueError("reset_wells 必须是孔位列表")
        with self._lock:
            session = self._get_session_locked(session_id)
            width, height = session["image_width"], session["image_height"]
            reset_plan: list[tuple[str, tuple[int, int]]] = []
            for raw_well in reset_list:
                well = self._well_name(raw_well)
                reset_plan.append((well, self._well_ij(well)))
            update_plan: list[tuple[str, tuple[int, int], tuple[float, float]]] = []
            for raw_well, value in center_updates.items():
                well = self._well_name(raw_well)
                update_plan.append((well, self._well_ij(well), self._parse_xy(value, width, height)))
            verify_plan = self._parse_verified_updates(verified_updates)

            # 全部参数校验通过后才修改会话，避免半更新状态。
            for _well, key in reset_plan:
                session["centers"][key] = session["orig_centers"][key]
                session["geometry_modified_wells"].discard(_well)
            for well, key, xy in update_plan:
                session["centers"][key] = xy
                session["geometry_modified_wells"].add(well)
            for well, flag in verify_plan.items():
                if flag:
                    session["verified_wells"].add(well)
                else:
                    session["verified_wells"].discard(well)

            engine = self.engine
            vals = engine.sample_well_colors(
                session["norm_img"], session["centers"], session["spacing"], frac=session["frac"]
            )
            records = engine.compute_plate_metrics(vals, session["detected"], session["tpl"])
            session["vals"] = vals
            session["records"] = records
            elapsed = time.perf_counter() - t0
            self._refresh_locked(session, elapsed)
            return _plain(
                {
                    "ok": True,
                    "session_id": session_id,
                    "records": session["records"],
                    "centers": self._public_centers(session["centers"]),
                    "verified_wells": self._ordered_wells(session["verified_wells"]),
                    "warnings": list(session["warnings"]),
                    "summary": session["summary"],
                    "elapsed_sec": round(elapsed, 4),
                }
            )

    def edit_well_meta(self, session_id: str, well: str, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("updates 必须是字典")
        clean: dict[str, str] = {}
        unknown = set(updates) - set(_EDITABLE_FIELDS)
        if unknown:
            raise ValueError(f"不允许修改字段: {', '.join(sorted(unknown))}")
        for key, value in updates.items():
            if isinstance(value, (dict, list, tuple, set)):
                raise ValueError(f"字段 {key} 必须是文本或标量")
            clean[key] = "" if value is None else str(value)
        t0 = time.perf_counter()
        with self._lock:
            session = self._get_session_locked(session_id)
            name = self._well_name(well)
            if clean:
                target = session["tpl"].setdefault(name, {})
                target.update(clean)
                session["meta_modified_wells"].add(name)
            records = self.engine.compute_plate_metrics(
                session["vals"], session["detected"], session["tpl"]
            )
            session["records"] = records
            elapsed = time.perf_counter() - t0
            self._refresh_locked(session, elapsed)
            return _plain(
                {
                    "ok": True,
                    "session_id": session_id,
                    "well": name,
                    "records": session["records"],
                    "warnings": list(session["warnings"]),
                    "summary": session["summary"],
                }
            )

    def export_single(self, session_id: str, out_dir: os.PathLike[str] | str) -> dict[str, Any]:
        if not out_dir or not isinstance(out_dir, (str, os.PathLike)):
            raise ValueError("请提供导出目录")
        out_root = Path(out_dir).expanduser().resolve()
        if out_root.exists() and not out_root.is_dir():
            raise ValueError("导出路径已存在且不是目录")
        with self._lock:
            session = self._get_session_locked(session_id)
            engine = self.engine
            pid = session["plate_id"]
            reag = session["reagent"]
            img_name = os.path.basename(session["img_path"])
            stem = os.path.splitext(img_name)[0]
            out_root.mkdir(parents=True, exist_ok=True)
            outputs = {
                "export_xlsx": os.path.abspath(
                    engine.save_export_xlsx(
                        session["records"], img_name, str(out_root / f"{stem}_原图导出.xlsx")
                    )
                ),
                "label_xlsx": os.path.abspath(
                    engine.save_label_xlsx(
                        session["records"], pid, img_name, session["route"], session["spacing"],
                        str(out_root / f"{stem}_标签.xlsx"),
                    )
                ),
                "label_png": os.path.abspath(
                    engine.save_label_png(
                        session["records"], pid, img_name, str(out_root / f"{pid}-{reag}-标签图.png")
                    )
                ),
                "vis_png": os.path.abspath(
                    engine.save_vis_overlay(
                        session["img"], session["centers"], session["spacing"], session["detected"],
                        str(out_root / f"{stem}_定位校验.png"),
                    )
                ),
            }
            summary = copy.deepcopy(session["summary"])
            warnings = list(session["warnings"])
            payload = self._history_payload_locked(session, outputs)
            run_id = self.history.add_run(
                created_at=None,
                mode="single",
                plate_id=pid,
                reagent=reag,
                image_path=session["img_path"],
                image_name=session["image_name"],
                out_dir=str(out_root),
                route=session["route"],
                detected_wells=len(session["detected"]),
                inferred_wells=96 - len(session["detected"]),
                warnings=warnings,
                summary=summary,
                payload=payload,
            )
            payload["run_id"] = run_id
            self.history.update_run(run_id, payload_json=payload)
            return _plain(
                {
                    "ok": True,
                    "run_id": run_id,
                    "outputs": outputs,
                    "plate_id": pid,
                    "warnings": warnings,
                    "summary": summary,
                }
            )

    def render_image(self, session_id: str, kind: str = "orig", max_w: int = 2048) -> bytes:
        kind_s = str(kind or "orig").lower()
        if kind_s not in {"orig", "label"}:
            raise ValueError("kind 只能是 orig 或 label")
        try:
            limit = int(max_w)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_w 必须是整数") from exc
        if limit < 1:
            raise ValueError("max_w 必须大于 0")
        limit = min(limit, 8192)
        with self._lock:
            session = self._get_session_locked(session_id)
            engine = self.engine
            if kind_s == "label":
                cached = session.get("label_png_bytes")
                if cached:
                    return bytes(cached)
                fd, temp_name = tempfile.mkstemp(prefix="broadtable_label_", suffix=".png")
                os.close(fd)
                try:
                    engine.save_label_png(
                        session["records"], session["plate_id"], session["image_name"], temp_name
                    )
                    with open(temp_name, "rb") as file_obj:
                        data = file_obj.read()
                finally:
                    try:
                        os.unlink(temp_name)
                    except OSError:
                        pass
                session["label_png_bytes"] = data
                return bytes(data)
            img = session["img"]
            height, width = img.shape[:2]
            if width > limit:
                new_h = max(1, int(round(height * limit / float(width))))
                frame = cv2_resize(engine, img, (limit, new_h))
            else:
                frame = img
            ok, encoded = engine.cv2.imencode(".jpg", frame, [int(engine.cv2.IMWRITE_JPEG_QUALITY), 90])
            if not ok:
                raise RuntimeError("原图 JPEG 编码失败")
            return encoded.tobytes()

    # ------------------------------------------------------------------ history restore
    def load_history_run(self, run: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(run, dict):
            raise ValueError("历史记录格式错误")
        if run.get("mode") != "single":
            raise ValueError("仅单板记录可载入工作台")
        payload = run.get("payload") or {}
        if not isinstance(payload, dict) or not isinstance(payload.get("records"), dict):
            raise ValueError("历史快照不含可载入数据")
        required = ("centers", "orig_centers", "tpl", "spacing_px", "summary")
        if any(key not in payload for key in required):
            raise ValueError("历史快照版本过旧，缺少工作台状态")
        recorded_path = payload.get("image_path") or run.get("image_path") or ""
        path = Path(recorded_path).expanduser() if recorded_path else None
        img = self.engine.imread_unicode(str(path)) if path is not None and path.is_file() else None
        if img is None:
            snapshot = copy.deepcopy(payload)
            snapshot["run_id"] = run.get("id")
            snapshot["created_at"] = run.get("created_at")
            return _plain(
                {
                    "ok": True,
                    "editable": False,
                    "mode": "readonly",
                    "reason": "原图已不在本地，返回只读历史快照",
                    "snapshot": snapshot,
                }
            )
        engine = self.engine
        height, width = img.shape[:2]
        try:
            centers = {}
            orig_centers = {}
            for i, row in enumerate(engine.ROWS):
                for j in range(12):
                    well = f"{row}{j + 1}"
                    cv = payload["centers"][well]
                    ov = payload["orig_centers"][well]
                    cx, cy = self._parse_xy(cv, width, height)
                    ox, oy = self._parse_xy(ov, width, height)
                    centers[(i, j)] = (cx, cy)
                    orig_centers[(i, j)] = (ox, oy)
            spacing_raw = payload["spacing_px"]
            spacing = (float(spacing_raw[0]), float(spacing_raw[1]))
            frac = float(payload.get("frac", 0.28))
            if not (math.isfinite(frac) and 0.0 < frac <= 1.0):
                frac = 0.28
            detected = set()
            if isinstance(payload.get("detected_pairs"), list):
                for pair in payload["detected_pairs"]:
                    i, j = int(pair[0]), int(pair[1])
                    if 0 <= i < 8 and 0 <= j < 12:
                        detected.add((i, j))
            else:
                for record in payload["records"].values():
                    if not record.get("inferred", False):
                        detected.add((int(record["i"]), int(record["j"])))
            tpl = copy.deepcopy(payload["tpl"])
            verified = {self._well_name(w) for w in payload.get("verified_wells", [])}
            geometry_changed = {
                self._well_name(w) for w in payload.get("geometry_modified_wells", [])
            }
            meta_changed = {self._well_name(w) for w in payload.get("meta_modified_wells", [])}
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise ValueError(f"历史快照数据损坏: {exc}") from exc
        norm_img = engine.normalize_lighting(img, clip=2.0, tile=8)
        vals = engine.sample_well_colors(norm_img, centers, spacing, frac=frac)
        records = engine.compute_plate_metrics(vals, detected, tpl)
        pid = str(payload.get("plate_id") or run.get("plate_id") or "")
        reag, abbr, _target, _color, _window = engine.PLATE_META.get(
            pid, ("自定义板", pid, "-", "-", "-")
        )
        session: dict[str, Any] = {
            "session_id": uuid.uuid4().hex,
            "img": img,
            "norm_img": norm_img,
            "centers": centers,
            "orig_centers": orig_centers,
            "spacing": spacing,
            "detected": detected,
            "route": str(payload.get("route") or run.get("route") or ""),
            "plate_id": pid,
            "reagent": reag,
            "abbr": abbr,
            "tpl": tpl,
            "records": records,
            "vals": vals,
            "verified_wells": verified,
            "geometry_modified_wells": geometry_changed,
            "meta_modified_wells": meta_changed,
            "img_path": str(path),
            "image_name": payload.get("image_name") or path.name,
            "image_bytes": int(os.path.getsize(path)),
            "image_width": int(width),
            "image_height": int(height),
            "sample_radius_px": max(3, int(min(spacing) * frac)),
            "frac": frac,
            "warnings": [],
            "summary": {},
            "label_png_bytes": None,
        }
        elapsed = float(payload.get("summary", {}).get("elapsed_sec", 0.0) or 0.0)
        self._refresh_locked(session, elapsed)
        with self._lock:
            self._store_session_locked(session)
            public = self._public_session_locked(session)
        return _plain({"ok": True, "editable": True, "mode": "editable", "session": public})

    # ------------------------------------------------------------------ uploads / self-test
    def save_uploaded_image(self, filename: Any, data: bytes) -> str:
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ValueError("上传图片内容为空")
        raw_name = str(filename or "upload.jpg").replace("\\", "/").split("/")[-1].strip()
        if not raw_name:
            raw_name = "upload.jpg"
        raw_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).rstrip(" .")
        suffix = Path(raw_name).suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png"}:
            raise ValueError("仅支持 jpg / jpeg / png 图像上传")
        stem = raw_name[: -len(suffix)].rstrip(" .")[: max(1, 180 - len(suffix))]
        if not stem:
            stem = "upload"
        if re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])", stem):
            stem = "_" + stem
        folder = self.uploads_dir / uuid.uuid4().hex
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / (stem + suffix)
        with open(target, "wb") as file_obj:
            file_obj.write(data)
        return str(target.resolve())

    def run_self_test(self) -> dict[str, Any]:
        buffer = io.StringIO()
        ok = False
        log = ""
        with self._self_test_lock:
            try:
                with _redirect_stdout(buffer):
                    result = self.engine.run_self_test()
                printed = buffer.getvalue().strip()
                fallback = json.dumps(_plain(result), ensure_ascii=False)
                log = printed or fallback
                if printed and isinstance(result, dict) and result:
                    log += "\n" + fallback
                ok = bool(result.get("ok", True)) if isinstance(result, dict) else bool(result)
            except Exception:
                log = buffer.getvalue().strip()
                detail = traceback.format_exc()
                log = (log + "\n" + detail).strip()
                ok = False
        return {"ok": ok, "log": log}


def cv2_resize(engine: Any, img: Any, size: tuple[int, int]) -> Any:
    return engine.cv2.resize(img, size, interpolation=engine.cv2.INTER_AREA)


class _RedirectStdout:
    """极小的 stdout 重定向上下文，避免依赖全局捕获状态。"""

    def __init__(self, stream: io.StringIO):
        self.stream = stream
        self.previous: Any = None

    def __enter__(self):
        self.previous = sys.stdout
        sys.stdout = self.stream
        return self.stream

    def __exit__(self, exc_type, exc, tb):
        sys.stdout = self.previous
        return False


_redirect_stdout = _RedirectStdout


class BatchManager:
    """后台逐板批处理；单项异常隔离，支持状态轮询、取消和重试。"""

    def __init__(self, adapter: EngineAdapter):
        self.adapter = adapter
        self.engine = adapter.engine
        self.history = adapter.history
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    def start_batch(
        self,
        items: list[dict[str, Any]],
        out_dir: os.PathLike[str] | str,
        template_xlsx: os.PathLike[str] | str | None = None,
        save_vis: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(items, list) or not items:
            raise ValueError("items 必须是非空列表")
        if not out_dir or not isinstance(out_dir, (str, os.PathLike)):
            raise ValueError("请提供批处理输出目录")
        out_root = Path(out_dir).expanduser().resolve()
        if out_root.exists() and not out_root.is_dir():
            raise ValueError("批处理输出路径已存在且不是目录")
        with self.adapter._lock:
            template_path = self.adapter._resolve_template_locked(template_xlsx)
        normalized = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValueError(f"第 {index} 项格式错误")
            raw_path = item.get("img_path")
            if not raw_path or not isinstance(raw_path, (str, os.PathLike)):
                raise ValueError(f"第 {index} 项缺少 img_path")
            img_path = str(Path(raw_path).expanduser().resolve())
            pid = item.get("plate_id")
            pid = str(pid).strip() if pid is not None else ""
            if not pid:
                pid = self.engine.infer_plate_id(img_path)
            normalized.append(
                {
                    "index": index,
                    "img_path": img_path,
                    "plate_id": pid,
                    "status": "pending",
                    "route": "",
                    "detected_wells": 0,
                    "inferred_wells": 0,
                    "warnings": [],
                    "error": None,
                    "outputs": {},
                    "run_id": None,
                }
            )
        job_id = uuid.uuid4().hex
        job: dict[str, Any] = {
            "job_id": job_id,
            "state": "running",
            "items": normalized,
            "total": len(normalized),
            "started_monotonic": time.perf_counter(),
            "elapsed_sec": 0.0,
            "outputs": {},
            "report": None,
            "error": None,
            "cancel_event": threading.Event(),
            "results": {},
            "out_dir": str(out_root),
            "template_path": template_path,
            "save_vis": bool(save_vis),
            "run_id": None,
            "lock": threading.RLock(),
            "finished_elapsed": None,
        }
        with self._lock:
            self._jobs[job_id] = job
        self._launch(job, list(range(len(normalized))))
        return self.get_status(job_id)

    def _launch(self, job: dict[str, Any], indices: list[int]) -> None:
        worker = threading.Thread(
            target=self._worker,
            args=(job, indices),
            name=f"broadtable-batch-{job['job_id'][:8]}",
            daemon=True,
        )
        with job["lock"]:
            job["worker"] = worker
        worker.start()

    def _snapshot_locked(self, job: dict[str, Any], state_override: str | None = None) -> dict[str, Any]:
        state = state_override or job["state"]
        counts = {"pending": 0, "running": 0, "ok": 0, "warn": 0, "error": 0}
        for item in job["items"]:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        completed = counts["ok"] + counts["warn"] + counts["error"]
        if state == "running":
            elapsed = job["elapsed_sec"]
            if job.get("finished_elapsed") is None:
                elapsed = round(time.perf_counter() - job["started_monotonic"], 2)
        else:
            elapsed = job["elapsed_sec"]
        return copy.deepcopy(
            {
                "job_id": job["job_id"],
                "state": state,
                "total": job["total"],
                "completed": completed,
                "counts": counts,
                "items": job["items"],
                "outputs": job["outputs"],
                "report": job["report"],
                "error": job["error"],
                "elapsed_sec": elapsed,
                "run_id": job["run_id"],
            }
        )

    def get_status(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        with job["lock"]:
            return self._snapshot_locked(job)

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"批处理任务不存在: {job_id}")
        with job["lock"]:
            if job["state"] != "running":
                return False
            job["cancel_event"].set()
            return True

    def retry_item(self, job_id: str, index: int) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"批处理任务不存在: {job_id}")
        if isinstance(index, bool):
            raise ValueError("index 必须是整数")
        try:
            idx = int(index)
        except (TypeError, ValueError) as exc:
            raise ValueError("index 必须是整数") from exc
        with job["lock"]:
            if job["state"] == "running":
                raise RuntimeError("批处理仍在运行，暂不能重试")
            if not 0 <= idx < job["total"]:
                raise ValueError(f"index 超出范围: {idx}")
            item = job["items"][idx]
            if item["status"] != "error":
                raise ValueError("仅处理失败的项目可重试")
            item["status"] = "pending"
            item["error"] = None
            item["warnings"] = []
            item["outputs"] = {}
            item["route"] = ""
            item["detected_wells"] = 0
            item["inferred_wells"] = 0
            job["results"].pop(idx, None)
            job["state"] = "running"
            job["error"] = None
            job["finished_elapsed"] = None
            job["cancel_event"] = threading.Event()
        self._launch(job, [idx])
        status = self.get_status(job_id)
        if status is None:
            raise RuntimeError("批处理任务状态丢失")
        return status

    def _process_one(self, job: dict[str, Any], idx: int) -> tuple[dict[str, Any], list[list[Any]]]:
        item = job["items"][idx]
        engine = self.engine
        out_root = job["out_dir"]
        token = uuid.uuid4().hex[:8]
        tmp_dir = os.path.join(out_root, f"_tmp_single_{idx}_{token}")
        try:
            res = engine.process_single_plate(
                item["img_path"],
                tmp_dir,
                plate_id=item["plate_id"],
                template_xlsx=job["template_path"],
                save_vis=job["save_vis"],
                verbose=False,
            )
            folders = {
                "export_xlsx": os.path.join(out_root, "导出表"),
                "label_xlsx": os.path.join(out_root, "标签表"),
                "label_png": os.path.join(out_root, "标签图"),
                "vis_png": os.path.join(out_root, "定位校验"),
            }
            for key, src in res["outputs"].items():
                folder = folders.get(key)
                if src and folder and os.path.exists(src):
                    os.makedirs(folder, exist_ok=True)
                    dst = os.path.join(folder, os.path.basename(src))
                    if os.path.abspath(src) != os.path.abspath(dst):
                        if os.path.exists(dst):
                            os.remove(dst)
                        os.replace(src, dst)
                    res["outputs"][key] = dst
            records = res.pop("records")
            rows: list[list[Any]] = []
            pid = item["plate_id"]
            for r_let in engine.ROWS:
                for col in range(1, 13):
                    r = records[f"{r_let}{col}"]
                    rows.append(
                        [
                            pid, res["reagent"], res["abbr"], r["well"], r_let, col,
                            r["metal"], r["ph"], r["conc"], r["typ"],
                            r["R"], r["G"], r["B"], r["H"], r["S"], r["L"],
                            "是" if r["inferred"] else "",
                            "" if r["d_rgb"] is None else round(r["d_rgb"], 1),
                            "" if r["d_e76"] is None else round(r["d_e76"], 1),
                            "" if r["d_e00"] is None else round(r["d_e00"], 2),
                            r["blank_ref"], r["flag"], r["label"], r["add"],
                        ]
                    )
            return res, rows
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _worker(self, job: dict[str, Any], indices: list[int]) -> None:
        try:
            out_root = job["out_dir"]
            for folder in ("导出表", "标签表", "标签图"):
                os.makedirs(os.path.join(out_root, folder), exist_ok=True)
            if job["save_vis"]:
                os.makedirs(os.path.join(out_root, "定位校验"), exist_ok=True)
            for idx in indices:
                if job["cancel_event"].is_set():
                    break
                with job["lock"]:
                    job["items"][idx]["status"] = "running"
                    job["items"][idx]["error"] = None
                try:
                    res, rows = self._process_one(job, idx)
                except Exception as exc:
                    with job["lock"]:
                        item = job["items"][idx]
                        item["status"] = "error"
                        item["error"] = f"{type(exc).__name__}: {exc}"
                        item["warnings"] = []
                        item["outputs"] = {}
                        item["route"] = ""
                        item["detected_wells"] = 0
                        item["inferred_wells"] = 0
                    continue
                with job["lock"]:
                    job["results"][idx] = {"summary": res, "rows": rows}
                    item = job["items"][idx]
                    item["status"] = "warn" if res.get("warnings") else "ok"
                    item["plate_id"] = res["plate_id"]
                    item["route"] = res["route"]
                    item["detected_wells"] = int(res["detected_wells"])
                    item["inferred_wells"] = int(res["inferred_wells"])
                    item["warnings"] = list(res["warnings"])
                    item["error"] = None
                    item["outputs"] = copy.deepcopy(res["outputs"])
            cancelled = job["cancel_event"].is_set()
            self._finalize(job, cancelled)
        except Exception as exc:
            with job["lock"]:
                job["state"] = "error"
                job["error"] = f"{type(exc).__name__}: {exc}"
                job["elapsed_sec"] = round(time.perf_counter() - job["started_monotonic"], 2)
                job["finished_elapsed"] = job["elapsed_sec"]

    def _write_artifacts(
        self,
        job: dict[str, Any],
        summaries: list[dict[str, Any]],
        all_rows: list[list[Any]],
        elapsed: float,
        cancelled: bool,
        has_errors: bool,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        out_dir = job["out_dir"]
        engine = self.engine
        csv_path = os.path.join(out_dir, "孔级全量_v2.csv")
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as file_obj:
            writer = csv.writer(file_obj)
            writer.writerow(_CSV_HEADER)
            writer.writerows(all_rows)
        xlsx_path = os.path.join(out_dir, "多板整合总表_v2.xlsx")
        wb = engine.Workbook()
        ws0 = wb.active
        ws0.title = "总览"
        ws0.append(
            [
                "板号", "试剂", "缩写", "原图", "定位路线", "直接检出", "推算孔",
                "有效样品孔", "样品ΔRGB中位", "最强有效样品孔", "质控孔数",
                "质控最大互差ΔRGB", "告警项",
            ]
        )
        for cell in ws0[1]:
            cell.font = engine.Font(bold=True)
        for summary in summaries:
            ws0.append(
                [
                    summary["plate_id"], summary["reagent"], summary["abbr"],
                    os.path.basename(summary["image"]), summary["route"],
                    summary["detected_wells"], summary["inferred_wells"],
                    summary["valid_sample_count"], summary["sample_drgb_median"],
                    summary["strongest_sample"], summary["qc_count"],
                    summary["qc_max_spread_drgb"], "; ".join(summary["warnings"]) or "正常",
                ]
            )
        ws1 = wb.create_sheet("数据")
        ws1.append(_CSV_HEADER)
        for cell in ws1[1]:
            cell.font = engine.Font(bold=True)
        for row in all_rows:
            ws1.append([None if value == "" else value for value in row])
        wb.save(xlsx_path)
        report: dict[str, Any] = {
            "ok": (not cancelled) and (not has_errors),
            "engine_version": engine.VERSION,
            "plate_count": len(summaries),
            "total_wells": len(all_rows),
            "csv_path": csv_path,
            "master_xlsx": xlsx_path,
            "elapsed_sec": elapsed,
            "plates": summaries,
        }
        rep_path = os.path.join(out_dir, "batch_report.json")
        with open(rep_path, "w", encoding="utf-8") as file_obj:
            json.dump(_plain(report), file_obj, ensure_ascii=False, indent=2)
        report["report_json"] = rep_path
        outputs = {"csv_path": csv_path, "master_xlsx": xlsx_path, "report_json": rep_path}
        return outputs, _plain(report)

    def _record_batch_history(
        self,
        job: dict[str, Any],
        snapshot: dict[str, Any],
        final_state: str,
    ) -> int:
        snap = snapshot
        items = snap["items"]
        success = [it for it in items if it["status"] in {"ok", "warn"}]
        counts = snap["counts"]
        routes: list[str] = []
        for it in success:
            if it["route"] and it["route"] not in routes:
                routes.append(it["route"])
        warnings: list[str] = []
        for it in success:
            for warning in it["warnings"]:
                if warning not in warnings:
                    warnings.append(warning)
        plate_ids: list[str] = []
        for it in success:
            if it["plate_id"] and it["plate_id"] not in plate_ids:
                plate_ids.append(it["plate_id"])
        summary = {
            "job_id": snap["job_id"],
            "state": final_state,
            "total": snap["total"],
            "completed": snap["completed"],
            "counts": counts,
            "plate_count": snap["report"]["plate_count"] if snap.get("report") else 0,
            "total_wells": snap["report"]["total_wells"] if snap.get("report") else 0,
            "outputs": snap["outputs"],
            "elapsed_sec": snap["elapsed_sec"],
        }
        fields: dict[str, Any] = {
            "mode": "batch",
            "plate_id": ",".join(plate_ids),
            "reagent": "多板批处理",
            "image_path": job["out_dir"],
            "image_name": f"批处理（{len(success)}/{snap['total']}）",
            "out_dir": job["out_dir"],
            "route": ",".join(routes) or "batch",
            "detected_wells": sum(int(it["detected_wells"]) for it in success),
            "inferred_wells": sum(int(it["inferred_wells"]) for it in success),
            "warnings": warnings,
            "summary": summary,
            "payload": {
                "job_id": snap["job_id"],
                "state": final_state,
                "total": snap["total"],
                "counts": counts,
                "items": items,
                "outputs": snap["outputs"],
                "report": snap["report"],
            },
        }
        run_id = job.get("run_id")
        if run_id is None:
            run_id = self.history.add_run(fields)
            job["run_id"] = int(run_id)
            with job["lock"]:
                for item in job["items"]:
                    if item["status"] in {"ok", "warn"}:
                        item["run_id"] = int(run_id)
            # 同步带 run_id 的最终快照，后续同一任务的轮询/重试仍使用这条历史记录。
            final_snapshot = self._snapshot_locked(job, state_override=final_state)
            fields["payload"]["items"] = final_snapshot["items"]
            fields["payload"]["counts"] = final_snapshot["counts"]
            self.history.update_run(run_id, payload_json=fields["payload"])
        else:
            with job["lock"]:
                for item in job["items"]:
                    if item["status"] in {"ok", "warn"}:
                        item["run_id"] = int(run_id)
            final_snapshot = self._snapshot_locked(job, state_override=final_state)
            fields["payload"]["items"] = final_snapshot["items"]
            fields["payload"]["counts"] = final_snapshot["counts"]
            self.history.update_run(run_id, **fields)
        return int(run_id)

    def _finalize(self, job: dict[str, Any], cancelled: bool) -> None:
        with job["lock"]:
            ordered = [job["results"][idx] for idx in sorted(job["results"])]
            summaries = [entry["summary"] for entry in ordered]
            all_rows = [row for entry in ordered for row in entry["rows"]]
            elapsed = round(time.perf_counter() - job["started_monotonic"], 2)
            has_errors = any(item["status"] == "error" for item in job["items"])
        outputs, report = self._write_artifacts(
            job, summaries, all_rows, elapsed, cancelled, has_errors
        )
        final_state = "cancelled" if cancelled else "done"
        with job["lock"]:
            job["outputs"] = outputs
            job["report"] = report
            job["elapsed_sec"] = elapsed
            job["run_id"] = job.get("run_id")
        snapshot = self._snapshot_for_history(job, final_state)
        run_id = self._record_batch_history(job, snapshot, final_state)
        with job["lock"]:
            job["state"] = final_state
            job["elapsed_sec"] = elapsed
            job["finished_elapsed"] = elapsed
            job["outputs"] = outputs
            job["report"] = report
            job["run_id"] = run_id
            if job.get("run_id") is not None:
                for item in job["items"]:
                    if item["status"] in {"ok", "warn"}:
                        item["run_id"] = int(run_id)

    def _snapshot_for_history(self, job: dict[str, Any], final_state: str) -> dict[str, Any]:
        """在尚未对外标记完成时构造快照，并携带已确定的最终耗时和输出。"""
        with job["lock"]:
            snapshot = self._snapshot_locked(job)
            snapshot["state"] = final_state
            counts = {"pending": 0, "running": 0, "ok": 0, "warn": 0, "error": 0}
            for item in job["items"]:
                counts[item["status"]] = counts.get(item["status"], 0) + 1
            snapshot["counts"] = counts
            snapshot["completed"] = counts["ok"] + counts["warn"] + counts["error"]
            snapshot["elapsed_sec"] = job["elapsed_sec"]
            return snapshot
