#!/usr/bin/python3
"""
Test auth proxy for molior (auth_proxy in molior.yml): checks the users of its configuration, as an LDAP proxy would.
Only for tests, the real auth proxy is outside of this repository.

    POST /login {"username": "...", "password": "..."}
      200 {"username", "firstname", "lastname", "email"}  known user and password
      401 {"error": "invalid credentials"}                 else
    GET /health  200 "ok"

Listens on MOLIOR_AUTH_HOST:MOLIOR_AUTH_PORT (default 127.0.0.1:8080).
Configuration: MOLIOR_AUTH_CONFIG (default /etc/molior-auth/config.yml, chart molior.authProxy.sidecar.config):
    users:
      <username>: {password: ..., firstname: ..., lastname: ..., email: ...}
"""
import json
import os

import yaml
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG_FILE = os.environ.get("MOLIOR_AUTH_CONFIG", "/etc/molior-auth/config.yml")
PORT = int(os.environ.get("MOLIOR_AUTH_PORT", "8080"))


class Handler(BaseHTTPRequestHandler):
    def _reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._reply(200, "ok")
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/login":
            self._reply(404, {"error": "not found"})
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            username, password = data["username"], data["password"]
        except (ValueError, KeyError, TypeError):
            self._reply(400, {"error": "invalid request"})
            return
        with open(CONFIG_FILE) as f:
            user = ((yaml.safe_load(f) or {}).get("users") or {}).get(username)
        if not user or user.get("password") != password:
            self.log_message("login of '%s' refused", username)
            self._reply(401, {"error": "invalid credentials"})
            return
        self.log_message("login of '%s' ok", username)
        self._reply(200, {"username": username, "firstname": user.get("firstname"),
                          "lastname": user.get("lastname"), "email": user.get("email")})


if __name__ == "__main__":
    # the loopback only: as the sidecar of the molior pod, only molior calls it
    ThreadingHTTPServer((os.environ.get("MOLIOR_AUTH_HOST", "127.0.0.1"), PORT), Handler).serve_forever()
