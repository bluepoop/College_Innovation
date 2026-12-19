"""SQLite 历史记录库（仅使用 Python 标准库）。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "history.db"

_COLUMNS = (
    "created_at",
    "mode",
    "plate_id",
    "reagent",
    "image_path",
    "image_name",
    "out_dir",
    "route",
    "detected_wells",
    "inferred_wells",
    "warnings_json",
    "summary_json",
    "payload_json",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    mode TEXT,
    plate_id TEXT,
    reagent TEXT,
    image_path TEXT,
    image_name TEXT,
    out_dir TEXT,
    route TEXT,
    detected_wells INT,
    inferred_wells INT,
    warnings_json TEXT,
    summary_json TEXT,
    payload_json TEXT
)
"""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _as_json(value: Any, default: Any) -> str:
    """把内存对象或已有 JSON 字符串规范为可落库的 UTF-8 JSON 文本。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            if value == "":
                value = default
    if value is None:
        value = default
    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=str)


def _loads(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _collect_recorded_paths(node: Any, found: set[str]) -> None:
    """只从历史 payload 的固定图像字段收集路径，不接受任何客户端路径。"""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"image_path", "img_path", "vis_png"} and isinstance(value, str) and value.strip():
                found.add(value.strip())
            elif isinstance(value, (dict, list)):
                _collect_recorded_paths(value, found)
    elif isinstance(node, list):
        for value in node:
            if isinstance(value, (dict, list)):
                _collect_recorded_paths(value, found)


class HistoryStore:
    """单文件 SQLite 存储；每次操作使用独立短连接，可跨线程调用。"""

    def __init__(self, db_path: os.PathLike[str] | str | None = None):
        self.db_path = Path(db_path).expanduser().resolve() if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(_SCHEMA)
                conn.commit()
            finally:
                conn.close()

    def add_run(self, run: dict[str, Any] | None = None, **fields: Any) -> int:
        """新增一条运行记录并返回自增 id。"""
        data: dict[str, Any] = {}
        if run is not None:
            if not isinstance(run, dict):
                raise TypeError("run 必须是字典")
            data.update(run)
        data.update(fields)
        if not data.get("created_at"):
            data["created_at"] = _now_iso()
        data["mode"] = data.get("mode") or "single"
        data["plate_id"] = data.get("plate_id") or ""
        data["reagent"] = data.get("reagent") or ""
        data["image_path"] = data.get("image_path") or ""
        data["image_name"] = data.get("image_name") or ""
        data["out_dir"] = data.get("out_dir") or ""
        data["route"] = data.get("route") or ""
        data["detected_wells"] = int(data.get("detected_wells") or 0)
        data["inferred_wells"] = int(data.get("inferred_wells") or 0)

        def wire(js_key: str, list_key: str, default: Any) -> str:
            if js_key in data and data[js_key] is not None:
                return _as_json(data[js_key], default)
            return _as_json(data.get(list_key), default)

        values = (
            str(data["created_at"]),
            str(data["mode"]),
            str(data["plate_id"]),
            str(data["reagent"]),
            str(data["image_path"]),
            str(data["image_name"]),
            str(data["out_dir"]),
            str(data["route"]),
            data["detected_wells"],
            data["inferred_wells"],
            wire("warnings_json", "warnings", []),
            wire("summary_json", "summary", {}),
            wire("payload_json", "payload", {}),
        )
        marks = ",".join("?" for _ in _COLUMNS)
        sql = f"INSERT INTO runs ({','.join(_COLUMNS)}) VALUES ({marks})"
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(sql, values)
                conn.commit()
                return int(cur.lastrowid)
            finally:
                conn.close()

    def update_run(self, run_id: int, **fields: Any) -> bool:
        """更新已存在记录（用于批处理重试后同步同一任务的快照）。"""
        data = dict(fields)
        if not data:
            return self.get_run(run_id) is not None
        allowed = set(_COLUMNS)
        unknown = set(data) - allowed - {"warnings", "summary", "payload"}
        if unknown:
            raise ValueError(f"未知历史字段: {', '.join(sorted(unknown))}")
        pairs: list[tuple[str, Any]] = []
        if "warnings" in data and "warnings_json" not in data:
            data["warnings_json"] = data["warnings"]
        if "summary" in data and "summary_json" not in data:
            data["summary_json"] = data["summary"]
        if "payload" in data and "payload_json" not in data:
            data["payload_json"] = data["payload"]
        for key in _COLUMNS:
            if key not in data:
                continue
            value = data[key]
            if key == "warnings_json":
                value = _as_json(value, [])
            elif key == "summary_json":
                value = _as_json(value, {})
            elif key == "payload_json":
                value = _as_json(value, {})
            elif key in {"detected_wells", "inferred_wells"}:
                value = int(value or 0)
            else:
                value = str(value if value is not None else "")
            pairs.append((key, value))
        if not pairs:
            return self.get_run(run_id) is not None
        assignments = ", ".join(f"{key}=?" for key, _ in pairs)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    f"UPDATE runs SET {assignments} WHERE id=?",
                    [value for _, value in pairs] + [int(run_id)],
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    @staticmethod
    def _decode(row: sqlite3.Row, include_payload: bool = True) -> dict[str, Any]:
        item = dict(row)
        item["warnings"] = _loads(item.pop("warnings_json", None), [])
        item["summary"] = _loads(item.pop("summary_json", None), {})
        payload_text = item.pop("payload_json", None)
        if include_payload:
            item["payload"] = _loads(payload_text, {})
        else:
            item["has_payload"] = bool(payload_text and payload_text not in ("null", "{}"))
        return item

    def list_runs(
        self,
        query: str | None = None,
        plate_id: str | None = None,
        only_warnings: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        try:
            limit_i = max(1, min(500, int(limit)))
        except (TypeError, ValueError):
            limit_i = 50
        where: list[str] = []
        args: list[Any] = []
        if plate_id:
            where.append("plate_id = ?")
            args.append(str(plate_id).strip())
        if only_warnings:
            where.append(
                "warnings_json IS NOT NULL AND warnings_json NOT IN ('', '[]', 'null', '{}')"
            )
        if query and str(query).strip():
            needle = str(query).strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{needle}%"
            cols = ("plate_id", "reagent", "image_name", "mode", "summary_json", "warnings_json")
            where.append("(" + " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in cols) + ")")
            args.extend([pattern] * len(cols))
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        sql = f"SELECT * FROM runs{clause} ORDER BY id DESC LIMIT ?"
        args.append(limit_i)
        conn = self._connect()
        try:
            rows = conn.execute(sql, args).fetchall()
            return [self._decode(row, include_payload=False) for row in rows]
        finally:
            conn.close()

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        try:
            key = int(run_id)
        except (TypeError, ValueError):
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (key,)).fetchone()
            return self._decode(row, include_payload=True) if row is not None else None
        finally:
            conn.close()

    def delete_run(self, run_id: int) -> bool:
        try:
            key = int(run_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM runs WHERE id=?", (key,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def recorded_image_paths(self) -> set[str]:
        """返回历史库实际记录的原图路径和定位校验图路径（不读取客户端参数）。"""
        paths: set[str] = set()
        conn = self._connect()
        try:
            rows = conn.execute("SELECT mode, image_path, payload_json FROM runs").fetchall()
        finally:
            conn.close()
        for row in rows:
            if row["mode"] == "single" and row["image_path"]:
                paths.add(str(row["image_path"]))
            payload = _loads(row["payload_json"], {})
            _collect_recorded_paths(payload, paths)
        return paths
