-- 所有「网格推算」孔：模型没检出、由网格补齐，需人工复核
SELECT p.plate_no, w.well_code, w.r, w.g, w.b
FROM well w JOIN plate p ON p.id = w.plate_id
WHERE w.quality = '网格推算'
ORDER BY p.plate_no, w.row_idx, w.col_idx;
