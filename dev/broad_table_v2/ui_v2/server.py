"""BroadTable v2.1 本地 HTTP 服务（ThreadingHTTPServer，仅监听回环地址）。"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from ui_v2.engine_adapter import DATA_DIR, UI_DIR, EngineAdapter
    from ui_v2.history_store import HistoryStore
else:
    from .engine_adapter import DATA_DIR, UI_DIR, EngineAdapter
    from .history_store import HistoryStore


MAX_BODY_BYTES = 160 * 1024 * 1024
_EDITABLE_FIELDS = {"label", "typ", "metal", "ph", "conc", "add", "blank_ref"}
_PLACEHOLDER_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>BroadTable v2.1</title>
<style>body{font-family:"Microsoft YaHei",sans-serif;background:#f9f1ce;color:#29251d;margin:0;padding:12vh 8vw}
main{max-width:760px}h1{font-size:28px}p{line-height:1.9}code{background:#fff8df;padding:3px 7px;border-radius:4px}</style>
</head><body><main><h1>BroadTable v2.1 本地服务已就绪</h1>
<p>后端 REST API 正在运行。当前尚未安装前端页面，将界面文件放入 <code>ui_v2/web/</code> 后访问根路径即可。</p>
<p>可用 <code>GET /api/health</code> 与 <code>GET /api/meta</code> 检查服务。</p></main></body></html>"""


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "item"):
        return value.item()
    raise TypeError(f"JSON 不支持的类型: {type(value).__name__}")


def _find_browser() -> str | None:
    local = os.environ.get("LOCALAPPDATA", "")
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    candidates = [
        os.path.join(program_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(program_files, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(program_files, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(program_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    for name in ("msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def open_app(url: str) -> bool:
    """优先以 Chromium app 模式打开，启动失败回退系统默认浏览器。"""
    browser = _find_browser()
    if browser:
        try:
            subprocess.Popen(
                [browser, f"--app={url}", "--window-size=1420,880"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            pass
    return bool(webbrowser.open(url))


def _dialog_worker(mode: str, title: str | None = None) -> dict[str, Any]:
    """在独立线程创建置顶的 Tk 根窗口并调用原生文件对话框。"""
    box: dict[str, Any] = {}

    def run() -> None:
        import tkinter as tk
        from tkinter import filedialog

        root = None
        try:
            root = tk.Tk()
            root.withdraw()
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            root.update()
            if mode == "image":
                value = filedialog.askopenfilename(
                    parent=root,
                    title=title or "选择孔板原图",
                    filetypes=[("孔板图像", "*.jpg *.jpeg *.png"), ("所有文件", "*.*")],
                )
                box["result"] = {"cancelled": not bool(value), "path": os.path.abspath(value) if value else ""}
            elif mode == "images":
                values = filedialog.askopenfilenames(
                    parent=root,
                    title=title or "选择多张孔板原图",
                    filetypes=[("孔板图像", "*.jpg *.jpeg *.png"), ("所有文件", "*.*")],
                )
                paths = [os.path.abspath(value) for value in values if value]
                box["result"] = {"cancelled": not bool(paths), "paths": paths, "path": paths[0] if paths else ""}
            elif mode == "xlsx":
                value = filedialog.askopenfilename(
                    parent=root,
                    title=title or "选择模板工作簿",
                    filetypes=[("Excel 工作簿", "*.xlsx"), ("所有文件", "*.*")],
                )
                box["result"] = {"cancelled": not bool(value), "path": os.path.abspath(value) if value else ""}
            elif mode == "save_xlsx":
                value = filedialog.asksaveasfilename(
                    parent=root,
                    title=title or "导出 Excel 工作簿",
                    defaultextension=".xlsx",
                    filetypes=[("Excel 工作簿", "*.xlsx")],
                )
                path = ""
                if value:
                    path = os.path.abspath(value)
                    if not path.lower().endswith(".xlsx"):
                        path += ".xlsx"
                box["result"] = {"cancelled": not bool(path), "path": path}
            elif mode == "dir":
                value = filedialog.askdirectory(
                    parent=root,
                    title=title or "选择目录",
                    mustexist=True,
                )
                box["result"] = {"cancelled": not bool(value), "path": os.path.abspath(value) if value else ""}
            else:
                raise ValueError(f"未知对话框模式: {mode}")
        except Exception as exc:
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass

    worker = threading.Thread(target=run, name=f"broadtable-dialog-{mode}", daemon=True)
    worker.start()
    worker.join()
    if "error" in box:
        raise RuntimeError(box["error"])
    return box["result"]


class BroadTableServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], adapter: EngineAdapter, web_dir: Path, quiet: bool = False):
        self.adapter = adapter
        self.web_dir = Path(web_dir).resolve()
        self.quiet = bool(quiet)
        self.last_activity = time.monotonic()
        super().__init__(address, BroadTableHandler)


class BroadTableHandler(BaseHTTPRequestHandler):
    server: BroadTableServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        if not getattr(self.server, "quiet", False):
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ------------------------------------------------------------------ transport helpers
    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head_only and data:
            self.wfile.write(data)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(
            payload, ensure_ascii=False, allow_nan=False, default=_json_default
        ).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _read_body(self, limit: int = MAX_BODY_BYTES) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ApiError(400, "Content-Length 不合法") from exc
        if length < 0:
            raise ApiError(400, "Content-Length 不合法")
        if length > limit:
            raise ApiError(413, "请求体过大")
        data = self.rfile.read(length) if length else b""
        if len(data) != length:
            raise ApiError(400, "请求体读取不完整")
        return data

    def _json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, f"请求 JSON 不合法: {exc}") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "请求 JSON 顶层必须是对象")
        return data

    def _query(self) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)

    def _q(self, name: str, default: str = "") -> str:
        values = self._query().get(name)
        return values[0] if values else default

    @staticmethod
    def _int_value(value: Any, name: str) -> int:
        if isinstance(value, bool):
            raise ApiError(400, f"{name} 必须是整数")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, f"{name} 必须是整数") from exc

    def _dispatch_error(self, exc: Exception) -> None:
        if isinstance(exc, ApiError):
            self._send_json(exc.status, {"ok": False, "error": exc.message})
        elif isinstance(exc, KeyError):
            message = str(exc.args[0]) if exc.args else str(exc)
            self._send_json(404, {"ok": False, "error": message})
        elif isinstance(exc, FileNotFoundError):
            self._send_json(404, {"ok": False, "error": str(exc)})
        elif isinstance(exc, RuntimeError):
            self._send_json(409, {"ok": False, "error": str(exc)})
        elif isinstance(exc, (ValueError, TypeError)):
            self._send_json(400, {"ok": False, "error": str(exc)})
        else:
            self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    # ------------------------------------------------------------------ static
    def _serve_static(self, raw_path: str, head_only: bool = False) -> None:
        web_root = self.server.web_dir
        rel = urllib.parse.unquote(raw_path).lstrip("/")
        if rel in ("", "/"):
            rel = "index.html"
        if rel == "index.html" and not (web_root / "index.html").is_file():
            self._send_bytes(200, _PLACEHOLDER_HTML.encode("utf-8"), "text/html; charset=utf-8", head_only=head_only)
            return
        try:
            root_resolved = web_root.resolve()
            candidate = (web_root / rel).resolve()
            if os.path.commonpath([str(root_resolved), str(candidate)]) != str(root_resolved):
                raise ApiError(403, "禁止访问静态目录之外的路径")
        except (OSError, ValueError) as exc:
            raise ApiError(403, "非法静态资源路径") from exc
        if not candidate.is_file():
            raise ApiError(404, "静态资源不存在")
        mime = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        if mime.startswith("text/") or mime in {"application/javascript", "application/json", "image/svg+xml"}:
            mime += "; charset=utf-8"
        self._send_bytes(200, candidate.read_bytes(), mime, head_only=head_only)

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:
        self.server.last_activity = time.monotonic()
        split = urllib.parse.urlsplit(self.path)
        path = split.path
        if not path.startswith("/api/"):
            try:
                self._serve_static(path)
            except Exception as exc:
                self._send_json(getattr(exc, "status", 404), {"ok": False, "error": getattr(exc, "message", str(exc))})
            return
        try:
            result = self._get_api(path)
            if isinstance(result, bytes):
                raise RuntimeError("内部响应类型错误")
            self._send_json(200, result)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            try:
                self._dispatch_error(exc)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def do_HEAD(self) -> None:
        split = urllib.parse.urlsplit(self.path)
        if split.path.startswith("/api/"):
            self._send_json(405, {"ok": False, "error": "HEAD 仅支持静态资源"})
            return
        try:
            self._serve_static(split.path, head_only=True)
        except Exception as exc:
            self._send_json(getattr(exc, "status", 404), {"ok": False, "error": getattr(exc, "message", str(exc))})

    def _get_api(self, path: str) -> dict[str, Any] | bytes:
        adapter = self.server.adapter
        if path == "/api/health":
            return {
                "ok": True,
                "status": "ok",
                "version": adapter.engine.VERSION,
                "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        if path == "/api/meta":
            return {"ok": True, **adapter.get_meta()}
        if path == "/api/single/image":
            session_id = self._q("session_id")
            kind = self._q("kind", "orig").lower()
            max_w = self._q("max_w", "2048")
            try:
                max_w_i = int(max_w)
            except ValueError as exc:
                raise ApiError(400, "max_w 必须是整数") from exc
            if kind not in {"orig", "label"}:
                raise ApiError(400, "kind 只能是 orig 或 label")
            data = adapter.render_image(session_id, kind=kind, max_w=max_w_i)
            self._send_bytes(
                200, data, "image/jpeg" if kind == "orig" else "image/png",
                {"Content-Disposition": "inline"},
            )
            return b""
        if path == "/api/batch/status":
            job_id = self._q("job_id")
            if not job_id:
                raise ApiError(400, "缺少 job_id")
            status = adapter.batch.get_status(job_id)
            if status is None:
                raise ApiError(404, f"批处理任务不存在: {job_id}")
            return {"ok": True, **status}
        if path == "/api/history":
            only_raw = self._q("only_warnings", "false").strip().lower()
            only_warnings = only_raw in {"1", "true", "yes", "on"}
            limit = self._q("limit", "50")
            limit_i = self._int_value(limit, "limit")
            runs = adapter.history.list_runs(
                query=self._q("query") or None,
                plate_id=self._q("plate_id") or None,
                only_warnings=only_warnings,
                limit=limit_i,
            )
            return {"ok": True, "runs": runs, "count": len(runs)}
        if path == "/api/history/detail":
            run_id = self._int_value(self._q("id"), "id")
            run = adapter.history.get_run(run_id)
            if run is None:
                raise ApiError(404, f"历史记录不存在: {run_id}")
            return {"ok": True, "run": run}
        if path == "/api/history/image":
            requested = self._q("path")
            if not requested:
                raise ApiError(400, "缺少 path")
            allowed = {
                os.path.normcase(os.path.realpath(item))
                for item in adapter.history.recorded_image_paths()
            }
            target = os.path.normcase(os.path.realpath(requested))
            if target not in allowed:
                raise ApiError(403, "仅允许读取历史记录关联的原图或定位校验图")
            if not os.path.isfile(requested):
                raise ApiError(404, "历史关联的图像文件已不存在")
            mime = mimetypes.guess_type(requested)[0] or "application/octet-stream"
            self._send_bytes(200, Path(requested).read_bytes(), mime)
            return b""
        raise ApiError(404, f"未知接口: GET {path}")

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:
        self.server.last_activity = time.monotonic()
        split = urllib.parse.urlsplit(self.path)
        path = split.path
        if not path.startswith("/api/"):
            self._send_json(404, {"ok": False, "error": "接口不存在"})
            return
        self._shutdown_after_reply = False
        try:
            result = self._post_api(path)
            self._send_json(200, result)
            if self._shutdown_after_reply:
                threading.Thread(target=self.server.shutdown, name="broadtable-shutdown", daemon=True).start()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            try:
                self._dispatch_error(exc)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _post_api(self, path: str) -> dict[str, Any]:
        adapter = self.server.adapter
        if path == "/api/single/analyze":
            return self._post_analyze()
        body = self._json_body()
        if path == "/api/single/recompute":
            result = adapter.recompute_single(
                body.get("session_id"),
                center_updates=body.get("center_updates"),
                reset_wells=body.get("reset_wells"),
                verified_updates=body.get("verified_updates"),
            )
            return {**result}
        if path == "/api/single/edit-well":
            updates = body.get("updates")
            if updates is None:
                updates = {key: body[key] for key in _EDITABLE_FIELDS if key in body}
            return adapter.edit_well_meta(body.get("session_id"), body.get("well"), updates)
        if path == "/api/single/export":
            return adapter.export_single(body.get("session_id"), body.get("out_dir"))
        if path == "/api/batch/scan-dir":
            raw_dir = body.get("dir") or body.get("dir_path") or body.get("path")
            if not raw_dir or not isinstance(raw_dir, str):
                raise ApiError(400, "缺少扫描目录 dir")
            root = Path(raw_dir).expanduser().resolve()
            if not root.is_dir():
                raise ApiError(404, f"扫描目录不存在: {root}")
            items = []
            for entry in sorted(os.scandir(root), key=lambda e: e.name.lower()):
                if not entry.is_file() or Path(entry.name).suffix.lower() not in {".jpg", ".jpeg", ".png"}:
                    continue
                absolute = os.path.abspath(entry.path)
                items.append(
                    {
                        "img_path": absolute,
                        "filename": entry.name,
                        "plate_id": adapter.engine.infer_plate_id(absolute),
                        "size_bytes": int(entry.stat().st_size),
                    }
                )
            return {"ok": True, "dir": str(root), "items": items, "count": len(items)}
        if path == "/api/batch/start":
            save_vis = body.get("save_vis", True)
            if not isinstance(save_vis, bool):
                raise ApiError(400, "save_vis 必须是布尔值")
            status = adapter.batch.start_batch(
                body.get("items"),
                body.get("out_dir"),
                template_xlsx=body.get("template_xlsx"),
                save_vis=save_vis,
            )
            if status is None:
                raise RuntimeError("批处理任务启动失败")
            return {"ok": True, **status}
        if path == "/api/batch/cancel":
            job_id = body.get("job_id")
            if not job_id:
                raise ApiError(400, "缺少 job_id")
            accepted = adapter.batch.cancel(job_id)
            status = adapter.batch.get_status(job_id)
            return {"ok": True, "cancelled": accepted, "job_id": job_id, "status": status}
        if path == "/api/batch/retry":
            job_id = body.get("job_id")
            if not job_id:
                raise ApiError(400, "缺少 job_id")
            if "index" not in body or body["index"] is None:
                raise ApiError(400, "缺少 index")
            status = adapter.batch.retry_item(job_id, body["index"])
            return {"ok": True, **status}
        if path == "/api/history/load-to-session":
            raw_id = body.get("id", body.get("run_id"))
            run_id = self._int_value(raw_id, "id")
            run = adapter.history.get_run(run_id)
            if run is None:
                raise ApiError(404, f"历史记录不存在: {run_id}")
            return adapter.load_history_run(run)
        if path == "/api/template/load":
            template_path = body.get("path") or body.get("template_xlsx")
            result = adapter.load_template(template_path)
            return {"ok": True, **result}
        if path == "/api/template/clear":
            result = adapter.clear_template()
            return {"ok": True, **result}
        if path == "/api/template/export-builtin":
            out_path = body.get("path") or body.get("out_path")
            result = adapter.export_builtin_template(out_path)
            return {"ok": True, **result}
        if path == "/api/self-test":
            result = adapter.run_self_test()
            if result["ok"]:
                return {"ok": True, "log": result["log"]}
            return {"ok": False, "error": "引擎自检未通过", "log": result["log"]}
        if path == "/api/dialog/pick-file":
            mode = str(body.get("mode") or "image").strip().lower()
            if mode not in {"image", "images", "xlsx", "save_xlsx"}:
                raise ApiError(400, "mode 必须是 image / images / xlsx / save_xlsx")
            result = _dialog_worker(mode, body.get("title"))
            return {"ok": True, **result}
        if path == "/api/dialog/pick-dir":
            result = _dialog_worker("dir", body.get("title"))
            return {"ok": True, **result}
        if path == "/api/dialog/open-path":
            target = body.get("path")
            if not target or not isinstance(target, str):
                raise ApiError(400, "缺少 path")
            absolute = os.path.abspath(os.path.expanduser(target))
            if not os.path.exists(absolute):
                raise ApiError(404, f"路径不存在: {absolute}")
            if not hasattr(os, "startfile"):
                raise RuntimeError("当前平台不支持 os.startfile")
            os.startfile(absolute)  # type: ignore[attr-defined]
            return {"ok": True, "path": absolute}
        if path == "/api/shutdown":
            self._shutdown_after_reply = True
            return {"ok": True, "shutting_down": True}
        raise ApiError(404, f"未知接口: POST {path}")

    def _post_analyze(self) -> dict[str, Any]:
        adapter = self.server.adapter
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type.startswith("image/") or content_type == "application/octet-stream":
            data = self._read_body()
            filename = self.headers.get("X-Filename") or self._q("filename")
            if filename:
                filename = urllib.parse.unquote(filename)
            if not filename:
                ext = {"image/png": ".png", "image/jpeg": ".jpg"}.get(content_type, ".png")
                filename = "upload" + ext
            uploaded = adapter.save_uploaded_image(filename, data)
            body: dict[str, Any] = {"img_path": uploaded}
        else:
            body = self._json_body()
            if body.get("content_base64") is not None:
                encoded = body.get("content_base64")
                if not isinstance(encoded, str) or not encoded.strip():
                    raise ApiError(400, "content_base64 必须是非空字符串")
                encoded = encoded.strip()
                if encoded.startswith("data:"):
                    if "," not in encoded:
                        raise ApiError(400, "base64 data URL 格式不合法")
                    encoded = encoded.split(",", 1)[1]
                try:
                    decoded = base64.b64decode("".join(encoded.split()), validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ApiError(400, f"content_base64 解码失败: {exc}") from exc
                uploaded = adapter.save_uploaded_image(body.get("filename") or "upload.jpg", decoded)
                body["img_path"] = uploaded
            elif not body.get("img_path"):
                raise ApiError(400, "请提供 img_path 或 content_base64 上传图像")
        result = adapter.analyze_single(
            body.get("img_path"),
            plate_id=body.get("plate_id") or None,
            template_xlsx=body.get("template_xlsx") or None,
            frac=body.get("frac", 0.28),
        )
        return result

    # ------------------------------------------------------------------ DELETE / others
    def do_DELETE(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path != "/api/history":
                raise ApiError(404, f"未知接口: DELETE {path}")
            run_id = self._int_value(self._q("id"), "id")
            deleted = self.server.adapter.history.delete_run(run_id)
            if not deleted:
                raise ApiError(404, f"历史记录不存在: {run_id}")
            self._send_json(200, {"ok": True, "id": run_id, "deleted": True})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            try:
                self._dispatch_error(exc)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

    def _method_not_allowed(self) -> None:
        self._send_json(405, {"ok": False, "error": f"不支持的请求方法: {self.command}"})


def build_server(
    port: int = 8765,
    db_path: os.PathLike[str] | str | None = None,
    data_dir: os.PathLike[str] | str | None = None,
    web_dir: os.PathLike[str] | str | None = None,
    quiet: bool = False,
) -> BroadTableServer:
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("port 必须是 0~65535 的整数")
    runtime_dir = Path(data_dir).expanduser().resolve() if data_dir else DATA_DIR
    history = HistoryStore(db_path or (runtime_dir / "history.db"))
    adapter = EngineAdapter(history=history, data_dir=runtime_dir)
    root = Path(web_dir).expanduser().resolve() if web_dir else UI_DIR / "web"
    return BroadTableServer(("127.0.0.1", port), adapter, root, quiet=quiet)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BroadTable v2.1 本地后端服务")
    parser.add_argument("--port", type=int, default=8765, help="监听端口；0 表示自动分配空闲端口")
    parser.add_argument("--open-app", action="store_true", help="启动后以 Edge/Chrome app 模式打开界面")
    parser.add_argument("--db-path", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--data-dir", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--web-dir", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--quiet", action="store_true", help="不打印逐请求访问日志")
    parser.add_argument("--auto-exit-sec", type=float, default=0.0, help="无前端心跳超过该秒数后自动退出（0=禁用）")
    args = parser.parse_args(argv)
    server = build_server(
        port=args.port,
        db_path=args.db_path,
        data_dir=args.data_dir,
        web_dir=args.web_dir,
        quiet=args.quiet,
    )
    port = int(server.server_address[1])
    url = f"http://127.0.0.1:{port}"
    if sys.stdout is not None:
        try:
            print(f"READY_URL={url}", flush=True)
        except Exception:
            pass
    if args.open_app:
        open_app(url)
    if args.auto_exit_sec and args.auto_exit_sec > 0:
        idle_limit = float(args.auto_exit_sec)
        def _watchdog() -> None:
            while True:
                time.sleep(2.0)
                if time.monotonic() - server.last_activity > idle_limit:
                    try:
                        server.shutdown()
                    except Exception:
                        pass
                    return
        threading.Thread(target=_watchdog, name="broadtable-idle-exit", daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.15)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
