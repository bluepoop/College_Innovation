"""Packaged smoke test: real model, imports, GUI, annotations and exports."""
import json
from pathlib import Path
import tempfile
import traceback


def run(image_path, report_path):
    root = None
    try:
        import tkinter as tk
        import xlrd
        from dev.broad_table.main import BroadTable
        from dev.broad_table.pipeline import DEFAULT_MODEL, extract_tables
        from table.core import export_tables, load_tables
        from PIL import Image, ImageOps
        sheets, wells = extract_tables(image_path)
        root = tk.Tk()
        root.withdraw()
        app = BroadTable(root)
        app.editor.sheets = sheets
        app.editor.reset_choices()
        app.editor.apply_change(lambda: app.editor.sheet.annotate('row', 3, 2, 3, 'fixed', text='smoke'))
        root.update()
        app.editor.edit_cell(3, 2)
        dialog = app.editor.cell_dialog
        dialog.clear_tags()
        dialog.add_tag('updated')
        dialog.submit()
        assert app.editor.sheet.labels[3, 2] == ['updated']
        app.editor.undo()
        app.editor.set_zoom(1.5)
        with Image.open(image_path) as image:
            app.original = ImageOps.exif_transpose(image).convert('RGB')
        app.set_image_zoom(2)
        app.save_image.set(True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            app.editor.write_output(path / 'result.xlsx', lambda target: export_tables(target, sheets))
            with Image.open(path / 'result.png') as saved:
                assert saved.size == app.original.size
            assert '【smoke】' in load_tables(path / 'result.xlsx')[0].rows[2][1]
            export_tables(path / 'result.csv', [sheets[1]])
            assert load_tables(path / 'result.csv')[0].rows[0] == sheets[1].rows[0]
            (path / 'test.xml').write_text('<table><row><cell>ok</cell></row></table>', encoding='utf-8')
            assert load_tables(path / 'test.xml')[0].rows == [['ok']]
        result = {'ok': True, 'wells': len(wells), 'sheets': [s.name for s in sheets],
                  'bundled_model': DEFAULT_MODEL.is_file()}
    except Exception:
        result = {'ok': False, 'error': traceback.format_exc()}
    finally:
        if root is not None:
            root.destroy()
    Path(report_path).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    if not result['ok']:
        raise SystemExit(1)
