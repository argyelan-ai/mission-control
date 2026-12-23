"""The way out of the stand to ONE model, when a real one is wanted (`STAND_MODEL_URL`).

The agent's box has no way out of its own: it reaches this program, and this
program reaches the address it was started with. It passes on two requests, the
list of the models and a completion of the named model, and nothing else: a model
server can have more addresses, and a real model in the box may try them. One
request at a time, because somebody else can be working with the same model.
"""
import http.client
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

TO = urlsplit(os.environ["STAND_MODEL_URL"].rstrip("/"))
NAME = os.environ["STAND_MODEL_NAME"]
KEY = os.environ.get("STAND_MODEL_KEY", "")
PORT, MAX_BODY, SILENCE_S = 8000, 64 * 1024 * 1024, 1800
ONE = threading.Lock()


class Relay(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/v1/models":
            return self.refuse(403, "only the list of the models and a completion are passed on")
        self.pass_on("GET", "/models", None)

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.refuse(403, "only the list of the models and a completion are passed on")
        size = int(self.headers.get("content-length") or 0)
        if not 0 < size <= MAX_BODY:
            return self.refuse(413, "no body, or too large a one")
        body = self.rfile.read(size)
        try:
            asked = json.loads(body).get("model")
        except (ValueError, AttributeError):
            return self.refuse(400, "no JSON object")
        if asked != NAME:
            return self.refuse(403, "another model than the stand was started with")
        with ONE:
            self.pass_on("POST", "/chat/completions", body)

    def pass_on(self, method, path, body):
        kind = http.client.HTTPSConnection if TO.scheme == "https" else http.client.HTTPConnection
        there = kind(TO.hostname, TO.port, timeout=SILENCE_S)
        begun = False
        try:
            headers = {"content-type": "application/json", "accept": self.headers.get("accept", "*/*")}
            if KEY:
                headers["authorization"] = f"Bearer {KEY}"
            # A redirect is not followed: it would lead somewhere else.
            there.request(method, TO.path + path, body, headers)
            said = there.getresponse()
            self.send_response(said.status)
            self.send_header("content-type", said.headers.get("content-type", "application/json"))
            self.end_headers()
            begun = True
            # As it comes: a word at a time. When the box hangs up (a stop), writing
            # fails, and the connection to the model ends with it.
            while piece := said.read1(65536):
                self.wfile.write(piece)
                self.wfile.flush()
        except OSError as e:
            if not begun:
                self.refuse(502, f"the model does not answer: {type(e).__name__}")
        finally:
            there.close()

    def refuse(self, status, why):
        said = json.dumps({"error": {"message": f"stand: {why}"}}).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(said)

    def log_message(self, form, *args):
        print(form % args, file=sys.stderr)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Relay).serve_forever()
