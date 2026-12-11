-- 取某板某几行几列的 RGB 与 HSL（示例：板1 A 行前 4 列）
SELECT p.plate_no, w.well_code, w.r, w.g, w.b, w.h_deg AS H, w.s_pct AS S, w.l_pct AS L, w.quality
FROM well w JOIN plate p ON p.id = w.plate_id
WHERE p.plate_no = '板1' AND w.row_idx = 0 AND w.col_idx < 4
ORDER BY w.col_idx;
