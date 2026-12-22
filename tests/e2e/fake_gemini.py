"""Fake Gemini API for the end-to-end run.

POST /v1beta/models/<model>:generateContent answers audio requests with a transcript and
other requests with analysis JSON. POST /admin/mode switches failures on, for example
{"mode": "429", "target": "audio", "count": 1}. GET /admin/stats counts the requests.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TRANSCRIPT = """\
[00:00] [Agent]: আসসালামু আলাইকুম, আমি কীভাবে সাহায্য করতে পারি?
[00:04] [Customer]: আমার বিল নিয়ে একটা সমস্যা, E2E-TRANSCRIPT-MARKER।
[00:09] [Agent]: ঠিক আছে, আমি দেখছি।
[00:14] [Customer]: আগেও জানিয়েছি, কিন্তু সমাধান হয়নি।
"""

ANALYSIS = {
    "is_conversation": True,
    "call_summary": "গ্রাহক বিল নিয়ে অভিযোগ করেন। সমস্যার সমাধান হয়নি।",
    "brand": None,
    "issue_category": "billing",
    "issue_summary": "বিল সংক্রান্ত সমস্যা।",
    "resolution": "unresolved",
    "resolution_note": "সমাধান দেওয়া হয়নি।",
    "customer_sentiment": "frustrated",
    "sentiment_score": 2,
    "customer_satisfaction": "dissatisfied",
    "satisfaction_reason": "গ্রাহক বলেন আগেও জানিয়েছেন।",
    "criteria": {"greeting": 15, "listening": 10, "knowledge": 8, "politeness": 14,
                 "resolution": 5},
    "agent_flags": ["no resolution offered"],
    "strengths": ["polite greeting"],
    "coaching_tip": "সমাধানের সময়সীমা জানান।",
    "needs_attention": True,
    "attention_reason": "Unresolved billing complaint.",
}

lock = threading.Lock()
failure = {"mode": "ok", "target": "all", "count": 0, "delay": 0}
stats = {"audio": 0, "analysis": 0, "other": 0, "failed": 0}


def kind_of(body):
    parts = [p for c in body.get("contents", []) for p in c.get("parts", [])]
    if any(k in p for p in parts for k in ("inlineData", "inline_data", "fileData", "file_data")):
        return "audio"
    config = body.get("generationConfig") or {}
    return "analysis" if config.get("responseMimeType") == "application/json" else "other"


def next_failure(kind):
    with lock:
        if failure["count"] > 0 and failure["target"] in (kind, "all"):
            failure["count"] -= 1
            stats["failed"] += 1
            return failure["mode"], failure["delay"]
        stats[kind] += 1
        return "ok", 0


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/admin/stats":
            with lock:
                self.reply(200, stats)
        elif self.path.startswith("/v1beta/models/"):
            name = self.path.split("?")[0].removeprefix("/v1beta/")
            self.reply(200, {"name": name, "supportedGenerationMethods": ["generateContent"]})
        else:
            self.reply(404, {"error": {"code": 404, "message": "not found"}})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw or b"{}")
        if self.path == "/admin/mode":
            with lock:
                failure.update({"mode": "ok", "target": "all", "count": 1, "delay": 0}, **body)
            return self.reply(200, failure)
        if ":generateContent" not in self.path:
            return self.reply(404, {"error": {"code": 404, "message": "not found"}})

        kind = kind_of(body)
        mode, delay = next_failure(kind)
        if mode == "429":
            return self.reply(429, {"error": {"code": 429, "message": "Quota exceeded",
                                              "status": "RESOURCE_EXHAUSTED"}})
        if mode == "500":
            return self.reply(500, {"error": {"code": 500, "message": "Internal error",
                                              "status": "INTERNAL"}})
        if mode == "delay":
            time.sleep(delay)
        if mode == "invalid_json":
            text = "this is not JSON"
        elif kind == "audio":
            text = TRANSCRIPT
        elif kind == "analysis":
            text = json.dumps(ANALYSIS, ensure_ascii=False)
        else:
            text = "ok"
        self.reply(200, {
            "candidates": [{"content": {"parts": [{"text": text}], "role": "model"},
                            "finishReason": "STOP", "index": 0}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1,
                              "totalTokenCount": 2},
        })


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
