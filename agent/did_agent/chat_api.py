"""Localhost HTTP API for the dashboard chatbot.

Exposes:
  POST /chat  — submit a message, get back a job_id immediately
  POST /chat/transcribe — upload a short audio clip, get back {"text": ...}
  GET  /chat/<job_id> — poll for the result (pending / done)
  GET  /health — liveness probe, touches nothing
  GET  /*     — serve dashboard static files

Async design: Cloudflare quick tunnels have a 100s timeout, but Ollama
inference takes 2-3 min. So POST /chat returns instantly with a job_id;
the client polls GET /chat/<id> every few seconds until the reply is ready.

Runs a stdlib ThreadingHTTPServer in a daemon thread — zero new dependencies.
Only binds to 127.0.0.1 (public access via Cloudflare tunnel).
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import mimetypes
import os
import re
import socket
import tempfile
import threading
import time
import uuid
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from did_agent import voice
from did_agent.config import Settings
from did_agent.llm.client import Agent

log = logging.getLogger("did_agent.chat_api")

_HISTORY_TURNS = 12
# Conversation memory is per browser tab: the widget sends a random session id and each id
# gets its own history. A request without a valid id gets no memory at all, so one
# visitor's questions can never become context for another visitor's answer.
_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
SESSION_IDLE_SECONDS = 30 * 60
MAX_SESSIONS = 500


def valid_session(value) -> str | None:
    """The session id if it is a well-formed client token, else None."""
    return value if isinstance(value, str) and _SESSION_RE.fullmatch(value) else None


class SessionStore:
    """Bounded, expiring per-session chat history (thread-safe)."""

    def __init__(self, max_sessions: int = MAX_SESSIONS, idle_seconds: float = SESSION_IDLE_SECONDS, clock=time.monotonic):
        self._max = max_sessions
        self._idle = idle_seconds
        self._clock = clock
        self._data: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()
        self._lock = threading.Lock()

    def _expire(self, now: float) -> None:
        # Oldest-used entries are first, so stop at the first one still fresh.
        while self._data:
            key, (used, _) = next(iter(self._data.items()))
            if now - used <= self._idle:
                break
            del self._data[key]

    def get(self, session: str | None) -> list[dict]:
        if session is None:
            return []
        with self._lock:
            now = self._clock()
            self._expire(now)
            entry = self._data.get(session)
            if entry is None:
                return []
            self._data[session] = (now, entry[1])
            self._data.move_to_end(session)
            return list(entry[1])

    def put(self, session: str | None, turns: list[dict]) -> None:
        if session is None:
            return
        with self._lock:
            now = self._clock()
            self._expire(now)
            self._data[session] = (now, turns[-_HISTORY_TURNS:])
            self._data.move_to_end(session)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


_SESSIONS = SessionStore()
_DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "dashboard"

# Job store: job_id -> (created, {"status": "pending"|"done"|"error", "reply": str}).
# Insertion order is creation order, so the oldest job is always first.
_JOBS: dict[str, tuple[float, dict]] = {}
_JOBS_LOCK = threading.Lock()
# A job nobody polls is dropped this long after it was submitted. The widget gives up
# polling after 6 minutes.
JOB_TTL_SECONDS = 15 * 60

# --- /chat limits -------------------------------------------------------------
MAX_CHAT_BYTES = 16_384
# Submissions per minute from all clients together, on top of the per-client limit.
_CHAT_GLOBAL_LIMIT = 60
# Replies being generated at once; each one is a thread and an LLM call.
_CHAT_SLOTS = 4


def _expire_jobs(now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    with _JOBS_LOCK:
        while _JOBS:
            job_id, (created, _) = next(iter(_JOBS.items()))
            if now - created <= JOB_TTL_SECONDS:
                break
            del _JOBS[job_id]


def _finish_job(job_id: str, result: dict) -> None:
    with _JOBS_LOCK:
        # A job that expired while it ran stays gone.
        if job_id in _JOBS:
            _JOBS[job_id] = (_JOBS[job_id][0], result)


# --- /chat/transcribe limits (D-15) -----------------------------------------
MAX_AUDIO_BYTES = 1_048_576
# Base MIME type (lowercase, parameters stripped) -> temp file suffix. The suffix is
# only ever taken from this map, never from the client (T-08-09). audio/aac is left
# out on purpose: hosted Whisper does not list it.
_AUDIO_EXT = {
    "audio/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mp4": ".mp4",
    "audio/x-m4a": ".m4a",
    "audio/m4a": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/flac": ".flac",
}
_RATE_LIMIT = 10
_RATE_WINDOW = 60.0
_MAX_TRACKED_IPS = 5000
_WHISPER_SLOTS = 2
# Wall-clock budget for receiving one whole upload body, counted across every read. The
# per-read socket timeout alone lets a client send a byte every few seconds forever.
_BODY_DEADLINE = 20.0
# Wall-clock budget for one transcription. Past it the request gets 504 and gives its
# Whisper slot back.
_TRANSCRIBE_DEADLINE = 60.0
# How much of an upload we will not read is discarded, and for how long, after the reply.
_LINGER_BYTES = 65536
_LINGER_SECONDS = 0.5
# A client already over its rate limit has at most this much of a body read before the
# 429; anything larger is refused unread. Ordinary voice clips fit, so they get a clean 429.
_OVER_LIMIT_DRAIN_BYTES = 262_144


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class _RateLimiter:
    """In-memory sliding-window limiter, safe to share between handler threads.

    At most `max_keys` keys are tracked. `_hits` is kept ordered by each key's latest
    counted request, oldest first, so expired keys sit at the front and both pruning
    and eviction are a pop from the front rather than a scan.
    """

    def __init__(
        self,
        limit: int = _RATE_LIMIT,
        window: float = _RATE_WINDOW,
        clock=time.monotonic,
        max_keys: int = _MAX_TRACKED_IPS,
    ):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._clock = clock
        self._hits: OrderedDict[str, deque] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self._clock()
        with self._lock:
            self._prune(now)
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= self.max_keys:
                    # Full and nothing has expired: the least recently counted key goes.
                    self._hits.popitem(last=False)
                hits = self._hits[key] = deque()
            else:
                while hits and now - hits[0] >= self.window:
                    hits.popleft()
                if len(hits) >= self.limit:
                    return False
            hits.append(now)
            self._hits.move_to_end(key)
            return True

    def retry_after(self, key: str) -> int:
        now = self._clock()
        with self._lock:
            hits = self._hits.get(key)
            if not hits:
                return 1
            return max(1, int(self.window - (now - hits[0]) + 0.999))

    def _prune(self, now: float) -> None:
        """Drop keys whose latest request has left the window. Costs one step per dropped key."""
        while self._hits:
            hits = next(iter(self._hits.values()))
            if hits and now - hits[-1] < self.window:
                break
            self._hits.popitem(last=False)


# Explicit proxy-side ranges. ip.is_private is too broad: it also covers documentation
# and other reserved blocks that a public client can legitimately connect from.
_TRUSTED_PEERS = tuple(
    ipaddress.ip_network(n)
    for n in ("127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


_V6_HOST_BITS = (1 << 64) - 1


def _parse_ip(value: str):
    """Parse an address; an IPv4-mapped IPv6 address (::ffff:a.b.c.d) comes back as IPv4."""
    try:
        ip = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _limit_key(ip) -> str:
    """IPv4 clients are keyed by address, IPv6 clients by /64.

    One IPv6 subscriber normally holds a whole /64, so keying by full address would
    give a single client as many buckets as it cares to use.
    """
    if ip.version == 4:
        return str(ip)
    return str(ipaddress.IPv6Network((int(ip) & ~_V6_HOST_BITS, 64)))


def client_ip(peer: str, headers, trust_cf: bool = False) -> str:
    """Return the rate-limit key for a request.

    Trust rule (T-08-05): the forwarded headers are honoured only when the socket peer
    is loopback or private, i.e. our own reverse proxy. A public peer could forge them,
    so for those the socket address wins. From X-Forwarded-For we take the RIGHTMOST
    entry, the hop our own proxy appended, which the client cannot spoof.

    CF-Connecting-IP is read only when `trust_cf` is set (CHAT_TRUST_CF_CONNECTING_IP),
    for deployments that really sit behind Cloudflare. A plain reverse proxy such as
    Caddy passes a client-supplied CF-Connecting-IP through unchanged, so trusting it
    there would hand every request a rate-limit bucket of the client's choosing.

    IPv4-mapped IPv6 addresses count as their IPv4 address, both for the trust test (a
    dual-stack listener reports the local proxy as ::ffff:127.0.0.1) and for the key.
    IPv6 clients are keyed by /64 (see _limit_key).
    """
    peer_ip = _parse_ip(peer or "")
    if peer_ip is None:
        return peer
    if not any(peer_ip in net for net in _TRUSTED_PEERS if net.version == peer_ip.version):
        return _limit_key(peer_ip)
    cf = headers.get("CF-Connecting-IP") if trust_cf else None
    if cf:
        parsed = _parse_ip(cf)
        if parsed is not None:
            return _limit_key(parsed)
    xff = headers.get("X-Forwarded-For")
    if xff:
        parsed = _parse_ip(xff.split(",")[-1])
        if parsed is not None:
            return _limit_key(parsed)
    return _limit_key(peer_ip)


def _make_handler(
    agent: Agent,
    settings: Settings,
    limiter=None,
    whisper_slots=None,
    body_deadline: float = _BODY_DEADLINE,
    transcribe_deadline: float = _TRANSCRIBE_DEADLINE,
    chat_limiter=None,
    chat_global_limiter=None,
    chat_slots=None,
):
    """Create a request handler class closed over the agent and settings."""
    token = settings.chat_api_token
    trust_cf = settings.chat_trust_cf_connecting_ip
    limiter = limiter or _RateLimiter()
    whisper_slots = whisper_slots or threading.BoundedSemaphore(_WHISPER_SLOTS)
    chat_limiter = chat_limiter or _RateLimiter()
    chat_global_limiter = chat_global_limiter or _RateLimiter(limit=_CHAT_GLOBAL_LIMIT)
    chat_slots = chat_slots or threading.BoundedSemaphore(_CHAT_SLOTS)

    class Handler(BaseHTTPRequestHandler):
        # Per-read socket timeout (T-08-08). Upload bodies are additionally held to a
        # total deadline in _read_body.
        timeout = 30

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors_headers()
            self.end_headers()

        def do_GET(self):
            path = self.path.split("?")[0].lstrip("/")

            if path == "health":
                self._json_response(200, {"status": "ok"})
                return

            # Poll for job result: GET /chat/<job_id>
            if path.startswith("chat/"):
                if not self._token_ok():
                    self._json_response(401, {"error": "Unauthorized"})
                    return
                job_id = path[5:]
                _expire_jobs()
                entry = _JOBS.get(job_id)
                if not entry:
                    self._json_response(404, {"error": "Unknown job"})
                    return
                job = entry[1]
                self._json_response(200, job)
                # Clean up completed jobs after retrieval
                if job["status"] in ("done", "error"):
                    _JOBS.pop(job_id, None)
                return

            # Serve static files from the dashboard directory.
            if not path or path == "/":
                path = "grants-dashboard.html"
            # Containment by path components, not by string prefix: a sibling directory
            # such as "dashboard-old" starts with the same text but is not inside.
            root = _DASHBOARD_DIR.resolve()
            fp = (root / path).resolve()
            if not fp.is_relative_to(root) or not fp.is_file():
                self.send_error(404)
                return
            ctype = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
            data = fp.read_bytes()
            self.send_response(200)
            self._cors_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _token_ok(self) -> bool:
            # CHAT_API_TOKEN is the one switch: blank means the chat is public, set means
            # every request needs it. Nothing the client sends can waive it.
            if token:
                return hmac.compare_digest(
                    self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()
                )
            return True

        def _authorized(self) -> bool:
            if self._token_ok():
                return True
            # Drain the body first: closing on unread request data resets the connection.
            self._reject_upload(401, {"error": "Unauthorized"}, drain_limit=_OVER_LIMIT_DRAIN_BYTES)
            return False

        def _read_body(self, n: int, keep: bool = True) -> tuple[str, bytes]:
            """Read `n` body bytes under one wall-clock deadline for the whole body.

            Returns ("ok", data), ("timeout", b"") when the deadline passes first, or
            ("eof", b"") when the client stops or the socket fails. With keep=False the
            bytes are discarded as they arrive. Anything but "ok" leaves the stream in an
            unknown position, so the connection is marked for closing.
            """
            deadline_at = time.monotonic() + body_deadline
            buf = bytearray()
            got = 0
            status = "ok"
            try:
                while got < n:
                    left = deadline_at - time.monotonic()
                    if left <= 0:
                        status = "timeout"
                        break
                    self.connection.settimeout(left)
                    chunk = self.rfile.read1(min(65536, n - got))
                    if not chunk:
                        status = "eof"
                        break
                    got += len(chunk)
                    if keep:
                        buf += chunk
            except TimeoutError:
                status = "timeout"
            except OSError:
                status = "eof"
            finally:
                try:
                    self.connection.settimeout(self.timeout)
                except OSError:
                    pass
            if status != "ok":
                self.close_connection = True
                return status, b""
            return status, bytes(buf)

        def _reject_upload(
            self,
            code: int,
            data: dict,
            extra_headers: dict | None = None,
            drain_limit: int = MAX_AUDIO_BYTES,
        ) -> None:
            """Reply early to an upload, discarding a declared body of at most `drain_limit`.

            Closing a socket that still holds unread request data makes some stacks reset
            the connection, so the client sees a network error instead of the status code.
            The read is held to the same total deadline as a real upload. A larger body, or
            one still arriving at the deadline, is not read: the reply is sent and the
            connection dropped (see _linger).
            """
            try:
                declared = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                declared = -1
            drained = declared == 0
            if 0 < declared <= drain_limit:
                drained = self._read_body(declared, keep=False)[0] != "timeout"
            if drained:
                self._json_response(code, data, extra_headers)
                return
            self.close_connection = True
            try:
                self._json_response(code, data, {**(extra_headers or {}), "Connection": "close"})
            except OSError:
                return
            self._linger()

        def _linger(self) -> None:
            """After replying to an upload we will not read, give the client a moment to see it.

            Closing while request bytes are still arriving resets the connection on some
            stacks and the reply is lost with it. So finish our side, then discard a small,
            fixed amount of what is in flight (_LINGER_BYTES within _LINGER_SECONDS) and close.
            """
            self.close_connection = True
            deadline_at = time.monotonic() + _LINGER_SECONDS
            got = 0
            try:
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_WR)
                # Straight from the socket: rfile refuses to read again after a timeout.
                while got < _LINGER_BYTES:
                    left = deadline_at - time.monotonic()
                    if left <= 0:
                        break
                    self.connection.settimeout(left)
                    chunk = self.connection.recv(min(65536, _LINGER_BYTES - got))
                    if not chunk:
                        break
                    got += len(chunk)
            except OSError:
                pass

        def do_POST(self):
            route = self.path.split("?")[0]
            if route == "/chat/transcribe":
                self._handle_transcribe()
                return
            if route != "/chat":
                self._reject_upload(404, {"error": "Not found"}, drain_limit=_OVER_LIMIT_DRAIN_BYTES)
                return
            # Same order as /chat/transcribe: the limiter first, so refused requests count.
            key = client_ip(self.client_address[0], self.headers, trust_cf)
            for lim, lim_key in ((chat_limiter, key), (chat_global_limiter, "all")):
                if not lim.allow(lim_key):
                    self._reject_upload(
                        429,
                        {"error": "Too many requests"},
                        {"Retry-After": str(lim.retry_after(lim_key))},
                        drain_limit=MAX_CHAT_BYTES,
                    )
                    return
            if not self._authorized():
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._json_response(400, {"error": "Invalid Content-Length"})
                return
            if length > MAX_CHAT_BYTES:
                # Answered without reading the body, as for an oversize audio upload.
                self.close_connection = True
                self._json_response(413, {"error": "Message too large"}, {"Connection": "close"})
                self._linger()
                return
            status, raw = self._read_body(length) if length > 0 else ("ok", b"{}")
            if status != "ok":
                code, data = (
                    (408, {"error": "Upload too slow"}) if status == "timeout" else (400, {"error": "Incomplete body"})
                )
                try:
                    self._json_response(code, data, {"Connection": "close"})
                except OSError:
                    return  # the client has already gone
                if status == "timeout":
                    self._linger()
                return
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                self._json_response(400, {"error": "Invalid JSON"})
                return

            message = body.get("message") if isinstance(body, dict) else None
            message = message.strip() if isinstance(message, str) else ""
            if not message:
                self._json_response(400, {"error": "message is required"})
                return

            if not chat_slots.acquire(blocking=False):
                self._json_response(503, {"error": "Server busy, try again"})
                return
            session = valid_session(body.get("session_id"))
            job_id = uuid.uuid4().hex[:12]
            _expire_jobs()
            with _JOBS_LOCK:
                _JOBS[job_id] = (time.monotonic(), {"status": "pending"})

            # Run inference in a background thread so we respond within seconds.
            def _run():
                history = _SESSIONS.get(session)
                try:
                    reply = agent.respond(message, history)
                    _SESSIONS.put(
                        session,
                        history + [{"role": "user", "content": message}, {"role": "assistant", "content": reply}],
                    )
                    _finish_job(job_id, {"status": "done", "reply": reply or "(no reply)"})
                except Exception:
                    log.exception("agent.respond failed in chat API")
                    _finish_job(job_id, {"status": "error", "reply": "Agent error — try again."})
                finally:
                    chat_slots.release()

            threading.Thread(target=_run, daemon=True).start()
            self._json_response(202, {"job_id": job_id})

        def _handle_transcribe(self):
            # The limiter comes first so that every request counts, including the ones
            # refused below with 401 or 415. Otherwise those are a free path: each is
            # answered only after its body, up to MAX_AUDIO_BYTES, has been read.
            key = client_ip(self.client_address[0], self.headers, trust_cf)
            if not limiter.allow(key):
                self._reject_upload(
                    429,
                    {"error": "Too many requests"},
                    {"Retry-After": str(limiter.retry_after(key))},
                    drain_limit=_OVER_LIMIT_DRAIN_BYTES,
                )
                return
            if not self._token_ok():
                self._reject_upload(401, {"error": "Unauthorized"})
                return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            suffix = _AUDIO_EXT.get(ctype)
            if suffix is None:
                self._reject_upload(415, {"error": "Unsupported media type"})
                return
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._json_response(411, {"error": "Content-Length required"})
                return
            try:
                n = int(raw_len)
            except ValueError:
                self._json_response(400, {"error": "Invalid Content-Length"})
                return
            if n <= 0:
                self._json_response(400, {"error": "Empty body"})
                return
            if n > MAX_AUDIO_BYTES:
                # Answer without reading the body and drop the connection (T-08-06). Only
                # the small fixed amount in _linger is discarded so the reply can be seen.
                self.close_connection = True
                self._json_response(413, {"error": "Audio too large"}, {"Connection": "close"})
                self._linger()
                return
            # The whole body is in memory before a Whisper slot is taken, so a slow
            # sender can only tie up its own connection, never a slot.
            status, body = self._read_body(n)
            if status != "ok":
                code, data = (
                    (408, {"error": "Upload too slow"}) if status == "timeout" else (400, {"error": "Incomplete body"})
                )
                try:
                    self._json_response(code, data, {"Connection": "close"})
                except OSError:
                    return  # the client has already gone
                if status == "timeout":
                    self._linger()
                return
            if not whisper_slots.acquire(blocking=False):
                self._json_response(503, {"error": "Server busy, try again"})
                return
            try:
                code, payload = self._transcribe(body, suffix)
            finally:
                whisper_slots.release()
            self._json_response(code, payload)

        def _transcribe(self, body: bytes, suffix: str) -> tuple[int, dict]:
            """Run Whisper on `body` under transcribe_deadline; returns (status, payload).

            The call runs in a worker thread so the handler can stop waiting at the
            deadline. The worker deletes the temp file as soon as the backend returns,
            which is before the handler is woken, so a client that has seen a reply can
            rely on the audio no longer being on disk (T-08-12). After a 504 the handler
            deletes the file itself; the worker repeats that when the abandoned call
            finally returns, for platforms that refuse to delete a file still in use.
            """
            try:
                fd, path = tempfile.mkstemp(suffix=suffix)
            except OSError:
                log.exception("transcribe: could not create temp file")
                return 502, {"error": "Transcription failed"}
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(body)
            except OSError:
                log.exception("transcribe: could not write temp file")
                _unlink(path)
                return 502, {"error": "Transcription failed"}

            result: dict = {}
            done = threading.Event()

            def work() -> None:
                try:
                    result["text"] = voice.transcribe(
                        path,
                        settings.whisper_model,
                        settings.whisper_base_url,
                        settings.whisper_api_key,
                        timeout=transcribe_deadline,
                    )
                except Exception:
                    log.exception("transcribe failed")
                finally:
                    _unlink(path)
                    done.set()

            threading.Thread(target=work, daemon=True, name="transcribe").start()
            if not done.wait(transcribe_deadline):
                log.warning("transcribe exceeded %.0fs; giving up on it", transcribe_deadline)
                _unlink(path)
                return 504, {"error": "Transcription timed out"}
            if "text" not in result:
                return 502, {"error": "Transcription failed"}
            return 200, {"text": (result["text"] or "").strip()}

        def _cors_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

        def _json_response(self, code: int, data: dict, extra_headers: dict | None = None):
            payload = json.dumps(data).encode()
            self.send_response(code)
            self._cors_headers()
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

    return Handler


def start(agent: Agent, settings: Settings) -> None:
    """Start the chat API server in a daemon thread."""
    host, port = settings.chat_api_host, settings.chat_api_port
    handler = _make_handler(agent, settings)
    try:
        server = ThreadingHTTPServer((host, port), handler)
    except OSError as exc:
        log.warning("Chat API could not bind to %s:%d: %s", host, port, exc)
        return
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="chat-api")
    thread.start()
    log.info("Chat API listening on http://%s:%d/chat", host, port)
