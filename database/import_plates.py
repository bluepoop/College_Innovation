# -*- coding: utf-8 -*-
"""把仓库里的孔板导出表与文档索引导入 SQLite（database/lab.db）。

用法：
    python import_plates.py --init                  # 建库 + 导入七板 + 索引文档
    python import_plates.py                         # 只重新导入（库已存在）

数据来源：
    broad_dectector/data/plate_20261202/tables/*_原图导出.xlsx   （每个 96 行“数据表”工作表）
    docs/**                                                      （文档索引）
"""
from __future__ import annotations

import argparse
import os
import glob
import re
import sqlite3
import sys
from datetime import date

from openpyxl import load_workbook

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DEFAULT_DB = os.path.join(HERE, "lab.db")
TABLE_DIR = os.path.join(REPO, "broad_dectector", "data", "plate_20261202", "tables")
ORIG_DIR = os.path.join(REPO, "broad_dectector", "data", "plate_20261202", "original")
DOC_DIR = os.path.join(REPO, "docs")

# 文件名里的板号 -> (染料, 缩写)
DYE_MAP = {
    "板1": ("邻菲啰啉", "Phen"),
    "板2": ("二甲酚橙", "XO"),
    "板4": ("丁二酮肟", "DMG"),
    "板5": ("铬天青S", "CAS"),
    "板6": ("BCO", "BCO"),
    "板7": ("Zincon", "Zincon"),
    "板8": ("新铜试剂", "Neocuproine"),
}

# 文档目录 -> doc.kind
DOC_KIND = {
    "01_实验设计": "设计",
    "02_实验记录与总结": "总结",
    "03_后续实验设计": "后续设计",
    "04_算法与工具说明": "算法说明",
}

# 标签表工作表 -> 板号
SHEET_TO_PLATE = {
    "P1 Phen": "板1",
    "P2 XO": "板2",
    "P4 DMG": "板4",
    "P5 CAS": "板5",
    "P6 BCO": "板6",
    "P7 Zincon": "板7",
    "P8 Neocuproine": "板8",
}

LABEL_XLSX = os.path.join(REPO, "docs", "01_实验设计", "96孔板标签表_7块板.xlsx")


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    with open(os.path.join(HERE, "schema.sql"), encoding="utf-8") as fh:
        conn.executescript(fh.read())
    conn.commit()


def ensure_experiment(conn: sqlite3.Connection) -> int:
    cur = conn.execute("SELECT id FROM experiment WHERE code = ?", ("E20261202",))
    row = cur.fetchone()
    if row:
        return row[0]
    cur = conn.execute(
        "INSERT INTO experiment(code, date, title, objective, operator, note) "
        "VALUES (?,?,?,?,?,?)",
        (
            "E20261202",
            "2026-12-02",
            "七种显色剂 96 孔板全 pH × 全金属筛选",
            "在 96 孔板上一次性铺开染料 × 金属 × pH 三重梯度，筛出可区分的显色窗口，"
            "为后续四板补做与传感阵列训练提供数据。",
            "YG",
            "板3 作废；板1/2/4/5/6/7/8 共 7 板 672 孔。",
        ),
    )
    conn.commit()
    return cur.lastrowid


def read_export(path: str) -> list[dict]:
    """读取导出表的“数据表”工作表，返回 96 条孔记录。"""
    wb = load_workbook(path, data_only=True)
    ws = wb["数据表"] if "数据表" in wb.sheetnames else wb[wb.sheetnames[-1]]
    header = [str(c or "").strip() for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    idx = {name: i for i, name in enumerate(header)}

    def cell(row, name):
        i = idx.get(name)
        return row[i] if i is not None and i < len(row) else None

    out = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        # 末列「是否推算」：否 = 模型检出的真实孔，是 = 网格补齐的推算孔
        inferred = str(cell(row, "是否推算") or "否").strip() in ("是", "1", "True", "true")
        has_color = cell(row, "R") is not None
        out.append(
            {
                "well_code": str(cell(row, "孔位")).strip(),
                "row_idx": int(cell(row, "行") or 0),
                "col_idx": int(cell(row, "列") or 0),
                "r": cell(row, "R"),
                "g": cell(row, "G"),
                "b": cell(row, "B"),
                "h_deg": cell(row, "H(°)"),
                "s_pct": cell(row, "S(%)"),
                "l_pct": cell(row, "L(%)"),
                "confidence": cell(row, "置信度"),
                "valid": 1 if has_color else 0,
                "quality": "网格推算" if inferred else "ok",
            }
        )
    wb.close()
    return out


def read_labels(path: str) -> dict:
    """读取 96孔板标签表_7块板.xlsx，返回 {板号: {孔位: {...}}}。

    每块板一个工作表（P1 Phen / P2 XO / …），列为：
    孔位 / 行 / 列 / 标签文本 / 金属 / pH / 浓度档 mg/L / 样品类型 / 格内加样 µL
    """
    if not os.path.exists(path):
        return {}
    wb = load_workbook(path, data_only=True)
    out: dict = {}
    for sheet in wb.sheetnames:
        plate_no = SHEET_TO_PLATE.get(sheet)
        if not plate_no:
            continue
        ws = wb[sheet]
        header = [str(c or "").strip() for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
        idx = {name: i for i, name in enumerate(header)}

        def get(row, name):
            i = idx.get(name)
            return row[i] if i is not None and i < len(row) else None

        wells = {}
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or not row[0]:
                continue
            code = str(row[0]).strip()
            ph = get(row, "pH")
            conc = get(row, "浓度档 mg/L")
            try:
                ph = float(ph) if ph not in (None, "") else None
            except (TypeError, ValueError):
                ph = None
            try:
                conc = float(conc) if conc not in (None, "") else None
            except (TypeError, ValueError):
                conc = None
            wells[code] = {
                "label": get(row, "标签文本"),
                "metal": None if str(get(row, "金属")).strip() in ("-", "None", "") else str(get(row, "金属")).strip(),
                "ph": ph,
                "conc": conc,
                "category": get(row, "样品类型"),
                "recipe": get(row, "格内加样 µL"),
            }
        out[plate_no] = wells
    wb.close()
    return out


def import_plates(conn: sqlite3.Connection, exp_id: int, table_dir: str,
                  label_path: str | None = None) -> int:
    total = 0
    labels = read_labels(label_path) if label_path and os.path.exists(label_path) else {}
    files = sorted(f for f in os.listdir(table_dir) if f.endswith(".xlsx") and "整合" not in f)
    for fname in files:
        m = re.match(r"(板\d+)[_-]", fname)
        plate_no = m.group(1) if m else fname.split("_")[0]
        dye, abbr = DYE_MAP.get(plate_no, (None, None))
        path = os.path.join(table_dir, fname)
        wells = read_export(path)
        lab = labels.get(plate_no, {})

        rel_table = os.path.relpath(path, REPO).replace("\\", "/")
        # 原图文件名带染料后缀（如 板1-邻菲啰啉_Phen.jpg），不能由导出表名直接推导，按板号匹配
        rel_image = None
        for cand in sorted(glob.glob(os.path.join(ORIG_DIR, f"{plate_no}-*.jpg"))):
            rel_image = os.path.relpath(cand, REPO).replace("\\", "/")
            break

        conn.execute(
            "INSERT INTO plate(experiment_id, plate_no, dye, dye_abbr, kind, image_path, table_path) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(experiment_id, plate_no) DO UPDATE SET "
            "  dye=excluded.dye, dye_abbr=excluded.dye_abbr, image_path=excluded.image_path,"
            "  table_path=excluded.table_path",
            (exp_id, plate_no, dye, abbr, "筛选板", rel_image, rel_table),
        )
        plate_id = conn.execute(
            "SELECT id FROM plate WHERE experiment_id=? AND plate_no=?", (exp_id, plate_no)
        ).fetchone()[0]
        conn.execute("DELETE FROM well WHERE plate_id=?", (plate_id,))

        conn.executemany(
            "INSERT INTO well(plate_id, well_code, row_idx, col_idx, r, g, b, h_deg, s_pct, l_pct,"
            " confidence, valid, label, metal, ph, conc_mg_l, category, recipe, quality)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    plate_id,
                    w["well_code"],
                    w["row_idx"],
                    w["col_idx"],
                    w["r"],
                    w["g"],
                    w["b"],
                    w["h_deg"],
                    w["s_pct"],
                    w["l_pct"],
                    w["confidence"],
                    w["valid"],
                    (lab.get(w["well_code"]) or {}).get("label"),
                    (lab.get(w["well_code"]) or {}).get("metal"),
                    (lab.get(w["well_code"]) or {}).get("ph"),
                    (lab.get(w["well_code"]) or {}).get("conc"),
                    (lab.get(w["well_code"]) or {}).get("category"),
                    (lab.get(w["well_code"]) or {}).get("recipe"),
                    w["quality"],
                )
                for w in wells
            ],
        )
        total += len(wells)
        print(f"  {plate_no} {dye or '':<6} {len(wells):3d} 孔"
              f"  标签 {'有' if lab else '无'}")
    conn.commit()
    return total


def index_docs(conn: sqlite3.Connection, doc_dir: str) -> int:
    if not os.path.isdir(doc_dir):
        print(f"  ! 文档目录不存在，跳过：{doc_dir}")
        return 0
    n = 0
    for sub in sorted(os.listdir(doc_dir)):
        full = os.path.join(doc_dir, sub)
        if not os.path.isdir(full):
            continue
        kind = DOC_KIND.get(sub, sub)
        for fname in sorted(os.listdir(full)):
            if fname.startswith("."):
                continue
            rel = os.path.relpath(os.path.join(full, fname), REPO).replace("\\", "/")
            m = re.search(r"(20\d{6})", fname)
            d = f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:]}" if m else None
            title = os.path.splitext(fname)[0]
            conn.execute(
                "INSERT INTO doc(kind, title, path, date) VALUES (?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET kind=excluded.kind, title=excluded.title, date=excluded.date",
                (kind, title, rel, d),
            )
            n += 1
    conn.commit()
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--tables", default=TABLE_DIR)
    ap.add_argument("--docs", default=DOC_DIR)
    ap.add_argument("--labels", default=LABEL_XLSX, help="96孔板标签表（金属/pH/浓度/类型）")
    ap.add_argument("--init", action="store_true", help="重建表结构")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    conn = connect(args.db)
    if args.init:
        init_db(conn)
        print(f"已建库：{args.db}")

    exp_id = ensure_experiment(conn)
    print("导入孔级数据：")
    wells = import_plates(conn, exp_id, args.tables, args.labels)
    docs = index_docs(conn, args.docs)

    p = conn.execute("SELECT COUNT(*) FROM plate").fetchone()[0]
    d = len({r[0] for r in conn.execute("SELECT path FROM doc")})
    lab = conn.execute("SELECT COUNT(*) FROM well WHERE label IS NOT NULL").fetchone()[0]
    print(f"完成：{p} 块板 / {wells} 个孔（带标签 {lab}）/ {docs} 篇文档（不重复 {d}）")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
