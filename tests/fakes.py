"""An in-process fake OpenAI-compatible server, plus scripted replies for the sample documents."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

Responder = Callable[[dict], "tuple[int, str]"]


def completion(content: str) -> tuple[int, str]:
    return 200, json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": content}}]})


class FakeLLM:
    """Serves POST /v1/chat/completions; records every request (body and headers)."""

    def __init__(self, responder: Responder):
        self.responder = responder
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                fake.requests.append(body)
                fake.headers.append(dict(self.headers))
                if self.path != "/v1/chat/completions":
                    status, text = 404, "not found"
                else:
                    status, text = fake.responder(body)
                data = text.encode()
                self.send_response(status)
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


def sequence(*replies: tuple[int, str]) -> Responder:
    """Return the given replies in order, repeating the last one."""
    state = {"i": 0}

    def responder(_body: dict) -> tuple[int, str]:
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
