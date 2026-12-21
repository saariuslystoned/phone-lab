"""Thin local live/replay web-viewer HUD for `phonelab.telemetry.v1` JSONL timelines."""
from __future__ import annotations

import json
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, urlsplit

from .stamp import load_timeline_jsonl
from .vitals import _percentile

TELEMETRY_VIEW_SCHEMA = "phonelab.telemetry.view.v1"
TELEMETRY_UI_PATH = Path(__file__).resolve().parent / "ui" / "telemetry.html"


def summarize_timeline(records: Sequence[dict[str, Any]], *, header: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute a compact summary rollup across timeline records."""
    fps_vals = [
        float(r["presentation"]["present_fps"])
        for r in records
        if isinstance((r.get("presentation") or {}).get("present_fps"), (int, float))
    ]
    p95_vals = [
        float(r["presentation"]["frame_time_p95_ms"])
        for r in records
        if isinstance((r.get("presentation") or {}).get("frame_time_p95_ms"), (int, float))
    ]
    soc_vals = [
        float(r["thermals"]["max_soc_c"])
        for r in records
        if isinstance((r.get("thermals") or {}).get("max_soc_c"), (int, float))
    ]
    rss_vals = [
        int(r["process"]["rss_kb"])
        for r in records
        if isinstance((r.get("process") or {}).get("rss_kb"), int)
    ]

    latest_drv = None
    for r in reversed(records):
        if isinstance(r.get("driver_stats"), dict):
            latest_drv = r["driver_stats"]
            break

    incidents_count = sum(
        len(r.get("incidents_triggered") or [])
        for r in records
        if isinstance(r.get("incidents_triggered"), list)
    )

    sorted_fps = sorted(fps_vals)
    return {
        "record_count": len(records),
        "present_fps_avg": round(sum(fps_vals) / len(fps_vals), 2) if fps_vals else None,
        "present_fps_min": round(sorted_fps[0], 2) if sorted_fps else None,
        "present_fps_p50": round(v, 2) if (v := _percentile(sorted_fps, 50)) is not None else None,
        "frame_time_p95_max_ms": round(max(p95_vals), 3) if p95_vals else None,
        "max_soc_c": round(max(soc_vals), 2) if soc_vals else None,
        "rss_kb_max": max(rss_vals) if rss_vals else None,
        "incidents_count": incidents_count,
        "driver_stats_status": latest_drv.get("status") if latest_drv else "unavailable",
        "clock_uncertainty_ms": (header or {}).get("clock_uncertainty_ms"),
        "package_metadata": (header or {}).get("package_metadata"),
    }


def collect_incidents(timeline_path: Path, records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect incident entries from timeline records and optional sibling incident bundles."""
    incidents: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for rec in records:
        for item in rec.get("incidents_triggered") or []:
            if not isinstance(item, dict):
                continue
            ep_id = str(item.get("episode_id") or "")
            stage = str(item.get("stage") or "")
            key = (ep_id, stage)
            if key in seen:
                continue
            seen.add(key)
            entry = dict(item)
            bundle_path = item.get("bundle_path")
            if isinstance(bundle_path, str):
                bp = Path(bundle_path)
                if not bp.is_file():
                    # Check relative to timeline parent
                    rel = timeline_path.parent / "incidents" / ep_id / bp.name
                    if rel.is_file():
                        bp = rel
                if bp.is_file():
                    try:
                        bundle = json.loads(bp.read_text(encoding="utf-8"))
                        if isinstance(bundle, dict):
                            entry["heuristic_hint"] = bundle.get("heuristic_hint")
                            entry["heuristic_basis"] = bundle.get("heuristic_basis")
                    except (OSError, ValueError):
                        pass
            incidents.append(entry)
    return incidents


def load_view_payload(timeline_path: Path, *, since: int = 0) -> dict[str, Any]:
    """Build the `/api/timeline` JSON response payload from disk (supports live tail)."""
    header, records = load_timeline_jsonl(timeline_path)
    start = max(0, min(int(since), len(records)))
    sliced = records[start:]
    incidents = collect_incidents(timeline_path, records)
    return {
        "schema": TELEMETRY_VIEW_SCHEMA,
        "source": timeline_path.name,
        "header": header,
        "count": len(records),
        "since": start,
        "records": sliced,
        "incidents": incidents,
        "summary": summarize_timeline(records, header=header),
    }


def make_telemetry_handler(timeline_path: Path):
    target = Path(timeline_path).resolve()

    class TelemetryHandler(BaseHTTPRequestHandler):
        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                if not TELEMETRY_UI_PATH.is_file():
                    self._send(500, "text/plain; charset=utf-8", b"telemetry UI asset missing\n")
                    return
                self._send(200, "text/html; charset=utf-8", TELEMETRY_UI_PATH.read_bytes())
                return
            if path == "/api/health":
                _, recs = load_timeline_jsonl(target)
                body = json.dumps({"ok": True, "records": len(recs)}).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            if path == "/api/timeline":
                qs = parse_qs(parsed.query)
                since = 0
                if "since" in qs and qs["since"]:
                    try:
                        since = max(0, int(qs["since"][0]))
                    except ValueError:
                        self._send(400, "application/json; charset=utf-8", b'{"ok":false,"error":"invalid since"}')
                        return
                payload = load_view_payload(target, since=since)
                body = json.dumps(payload).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
                return
            self._send(404, "application/json; charset=utf-8", b'{"ok":false,"error":"not found"}')

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return TelemetryHandler


def create_telemetry_server(
    timeline_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    """Create a `ThreadingHTTPServer` serving the local telemetry HUD."""
    handler = make_telemetry_handler(Path(timeline_path))
    return ThreadingHTTPServer((host, int(port)), handler)


def serve_telemetry_view(
    timeline_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = False,
    as_json: bool = False,
) -> int:
    """Start the local telemetry HUD server and block until interrupted."""
    target = Path(timeline_path)
    if not target.exists():
        msg = f"timeline file not found: {target}"
        if as_json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"error: {msg}")
        return 2

    httpd = create_telemetry_server(target, host=host, port=port)
    bound_host, bound_port = httpd.server_address[0], httpd.server_address[1]
    url = f"http://{bound_host}:{bound_port}/"
    if as_json:
        print(json.dumps({"ok": True, "url": url, "host": bound_host, "port": bound_port}), flush=True)
    else:
        print(f"telemetry HUD listening at {url} (source: {target})", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
