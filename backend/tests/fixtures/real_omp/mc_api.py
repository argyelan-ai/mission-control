"""MC's two agent routes for further chats, for a box without a network: how
a chat's session is opened, and which session it got (``/tmp/pins``)."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PINS = "/tmp/pins"


class Mc(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _say(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _path(self):
        chat = self.path.split("/chats/")[1].split("/")[0]
        return os.path.join(PINS, chat)

    def do_GET(self):
        native = open(self._path()).read() if os.path.exists(self._path()) else None
        self._say({"chatId": os.path.basename(self._path()), "harness": "omp", "style": "acp", "nativeSessionId": native, "agentDefault": False,
                   "action": "resume" if native else "start",
                   "acp": {"method": "session/load", "sessionId": native} if native else {"method": "session/new"}})

    def do_PUT(self):
        said = json.loads(self.rfile.read(int(self.headers["content-length"])))
        os.makedirs(PINS, exist_ok=True)
        with open(self._path(), "w") as fh:
            fh.write(said["nativeSessionId"])
        self._say({})


ThreadingHTTPServer(("127.0.0.1", 8902), Mc).serve_forever()
