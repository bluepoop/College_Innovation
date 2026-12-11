-- 每块板的孔数、有效孔数、平均 RGB
SELECT plate_no, dye, wells_total, wells_valid, avg_r, avg_g, avg_b
FROM v_plate_summary
ORDER BY plate_no;
