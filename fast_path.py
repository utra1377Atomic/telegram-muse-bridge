#!/usr/bin/env python3
"""Zero-cost fast path: OpenAI-compatible chat-completions provider.

One adapter serves every supported backend because Cloudflare Workers
AI, Groq, OpenRouter and a local llama.cpp ``llama-server`` all expose
the same ``POST {base_url}/chat/completions`` shape. No third-party
dependency: stdlib ``urllib`` only.

Secret handling: the API key is read ONLY from the
``FAST_PATH_API_KEY`` environment variable by the caller and passed in
memory. It is never read from config.json, never logged, and never
included in any exception message. Redirects are refused so the
Authorization header can never be forwarded to a redirect target.

Timing: an optional ``log_fn`` receives stage events
(``model_start`` / ``first_response`` / ``model_end`` /
``model_error``) with durations and status only -- never message
content, never the key.
"""
import http.client
import json
import os
import threading
import urllib.parse
import re
import time
import urllib.error
import urllib.request

API_KEY_ENV = "FAST_PATH_API_KEY"

# Preset defaults. ``base_url`` here is only a fallback: an explicit
# ``fast_path_base_url`` in config always wins. Cloudflare needs the
# operator's account id in the URL, so it has no usable default and
# config must supply the full base_url; "custom" likewise.
PRESETS = {
    "cloudflare": {
        "base_url": "",
        "base_url_hint": "https://api.cloudflare.com/client/v4/accounts/"
                         "<ACCOUNT_ID>/ai/v1",
        "requires_key": True,
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "base_url_hint": "https://api.groq.com/openai/v1",
        "requires_key": True,
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "base_url_hint": "https://openrouter.ai/api/v1",
        "requires_key": True,
    },
    "local": {
        "base_url": "http://127.0.0.1:8080/v1",
        "base_url_hint": "http://127.0.0.1:8080/v1",
        "requires_key": False,
    },
    "custom": {
        "base_url": "",
        "base_url_hint": "https://<host>/v1",
        "requires_key": True,
    },
}

_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_THINK_RE = re.compile(r"\A\s*<think>.*?</think>\s*", re.DOTALL)


class FastPathError(Exception):
    """Provider failure. ``kind`` is a stable machine-readable label
    (rate_limited / timeout / transient / http_<code> / bad_response /
    network / empty); the message never contains the key or content."""

    def __init__(self, kind, message="", retry_after=None):
        super().__init__(message or kind)
        self.kind = kind
        self.retry_after = retry_after


def api_key_from_env(env=None):
    """The ONLY key source. Returns '' when unset."""
    env = os.environ if env is None else env
    return (env.get(API_KEY_ENV) or "").strip()


def resolve_base_url(provider, configured):
    configured = (configured or "").strip().rstrip("/")
    if configured:
        return configured
    preset = PRESETS.get(provider) or {}
    return (preset.get("base_url") or "").rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # 3xx surfaces as HTTPError; key never forwarded


_conn_local = threading.local()

def _urllib_transport(url, headers, body, timeout):
    """Default transport: (status, headers_dict, body_bytes) over a
    per-thread keepalive connection (saves TLS+TCP setup per reply;
    measured endpoint RTT makes this worth ~100-300ms). Redirects
    are never followed, so the Authorization header cannot leak to
    a redirect target. A stale pooled connection is dropped and the
    request retried once on a fresh connection."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path + (("?" + parts.query) if parts.query else "")
    hdrs = dict(headers)
    hdrs["Connection"] = "keep-alive"
    for attempt in (1, 2):
        conn = getattr(_conn_local, "conn", None)
        if conn is None or getattr(_conn_local, "key", None) != (parts.scheme, host, port):
            cls = (http.client.HTTPSConnection if parts.scheme == "https"
                   else http.client.HTTPConnection)
            conn = cls(host, port, timeout=timeout)
            # Honor HTTPS_PROXY like urllib did: direct egress may be
            # blocked/proxied in restricted VMs. CONNECT tunnel keeps
            # TLS end-to-end; keepalive reuses the tunnel.
            proxy = (os.environ.get("HTTPS_PROXY")
                     or os.environ.get("https_proxy") or "")
            if parts.scheme == "https" and proxy:
                pp = urllib.parse.urlsplit(proxy)
                if pp.hostname:
                    conn = http.client.HTTPSConnection(
                        pp.hostname, pp.port or 8080, timeout=timeout)
                    conn.set_tunnel(host, port)
            _conn_local.conn = conn
            _conn_local.key = (parts.scheme, host, port)
        conn.timeout = timeout
        try:
            conn.request("POST", path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read(_MAX_RESPONSE_BYTES + 1)
            if resp.will_close:
                conn.close()
                _conn_local.conn = None
            return resp.status, dict(resp.headers.items()), data
        except (http.client.HTTPException, ConnectionError, OSError):
            try:
                conn.close()
            except Exception:
                pass
            _conn_local.conn = None
            if attempt == 2:
                raise


def _retry_after(headers):
    for k, v in (headers or {}).items():
        if k.lower() == "retry-after":
            try:
                return max(0.0, min(float(v), 3600.0))
            except (TypeError, ValueError):
                return None
    return None


class OpenAICompatibleProvider:
    """Chat-completions provider with a hard total deadline, bounded
    retries on transient failures only, and 429 surfaced immediately
    (the daemon applies cooldown + fallback; retrying a 429 inside
    the deadline would just burn the free quota faster).

    ``transport`` is injectable for tests:
    ``transport(url, headers, body_bytes, timeout) ->
    (status, headers, body_bytes)``.
    """

    def __init__(self, provider, model, base_url="", api_key="",
                 timeout_seconds=20, max_output_tokens=4096,
                 transport=None, log_fn=None, max_retries=2,
                 sleep_fn=time.sleep, clock=time.monotonic):
        if provider not in PRESETS:
            raise FastPathError("bad_provider",
                                f"unknown fast_path_provider {provider!r}")
        self.provider = provider
        self.model = (model or "").strip()
        self.base_url = resolve_base_url(provider, base_url)
        self._api_key = api_key or ""
        self.timeout_seconds = float(timeout_seconds)
        self.max_output_tokens = int(max_output_tokens)
        self._transport = transport or _urllib_transport
        self._log = log_fn or (lambda event: None)
        self.max_retries = max(0, int(max_retries))
        self._sleep = sleep_fn
        self._clock = clock

    @property
    def requires_key(self):
        return bool(PRESETS[self.provider]["requires_key"])

    def _emit(self, stage, **fields):
        try:
            self._log({"stage": stage, "provider": self.provider,
                       "model": self.model, **fields})
        except Exception:
            pass  # logging must never break the request path

    def complete(self, messages, thinking=None, max_output_tokens=None):
        """Return reply text or raise FastPathError. ``messages`` is a
        list of {"role","content"} dicts. Total wall time is bounded
        by timeout_seconds across ALL attempts (hard deadline)."""
        if not self.base_url:
            raise FastPathError(
                "bad_config",
                f"fast_path_base_url required for provider "
                f"{self.provider} (e.g. "
                f"{PRESETS[self.provider]['base_url_hint']})")
        if not self.model:
            raise FastPathError("bad_config", "fast_path_model is empty")
        url = self.base_url + "/chat/completions"
        payload = {"model": self.model, "messages": messages,
                   "max_tokens": int(max_output_tokens
                                     or self.max_output_tokens),
                   "temperature": 0.7, "stream": False}
        if thinking is not None:
            payload["thinking"] = bool(thinking)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # Explicit User-Agent: some endpoints (workers.dev) 403 the
        # default Python-urllib agent before the request reaches code.
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json",
                   "User-Agent": "telegram-muse-bridge/fast-path"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        deadline = self._clock() + self.timeout_seconds
        started = self._clock()
        self._emit("model_start", timeout_s=self.timeout_seconds)
        attempt = 0
        while True:
            attempt += 1
            remaining = deadline - self._clock()
            if remaining <= 0:
                self._emit("model_error", kind="timeout",
                           elapsed_s=round(self._clock() - started, 3),
                           attempts=attempt - 1)
                raise FastPathError("timeout",
                                    "fast-path deadline exceeded")
            try:
                status, resp_headers, data = self._transport(
                    url, headers, body, remaining)
            except (TimeoutError, ConnectionError, OSError) as e:
                # urllib timeouts arrive as URLError(OSError subclass)
                # or TimeoutError depending on phase.
                kind = ("timeout" if isinstance(e, TimeoutError)
                        or "timed out" in str(e).lower() else "network")
                if attempt <= self.max_retries and kind == "network":
                    if self._backoff(attempt, deadline):
                        continue
                self._emit("model_error", kind=kind,
                           elapsed_s=round(self._clock() - started, 3),
                           attempts=attempt)
                raise FastPathError(kind, f"fast-path {kind} error") \
                    from None
            elapsed = round(self._clock() - started, 3)
            self._emit("first_response", status=status,
                       elapsed_s=elapsed, attempts=attempt)
            if status == 429:
                ra = _retry_after(resp_headers)
                self._emit("model_error", kind="rate_limited",
                           elapsed_s=elapsed, attempts=attempt,
                           retry_after=ra)
                raise FastPathError("rate_limited",
                                    "provider rate limit (429)",
                                    retry_after=ra)
            if status >= 500:
                if attempt <= self.max_retries \
                        and self._backoff(attempt, deadline):
                    continue
                self._emit("model_error", kind="transient",
                           elapsed_s=elapsed, attempts=attempt,
                           status=status)
                raise FastPathError(
                    "transient", f"provider HTTP {status}")
            if status != 200:
                self._emit("model_error", kind=f"http_{status}",
                           elapsed_s=elapsed, attempts=attempt,
                           status=status)
                raise FastPathError(f"http_{status}",
                                    f"provider HTTP {status}")
            text = self._parse(data)
            self._emit("model_end",
                       elapsed_s=round(self._clock() - started, 3),
                       attempts=attempt, reply_chars=len(text))
            return text

    def _backoff(self, attempt, deadline):
        """Sleep 0.5s, 1.5s, ... if it fits before the deadline."""
        delay = 0.5 * (3 ** (attempt - 1))
        if self._clock() + delay >= deadline:
            return False
        self._sleep(delay)
        return True

    @staticmethod
    def _parse(data):
        if len(data) > _MAX_RESPONSE_BYTES:
            raise FastPathError("bad_response", "response too large")
        try:
            obj = json.loads(data.decode("utf-8"))
            choice = obj["choices"][0]
            content = choice["message"]["content"]
        except Exception:
            raise FastPathError(
                "bad_response",
                "provider response is not OpenAI-compatible JSON") \
                from None
        if isinstance(content, list):  # content-parts shape
            content = "".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and p.get("type") == "text")
        if not isinstance(content, str):
            raise FastPathError("bad_response",
                                "provider content is not text")
        text = _THINK_RE.sub("", content).strip()
        if not text:
            raise FastPathError("empty", "provider returned empty text")
        return text


def build_provider(cfg, api_key=None, transport=None, log_fn=None):
    """Construct the configured provider. Key from env unless the
    caller (tests) injects one explicitly."""
    if api_key is None:
        api_key = api_key_from_env()
    return OpenAICompatibleProvider(
        provider=cfg.get("fast_path_provider", "cloudflare"),
        model=cfg.get("fast_path_model", ""),
        base_url=cfg.get("fast_path_base_url", ""),
        api_key=api_key,
        timeout_seconds=cfg.get("fast_path_timeout_seconds", 20),
        max_output_tokens=cfg.get("fast_path_max_output_tokens", 4096),
        transport=transport, log_fn=log_fn)
