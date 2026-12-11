# database：实验数据库

把分散的孔板导出表、实验设计、实验总结、后续实验设计收进一个可查询的 SQLite 库，配套脚本可随时重建。

```
database/
├── schema.sql          表结构（experiment / plate / well / doc + v_plate_summary 视图）
├── import_plates.py    导入脚本（重建库、灌孔级数据、索引文档）
├── lab.db              生成物：可以直接用 DB Browser for SQLite 打开
└── queries/            常用查询示例
```

## 重建与更新

```powershell
cd database
python import_plates.py --init      # 建表 + 导入七板 672 孔 + 索引 docs/
python import_plates.py             # 只重新灌数据（库已存在时）
```

依赖：`openpyxl`。数据源写死在脚本顶部的 `TABLE_DIR` / `DOC_DIR`，换目录改这两个常量即可。

## 表结构

| 表 | 一行代表 | 关键字段 |
|---|---|---|
| `experiment` | 一次实验批次 | `code`（E20261202）、`date`、`objective`、`conclusion` |
| `plate` | 一块 96 孔板 | `plate_no`（板1…板8）、`dye`、`dye_abbr`、`image_path`、`table_path` |
| `well` | 一个孔 | `well_code`（A1…H12）、`row_idx`/`col_idx`、`r`/`g`/`b`、`h_deg`/`s_pct`/`l_pct`、`confidence`、`valid`、`label`、`category`、`quality` |
| `doc` | 一篇文档 | `kind`（设计 / 记录 / 总结 / 后续设计）、`title`、`path`、`date` |

约定：

- `well.quality`：`ok` = 模型检出的真实孔；`网格推算` = 原表末列「是否推算」为是的补齐孔（本轮 49 个，板7 最多 18 个，需人工复核）。
- `well.valid`：该孔有没有取到颜色（有 R 值即 1），与「推算」是两件事。
- 孔位坐标 `row_idx` 0–7 对应 A–H，`col_idx` 0–11 对应 1–12。

## 当前内容

- 实验批次 1 条：`E20261202`，2026-12-02，七板全 pH × 全金属筛选；
- 板 7 块（无板3，该板作废）：邻菲啰啉 / 二甲酚橙 / 丁二酮肟 / 铬天青S / BCO / Zincon / 新铜试剂；
- 孔 672 个，含 RGB、HSL、置信度、是否推算；
- 文档 11 篇：设计 4（初筛设计 v5、标签表、试剂配置方法、10 mL 微量配制卡）、总结 4（上次实验总结、中期六点汇报、答辩大纲、问题清单）、后续设计 3（补做排版、真实标签模板、实验路径规划）。

## 还没进库的东西（下一步）

1. **2026 年 3–4 月的历史实验记录**（`实验记录2026.3.21/3.22/4.23/4.25/4.26.xlsx`、`直接+金属.xlsx`、`酸性/碱性+金属 PH*.xlsx` 等）：手工填表、行列不统一，需要逐份写解析规则，暂按「原始档案」留在本地，未强行结构化；
2. **孔级标签**（`well.label` 目前为空）：可以把 `docs/01_实验设计/96孔板标签表_7块板.xlsx` 的金属 / pH / 浓度 / 类型映射进 `well.category` 与 `label`；
3. **实验图片与缩略图**：`plate.image_path` 已指向仓库内原图，前端可直接取用；
4. **结论表**：等中期结论定稿后，把每条结论（现象 → 解释 → 后续动作）落成独立表，与 `well` 通过标签关联。

## 查询示例

见 `queries/`：

- `01_板级汇总.sql`：每板孔数 / 有效孔 / 平均 RGB；
- `02_按染料取色.sql`：某板某行某列的 RGB 与 HSL；
- `03_推算孔清单.sql`：列出所有网格推算孔，供复核；
- `04_文档索引.sql`：按类型列出全部文档。