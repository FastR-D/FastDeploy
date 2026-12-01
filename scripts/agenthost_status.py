#!/usr/bin/env python3
"""Read-only status for the AgentHost deployment host, served over the edge tunnel."""
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import urllib.request


APPS = {"agenthost": "agenthost", "fastharness": "harness"}
RELEASE_FIELDS = ("tag", "sha", "run_id", "release", "deployed_at")
EVENT_FIELDS = (*RELEASE_FIELDS, "timestamp", "app", "operation", "status", "duration_ms")
HEALTH = {
    "/healthz": ("http://127.0.0.1:8081/healthz", False),
    "/_fastdeploy/health/fastharness": ("http://127.0.0.1:4781/healthz", True),
}


def selected(record, fields):
    return {key: record[key] for key in fields if isinstance(record.get(key), (str, int))}


def snapshot(root):
    active = {}
    for app, directory in APPS.items():
        try:
            release = json.loads((root / directory / "fastdeploy-active.json").read_text())
        except FileNotFoundError:
            continue
        active[app] = selected(release, RELEASE_FIELDS)

    history = {app: deque(maxlen=50) for app in APPS}
    try:
        with (root / "fastdeploy-history.jsonl").open() as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict) or event.get("app") not in history:
                        continue
                    public = selected(event, EVENT_FIELDS)
                    if event.get("error"):
                        public["error"] = "Deployment reported an error"
                    history[event["app"]].append(public)
                except (ValueError, TypeError):
                    continue
    except FileNotFoundError:
        pass
    return {"active": active, "history": [event for events in history.values() for event in events]}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/_fastdeploy/status":
            try:
                self.reply(200, snapshot(self.server.release_root))
            except (OSError, ValueError, AttributeError):
                self.reply(503, {"ok": False})
        elif self.path in HEALTH:
            endpoint, json_required = HEALTH[self.path]
            try:
                with urllib.request.urlopen(endpoint, timeout=1) as response:
                    healthy = response.status == 200 and (
                        not json_required or json.loads(response.read(8192)).get("ok") is True
                    )
            except (OSError, ValueError, AttributeError):
                healthy = False
            self.reply(200 if healthy else 503, {"ok": healthy})
        else:
            self.send_error(404)

    def reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 8090), Handler) as server:
        server.release_root = Path.home() / "ci-releases"
        server.serve_forever()
