"""Authoritative bridge configuration schema + validation.

Single source of truth used by daemon.py, hooks/queue_wake.py
(load + --check) and the installer check path, so the same invalid
config cannot pass one entry point and fail another (Finding B).
Side-effect free: importing this module touches no files.
"""
import re

DEFAULTS = {
    "allowed_user_ids": [], "allowed_chat_ids": [],
    "bot_token": "", "queue_dir": "./queue",
    "history_limit": 4, "history_char_cap": 600,
    "thinking_text": "thinking...", "rich_rtl": False,
    "attachment_root": "outbox",
    "max_download_mb": 20, "max_upload_mb": 50,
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
    "game_url": "",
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
    return cfg


def config_errors(cfg):
    """All schema/semantic errors for a merged config; [] == valid.
    Never includes the token value in any message."""
    errs = []
    tok = cfg.get("bot_token")
    if not isinstance(tok, str) or not TOKEN_RE.fullmatch(tok or ""):
        errs.append("bot_token missing/placeholder/malformed: set a real "
                    "token via TELEGRAM_BOT_TOKEN env (preferred) or "
                    "config bot_token, format '<digits>:<30+ chars>'")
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
                        ("inline_answer_timeout_seconds", 1, 60)):
        v = cfg.get(key)
        if not isinstance(v, int) or isinstance(v, bool) \
                or not (lo <= v <= hi):
            errs.append(f"{key} must be an integer {lo}-{hi}")
    if cfg.get("edited_message_mode") not in ("ignore", "queue"):
        errs.append("edited_message_mode must be 'ignore' or 'queue'")
    if cfg.get("inline_mode") not in ("echo", "queue", "disabled"):
        errs.append("inline_mode must be 'echo', 'queue' or 'disabled'")
    for key in ("rich_rtl", "streaming_enabled", "draft_can_stop",
                "store_raw_updates", "allow_hardlinked_attachments"):
        if not isinstance(cfg.get(key), bool):
            errs.append(f"{key} must be true or false")
    gu = cfg.get("game_url")
    if not isinstance(gu, str) or (gu and not (
            gu.startswith("https://") and len(gu) <= 2048
            and not any(c.isspace() or ord(c) < 0x20 for c in gu))):
        errs.append("game_url must be empty or an https:// URL")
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
