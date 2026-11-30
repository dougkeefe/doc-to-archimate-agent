"""An in-process fake LLM server (OpenAI chat and Anthropic Messages), plus scripted sample replies."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

# A responder gets the request body and returns (status, text) or (status, text, headers).
Responder = Callable[[dict], tuple]

PATHS = ("/v1/chat/completions", "/v1/messages")


def completion(content: str) -> tuple[int, str]:
    """An OpenAI chat reply. Served on /v1/messages it is translated into an Anthropic reply."""
    return 200, json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": content}}]})


def message(text: str, stop_reason: str = "end_turn", *, thinking: bool = False, **extra) -> tuple[int, str]:
    """An Anthropic Messages reply."""
    content = [{"type": "thinking", "thinking": "", "signature": "sig"}] if thinking else []
    if text:
        content.append({"type": "text", "text": text})
    body = {"id": "msg_1", "type": "message", "role": "assistant", "model": "fake-model",
            "content": content, "stop_reason": stop_reason, "usage": {"input_tokens": 1, "output_tokens": 1}}
    return 200, json.dumps({**body, **extra})


def _sse(events: list) -> str:
    return "".join(f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events)


def stream_openai(text: str) -> str:
    """A streamed chat completion carrying the same content as the given (non-streamed) body."""
    data = json.loads(text)
    choice = data["choices"][0]
    content = choice["message"]["content"] or ""
    half = len(content) // 2
    events = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": content[:half]}}]},
              {"choices": [{"index": 0, "delta": {"content": content[half:]}}]},
              {"choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason", "stop")}]},
              "[DONE]"]
    return _sse(events)


def stream_anthropic(text: str) -> str:
    """Messages API stream events for the given (non-streamed) message body."""
    msg = json.loads(text)
    events: list = [{"type": "message_start", "message": {"id": msg.get("id"), "model": msg.get("model"),
                                                         "usage": {"input_tokens": 1}}}]
    for i, block in enumerate(msg["content"]):
        events.append({"type": "content_block_start", "index": i, "content_block": {"type": block["type"]}})
        if block["type"] == "text":
            half = len(block["text"]) // 2
            for piece in (block["text"][:half], block["text"][half:]):
                events.append({"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": piece}})
        else:
            events.append({"type": "content_block_delta", "index": i, "delta": {"type": "thinking_delta", "thinking": ""}})
        events.append({"type": "content_block_stop", "index": i})
    delta: dict = {"stop_reason": msg.get("stop_reason")}
    if msg.get("stop_details"):
        delta["stop_details"] = msg["stop_details"]
    events.append({"type": "message_delta", "delta": delta, "usage": msg.get("usage", {})})
    events.append({"type": "message_stop"})
    return "".join(f"event: {e['type']}\n" + _sse([e]) for e in events)


def _as_anthropic(text: str) -> str:
    """Translate an OpenAI completion body into an Anthropic message; leave anything else alone."""
    try:
        data = json.loads(text)
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return text
    return message(content)[1]


class FakeLLM:
    """Serves POST /v1/chat/completions and /v1/messages; records every request (body, headers, path)."""

    def __init__(self, responder: Responder):
        self.responder = responder
        self.lock = threading.Lock()
        self.models: list[str] = ["fake-model"]  # served on GET /v1/models
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.paths: list[str] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                with fake.lock:
                    fake.requests.append(body)
                    fake.headers.append(dict(self.headers))
                    fake.paths.append(self.path)
                extra_headers: dict = {}
                if self.path not in PATHS:
                    status, text = 404, "not found"
                else:
                    reply = fake.responder(body)
                    status, text = reply[0], reply[1]
                    extra_headers = reply[2] if len(reply) > 2 else {}
                    if self.path == "/v1/messages" and status == 200:
                        text = _as_anthropic(text)
                    if status == 200 and body.get("stream") and text.lstrip().startswith("{"):
                        try:
                            text = stream_anthropic(text) if self.path == "/v1/messages" else stream_openai(text)
                        except (ValueError, KeyError, IndexError, TypeError):
                            pass  # not a well-formed reply: send it as is (malformed-response tests)
                data = text.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream" if text.startswith(("data:", "event:"))
                                 else "application/json")
                for k, v in extra_headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                with fake.lock:
                    fake.paths.append(self.path)
                data = json.dumps({"object": "list", "data": [{"id": m} for m in fake.models]}).encode()
                self.send_response(200 if self.path == "/v1/models" else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    @property
    def calls(self) -> int:
        return len(self.requests)

    def __enter__(self) -> "FakeLLM":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def sequence(*replies: tuple) -> Responder:
    """Return the given replies in order, repeating the last one."""
    state = {"i": 0}
    lock = threading.Lock()

    def responder(_body: dict) -> tuple:
        with lock:
            reply = replies[min(state["i"], len(replies) - 1)]
            state["i"] += 1
        return reply

    return responder


def _prov(location: str, excerpt: str, basis: str = "extracted", rationale=None) -> dict:
    return {"location": location, "excerpt": excerpt, "basis": basis, "rationale": rationale}


EVENTS = "3 Application Architecture > 3.2 Events"
PUBLISH = "The Order Service publishes OrderPlaced events to the Billing Service over Kafka."

DOCX_REPLY = {
    "elements": [
        {"ref": "e1", "type": "ApplicationComponent", "name": "Order Service",
         "documentation": "Publishes order events.", "properties": {"owner": "Order Platform Team"},
         "provenance": _prov(EVENTS, PUBLISH), "confidence": 0.92},
        {"ref": "e2", "type": "ApplicationComponent", "name": "Billing Service", "documentation": "",
         "properties": {"owner": "Finance IT"}, "provenance": _prov(EVENTS, PUBLISH), "confidence": 0.9},
        # type not allowed -> removed
        {"ref": "e3", "type": "Microservice", "name": "Kafka", "properties": {},
         "provenance": _prov(EVENTS, PUBLISH), "confidence": 0.7},
        # wrong location -> corrected; curly quotes in source, straight quotes in excerpt -> still found
        {"ref": "e4", "type": "BusinessActor", "name": "Order Platform Team", "properties": {},
         "provenance": _prov("3.2 Events", 'The Order Service is owned by the "Order Platform Team".'),
         "confidence": 0.85},
        # excerpt not in the text -> downgraded to inferred, confidence capped at 0.5
        {"ref": "e5", "type": "DataObject", "name": "OrderPlaced event", "properties": {},
         "provenance": _prov(EVENTS, "OrderPlaced events are retained for seven days."), "confidence": 0.8},
    ],
    "relationships": [
        {"type": "Flow", "source": "e1", "target": "e2", "name": "OrderPlaced events",
         "properties": {"protocol": "Kafka"}, "provenance": _prov(EVENTS, PUBLISH), "confidence": 0.88},
        {"type": "Access", "source": "e1", "target": "e5", "name": "", "properties": {},
         "provenance": _prov(EVENTS, PUBLISH), "confidence": 0.6},
        # target doesn't exist -> dangling
        {"type": "Serving", "source": "e1", "target": "e9", "name": "", "properties": {},
         "provenance": _prov(EVENTS, PUBLISH), "confidence": 0.6},
        # endpoint was removed (type_not_allowed) -> dangling
        {"type": "Flow", "source": "e1", "target": "e3", "name": "", "properties": {},
         "provenance": _prov(EVENTS, PUBLISH), "confidence": 0.6},
    ],
}

SERVES = "Billing Service serves the Invoice Customer business process."
RUNS = "Billing Service runs on the Billing Cluster node."

PDF_REPLY = {
    "elements": [
        # merges with the Billing Service from the .docx
        {"ref": "e1", "type": "ApplicationComponent", "name": "billing-service",
         "properties": {"owner": "Billing Team"}, "provenance": _prov("page 1", SERVES), "confidence": 0.95},
        {"ref": "e2", "type": "BusinessProcess", "name": "Invoice Customer", "properties": {},
         "provenance": _prov("page 1", SERVES), "confidence": 0.9},
        {"ref": "e3", "type": "Node", "name": "Billing Cluster", "properties": {},
         "provenance": _prov("page 1", RUNS), "confidence": 0.9},
        # inferred without rationale -> removed
        {"ref": "e4", "type": "Goal", "name": "Faster invoicing", "properties": {},
         "provenance": _prov("page 1", "Invoices are produced nightly.", basis="inferred"), "confidence": 0.4},
        # alias: "Order Svc" = "Order Service" (applied only when --aliases is given)
        {"ref": "e5", "type": "ApplicationComponent", "name": "Order Svc", "properties": {},
         "provenance": _prov("page 2, table 1", "Order Service | Order Cluster"), "confidence": 0.8},
    ],
    "relationships": [
        {"type": "Serving", "source": "e1", "target": "e2", "name": "", "properties": {},
         "provenance": _prov("page 1", SERVES), "confidence": 0.9},
        {"type": "Realization", "source": "e3", "target": "e1", "name": "", "properties": {},
         "provenance": _prov("page 1", RUNS, basis="inferred", rationale="Running on a node is modelled as realization."),
         "confidence": 0.7},
        # Node -Composition-> BusinessProcess is not permitted by ArchiMate 3.2 -> removed
        {"type": "Composition", "source": "e3", "target": "e2", "name": "", "properties": {},
         "provenance": _prov("page 1", RUNS), "confidence": 0.5},
    ],
}


def sample_responder(body: dict) -> tuple[int, str]:
    """Reply for the two sample documents based on the chunk text."""
    text = body["messages"][-1]["content"]
    if "OrderPlaced" in text:
        return completion(json.dumps(DOCX_REPLY))
    if "Invoice Customer" in text:
        return completion("```json\n" + json.dumps(PDF_REPLY) + "\n```")
    return completion('{"elements": [], "relationships": []}')
