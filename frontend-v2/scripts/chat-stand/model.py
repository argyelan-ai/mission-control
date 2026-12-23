"""The model of the stand: OpenAI-compatible, no network, and always the same.
A word in the operator's newest message picks a scene; the scenes have the
names of the development server's playground (`scripts/chat-dev/server.mjs`,
PLAY), so a click path can run against both.

A scene is a list of steps. Each request gets the next one: how many answers of
the model stand behind the operator's newest message says which. The tools and
their arguments are omp's, as in the recordings of the replay bench
(docker/omp-bridge/rpc)."""
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def think(text):
    return {"think": text}


def say(text, pace=0.02):
    return {"say": text, "pace": pace}


def call(name, **arguments):
    return {"calls": [(name, arguments)]}


def ask(*questions):
    return call("ask", questions=list(questions))


def option(label, description=""):
    return {"label": label, "description": description}


def todo(done):
    items = ["Read the code", "Change it", "Run the tests"]
    return call("todo", op="init", items=items) if done == 0 else call("todo", op="done", task=items[done - 1])


def helper(name, task):
    return call("task", context="The stand.", tasks=[{"name": name, "agent": "task", "task": task, "solutionSpace": "One fixed step."}])


MARKDOWN = "# Done\n\nAll **parts** are there:\n\n- one\n- two with `code`\n\n| File | Lines |\n|---|---|\n| `a.ts` | 3 |\n\n```ts\nconst x = 1;\n```\n"

SCENES = {
    # The helper's own task comes first: its text must not start a scene of the operator's.
    "count slowly": [call("bash", command="sleep 6; echo counted"), say("I counted. Nothing is wrong.")],
    "look at the styles": [call("bash", command="sleep 2; echo styles"), say("The styles are fine.")],
    "sleep": [{"think": "This takes a while.", "calls": [("bash", {"command": "sleep 300", "timeout": 400})]}, say("Woke up.")],
    "ask": [ask({"id": "colour", "header": "Colour", "question": "Which colour do you prefer?", "options": [option("Red", "Warm"), option("Blue")]}),
            {"after": lambda heard: say(f"You chose **{'Red' if 'Red' in heard else 'Blue' if 'Blue' in heard else 'nothing'}**.")}],
    "form": [ask({"id": "where", "header": "Where", "question": "Where should it run?", "options": [option("On this machine"), option("On the box")]},
                 {"id": "when", "header": "When", "question": "When?", "multiSelect": True, "options": [option("Now"), option("At night")]}),
             say("Thanks, I have what I need.")],
    "one word": [ask({"id": "name", "header": "Name", "question": "What shall the file be called?", "options": []}),
                 {"after": lambda heard: say(f"The answer was: {heard[:80]}")}],
    "todo": [todo(0), call("bash", command="sleep 1.5"), todo(1), call("bash", command="sleep 1.5"), todo(2), call("bash", command="sleep 1.5"),
             todo(3), say("All three are done.")],
    "helpers": [helper("StyleReader", "Look at the styles"), say("The helper found it.")],
    "leaves": [helper("SlowHelper", "Count slowly"), say("I have started a helper and will tell you when it is done."),
               say("The helper is done. It found nothing wrong.")],
    "nothing": [{}],
    "fail": [{"think": "I start with the file.", "calls": [("read", {"path": "src/app.ts"})]}, {"status": 400}],
    "many": [*[call("bash", command=f"echo step {n}") for n in range(1, 61)], say("60 steps.")],
    "long answer": [say(" ".join(f"word{i}" for i in range(1500)), 0.004)],
    "change a file": [call("write", path="greeting.ts", content="export const hello = 1;\nexport const bye = 2;\n"),
                      call("edit", path="greeting.ts", old_string="hello = 1", new_string="hello = 11"), say("The file is changed.")],
    "kinds": [think("Every kind of step once."), call("read", path="missing.ts"), call("write", path="sub/a.txt", content="needle\nhay\n"),
              call("grep", pattern="needle", path="sub"), call("grep", pattern="nowhere", path="sub"), call("glob", pattern="sub/*.txt"),
              call("bash", command="echo it went wrong; exit 3"), call("bash", command="seq 10000 && " + "echo a-very-long-command " * 9),
              call("bash", command="echo 'Authorization: Bearer abcdef0123456789'"), call("frobnicate", thing="x"), say(MARKDOWN)],
}
#: Everything else: a thought, a command, an answer.
SHORT = [{"think": "A short look first.", "calls": [("bash", {"command": "echo looked"})]},
         say("Here is the answer, written while you watch. It ends exactly where it stopped growing.", 0.08)]


def text_of(message):
    content = message.get("content")
    return content if isinstance(content, str) else "\n".join(p.get("text", "") for p in content or [] if isinstance(p, dict))


def step_of(messages):
    asked = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
    behind = messages[asked + 1:]
    words = text_of(messages[asked]).lower() if asked >= 0 else ""
    scene = next((s for word, s in SCENES.items() if word in words), SHORT)
    at = sum(m["role"] == "assistant" for m in behind)
    step = scene[min(at, len(scene) - 1)]
    if "after" in step:
        step = step["after"](next((text_of(m) for m in reversed(behind) if m["role"] == "tool"), ""))
    return step


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _head(self, status, kind):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("connection", "close")
        self.end_headers()

    def do_GET(self):
        self._head(200, "application/json")
        self.wfile.write(json.dumps({"object": "list", "data": [{"id": "fake", "object": "model"}]}).encode())

    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers["content-length"])))
        step = step_of(asked["messages"])
        with open("/tmp/asked.jsonl", "a") as log:  # which tools omp really offers, and what it was told
            log.write(json.dumps({"tools": [t["function"]["name"] for t in asked.get("tools", [])], "last": asked["messages"][-1]["role"], "step": str(step)[:200]}) + "\n")
        if "status" in step:
            self._head(step["status"], "application/json")
            self.wfile.write(json.dumps({"error": {"message": "The stand says no.", "type": "invalid_request_error"}}).encode())
            return
        self._head(200, "text/event-stream")

        def chunk(delta, finish=None, usage=None):
            data = {"id": "c", "object": "chat.completion.chunk", "model": "fake",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **({"usage": usage} if usage else {})}
            self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        try:
            chunk({"role": "assistant"})
            for word in step.get("think", "").split(" "):
                if word:
                    chunk({"reasoning_content": word + " "})
                    time.sleep(0.05)
            for part in step.get("say", "").split(" "):
                if part:
                    chunk({"content": part + " "})
                    time.sleep(step.get("pace", 0.02))
            for n, (name, arguments) in enumerate(step.get("calls", [])):
                chunk({"tool_calls": [{"index": n, "id": f"call_{time.time_ns()}_{n}", "type": "function",
                                       "function": {"name": name, "arguments": json.dumps(arguments)}}]})
            chunk({}, "tool_calls" if step.get("calls") else "stop", {"prompt_tokens": 1200, "completion_tokens": 40, "total_tokens": 1240})
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass  # the turn was stopped


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8901), Model).serve_forever()
