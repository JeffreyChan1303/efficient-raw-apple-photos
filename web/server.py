"""Local beta waitlist and static site. Requires Python 3.9 or later."""
from __future__ import annotations

import argparse
import re
import sqlite3
from contextlib import closing
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
MAX_FORM_BYTES = 2048
SIGNUP_STATUS = {
    "joined": '<p class="status" role="status">You’re on the waitlist.</p>',
    "invalid": '<p class="status status-error" role="alert">Enter a valid email address.</p>',
    "retry": '<p class="status status-error" role="alert">We couldn’t save your email. Please try again.</p>',
}
EMAIL_LOCAL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}")
DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def normalize_email(value: str) -> str | None:
    value = value.strip()
    local, separator, domain = value.rpartition("@")
    labels = domain.split(".")
    if (
        len(value) > 254
        or not separator
        or not EMAIL_LOCAL.fullmatch(local)
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or len(labels) < 2
        or not all(DOMAIN_LABEL.fullmatch(label) for label in labels)
    ):
        return None
    return f"{local}@{domain.lower()}"


def initialize(database: Path) -> None:
    database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    database.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS beta_waitlist (
                email TEXT NOT NULL PRIMARY KEY COLLATE NOCASE,
                joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)


def save_email(database: Path, email: str) -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO beta_waitlist (email) VALUES (?) ON CONFLICT(email) DO NOTHING",
            (email,),
        )


class WaitlistHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, database: Path, **kwargs):
        self.database = database
        super().__init__(*args, **kwargs)

    def log_message(self, format, *args):
        # Keep request paths and query strings out of logs.
        return

    def respond(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'self'; img-src 'self'; script-src 'self'; "
                         "form-action 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        request = urlsplit(self.path)
        if request.path == "/":
            html = (ROOT / "index.html").read_text(encoding="utf-8")
            status = parse_qs(request.query).get("signup", [""])[0]
            body = html.replace("<!-- signup-status -->", SIGNUP_STATUS.get(status, ""))
            self.respond(HTTPStatus.OK, body.encode("utf-8"), "text/html; charset=utf-8")
        elif request.path in ("/demo", "/demo/"):
            self.respond(HTTPStatus.OK, (ROOT / "demo.html").read_bytes(),
                         "text/html; charset=utf-8")
        elif request.path in ("/sample", "/sample/"):
            self.respond(HTTPStatus.OK, (ROOT / "sample.html").read_bytes(),
                         "text/html; charset=utf-8")
        elif request.path == "/styles.css":
            self.respond(HTTPStatus.OK, (ROOT / "styles.css").read_bytes(), "text/css; charset=utf-8")
        elif request.path == "/demo.js":
            self.respond(HTTPStatus.OK, (ROOT / "demo.js").read_bytes(), "text/javascript; charset=utf-8")
        elif request.path == "/sample.js":
            self.respond(HTTPStatus.OK, (ROOT / "sample.js").read_bytes(), "text/javascript; charset=utf-8")
        elif request.path == "/coastal-inlet.jpg":
            self.respond(HTTPStatus.OK, (ROOT / "coastal-inlet.jpg").read_bytes(), "image/jpeg")
        else:
            self.respond(HTTPStatus.NOT_FOUND, b"Not found.", "text/plain; charset=utf-8")

    def redirect_signup(self, result: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", f"/?signup={result}#beta")
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_POST(self) -> None:
        if self.path != "/waitlist":
            self.respond(HTTPStatus.NOT_FOUND, b"Not found.", "text/plain; charset=utf-8")
            return
        origin = self.headers.get("Origin")
        if origin and origin != f"http://{self.headers.get('Host')}":
            self.respond(HTTPStatus.FORBIDDEN, b"Cross-origin signup is disabled.", "text/plain; charset=utf-8")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.redirect_signup("invalid")
            return
        if self.headers.get_content_type() != "application/x-www-form-urlencoded" or not 0 < size <= MAX_FORM_BYTES:
            self.redirect_signup("invalid")
            return
        try:
            fields = parse_qs(self.rfile.read(size).decode("utf-8"), max_num_fields=4)
            emails = fields.get("email", [])
            email = normalize_email(emails[0]) if len(emails) == 1 else None
        except ValueError:
            email = None
        if email is None:
            self.redirect_signup("invalid")
            return
        try:
            save_email(self.database, email)
        except sqlite3.Error:
            self.redirect_signup("retry")
            return
        self.redirect_signup("joined")


def create_server(port: int, database: Path) -> ThreadingHTTPServer:
    initialize(database)
    return ThreadingHTTPServer(("127.0.0.1", port), partial(WaitlistHandler, database=database))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", type=Path, default=ROOT / "state" / "waitlist.sqlite")
    options = parser.parse_args()
    with create_server(options.port, options.database) as server:
        print(f"Beta waitlist: http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
