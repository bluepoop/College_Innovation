-- 05_按金属与pH查色.sql
-- 用途：标签回填后，可以直接按「金属 × pH」抽出显色，不再靠孔位猜。
-- 所有查询基于 well 表的结构化列：metal / ph / conc_mg_l / category / label

-- 1) 某块板上「金属 × pH」的平均明度 L 与彩度 S（看哪种金属在哪个 pH 显色最深）
--    典型：板1 邻菲啰啉对 Fe(Ⅲ) 在 pH 3.5 附近显橙红
SELECT p.plate_no,
       p.dye,
       w.metal,
       w.ph,
       COUNT(*)          AS n,
       ROUND(AVG(w.l_pct), 1) AS avg_L,
       ROUND(AVG(w.s_pct), 1) AS avg_S,
       ROUND(AVG(w.h_deg), 1) AS avg_H
FROM well w
JOIN plate p ON p.id = w.plate_id
WHERE w.category = '样品'
  AND w.metal IS NOT NULL
GROUP BY p.plate_no, p.dye, w.metal, w.ph
ORDER BY p.plate_no, w.metal, w.ph;

-- 2) 单块板的十字表：行=金属，列=pH，值=平均 L
--    把 :plate 换成 板1 / 板2 / 板4 … 即可（sqlite3 CLI 用 .parameter set）
SELECT w.metal,
       ROUND(AVG(CASE WHEN w.ph = 1.58 THEN w.l_pct END), 1) AS pH1_6,
       ROUND(AVG(CASE WHEN w.ph = 3.50 THEN w.l_pct END), 1) AS pH3_5,
       ROUND(AVG(CASE WHEN w.ph = 5.00 THEN w.l_pct END), 1) AS pH5_0,
       ROUND(AVG(CASE WHEN w.ph > 5.0 THEN w.l_pct END), 1)  AS pH_high
FROM well w
JOIN plate p ON p.id = w.plate_id
WHERE p.plate_no = '板1'
  AND w.category = '样品'
GROUP BY w.metal;

-- 3) 一个样品的全部重复孔 + 它的本底/空白对照
--    标签串形如：板1-Phen|Fe|pH1.58|10mg/L|样品
SELECT w.well_code, w.label, w.metal, w.ph, w.conc_mg_l, w.category,
       w.r, w.g, w.b, w.h_deg, w.s_pct, w.l_pct, w.confidence, w.quality
FROM well w
JOIN plate p ON p.id = w.plate_id
WHERE p.plate_no = '板1'
  AND w.ph = 1.58
  AND (w.metal IS NULL OR w.metal LIKE '铁%')
ORDER BY w.well_code;

-- 4) 标签完整性体检：每块板按样品类型计数，,'-‘ 的孔即无金属对照
SELECT p.plate_no,
       w.category,
       COUNT(*) AS n,
       SUM(CASE WHEN w.metal IS NULL THEN 1 ELSE 0 END) AS no_metal
FROM well w
JOIN plate p ON p.id = w.plate_id
GROUP BY p.plate_no, w.category
ORDER BY p.plate_no, w.category;
