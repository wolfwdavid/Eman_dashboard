"""Offline tests for the abuse controls on POST /chat and for the token check.

A real ThreadingHTTPServer is started on 127.0.0.1:0 with a fake agent, so no LLM,
Whisper, Telegram or Notion call is ever made.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from did_agent import chat_api


class GatedAgent:
    """Echoes the message; with a gate set, holds every reply until it is released."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.gate: threading.Event | None = None

    def respond(self, message, history):
        self.calls.append(message)
        if self.gate is not None:
            self.gate.wait(timeout=10)
        return f"echo: {message}"


class Server:
    def __init__(self, token: str = "", limit: int = 10, global_limit: int = 60, slots: int = 4) -> None:
        self.agent = GatedAgent()
        settings = SimpleNamespace(
            chat_api_token=token,
            chat_trust_cf_connecting_ip=False,
            chat_api_host="127.0.0.1",
            chat_api_port=0,
            whisper_model="base",
            whisper_base_url="",
            whisper_api_key="",
        )
        handler = chat_api._make_handler(
            agent=self.agent,
            settings=settings,
            chat_limiter=chat_api._RateLimiter(limit=limit, window=60.0),
            chat_global_limiter=chat_api._RateLimiter(limit=global_limit, window=60.0),
            chat_slots=threading.BoundedSemaphore(slots),
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def request(self, method: str, path: str, body: bytes | None = None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=body, headers=dict(headers or {}))
            r = c.getresponse()
            return r.status, dict(r.getheaders()), json.loads(r.read() or b"{}")
        finally:
            c.close()

    def chat(self, payload=None, raw: bytes | None = None, headers=None):
        body = raw if raw is not None else json.dumps(payload if payload is not None else {"message": "hi"}).encode()
        return self.request("POST", "/chat", body, {"Content-Type": "application/json", **(headers or {})})

    def wait_done(self, job_id: str, headers=None) -> dict:
        deadline = time.monotonic() + 5
        job: dict = {}
        while time.monotonic() < deadline:
            job = self.request("GET", f"/chat/{job_id}", headers=headers)[2]
            if job.get("status") != "pending":
                break
            time.sleep(0.02)
        return job

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(autouse=True)
def fresh_stores(monkeypatch):
    monkeypatch.setattr(chat_api, "_SESSIONS", chat_api.SessionStore())
    monkeypatch.setattr(chat_api, "_JOBS", {})


@pytest.fixture
def server():
    s = Server()
    yield s
    s.close()


@pytest.fixture
def locked():
    s = Server(token="secret")
    yield s
    s.close()


AUTH = {"Authorization": "Bearer secret"}
TUNNEL = {"Host": "anything.trycloudflare.com"}


# --- token ------------------------------------------------------------------


def test_tunnel_host_header_does_not_waive_the_token(locked):
    assert locked.chat(headers=TUNNEL)[0] == 401
    status, _, _ = locked.request("POST", "/chat/transcribe", b"abc", {"Content-Type": "audio/webm", **TUNNEL})
    assert status == 401
    assert locked.agent.calls == []


def test_token_is_needed_to_submit_and_to_poll(locked):
    assert locked.chat()[0] == 401
    assert locked.chat(headers={"Authorization": "Bearer wrong"})[0] == 401
    status, _, data = locked.chat(headers=AUTH)
    assert status == 202
    job_id = data["job_id"]
    assert locked.request("GET", f"/chat/{job_id}")[0] == 401
    assert locked.request("GET", f"/chat/{job_id}", headers=TUNNEL)[0] == 401
    assert locked.wait_done(job_id, AUTH) == {"status": "done", "reply": "echo: hi"}


def test_blank_token_leaves_the_chat_public(server):
    status, _, data = server.chat()
    assert status == 202
    assert server.wait_done(data["job_id"]) == {"status": "done", "reply": "echo: hi"}


# --- body size and shape ------------------------------------------------------


def test_oversize_body_is_413_without_reading_it(server):
    declared = str(chat_api.MAX_CHAT_BYTES + 1)
    status, headers, data = server.chat(raw=b"{}", headers={"Content-Length": declared})
    assert status == 413
    assert "error" in data
    assert headers.get("Access-Control-Allow-Origin") == "*"
    assert server.agent.calls == []


def test_body_at_the_cap_is_accepted(server):
    filler = "x" * (chat_api.MAX_CHAT_BYTES - len(json.dumps({"message": ""})))
    raw = json.dumps({"message": filler}).encode()
    assert len(raw) == chat_api.MAX_CHAT_BYTES
    assert server.chat(raw=raw)[0] == 202


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"\xff\xfe",
        b"[1, 2]",
        b'"just a string"',
        b"null",
        b"7",
        b'{"message": 5}',
        b'{"message": ["hi"]}',
        b'{"message": {"a": 1}}',
        b'{"message": "   "}',
        b"{}",
        b"",
        b"[" * 16000,
    ],
)
def test_malformed_body_is_400(server, raw):
    status, headers, data = server.chat(raw=raw)
    assert status == 400
    assert "error" in data
    assert headers.get("Access-Control-Allow-Origin") == "*"
    assert server.agent.calls == []
    assert chat_api._JOBS == {}


def test_non_string_session_id_is_ignored(server):
    status, _, data = server.chat({"message": "hi", "session_id": ["x"]})
    assert status == 202
    assert server.wait_done(data["job_id"])["status"] == "done"


# --- rate limits and concurrency ----------------------------------------------


def test_eleventh_submission_from_one_client_is_429(server):
    for _ in range(10):
        assert server.chat()[0] == 202
    status, headers, _ = server.chat()
    assert status == 429
    assert int(headers["Retry-After"]) >= 1
    # A different client behind our proxy still has its own budget.
    assert server.chat(headers={"X-Forwarded-For": "203.0.113.9"})[0] == 202


def test_refused_requests_count_toward_the_limit(server):
    for _ in range(10):
        assert server.chat(raw=b"not json")[0] == 400
    assert server.chat()[0] == 429
    assert server.agent.calls == []


def test_global_limit_holds_across_clients():
    s = Server(global_limit=3)
    try:
        for i in range(3):
            assert s.chat(headers={"X-Forwarded-For": f"203.0.113.{i + 1}"})[0] == 202
        status, headers, _ = s.chat(headers={"X-Forwarded-For": "203.0.113.50"})
        assert status == 429
        assert int(headers["Retry-After"]) >= 1
    finally:
        s.close()


def test_in_flight_jobs_are_capped_and_slots_come_back():
    s = Server(slots=2)
    s.agent.gate = threading.Event()
    try:
        first = [s.chat()[2]["job_id"] for _ in range(2)]
        status, _, data = s.chat()
        assert status == 503
        assert "error" in data
        assert len(chat_api._JOBS) == 2
        s.agent.gate.set()
        for job_id in first:
            assert s.wait_done(job_id)["status"] == "done"
        assert s.chat()[0] == 202
    finally:
        s.agent.gate.set()
        s.close()


def test_failed_reply_gives_its_slot_back():
    s = Server(slots=1)
    s.agent.respond = lambda message, history: 1 / 0
    try:
        for i in range(3):
            who = {"X-Forwarded-For": f"203.0.113.{i + 1}"}
            deadline = time.monotonic() + 5
            while True:
                status, _, data = s.chat(headers=who)
                # The previous job is answered just before its slot is released.
                if status != 503 or time.monotonic() > deadline:
                    break
                time.sleep(0.05)
            assert status == 202
            assert s.wait_done(data["job_id"])["status"] == "error"
    finally:
        s.close()


# --- job expiry ---------------------------------------------------------------


def test_unpolled_jobs_expire(server):
    ids = [server.chat()[2]["job_id"] for _ in range(3)]
    deadline = time.monotonic() + 5
    while len(server.agent.calls) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert set(chat_api._JOBS) == set(ids)
    chat_api._expire_jobs(now=time.monotonic() + chat_api.JOB_TTL_SECONDS - 5)
    assert set(chat_api._JOBS) == set(ids)
    chat_api._expire_jobs(now=time.monotonic() + chat_api.JOB_TTL_SECONDS + 1)
    assert chat_api._JOBS == {}
    assert server.request("GET", f"/chat/{ids[0]}")[0] == 404


def test_next_submission_sweeps_expired_jobs(server, monkeypatch):
    old = server.chat()[2]["job_id"]
    assert old in chat_api._JOBS
    monkeypatch.setattr(chat_api, "JOB_TTL_SECONDS", 0)
    time.sleep(0.05)
    assert server.chat()[0] == 202
    assert old not in chat_api._JOBS
    assert len(chat_api._JOBS) <= 1


def test_job_finishing_after_expiry_is_not_brought_back():
    s = Server()
    s.agent.gate = threading.Event()
    try:
        job_id = s.chat()[2]["job_id"]
        chat_api._expire_jobs(now=time.monotonic() + chat_api.JOB_TTL_SECONDS + 1)
        assert chat_api._JOBS == {}
        s.agent.gate.set()
        chat_api._finish_job(job_id, {"status": "done", "reply": "late"})
        assert chat_api._JOBS == {}
    finally:
        s.agent.gate.set()
        s.close()


# --- health -------------------------------------------------------------------


def test_health_is_cheap_and_needs_no_token(locked):
    status, _, data = locked.request("GET", "/health")
    assert (status, data) == (200, {"status": "ok"})
    assert locked.agent.calls == []
    assert chat_api._JOBS == {}
