from __future__ import annotations

import argparse
import binascii
import json
import logging
import os
import re
from base64 import b64decode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .intake import ROOT, LLMExtractor, make_mail, parse_eml
from .store import Conflict, Desk

STATIC = Path(__file__).with_name("static")
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
MAX_REQUEST = 400_000


def examples():
    return json.loads((ROOT / "data/demo.json").read_text())


def configured_extractor() -> LLMExtractor | None:
    base = os.getenv("ORDERDESK_LLM_URL")
    if not base:
        return None
    return LLMExtractor(base, os.getenv("ORDERDESK_LLM_MODEL", "qwen3-1.7b"),
                        os.getenv("ORDERDESK_LLM_KEY", ""))


class Server(ThreadingHTTPServer):
    def __init__(self, address, desk):
        self.desk = desk
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, content_type="application/json", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def json(self, data, code=200, headers=None):
        self.send(code, json.dumps(data, ensure_ascii=False).encode(), headers=headers)

    def read_json(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Content-Type must be application/json.")
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= MAX_REQUEST:
            raise ValueError("Request body is empty or too large.")
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ASSETS:
            asset, media = ASSETS[path]
            self.send(200, (STATIC / asset).read_bytes(), media)
        elif path == "/api/inbox":
            self.json(self.server.desk.overview())
        elif path == "/api/examples":
            self.json(examples())
        elif path == "/api/erp":
            self.json(self.server.desk.export_drafts(),
                      headers={"Content-Disposition": 'attachment; filename="erp-drafts.json"'})
        elif match := re.fullmatch(r"/api/messages/([0-9]{1,12})", path):
            try:
                self.json(self.server.desk.get(int(match[1])))
            except KeyError:
                self.json({"error": "Message not found."}, 404)
        else:
            self.json({"error": "Not found."}, 404)

    def do_POST(self):
        path = urlsplit(self.path).path
        status = 200
        try:
            if path == "/api/messages":
                data = self.read_json()
                if "eml" in data:
                    raw = b64decode(data["eml"], validate=True)
                    if len(raw) > 250_000:
                        raise ValueError("The .eml exceeds 250 KB.")
                    mail = parse_eml(raw)
                else:
                    mail = make_mail(data.get("sender"), data.get("subject"), data.get("body"))
                message, replay = self.server.desk.ingest(mail)
                result = {"message": message, "replay": replay}
                status = 200 if replay else 201
            elif match := re.fullmatch(r"/api/messages/([0-9]{1,12})/review", path):
                result = self.server.desk.resolve(int(match[1]), self.read_json())
            else:
                result, status = {"error": "Not found."}, 404
        except Conflict as error:
            result, status = {"error": str(error)}, 409
        except (ValueError, TypeError, binascii.Error, UnicodeError) as error:
            result, status = {"error": str(error)}, 400
        except KeyError:
            result, status = {"error": "Message not found."}, 404
        except Exception:
            logging.exception("Request processing failed")
            result, status = {"error": "Intake service failed. Retry or check the local service log."}, 500
        self.json(result, status)

    def log_message(self, fmt, *args):
        logging.info("%s %s", self.address_string(), fmt % args)


def main():
    parser = argparse.ArgumentParser(description="Run the local OrderDesk prototype.")
    parser.add_argument("--db", type=Path, default=Path(".orderdesk/desk.sqlite3"))
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--seed", action="store_true", help="Import the six sample messages.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    desk = Desk(args.db, configured_extractor())
    if args.seed:
        for sample in examples():
            desk.ingest(make_mail(sample["sender"], sample["subject"], sample["body"]))
    with Server(("127.0.0.1", args.port), desk) as server:
        print(f"OrderDesk is available at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
