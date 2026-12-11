-- College_Innovation 实验数据库结构
-- SQLite 3。所有表名、字段名用英文，注释与取值用中文。
-- 建库：python import_plates.py --init

PRAGMA foreign_keys = ON;

-- 实验批次：一次实验 = 一批板子 + 一个目的
CREATE TABLE IF NOT EXISTS experiment (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,          -- 如 E20261202
    date        TEXT NOT NULL,                 -- YYYY-MM-DD
    title       TEXT NOT NULL,
    objective   TEXT,                          -- 本次实验想回答的问题
    operator    TEXT,                          -- 操作人
    conclusion  TEXT,                          -- 结论文本（可与 doc 表互链）
    note        TEXT
);

-- 板：一块 96 孔板
CREATE TABLE IF NOT EXISTS plate (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id INTEGER NOT NULL REFERENCES experiment(id) ON DELETE CASCADE,
    plate_no     TEXT NOT NULL,                -- 板1、板2 …
    dye          TEXT,                         -- 染料中文名
    dye_abbr     TEXT,                         -- Phen / XO / DMG / CAS / BCO / Zincon / Neocuproine
    metal        TEXT,                         -- 主测金属（可空）
    ph_profile   TEXT,                         -- 该板 pH 梯度概览
    kind         TEXT,                         -- 筛选板 / 纠偏板 / 标曲板 / 补板
    image_path   TEXT,                         -- 原图相对仓库路径
    table_path   TEXT,                         -- 导出表相对仓库路径
    note         TEXT,
    UNIQUE(experiment_id, plate_no)
);

-- 孔：一块板 96 行
CREATE TABLE IF NOT EXISTS well (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plate_id    INTEGER NOT NULL REFERENCES plate(id) ON DELETE CASCADE,
    well_code   TEXT NOT NULL,                 -- A1 … H12
    row_idx     INTEGER NOT NULL,              -- 0–7
    col_idx     INTEGER NOT NULL,              -- 0–11
    r           INTEGER,
    g           INTEGER,
    b           INTEGER,
    h_deg       INTEGER,                       -- HSL 色相 0–360
    s_pct       INTEGER,                       -- 饱和度 %
    l_pct       INTEGER,                       -- 亮度 %
    confidence  INTEGER,                       -- exe 输出置信度
    valid       INTEGER,                       -- 1 有效 / 0 无效（'是'/'否'）
    label       TEXT,                          -- 完整标签串：板号-试剂|金属|pH|浓度|类型
    metal       TEXT,                          -- 该孔加入的金属，如 铁(Ⅲ) / 锌(Ⅱ) / Zn2+ / - 
    ph          REAL,                          -- 该孔缓冲 pH
    conc_mg_l   REAL,                          -- 金属浓度档 mg/L
    category    TEXT,                          -- 样品 / 质控 / 本底 / 空白 / 参考 / 留空
    recipe      TEXT,                          -- 格内加样说明（µL 配比）
    quality     TEXT,                          -- ok / 网格推算 / 高反光 / 低彩度 …
    note        TEXT,
    UNIQUE(plate_id, well_code)
);

-- 文档索引：设计 / 记录 / 总结 / 后续设计
CREATE TABLE IF NOT EXISTS doc (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    kind    TEXT NOT NULL,                     -- 设计 / 记录 / 总结 / 后续设计 / 算法说明
    title   TEXT NOT NULL,
    path    TEXT NOT NULL UNIQUE,              -- 相对仓库根
    date    TEXT,
    tags    TEXT,
    note    TEXT
);

CREATE INDEX IF NOT EXISTS idx_well_plate ON well(plate_id);
CREATE INDEX IF NOT EXISTS idx_well_code  ON well(well_code);
CREATE INDEX IF NOT EXISTS idx_doc_kind   ON doc(kind);

-- 板级汇总视图：每板孔数、有效孔数、平均 RGB
CREATE VIEW IF NOT EXISTS v_plate_summary AS
SELECT p.id,
       p.plate_no,
       p.dye,
       COUNT(w.id)                                     AS wells_total,
       SUM(CASE WHEN w.valid = 1 THEN 1 ELSE 0 END)     AS wells_valid,
       ROUND(AVG(CASE WHEN w.valid = 1 THEN w.r END),1) AS avg_r,
       ROUND(AVG(CASE WHEN w.valid = 1 THEN w.g END),1) AS avg_g,
       ROUND(AVG(CASE WHEN w.valid = 1 THEN w.b END),1) AS avg_b
FROM plate p LEFT JOIN well w ON w.plate_id = p.id
GROUP BY p.id;