"""A model that says the same thing every time (OpenAI-compatible, no
network): a phrase in the newest user message picks the answer."""
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

#: phrase -> (words, seconds per word)
ANSWERS = {
    "first message": ("First answer, written slowly on purpose.", 0.4),
    "second message": ("Second answer.", 0.01),
    "about errors": ("429 Too many requests means: wait. 401 Unauthorized means: look at the key.", 0.01),
    "long text": (" ".join(f"word{i}" for i in range(1200)), 0.004),
}


QUESTIONS = {"i": "Asking", "questions": [
    {"id": "colour", "question": "Which colour?", "options": [{"label": "Red"}, {"label": "Blue"}]},
    {"id": "name", "header": "Name", "question": "What is it called?", "options": []}]}


def _call_id():
    """As a real model gives them: never the same twice. Today's record knows a step by it."""
    return f"call_{time.time_ns():x}"


def text_of(message):
    content = message.get("content")
    return content if isinstance(content, str) else "\n".join(p.get("text", "") for p in content or [])


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _head(self, kind):
        self.send_response(200)
        self.send_header("content-type", kind)
        self.send_header("connection", "close")
        self.end_headers()

    def _refuse(self, status):
        body = json.dumps({"error": {"message": "The stand says no.", "type": "invalid_request_error"}}).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _writes_slowly(self, name, given):
        """The input in pieces, three and a half seconds in all."""
        self._head("text/event-stream")
        text = json.dumps(given)
        size = max(1, len(text) // 70)
        pieces = [{"index": 0, "id": _call_id(), "type": "function", "function": {"name": name, "arguments": ""}}]
        pieces += [{"index": 0, "function": {"arguments": text[i:i + size]}} for i in range(0, len(text), size)]
        for delta, finish in [({"tool_calls": [p]}, None) for p in pieces] + [({}, "tool_calls")]:
            self.wfile.write(("data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "model": "fake", "choices": [
                {"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n").encode())
            self.wfile.flush()
            time.sleep(0.05)
        self.wfile.write(b"data: [DONE]\n\n")

    def do_GET(self):
        self._head("application/json")
        self.wfile.write(json.dumps({"object": "list", "data": [{"id": "fake", "object": "model"}]}).encode())

    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers["content-length"])))
        newest = next((text_of(m) for m in reversed(asked["messages"]) if m["role"] == "user"), "")
        for status in (400, 401, 429):
            if f"refuse with {status}" in newest:
                return self._refuse(status)
        done = asked["messages"][-1]["role"] == "tool"
        if "a tool, then refuse" in newest and done:
            return self._refuse(400)
        call = ("bash", {"command": "echo ran", "i": "x"}) if "a tool, then refuse" in newest else \
            ("ask", QUESTIONS) if "ask me two" in newest and not done else None
        if said := re.search(r"call (\w+) with (\{.*\})", newest, re.S):
            call = None if done else (said[1], json.loads(said[2]))
        if "say nothing" in newest or os.path.exists("/tmp/silent"):
            self._head("text/event-stream")
            return time.sleep(600)
        if call and "slowly" in newest:
            return self._writes_slowly(*call)
        if call:
            self._head("text/event-stream")
            step = {"index": 0, "id": _call_id(), "type": "function", "function": {"name": call[0], "arguments": json.dumps(call[1])}}
            for delta, finish in (({"role": "assistant", "tool_calls": [step]}, None), ({}, "tool_calls")):
                self.wfile.write(("data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "model": "fake", "choices": [
                    {"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        words, pace = next((a for phrase, a in ANSWERS.items() if phrase in newest), ("ok", 0.01))
        self._head("text/event-stream")

        def say(delta, finish=None, usage=None):
            chunk = {"id": "c", "object": "chat.completion.chunk", "model": "fake",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **({"usage": usage} if usage else {})}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()

        try:
            say({"role": "assistant"})
            for word in words.split(" "):
                say({"content": word + " "})
                time.sleep(pace)
            say({}, "stop", {"prompt_tokens": 1200, "completion_tokens": 40, "total_tokens": 1240})
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass  # the turn was stopped


ThreadingHTTPServer(("127.0.0.1", 8901), Model).serve_forever()
