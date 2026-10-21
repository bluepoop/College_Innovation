"""Standalone Tkinter demo; TableDemo can also be embedded in a Toplevel."""
import copy
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

if __package__:
    from .core import Sheet, export_tables, load_project, load_tables, save_project, make_labels
else:
    from core import Sheet, export_tables, load_project, load_tables, save_project, make_labels


class TableDemo(ttk.Frame):
    def __init__(self, master):
        super().__init__(master, padding=12)
        self.pack(fill='both', expand=True)
        self.sheets = [Sheet('示例', [['样品', '浓度', '吸光度'], ['A', '0.1', '0.23'], ['B', '0.2', '0.45'], ['C', '0.4', '0.81']])]
        self.history = []
        self.label_dialog = None
        self.cell_dialog = None
        self.zoom = 1.0
        self.zoom_text = tk.StringVar(value='100%')
        self.dirty = False
        bar = ttk.Frame(self)
        bar.pack(fill='x')
        commands = [('导入表格', self.import_file), ('打开标签项目', self.open_project), ('保存标签项目', self.save), ('撤销操作', self.undo), ('清空当前表标签', self.clear), ('导出表格', self.export)]
        for i, (title, command) in enumerate(commands):
            ttk.Button(bar, text=title, command=command).grid(row=i // 3, column=i % 3, sticky='ew', padx=3, pady=2)
        for i in range(3):
            bar.columnconfigure(i, weight=1)
        self.sheet_choice = ttk.Combobox(bar, state='readonly', width=18)
        self.sheet_choice.grid(row=2, column=0, columnspan=3, sticky='ew', padx=3, pady=2)
        self.sheet_choice.bind('<<ComboboxSelected>>', lambda e: self.refresh())
        zoom_bar = ttk.Frame(self)
        zoom_bar.pack(fill='x', pady=4)
        ttk.Label(zoom_bar, text='表格缩放').pack(side='left')
        for title, factor in [('－', 1 / 1.2), ('＋', 1.2)]:
            ttk.Button(zoom_bar, text=title, width=3, command=lambda f=factor: self.set_zoom(self.zoom * f)).pack(side='left')
        ttk.Label(zoom_bar, textvariable=self.zoom_text, width=6).pack(side='left')
        ttk.Button(zoom_bar, text='100%', command=lambda: self.set_zoom(1)).pack(side='left')
        ttk.Label(zoom_bar, text='Ctrl＋滚轮缩放').pack(side='left', padx=8)
        ttk.Label(self, text='点击“＋标签”批量添加；双击单元格修改数值、编辑或删除标签。', wraplength=680).pack(anchor='w', pady=8)
        body = ttk.Frame(self)
        body.pack(fill='both', expand=True)
        self.table = tk.Canvas(body, background='white', highlightthickness=0)
        self.grid_frame = ttk.Frame(self.table)
        self.table.create_window((0, 0), window=self.grid_frame, anchor='nw')
        self.grid_frame.bind('<Configure>', lambda e: self.table.configure(scrollregion=self.table.bbox('all')))
        vertical = ttk.Scrollbar(body, orient='vertical', command=self.table.yview)
        horizontal = ttk.Scrollbar(body, orient='horizontal', command=self.table.xview)
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.table.grid(row=0, column=0, sticky='nsew')
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.detail = tk.StringVar(value='点击单元格查看完整内容和标签。')
        ttk.Label(self, textvariable=self.detail, wraplength=1050).pack(anchor='w', pady=8)
        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status).pack(anchor='w')
        self.reset_choices()

    @property
    def sheet(self):
        return self.sheets[max(0, self.sheet_choice.current())]

    def reset_choices(self):
        self.sheet_choice['values'] = [s.name for s in self.sheets]
        self.sheet_choice.current(0)
        self.history.clear()
        self.dirty = False
        self.refresh()

    def refresh(self):
        if self.cell_dialog is not None and self.cell_dialog.winfo_exists():
            self.cell_dialog.destroy()
        if self.label_dialog is not None and self.label_dialog.winfo_exists():
            self.label_dialog.destroy()
        sheet = self.sheet
        self.detail.set('点击单元格查看完整内容和标签；双击可编辑。')
        for child in self.grid_frame.winfo_children():
            child.destroy()
        for c in range(1, sheet.width + 1):
            ttk.Button(self.grid_frame, text=f'第 {c} 列 ＋标签', command=lambda c=c: self.open_labels('column', c)).grid(row=0, column=c, sticky='ew')
        for r, row in enumerate(sheet.rows, 1):
            ttk.Button(self.grid_frame, text=f'第 {r} 行 ＋标签', command=lambda r=r: self.open_labels('row', r)).grid(row=r, column=0, sticky='nsew')
            for c, value in enumerate(row, 1):
                content = value + ''.join(f' 【{tag}】' for tag in sheet.labels.get((r, c), []))
                cell = tk.Label(self.grid_frame, text=content, background='white', foreground='black', width=26, height=2, font=('Microsoft YaHei UI', max(5, round(10 * self.zoom))), anchor='w', relief='solid', borderwidth=1)
                cell.grid(row=r, column=c, sticky='nsew')
                cell.bind('<Button-1>', lambda e, r=r, c=c: self.select_cell(r, c))
                cell.bind('<Double-Button-1>', lambda e, r=r, c=c: self.edit_cell(r, c))
        for axis, size, direction in [('row', len(sheet.rows), '行'), ('column', sheet.width, '列')]:
            for index in range(1, size + 1):
                panel = ttk.Frame(self.grid_frame, padding=3)
                panel.grid(row=index if axis == 'row' else len(sheet.rows) + 1,
                           column=sheet.width + 1 if axis == 'row' else index, sticky='w')
                for title, delete in [(f'＋ 增加{direction}', False), (f'－ 删除{direction}', True)]:
                    ttk.Button(panel, text=title, width=9,
                               state='disabled' if delete and size == 1 else 'normal',
                               command=lambda a=axis, i=index, d=delete: self.resize_sheet(a, i, d)).pack(side='left', padx=2)
        self.status.set(f'{sheet.name}：{len(sheet.rows)} 行 × {sheet.width} 列；{len(sheet.labels)} 个单元格有标签' + ('；有未保存修改' if self.dirty else ''))
        pending = [self.table]
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            widget.bind('<Control-MouseWheel>', self.zoom_wheel)

    def set_zoom(self, value):
        self.zoom = max(0.5, min(3.0, value))
        self.zoom_text.set(f'{self.zoom:.0%}')
        x, y = self.table.xview()[0], self.table.yview()[0]
        self.refresh()
        self.update_idletasks()
        self.table.xview_moveto(x)
        self.table.yview_moveto(y)

    def zoom_wheel(self, event):
        self.set_zoom(self.zoom * (1.1 if event.delta > 0 else 1 / 1.1))
        return 'break'

    def open_labels(self, axis, index):
        if self.label_dialog is not None and self.label_dialog.winfo_exists():
            self.label_dialog.destroy()
        self.label_dialog = LabelDialog(self, axis, index)

    def confirm_discard(self):
        return not self.dirty or messagebox.askyesno('未保存修改', '表格内容或标签尚未保存，确定放弃这些修改？', parent=self)

    def select_cell(self, row, column):
        self.detail.set(f'第 {row} 行，第 {column} 列 | 内容：{self.sheet.rows[row-1][column-1]} | 标签：'
                        + '、'.join(self.sheet.labels.get((row, column), [])))

    def apply_change(self, action):
        before = copy.deepcopy(self.sheet)
        action()
        if self.sheet != before:
            self.history.append((self.sheet, before))
            self.dirty = True
            self.refresh()

    def resize_sheet(self, axis, index, delete=False):
        try:
            self.apply_change(lambda: self.sheet.resize(axis, index if delete else index + 1, delete=delete))
        except ValueError as exc:
            messagebox.showerror('行列操作失败', str(exc), parent=self)

    def edit_cell(self, row, column):
        try:
            if not 1 <= row <= len(self.sheet.rows) or not 1 <= column <= self.sheet.width:
                raise ValueError('单元格编号超出表格边界（从 1 开始）')
            if self.cell_dialog is not None and self.cell_dialog.winfo_exists():
                self.cell_dialog.destroy()
            self.cell_dialog = CellDialog(self, row, column)
        except ValueError as exc:
            messagebox.showerror('修改失败', str(exc), parent=self)

    def import_file(self):
        if not self.confirm_discard():
            return
        path = filedialog.askopenfilename(filetypes=[('表格文件', '*.xlsx *.xls *.csv *.tsv *.txt *.xml')])
        if path:
            self.try_load(path, load_tables)

    def open_project(self):
        if not self.confirm_discard():
            return
        path = filedialog.askopenfilename(filetypes=[('标签项目', '*.json')])
        if path:
            self.try_load(path, load_project)

    def try_load(self, path, loader):
        try:
            sheets = loader(path)
            self.sheets = sheets
            self.reset_choices()
        except Exception as exc:
            messagebox.showerror('导入失败', str(exc), parent=self)

    def save(self):
        path = filedialog.asksaveasfilename(defaultextension='.json', filetypes=[('标签项目', '*.json')])
        if path:
            try:
                self.write_output(path, lambda target: save_project(target, self.sheets))
                self.dirty = False
                self.refresh()
            except Exception as exc:
                messagebox.showerror('保存失败', str(exc), parent=self)

    def export(self):
        path = filedialog.asksaveasfilename(
            parent=self, title='导出表格（原始内容＋标签）',
            defaultextension='.xlsx',
            filetypes=[('Excel：全部工作表', '*.xlsx'), ('CSV：当前工作表', '*.csv')])
        if path:
            try:
                from pathlib import Path
                sheets = [self.sheet] if Path(path).suffix.lower() == '.csv' else self.sheets
                self.write_output(path, lambda target: export_tables(target, sheets))
                messagebox.showinfo('导出成功', f'已导出到：\n{path}\n\n单元格包含原始内容和【标签】。\n若需继续编辑独立标签，请同时保存标签项目。', parent=self)
            except Exception as exc:
                messagebox.showerror('导出失败', str(exc), parent=self)

    def write_output(self, path, writer):
        writer(path)

    def clear(self):
        self.apply_change(self.sheet.labels.clear)

    def undo(self):
        if self.history:
            sheet, before = self.history.pop()
            sheet.rows, sheet.labels = before.rows, before.labels
            self.sheet_choice.current(next(i for i, item in enumerate(self.sheets) if item is sheet))
            self.dirty = True
            self.refresh()

class CellDialog(tk.Toplevel):
    def __init__(self, app, row, column):
        super().__init__(app)
        self.withdraw()
        self.app, self.row, self.column = app, row, column
        self.target = app.sheet
        self.title(f'编辑单元格 · 第 {row} 行第 {column} 列')
        self.transient(app.winfo_toplevel())
        self.geometry('520x460')
        self.bind('<Escape>', lambda e: self.destroy())
        panel = ttk.Frame(self, padding=12)
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text='单元格值（支持多行，可清空）').pack(anchor='w')
        self.value = tk.Text(panel, height=4, wrap='word')
        self.value.pack(fill='x', pady=5)
        self.value.insert('1.0', self.target.rows[row - 1][column - 1])
        ttk.Label(panel, text='标签：直接修改文字，点“删除”移除；保存后生效').pack(anchor='w')
        area = ttk.Frame(panel)
        area.pack(fill='both', expand=True, pady=5)
        canvas = tk.Canvas(area, highlightthickness=0, background='white')
        scroll = ttk.Scrollbar(area, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        self.tag_panel = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=self.tag_panel, anchor='nw')
        canvas.bind('<Configure>', lambda e: canvas.itemconfigure(window, width=e.width))
        self.tag_panel.bind('<Configure>', lambda e: canvas.configure(scrollregion=canvas.bbox('all')))
        self.tags = []
        for tag in self.target.labels.get((row, column), []):
            self.add_tag(tag)
        self.error = tk.StringVar()
        ttk.Label(panel, textvariable=self.error).pack(anchor='w')
        bar = ttk.Frame(panel)
        bar.pack(fill='x')
        ttk.Button(bar, text='添加标签', command=self.add_tag).pack(side='left')
        ttk.Button(bar, text='删除全部标签', command=self.clear_tags).pack(side='left', padx=4)
        ttk.Button(bar, text='取消', command=self.destroy).pack(side='right')
        ttk.Button(bar, text='保存修改', command=self.submit).pack(side='right', padx=4)
        self.geometry(f'+{app.winfo_rootx() + 40}+{app.winfo_rooty() + 40}')
        self.deiconify()
        self.lift()

    def add_tag(self, text=''):
        frame = ttk.Frame(self.tag_panel)
        frame.pack(fill='x', pady=3)
        var = tk.StringVar(value=text)
        self.tags.append((frame, var))
        ttk.Entry(frame, textvariable=var).pack(side='left', fill='x', expand=True)
        ttk.Button(frame, text='删除', width=5, command=lambda: self.remove_tag(frame)).pack(side='right')

    def remove_tag(self, frame):
        self.tags = [(f, v) for f, v in self.tags if f is not frame]
        frame.destroy()

    def clear_tags(self):
        for frame, _ in list(self.tags):
            self.remove_tag(frame)

    def submit(self):
        if self.app.sheet is not self.target:
            self.error.set('工作表已切换，请重新打开单元格')
            return
        value, tags = self.value.get('1.0', 'end-1c'), [v.get() for _, v in self.tags]
        try:
            self.app.apply_change(lambda: self.target.edit_cell(self.row, self.column, value, tags))
            self.destroy()
        except ValueError as exc:
            self.error.set(str(exc))


class LabelDialog(tk.Toplevel):
    def __init__(self, app, axis, index):
        super().__init__(app)
        self.withdraw()
        self.app, self.axis, self.index = app, axis, index
        self.target_sheet = app.sheet
        self.length = app.sheet.width if axis == 'row' else len(app.sheet.rows)
        self.title(f'第 {index} {"行" if axis == "row" else "列"}添加标签')
        self.configure(background='white')
        self.resizable(False, False)
        self.transient(app.winfo_toplevel())
        # Do not capture all application input: an obscured dialog must never
        # prevent the user from interacting with or closing the main window.
        self.protocol('WM_DELETE_WINDOW', self.destroy)
        self.bind('<Escape>', lambda event: self.destroy())
        self.mode = 'fixed'
        self.method = tk.StringVar(value='step')
        self.values = {key: tk.StringVar(value=value) for key, value in {
            'text': '', 'first': '1', 'step': '1', 'last': '10', 'suffix': '',
            'start': '1', 'end': str(self.length)}.items()}
        self.panel = ttk.Frame(self, padding=18)
        self.panel.pack(fill='both', expand=True)
        self.show_types()
        self.update_idletasks()
        parent = app.winfo_toplevel()
        x = max(0, min(parent.winfo_rootx() + 60, self.winfo_screenwidth() - 480))
        y = max(0, min(parent.winfo_rooty() + 60, self.winfo_screenheight() - 600))
        self.geometry(f'+{x}+{y}')
        self.deiconify()
        self.lift()
        self.after_idle(self.focus_set)

    def empty_panel(self):
        for child in self.panel.winfo_children():
            child.destroy()

    def show_types(self):
        self.empty_panel()
        ttk.Label(self.panel, text='请选择添加类型').pack(anchor='w', pady=8)
        for name, mode in [('固定标签', 'fixed'), ('等差数列', 'arithmetic'), ('等比数列', 'geometric')]:
            ttk.Button(self.panel, text=name, command=lambda mode=mode: self.choose(mode)).pack(fill='x', pady=4)

    def choose(self, mode):
        self.mode = mode
        self.show_form()

    def entry(self, title, key):
        row = ttk.Frame(self.panel)
        row.pack(fill='x', pady=4)
        ttk.Label(row, text=title, width=20).pack(side='left')
        entry = ttk.Entry(row, textvariable=self.values[key], width=30)
        entry.pack(side='right')
        return entry

    def show_form(self):
        self.empty_panel()
        mode = self.mode
        ttk.Label(self.panel, text={'fixed': '固定标签', 'arithmetic': '等差数列', 'geometric': '等比数列'}[mode]).pack(anchor='w', pady=6)
        first_entry = self.entry('标签文字' if mode == 'fixed' else '前缀（可留空）', 'text')
        if mode != 'fixed':
            delta = '公差' if mode == 'arithmetic' else '公比'
            for title, value in [(f'首项 ＋ {delta}', 'step'), ('从起点到终点（按格子数分配）', 'endpoints')]:
                ttk.Radiobutton(self.panel, text=title, variable=self.method, value=value, command=self.show_form).pack(anchor='w')
            self.entry('首项 / 起点', 'first')
            self.entry(delta if self.method.get() == 'step' else '终点（包含）', 'step' if self.method.get() == 'step' else 'last')
            self.entry('后缀 / 单位（可留空）', 'suffix')
            ttk.Label(self.panel, text='起止模式按所选格子数计算公差/公比；等比起止需非零且同号。', wraplength=410).pack(anchor='w', pady=6)
        direction = '列' if self.axis == 'row' else '行'
        ttk.Label(self.panel, text='默认覆盖整行/整列（含表头），可调整范围：').pack(anchor='w', pady=(12, 3))
        self.entry(f'从第几{direction}', 'start')
        self.entry(f'到第几{direction}', 'end')
        self.preview = tk.StringVar(value='')
        ttk.Label(self.panel, textvariable=self.preview, wraplength=410).pack(anchor='w', pady=8)
        bar = ttk.Frame(self.panel)
        bar.pack(fill='x')
        ttk.Button(bar, text='返回类型', command=self.show_types).pack(side='left')
        ttk.Button(bar, text='预览', command=self.preview_labels).pack(side='left', padx=6)
        ttk.Button(bar, text='添加', command=self.submit).pack(side='right')
        first_entry.focus_set()

    def parameters(self):
        v = {key: var.get() for key, var in self.values.items()}
        start, end = int(v['start']), int(v['end'])
        if not 1 <= start <= end <= self.length:
            raise ValueError(f'范围需在 1 到 {self.length} 之间，起点不能大于终点')
        values = {key: v[key] for key in ('text', 'first', 'step', 'suffix')}
        if self.mode != 'fixed' and self.method.get() == 'endpoints':
            values['last'] = v['last']
            values['step'] = '1'
        return start, end, values

    def preview_labels(self):
        try:
            start, end, values = self.parameters()
            tags = make_labels(end - start + 1, self.mode, **values)
            shown = tags if len(tags) <= 6 else tags[:3] + ['…'] + tags[-2:]
            self.preview.set(f'共 {len(tags)} 个标签：' + '、'.join(shown))
        except (ValueError, ArithmeticError) as exc:
            self.preview.set(str(exc))

    def submit(self):
        try:
            if self.app.sheet is not self.target_sheet:
                raise ValueError('工作表已切换或重新导入，请关闭此窗口并重新点击目标行/列')
            start, end, values = self.parameters()
            self.app.apply_change(lambda: self.app.sheet.annotate(self.axis, self.index, start, end, self.mode, **values))
            self.destroy()
        except (ValueError, ArithmeticError) as exc:
            self.preview.set(str(exc))


def main():
    root = tk.Tk()
    root.title('chemDb 表格标签 Demo')
    root.geometry('1200x700')
    root.configure(background='white')
    style = ttk.Style(root)
    style.theme_use('clam')
    style.configure('.', background='white', foreground='black', fieldbackground='white')
    style.configure('Treeview', rowheight=30)
    app = TableDemo(root)
    root.protocol('WM_DELETE_WINDOW', lambda: root.destroy() if app.confirm_discard() else None)
    root.mainloop()


if __name__ == '__main__':
    main()
