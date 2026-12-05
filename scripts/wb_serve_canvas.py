#!/usr/bin/env python3
"""Temporarily start a local static server for the rendering verification.

It only binds to 127.0.0.1.
"""
import functools
import http.server
import socketserver
from pathlib import Path

DIR = str(Path(__file__).resolve().parent.parent / "data")
PORT = 18901


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    handler = functools.partial(Handler, directory=DIR)
    with socketserver.TCPServer(("127.0.0.1", PORT), handler) as httpd:
        print("serving", DIR, "on", PORT,
              "（本機靜態伺服器 / local static server）", flush=True)
        httpd.serve_forever()
