"""Run from anywhere: python <repo>/dev/broad_table/main.py."""
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

ROOT = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageOps, ImageTk
from table.core import Sheet
from table.main import TableDemo
from dev.broad_table.pipeline import DEFAULT_MODEL, extract_tables
from dev.broad_table.saving import save_with_image


class ImageTableEditor(TableDemo):
    def write_output(self, path, writer):
        owner = self.owner
        if owner.save_image.get():
            if owner.original is None:
                raise ValueError('当前没有关联图片，请先导入图片或取消“同时保存原图”')
            image_path = Path(path).with_suffix('.png')
            if image_path.exists() and not messagebox.askyesno('覆盖图片', f'同时保存将覆盖：\n{image_path}\n是否继续？', parent=self):
                raise ValueError('已取消保存，原文件未修改')
            save_with_image(path, writer, owner.original)
        else:
            writer(path)

    def try_load(self, path, loader):
        previous = self.sheets
        super().try_load(path, loader)
        if self.sheets is not previous:
            self.on_external_load()


class BroadTable(ttk.Frame):
    def __init__(self, master):
        super().__init__(master, padding=8)
        self.pack(fill='both', expand=True)
        self.results = queue.Queue()
        self.busy = False
        self.closed = False
        self.original = None
        self.wells = []
        self.preview_photo = None
        self.image_zoom = None  # None means fit to viewport.
        self.image_zoom_text = tk.StringVar(value='适应窗口')
        self.save_image = tk.BooleanVar(value=False)
        self.model_path = tk.StringVar(value=str(DEFAULT_MODEL))
        self.show_boxes = tk.BooleanVar(value=True)
        toolbar = ttk.Frame(self)
        toolbar.pack(fill='x', pady=(0, 6))
        self.import_button = ttk.Button(toolbar, text='导入图片并提取表格', command=self.import_image)
        self.import_button.pack(side='left')
        self.model_button = ttk.Button(toolbar, text='选择检测模型', command=self.choose_model)
        self.model_button.pack(side='left', padx=8)
        ttk.Checkbutton(toolbar, text='保存/导出时同时保存原图 PNG', variable=self.save_image).pack(side='left', padx=8)
        ttk.Label(toolbar, text='96 孔板（8 × 12）').pack(side='left')
        self.progress = ttk.Progressbar(toolbar, mode='indeterminate', length=120)
        self.progress.pack(side='right')
        self.notice = tk.StringVar(value='导入图片后，左侧显示提取表格，右侧显示原图。')
        ttk.Label(self, textvariable=self.notice, wraplength=1250).pack(anchor='w', pady=4)
        panes = ttk.Panedwindow(self, orient='horizontal')
        panes.pack(fill='both', expand=True)
        left = ttk.Frame(panes, width=800)
        right = ttk.Frame(panes, width=480, padding=8)
        panes.add(left, weight=3)
        panes.add(right, weight=2)
        self.editor = ImageTableEditor(left)
        self.editor.owner = self
        self.editor.on_external_load = self.clear_image
        self.editor.sheets = [Sheet('待导入', [['请点击上方“导入图片并提取表格”']])]
        self.editor.reset_choices()
        self.overlay = ttk.Label(left, text='正在识别图片，请稍候…', anchor='center')
        ttk.Checkbutton(right, text='显示孔位框（绿：检测；橙：推算）', variable=self.show_boxes, command=self.render_image).pack(anchor='w')
        self.image_name = tk.StringVar(value='尚未导入图片')
        ttk.Label(right, textvariable=self.image_name, wraplength=420).pack(anchor='w', pady=6)
        zoom_bar = ttk.Frame(right)
        zoom_bar.pack(fill='x', pady=4)
        for title, command in [('－', lambda: self.zoom_image(1 / 1.2)), ('＋', lambda: self.zoom_image(1.2)), ('100%', lambda: self.set_image_zoom(1)), ('适应窗口', lambda: self.set_image_zoom(None))]:
            ttk.Button(zoom_bar, text=title, command=command).pack(side='left')
        ttk.Label(zoom_bar, textvariable=self.image_zoom_text).pack(side='left')
        image_area = ttk.Frame(right)
        image_area.pack(fill='both', expand=True)
        self.canvas = tk.Canvas(image_area, background='white', highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky='nsew')
        image_area.columnconfigure(0, weight=1)
        image_area.rowconfigure(0, weight=1)
        xscroll = ttk.Scrollbar(image_area, orient='horizontal', command=lambda *args: self.scroll_image('x', *args))
        yscroll = ttk.Scrollbar(image_area, orient='vertical', command=lambda *args: self.scroll_image('y', *args))
        xscroll.grid(row=1, column=0, sticky='ew')
        yscroll.grid(row=0, column=1, sticky='ns')
        self.canvas.configure(xscrollcommand=xscroll.set, yscrollcommand=yscroll.set)
        self.canvas.bind('<Configure>', lambda event: self.render_image())
        self.canvas.bind('<MouseWheel>', lambda e: self.zoom_image(1.1 if e.delta > 0 else 1 / 1.1))
        self.canvas.bind('<ButtonPress-1>', lambda e: self.canvas.scan_mark(e.x, e.y))
        self.canvas.bind('<B1-Motion>', self.pan_image)
        ttk.Label(right, text='颜色值沿用检测程序的光照标准化结果；右侧为原图。\n推算孔不代表实际检测成功，请结合图片核对。', wraplength=420).pack(anchor='w', pady=6)
        self.poll_id = self.after(100, self.poll)

    def choose_model(self):
        path = filedialog.askopenfilename(parent=self, title='选择训练好的孔板模型', filetypes=[('YOLO 模型', '*.pt')])
        if path:
            self.model_path.set(path)
            self.notice.set(f'检测模型：{Path(path).name}')

    def import_image(self):
        if self.busy:
            return
        if not self.editor.confirm_discard():
            return
        path = filedialog.askopenfilename(parent=self, title='选择孔板图片', filetypes=[('图片', '*.jpg *.jpeg *.png *.bmp *.tif *.tiff')])
        if path:
            self.start_image(path)

    def start_image(self, path):
        """Start only after the caller has confirmed replacing any edits."""
        if self.busy:
            return
        self.busy = True
        self.import_button.configure(state='disabled')
        self.model_button.configure(state='disabled')
        if self.editor.label_dialog is not None and self.editor.label_dialog.winfo_exists():
            self.editor.label_dialog.destroy()
        if self.editor.cell_dialog is not None and self.editor.cell_dialog.winfo_exists():
            self.editor.cell_dialog.destroy()
        self.overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.overlay.lift()
        self.disabled_controls = []
        pending = [self.editor]
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            if isinstance(widget, (ttk.Button, ttk.Combobox)):
                self.disabled_controls.append((widget, str(widget.cget('state'))))
                widget.configure(state='disabled')
        self.overlay.focus_set()
        # Take keyboard focus away from any previous table toolbar button.
        self.focus_set()
        self.progress.start(12)
        self.notice.set('正在加载模型并提取颜色…首次加载可能需要一段时间。')
        model = self.model_path.get()

        def worker():
            try:
                with Image.open(path) as source:
                    original = ImageOps.exif_transpose(source).convert('RGB')
                sheets, wells = extract_tables(path, model)
                self.results.put(('ok', (str(path), original, sheets, wells)))
            except Exception as exc:
                self.results.put(('error', str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        if self.closed:
            return
        try:
            kind, payload = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            self.progress.stop()
            self.overlay.place_forget()
            for widget, state in self.disabled_controls:
                if widget.winfo_exists():
                    widget.configure(state=state)
            self.import_button.configure(state='normal')
            self.model_button.configure(state='normal')
            if kind == 'error':
                self.notice.set('提取失败，原表格与图片仍保留。')
                messagebox.showerror('图片提取失败', payload, parent=self)
            else:
                path, self.original, sheets, self.wells = payload
                self.editor.sheets = sheets
                self.editor.reset_choices()
                self.editor.dirty = True
                self.editor.refresh()
                inferred = sum(bool(well.get('inferred')) for well in self.wells)
                self.notice.set(f'已提取 {len(self.wells)} 个孔位，其中 {inferred} 个为推算。可切换 RGB布局 / 数据表，编辑后点击“导出表格”。')
                self.image_name.set(Path(path).name)
                self.image_zoom = None
                self.canvas.xview_moveto(0)
                self.canvas.yview_moveto(0)
                self.render_image()
        self.poll_id = self.after(100, self.poll)

    def clear_image(self):
        self.original = None
        self.wells = []
        self.image_name.set('当前表格未关联图片')
        self.notice.set('已打开表格文件，可继续编辑并导出。')
        self.render_image()

    def current_image_zoom(self):
        if self.image_zoom is not None:
            return self.image_zoom
        if self.original is None:
            return 1
        return max(0.001, min(max(1, self.canvas.winfo_width()) / self.original.width,
                              max(1, self.canvas.winfo_height()) / self.original.height))

    def set_image_zoom(self, value):
        old = self.current_image_zoom()
        center_x = (self.canvas.canvasx(0) + self.canvas.winfo_width() / 2) / old
        center_y = (self.canvas.canvasy(0) + self.canvas.winfo_height() / 2) / old
        self.image_zoom = None if value is None else max(0.05, min(8, value))
        self.render_image()
        if value is not None and self.original is not None:
            scale = self.current_image_zoom()
            self.canvas.xview_moveto(max(0, (center_x * scale - self.canvas.winfo_width() / 2) / (self.original.width * scale)))
            self.canvas.yview_moveto(max(0, (center_y * scale - self.canvas.winfo_height() / 2) / (self.original.height * scale)))
        else:
            self.canvas.xview_moveto(0)
            self.canvas.yview_moveto(0)
        self.render_image()

    def zoom_image(self, factor):
        self.set_image_zoom(self.current_image_zoom() * factor)
        return 'break'

    def scroll_image(self, axis, *args):
        (self.canvas.xview if axis == 'x' else self.canvas.yview)(*args)
        self.render_image()

    def pan_image(self, event):
        self.canvas.scan_dragto(event.x, event.y, gain=1)
        self.render_image()

    def render_image(self):
        self.canvas.delete('all')
        if self.original is None:
            self.canvas.configure(scrollregion=(0, 0, 1, 1))
            self.canvas.create_text(20, 20, anchor='nw', text='原图预览', fill='black')
            return
        scale = self.current_image_zoom()
        self.image_zoom_text.set(f'{scale:.0%}' + ('（适应）' if self.image_zoom is None else ''))
        total_w, total_h = max(1, round(self.original.width * scale)), max(1, round(self.original.height * scale))
        self.canvas.configure(scrollregion=(0, 0, total_w, total_h))
        left, top = max(0, self.canvas.canvasx(0)), max(0, self.canvas.canvasy(0))
        right = min(total_w, left + max(1, self.canvas.winfo_width()))
        bottom = min(total_h, top + max(1, self.canvas.winfo_height()))
        if right <= left or bottom <= top:
            return
        # Render only the visible region, even at 800%, to bound memory use.
        sx, sy = total_w / self.original.width, total_h / self.original.height
        image = self.original.resize((max(1, round(right - left)), max(1, round(bottom - top))),
                                     Image.Resampling.LANCZOS,
                                     box=(left / sx, top / sy, right / sx, bottom / sy))
        if self.show_boxes.get():
            draw = ImageDraw.Draw(image)
            for well in self.wells:
                x1, y1, x2, y2 = well['bbox']
                box = (x1 * sx - left, y1 * sy - top, x2 * sx - left, y2 * sy - top)
                if box[2] < 0 or box[3] < 0 or box[0] > image.width or box[1] > image.height:
                    continue
                color = '#cf7200' if well.get('inferred') else '#008c36'
                draw.rectangle(box, outline=color, width=2)
                draw.text((max(0, box[0]), max(0, box[1] - 12)), well.get('well_id', '?'), fill=color)
        self.preview_photo = ImageTk.PhotoImage(image)
        self.canvas.create_image(left, top, image=self.preview_photo, anchor='nw')

    def close(self):
        if self.editor.confirm_discard():
            self.closed = True
            self.after_cancel(self.poll_id)
            self.winfo_toplevel().destroy()


def main():
    root = tk.Tk()
    root.title('broad_table — 图片颜色提取与表格处理')
    root.geometry('1450x850')
    root.minsize(1000, 600)
    style = ttk.Style(root)
    style.theme_use('clam')
    style.configure('.', background='white', foreground='black', fieldbackground='white')
    app = BroadTable(root)
    root.protocol('WM_DELETE_WINDOW', app.close)
    root.mainloop()


if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    if len(sys.argv) == 4 and sys.argv[1] == '--self-test':
        from dev.broad_table.self_test import run
        run(sys.argv[2], sys.argv[3])
    else:
        main()
