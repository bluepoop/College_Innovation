"""Visible end-to-end integration check with real inference and export."""
import sys
from pathlib import Path
import tempfile
import time
import tkinter as tk

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dev.broad_table.main import BroadTable
from table.core import export_tables, load_tables
from PIL import Image

root = tk.Tk()
root.geometry('1400x850')
app = BroadTable(root)
failures = []
started = time.monotonic()
heartbeats = []
app.start_image(ROOT / 'broad_dectector/test_img/1.jpg')


def check():
    try:
        heartbeats.append(1)
        if app.busy:
            if time.monotonic() - started > 90:
                raise AssertionError('Inference timed out')
            root.after(100, check)
            return
        assert len(heartbeats) > 1, 'Background detection blocked event loop'
        assert app.original is not None and app.preview_photo is not None
        assert len(app.wells) == 96
        assert len(app.editor.sheets) == 2
        app.editor.open_labels('row', 3)
        dialog = app.editor.label_dialog
        dialog.choose('fixed')
        dialog.values['text'].set('check')
        dialog.submit()
        assert app.editor.sheet.labels[3, 1] == ['check']
        app.editor.apply_change(lambda: app.editor.sheet.set_cell(3, 2, 'edited'))
        app.editor.resize_sheet('row', 3)
        app.editor.undo()
        app.editor.edit_cell(3, 2)
        cell = app.editor.cell_dialog
        cell.tags[0][1].set('changed')
        cell.add_tag('extra')
        cell.submit()
        assert app.editor.sheet.labels[3, 2] == ['changed', 'extra']
        app.editor.edit_cell(3, 2)
        cell = app.editor.cell_dialog
        cell.clear_tags()
        cell.submit()
        assert (3, 2) not in app.editor.sheet.labels
        app.editor.undo()
        app.editor.undo()
        app.editor.set_zoom(1.5)
        assert app.editor.zoom == 1.5
        app.set_image_zoom(2)
        app.scroll_image('x', 'moveto', 0.3)
        app.scroll_image('y', 'moveto', 0.3)
        assert app.preview_photo.width() <= app.canvas.winfo_width()
        app.set_image_zoom(None)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'out.xlsx'
            app.save_image.set(True)
            app.editor.write_output(output, lambda target: export_tables(target, app.editor.sheets))
            assert load_tables(output)[0].rows[2][1] == 'edited 【check】'
            with Image.open(output.with_suffix('.png')) as image:
                assert image.size == app.original.size
        app.show_boxes.set(False)
        app.render_image()
        app.editor.try_load(ROOT / 'table/examples/samples.csv', load_tables)
        assert app.original is None and not app.wells
        print('Inference, cell value/tags/delete/undo, independent zoom, paired save: OK')
    except Exception as exc:
        failures.append(exc)
    finally:
        if not app.busy or failures:
            app.editor.dirty = False
            app.close()


root.after(100, check)
root.mainloop()
if failures:
    raise failures[0]
