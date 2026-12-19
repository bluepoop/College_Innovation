# broad_table_v2：孔板识别 / 取色 / 打标签 一体化引擎（v2.0 · 20261209）与本地工作台（v2.1）

本目录是**新增**的 v2 算法与工具，与仓库原有的 `dev/broad_table/`（下称 v1）并存，**不替换、不修改** v1 的任何文件。

## 与 v1 的区别

| | v1（`dev/broad_table/`） | v2（本目录） |
|---|---|---|
| 定位算法 | 复用 `broad_dectector` 的 YOLO `best.pt` | 透视矫正 + 霍夫圆 + 1D K-means + 最小二乘仿射晶格，彩色液面时用 RANSAC 单应兜底 |
| 取色 | 直接取孔中心区域 | Lab L 通道 CLAHE 光照归一 + 「0.28 孔距中心圆」抗反光取色 |
| 色差输出 | ΔRGB | ΔRGB / ΔE76 / ΔE00 三套标尺并列 |
| 质控 | 无 | 原图过小告警、高反光孔拦截、低彩度浑浊孔标记、已登记空孔跳过 |
| 空白基准 | 固定同列 G 行 | 可配置 `blank_ref`，支持同行空白、A 行 0 浓度空白、分区空白 |
| 运行形态 | 仅 GUI | GUI + CLI（`single` / `batch` / `init-templates` / `--self-test`） |
| 标签模板 | 无内置 | 内置 P1–P8 与 M1 / P3 / B2 / B34 真实排版模板 |

v2 的算法在 7 板 672 孔标定数据上验证过，标定结果见 `broad_dectector/data/plate_20261202/`。

## 目录

```
broad_table_v2/
├── broad_table_v2.py                    主程序（1485 行，CLI + Tkinter GUI）
├── ui_v2/                               v2.1 新前端（浏览器工作台，不改动引擎）
│   ├── server.py                        本地 HTTP 服务（仅监听 127.0.0.1，标准库实现）
│   ├── engine_adapter.py                线程安全适配层：调用、编辑、导出、批处理
│   ├── history_store.py                 SQLite 历史记录（data/history.db，不入库）
│   ├── entry_gui.py                     PyInstaller 窗口版入口（无参数即打开工作台）
│   └── web/                             前端（原生 HTML / CSS / JS，无外部 CDN）
├── launcher/broad_table_v2.exe          启动器（.NET，7.5 KB，不含算法本体）
├── docs/孔板图像识别与取色算法说明_20261209.md / .docx
└── templates/后续4板与纠偏7板真实标签模板_20261209.xlsx
```

## 运行

算法本体是 Python 脚本，需要 Python 3.10+ 与 `opencv-python`、`numpy`、`openpyxl`：

```powershell
pip install opencv-python numpy openpyxl
python broad_table_v2.py                # 或 --gui，启动图形界面
python broad_table_v2.py single -i 图片.jpg -o 结果目录
python broad_table_v2.py batch -i 图片目录 -o 结果目录
python broad_table_v2.py init-templates -o 模板目录
python broad_table_v2.py --self-test
```

`launcher/broad_table_v2.exe` 只是一个双击启动器：它在固定位置查找 Python 与 `broad_table_v2.py` 并转发参数，**不内置算法、不能单独拷走运行**。

## v2.1 本地工作台（ui_v2）

`ui_v2/` 是给引擎补上的浏览器前端：单板工作台、批处理、历史记录、标签编辑与导出。后端只监听 `127.0.0.1`，前端不加载任何外网资源。引擎本身（`broad_table_v2.py`）保持不变，`engine_adapter.py` 会自动在 `../scripts/`（开发机布局）或同级目录（仓库布局）寻找引擎。

仍使用上面同一套 Python 依赖（`opencv-python`、`numpy`、`openpyxl`、`Pillow`），另外不需要安装 Web 框架：

```powershell
# 在 dev/broad_table_v2/ 下执行
python ui_v2/server.py --port 8765 --open-app     # 启动并用 Edge/Chrome 应用窗口打开
python ui_v2/server.py --port 0 --open-app --quiet --auto-exit-sec 45  # 自动选端口、关窗后自动退出
```

源码方式运行时，历史库、上传原图、导出文件都放在 `ui_v2/data/`，该目录已加入 `.gitignore`，不会随仓库提交。打包后的免安装版把运行时数据放在 `%LOCALAPPDATA%\BroadTableV2\ui_data`（可用环境变量 `BROADTABLE_UI_DATA_DIR` 覆盖），启动异常记录在同目录的 `startup_error.log`。

## 免安装版（可直接双击运行）

已用 PyInstaller 打包成单文件免环境版，挂在 Releases：

| 版本 | 文件 | 体积 | 说明 |
|---|---|---|---|
| v0.3-midterm | `broad_table-v2.1.0-ui-win64.exe` | 84.7 MB | 新的浏览器工作台（`ui_v2`）：单板、批处理、历史、编辑、导出 |
| v0.2-midterm | `broad_table-v2.0.0-pyinstaller-win64.exe` | 83.6 MB | 本目录 v2.0.0 的打包版，不需要装 Python / 依赖 |
| v0.1-midterm | `broad_table-v1-pyinstaller-20261028.exe` | 275 MB | v1（`dev/broad_table/`）的打包版，含 YOLO/torch 依赖 |

打包版很小，是因为它不再依赖 torch —— 定位换成透视矫正 + 霍夫圆 + 晶格拟合，只用到 `opencv-python` / `numpy` / `openpyxl` / `Pillow`。**双击桌面免安装版**即自动选择空闲端口、用 Edge/Chrome 应用窗口打开工作台，关窗后约 45 秒服务自动退出；不需要 Python，也不需要本机任何开发目录。

v2.0（旧 Tkinter 界面）打包命令（用的是 DSH 托管 Python 3.12 + opencv 5.1，PyInstaller 6.22）：

```powershell
python -m PyInstaller --noconfirm --clean --onefile --windowed --name broad_table_v2 ^
  --distpath dist --workpath work --specpath . broad_table_v2.py
```

双击 `broad_table_v2.exe` 无参数即进 GUI；带参数照样能跑 CLI（`single` / `batch` / `init-templates` / `--self-test`），只是 windowed 版没有控制台回显，结果看输出目录。

v2.1（浏览器工作台）打包命令，在 `dev/broad_table_v2/` 下执行，把引擎与网页作为数据一并封装：

```powershell
python -m PyInstaller --noconfirm --clean --onefile --windowed --name BroadTable_v2.1 ^
  --paths . --hidden-import broad_table_v2 --collect-submodules ui_v2 ^
  --add-data "broad_table_v2.py;." --add-data "ui_v2/web;ui_v2/web" ui_v2/entry_gui.py
```

`entry_gui.py` 在 windowed 模式下捕获启动异常写入 `%LOCALAPPDATA%\BroadTableV2\ui_data\startup_error.log`。打包版可用 `--port 8765 --open-app` 等参数覆盖默认行为，也支持 `--self-test` 等原有引擎自检。

**已知限制**：onefile 版启动时要把自身解到临时目录，如果 `%TEMP%` 不可写（企业策略、只读配置环境），会报 `Could not create temporary directory!` 并秒退。此时把 `TEMP` / `TMP` 指到一个可写目录再运行即可，或改用 `--onedir` 打包。

## 为什么不把大 EXE 放进 Git

单文件版体积偏大且每次改动都要重新打包，这类二进制走 Releases 附件（单文件上限 2 GB）发布，不进 Git 历史，避免仓库被二进制撑爆。仓库里只保留源码与前端；免安装版通过 Releases 下载。

## 数据

本目录不含实验图像。七板标定数据在 `broad_dectector/data/plate_20261202/`。
