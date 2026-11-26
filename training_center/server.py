"""只读与操作接口：一个零依赖的 HTTP JSON 服务。

启动：

    python3 -m training_center.server --db training.db --data data --port 8080

请求体为 JSON，路径以 ``/`` 分组的资源名调用 ``TrainingService`` 的公开方法。
业务错误返回 409 + 稳定错误码；参数缺失/类型错返回 400。
"""

from __future__ import annotations

import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .service import TrainingError, TrainingService
from .storage import Store


ROUTES: list[tuple[str, str, str, str]] = [
    # (HTTP 方法, 正则, 处理函数名, 说明)
    ("GET", r"/health", "health", "存活检查"),
    ("GET", r"/needs/(?P<need_id>[^/]+)", "need_status", "学校视角：单份申报状态"),
    ("GET", r"/schools/(?P<school>[^/]+)/needs", "school_needs", "学校视角：本校全部申报"),
    ("GET", r"/schools/(?P<school>[^/]+)/sessions/(?P<session_id>[^/]+)", "school_session", "学校视角：本校在某场次的安排"),
    ("GET", r"/teachers/(?P<teacher_id>[^/]+)/agenda", "teacher_agenda", "教师视角：某日安排与缺项"),
    ("GET", r"/teachers/(?P<teacher_id>[^/]+)/proofs", "teacher_proofs", "教师视角：完成凭证与适用性"),
    ("GET", r"/sessions/(?P<session_id>[^/]+)", "session_detail", "中心视角：场次详情"),
    ("GET", r"/center", "center_dashboard", "中心视角：总览与互斥选择"),
    ("GET", r"/contention", "contention_report", "中心视角：相互排斥的待履行安排"),
    ("POST", r"/needs", "register_need", "学校申报"),
    ("POST", r"/needs/(?P<need_id>[^/]+)/confirm", "confirm_window", "教师本人确认窗口"),
    ("POST", r"/sessions", "create_session", "草稿场次"),
    ("POST", r"/sessions/(?P<session_id>[^/]+)/segments", "add_segment", "追加教段"),
    ("POST", r"/sessions/(?P<session_id>[^/]+)/confirm", "confirm_session", "确认开班"),
    ("POST", r"/sessions/(?P<session_id>[^/]+)/open", "open_session", "开课"),
    ("POST", r"/sessions/(?P<session_id>[^/]+)/seats", "apply_seat", "报名占位"),
    ("POST", r"/sessions/(?P<session_id>[^/]+)/demand", "try_add_demand", "追加需求"),
    ("POST", r"/sessions/(?P<session_id>[^/]+)/teaching", "report_teaching", "授课上报"),
    ("POST", r"/sessions/(?P<session_id>[^/]+)/attendance", "report_attendance", "到课上报"),
    ("POST", r"/sessions/(?P<session_id>[^/]+)/finalize", "finalize_session", "确认实际完成并发凭证"),
    ("POST", r"/seats/(?P<seat_id>[^/]+)/release", "release_seat", "释放席位"),
    ("POST", r"/seats/(?P<seat_id>[^/]+)/reassign", "reassign_seat", "改派受限席位"),
    ("POST", r"/venues/(?P<venue_id>[^/]+)/close", "close_venue", "教室关闭"),
    ("POST", r"/tutors/(?P<tutor_id>[^/]+)/withdraw", "withdraw_tutor", "讲师退出"),
    ("POST", r"/segments/(?P<segment_id>[^/]+)/substitute", "substitute_segment", "替课"),
    ("POST", r"/records/(?P<record_id>[^/]+)/revise", "revise_record", "更正既有完成记录"),
]


def make_handler(service: TrainingService) -> type[BaseHTTPRequestHandler]:
    compiled = [(method, re.compile(pattern), name) for method, pattern, name, _ in ROUTES]

    class Handler(BaseHTTPRequestHandler):
        server_version = "TrainingCenter/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # 保持安静，便于测试
            pass

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise TrainingError("bad_json", f"请求体不是合法 JSON：{exc}") from exc
            if not isinstance(data, dict):
                raise TrainingError("bad_json", "请求体必须是 JSON 对象")
            return data

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if method == "GET" and path == "/health":
                self._send(200, {"ok": True, "data": {"status": "ok"}})
                return
            match = None
            for route_method, pattern, name in compiled:
                if route_method != method:
                    continue
                found = pattern.fullmatch(path)
                if found:
                    match = (name, found.groupdict())
                    break
            if not match:
                self._send(404, {"code": "not_found", "message": f"没有路由 {method} {path}"})
                return
            name, params = match
            query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
            try:
                payload = self._body() if method in ("POST", "PUT", "PATCH") else {}
                kwargs = {**params, **query, **payload}
                result = getattr(service, name)(**kwargs)
            except TrainingError as exc:
                self._send(409, exc.as_dict())
                return
            except TypeError as exc:
                self._send(400, {"code": "bad_request", "message": str(exc)})
                return
            except ValueError as exc:
                self._send(400, {"code": "bad_value", "message": str(exc)})
                return
            self._send(200, {"ok": True, "data": result})

        def _send(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

    return Handler


def create_server(db_path: str | Path, data_dir: str | Path | None = None,
                  host: str = "127.0.0.1", port: int = 8080) -> HTTPServer:
    store = Store(db_path)
    if data_dir and not store.one("SELECT id FROM windows LIMIT 1"):
        store.seed_from_data(data_dir)
    service = TrainingService(store)
    return HTTPServer((host, port), make_handler(service))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="教材培训后端（标准库 HTTP）")
    parser.add_argument("--db", default="training.db", help="SQLite 路径")
    parser.add_argument("--data", default="data", help="初始资料目录")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    server = create_server(args.db, args.data, args.host, args.port)
    print(f"listening on http://{args.host}:{args.port} db={args.db}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
