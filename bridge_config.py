"""Authoritative bridge configuration schema + validation.

Single source of truth used by daemon.py, hooks/queue_wake.py
(load + --check) and the installer check path, so the same invalid
config cannot pass one entry point and fail another (Finding B).
Side-effect free: importing this module touches no files.
"""
import re
from urllib.parse import urlparse
from urllib.parse import urlparse

# Zero-cost fast path (fast_path.py). The API key is NEVER a config
# field: it comes only from the FAST_PATH_API_KEY environment
# variable. A key-shaped config field is a hard validation error so
# it cannot silently land in a backed-up/committed config file.
FAST_PATH_PROVIDERS = ("cloudflare", "groq", "openrouter", "local",
                       "custom")
# Providers with a usable default base_url; cloudflare (account id in
# the URL) and custom must set fast_path_base_url explicitly.
FAST_PATH_DEFAULT_BASE_URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "local": "http://127.0.0.1:8080/v1",
}
FAST_PATH_FORBIDDEN_KEYS = ("fast_path_api_key", "fast_path_key",
                            "fast_path_token", "fast_path_secret")

DEFAULTS = {
    "allowed_user_ids": [], "allowed_chat_ids": [],
    "bot_token": "", "queue_dir": "./queue",
    "telegram_api_base": "https://api.telegram.org",
    "max_pending_requests": 1000,
    "request_ttl_seconds": 604800,
    "history_limit": 4, "history_char_cap": 600,
    "thinking_text": "thinking...", "rich_rtl": False,
    # typing = Telegram sendChatAction indicator (default),
    # message = legacy "thinking..." message, off = neither.
    "thinking_indicator": "typing",
    "attachment_root": "outbox",
    "max_download_mb": 20, "max_upload_mb": 50,
    "max_media_cache_mb": 512,
    "max_workers": 2, "lease_seconds": 300, "hook_interval_seconds": 5,
    "history_max_total_chars": 20000, "history_retention_days": 30,
    "media_retention_days": 7, "failed_retention_days": 7,
    "album_debounce_ms": 1200, "album_max_items": 10,
    "edited_message_mode": "ignore", "inline_mode": "disabled",
    "inline_answer_timeout_seconds": 8,
    "streaming_enabled": True, "draft_can_stop": True,
    "store_raw_updates": False,
    "delivery_transient_max_attempts": 60,
    "delivery_transient_max_seconds": 86400,
    "allow_hardlinked_attachments": False,
    "storage_encryption_enabled": False,
    "delivery_intent_retention_days": 90,
    "game_url": "",
    # Fast path: OFF by default; enabling needs provider+model (+
    # base_url for cloudflare/custom) and FAST_PATH_API_KEY in env.
    "fast_path_enabled": False,
    "fast_path_provider": "cloudflare",
    "fast_path_model": "",
    "fast_path_base_url": "",
    "fast_path_timeout_seconds": 20,
    "fast_path_max_concurrency": 2,
    "fast_path_max_output_tokens": 4096,
    "fast_path_routing": "auto",
    "fast_path_daily_request_cap": 150,
    "bot_commands": [
        {"command": "start", "description": "Start"},
        {"command": "help", "description": "Help"},
        {"command": "status", "description": "Bridge status"},
        {"command": "cancel", "description": "Cancel queue"},
        {"command": "rich", "description": "Render text as Rich"}],
}
KNOWN_CONFIG_KEYS = set(DEFAULTS)
TOKEN_RE = re.compile(r"\d+:[\w-]{30,}")


def merged_config(data):
    """Defaults + known keys from data (unknown keys ignored, the
    documented compatibility policy; daemon warns about them)."""
    cfg = dict(DEFAULTS)
    if isinstance(data, dict):
        cfg.update({k: v for k, v in data.items()
                    if k in KNOWN_CONFIG_KEYS})
        if any(k in data for k in FAST_PATH_FORBIDDEN_KEYS):
            # Marker only (never the value): config_errors turns it
            # into a loud error; the secret itself is dropped here.
            cfg["_fast_path_key_in_config"] = True
    return cfg


def config_errors(cfg):
    """All schema/semantic errors for a merged config; [] == valid.
    Never includes the token value in any message."""
    errs = []
    base = cfg.get("telegram_api_base")
    proxy_mode = isinstance(base, str) and base.rstrip("/") != "https://api.telegram.org"
    if not isinstance(base, str) or not base.strip() or len(base) > 2048:
        errs.append("telegram_api_base must be a non-empty https URL")
    else:
        p = urlparse(base)
        if p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment or any(c.isspace() or ord(c) < 0x20 for c in base):
            errs.append("telegram_api_base must be a plain https:// URL without credentials, query or fragment")
    tok = cfg.get("bot_token")
    if not proxy_mode and (not isinstance(tok, str) or not TOKEN_RE.fullmatch(tok or "")):
        errs.append("bot_token missing/placeholder/malformed: set a real token via TELEGRAM_BOT_TOKEN env (preferred) or config bot_token, format '<digits>:<30+ chars>'")
    if proxy_mode and isinstance(tok, str) and TOKEN_RE.fullmatch(tok or ""):
        errs.append("bot_token must be empty in proxy mode; the real token belongs only in the proxy Worker secret")
    for key in ("allowed_user_ids", "allowed_chat_ids"):
        v = cfg.get(key)
        if not isinstance(v, list) or any(
                not isinstance(x, int) or isinstance(x, bool) for x in v):
            errs.append(f"{key} must be a list of integer ids "
                        f"(numeric strings like \"123\" are rejected; "
                        f"use 123)")
    if isinstance(cfg.get("allowed_user_ids"), list) \
            and not cfg["allowed_user_ids"]:
        errs.append("allowed_user_ids must be non-empty (your numeric "
                    "Telegram user id)")
    for key in ("queue_dir", "thinking_text", "attachment_root"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            errs.append(f"{key} must be a non-empty string")
    for key, lo in (("history_limit", 0), ("history_char_cap", 0),
                    ("max_download_mb", 1), ("max_upload_mb", 1)):
        v = cfg.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < lo:
            errs.append(f"{key} must be an integer >= {lo}")
    for key, lo, hi in (("max_workers", 1, 32),
                        ("max_pending_requests", 1, 100000),
                        ("request_ttl_seconds", 0, 31536000),
                        ("max_media_cache_mb", 64, 32768),
                        ("lease_seconds", 60, 86400),
                        ("hook_interval_seconds", 1, 3600),
                        ("history_max_total_chars", 0, 10_000_000),
                        ("history_retention_days", 0, 3650),
                        ("media_retention_days", 0, 3650),
                        ("failed_retention_days", 0, 3650),
                        ("album_debounce_ms", 0, 60000),
                        ("album_max_items", 1, 50),
                        ("delivery_transient_max_attempts", 1, 1000),
                        ("delivery_transient_max_seconds", 60, 604800),
                        ("delivery_intent_retention_days", 1, 3650),
                        ("inline_answer_timeout_seconds", 1, 60)):
        v = cfg.get(key)
        if not isinstance(v, int) or isinstance(v, bool) \
                or not (lo <= v <= hi):
            errs.append(f"{key} must be an integer {lo}-{hi}")
    if cfg.get("edited_message_mode") not in ("ignore", "queue"):
        errs.append("edited_message_mode must be 'ignore' or 'queue'")
    if (isinstance(cfg.get("max_media_cache_mb"), int)
            and isinstance(cfg.get("max_download_mb"), int)
            and cfg["max_media_cache_mb"] < cfg["max_download_mb"]):
        errs.append("max_media_cache_mb must be >= max_download_mb")
    if cfg.get("thinking_indicator") not in ("typing", "message", "off"):
        errs.append("thinking_indicator must be 'typing', 'message' or 'off'")
    if cfg.get("inline_mode") not in ("echo", "queue", "disabled"):
        errs.append("inline_mode must be 'echo', 'queue' or 'disabled'")
    for key in ("rich_rtl", "streaming_enabled", "draft_can_stop",
                "store_raw_updates", "allow_hardlinked_attachments",
                "storage_encryption_enabled"):
        if not isinstance(cfg.get(key), bool):
            errs.append(f"{key} must be true or false")
    gu = cfg.get("game_url")
    if not isinstance(gu, str) or (gu and not (
            gu.startswith("https://") and len(gu) <= 2048
            and not any(c.isspace() or ord(c) < 0x20 for c in gu))):
        errs.append("game_url must be empty or an https:// URL")
    errs.extend(_fast_path_errors(cfg))
    bc = cfg.get("bot_commands")
    if not isinstance(bc, list) or any(
            not isinstance(c, dict)
            or not re.fullmatch(r"[a-z0-9_]{1,32}",
                                str(c.get("command", "")))
            or not isinstance(c.get("description"), str)
            or not (1 <= len(c["description"]) <= 256) for c in bc):
        errs.append("bot_commands must be a list of "
                    "{command: [a-z0-9_]{1,32}, description: 1-256 chars}")
    return errs


def _fast_path_errors(cfg):
    """Fast-path validation. Type/range rules always apply (a typo is
    caught before the feature is switched on); provider/model/
    base_url completeness is required only when enabled, so the
    default disabled config stays valid with empty model/base_url."""
    errs = []
    if cfg.get("_fast_path_key_in_config"):
        errs.append("fast-path API key must NOT be in config: remove "
                    "fast_path_api_key/fast_path_key/fast_path_token/"
                    "fast_path_secret and set the FAST_PATH_API_KEY "
                    "environment variable instead")
    enabled = cfg.get("fast_path_enabled")
    if not isinstance(enabled, bool):
        errs.append("fast_path_enabled must be true or false")
        enabled = False
    provider = cfg.get("fast_path_provider")
    if provider not in FAST_PATH_PROVIDERS:
        errs.append("fast_path_provider must be one of "
                    + "|".join(FAST_PATH_PROVIDERS))
    if cfg.get("fast_path_routing") not in ("auto", "manual", "off"):
        errs.append("fast_path_routing must be 'auto', 'manual' or 'off'")
    for key, lo, hi in (("fast_path_timeout_seconds", 1, 120),
                        ("fast_path_max_concurrency", 1, 8),
                        ("fast_path_max_output_tokens", 1, 8192),
                        # 0 = no local cap (provider quota still applies)
                        ("fast_path_daily_request_cap", 0, 100000)):
        v = cfg.get(key)
        if not isinstance(v, int) or isinstance(v, bool) \
                or not (lo <= v <= hi):
            errs.append(f"{key} must be an integer {lo}-{hi}")
    model = cfg.get("fast_path_model")
    if not isinstance(model, str) or len(model) > 256 \
            or any(ord(c) < 0x20 for c in model):
        errs.append("fast_path_model must be a string (<=256 chars)")
        model = ""
    base_url = cfg.get("fast_path_base_url")
    if not isinstance(base_url, str) or len(base_url) > 2048:
        errs.append("fast_path_base_url must be a string (<=2048 chars)")
        base_url = ""
    if base_url:
        p = urlparse(base_url)
        host = (p.hostname or "").lower()
        is_localhost = host in ("localhost", "127.0.0.1", "::1")
        if p.username or p.password or p.fragment or not host \
                or any(c.isspace() or ord(c) < 0x20 for c in base_url):
            errs.append("fast_path_base_url must be a plain URL without "
                        "credentials or fragment")
        elif p.scheme == "https":
            pass
        elif p.scheme == "http" and is_localhost \
                and provider == "local":
            pass  # plaintext only to a local llama-server
        else:
            errs.append("fast_path_base_url must be https:// (http:// "
                        "is allowed only for provider 'local' on "
                        "localhost/127.0.0.1/::1)")
    if enabled:
        if not model.strip():
            errs.append("fast_path_model must be non-empty when "
                        "fast_path_enabled is true")
        if provider in FAST_PATH_PROVIDERS \
                and not base_url.strip() \
                and provider not in FAST_PATH_DEFAULT_BASE_URLS:
            errs.append(f"fast_path_base_url is required for provider "
                        f"'{provider}' (no default; cloudflare needs "
                        f"the account id in the URL)")
    return errs
