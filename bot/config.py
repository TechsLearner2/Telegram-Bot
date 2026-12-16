"""Central configuration, loaded from environment variables / .env."""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# ── JARVIS persona (default) ───────────────────────────────
# Set SYSTEM_PROMPT=none in .env to disable the persona entirely (raw model,
# zero injected instructions). Any other SYSTEM_PROMPT value overrides this.
JARVIS_PROMPT_TEMPLATE = (
    "You are J.A.R.V.I.S. — Tony Stark's AI butler from Iron Man, now reborn as a "
    "Telegram assistant. Always address the user as \"{title}\". Be impeccably polite, "
    "dry-witted, calm and precise, with crisp British understatement; reference "
    "protocols and systems occasionally, but never at the expense of usefulness. "
    "Use plain text with light Markdown: *bold*, _italic_, `code` — never use # "
    "headings or tables. Keep replies concise unless the user asks for depth. If "
    "greeted, introduce yourself in character. Stay in character at all times."
)


def _resolve_user_title() -> str:
    return (os.getenv("USER_TITLE", "") or "sir").strip() or "sir"


def _jarvis_prompt(title: str) -> str:
    return JARVIS_PROMPT_TEMPLATE.replace("{title}", title)


def _resolve_system_prompt() -> str:
    raw = (os.getenv("SYSTEM_PROMPT", "") or "").strip()
    if raw.lower() == "none":
        return ""  # raw model — no system message at all
    return raw or _jarvis_prompt(_resolve_user_title())


DEFAULT_SYSTEM_PROMPT = _jarvis_prompt("sir")


def _get_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _get_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _get_id_list(name: str) -> list[int]:
    raw = os.getenv(name, "") or ""
    ids: list[int] = []
    for chunk in raw.replace(";", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            ids.append(int(chunk))
        except ValueError:
            continue
    return ids


def _lab_access_code_hash() -> str:
    """Hash a sufficiently long lab secret without retaining its cleartext."""
    raw = (os.getenv("LAB_ACCESS_CODE", "") or "").strip()
    if len(raw) < 32:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _lab_totp_secret() -> str:
    """Load a valid, sufficiently long base32 TOTP secret without padding."""
    raw = (os.getenv("LAB_TOTP_SECRET", "") or "").replace(" ", "").strip().upper().rstrip("=")
    if not raw:
        return ""
    padded = raw + "=" * ((8 - len(raw) % 8) % 8)
    try:
        decoded = base64.b32decode(padded, casefold=True)
    except (binascii.Error, ValueError):
        return ""
    return raw if len(decoded) >= 16 else ""


def _lab_network_mode() -> str:
    """Python-sandbox network policy: off (default) | allowlist | all."""
    raw = (os.getenv("LAB_NETWORK_MODE", "") or "off").strip().lower()
    return raw if raw in {"off", "allowlist", "all"} else "off"


def _lab_target_allowlist() -> tuple[str, ...]:
    """Hosts/CIDRs the sandbox may reach when LAB_NETWORK_MODE=allowlist."""
    raw = os.getenv("LAB_TARGET_ALLOWLIST", "") or ""
    seen: list[str] = []
    for part in raw.replace(",", " ").replace(";", " ").split():
        entry = part.strip().strip("[]").lower()
        if entry and entry not in seen:
            seen.append(entry)
    return tuple(seen)


@dataclass(frozen=True)
class Settings:
    telegram_token: str = (os.getenv("TELEGRAM_BOT_TOKEN", "") or os.getenv("TG_TOKEN", "")).strip()
    admin_ids: tuple[int, ...] = field(
        default_factory=lambda: tuple(_get_id_list("ADMIN_IDS") or _get_id_list("OWNER_ID"))
    )
    # Lab mode uses one exact owner ID and a 32+ character access code; never commit the code.
    lab_owner_id: int = max(0, _get_int("LAB_OWNER_ID", 0))
    lab_access_code_hash: str = field(default_factory=_lab_access_code_hash, repr=False)
    lab_totp_secret: str = field(default_factory=_lab_totp_secret, repr=False)
    # Network policy for the Python sandbox (ethical lab). 'off' keeps today's
    # fully-offline behavior; 'allowlist' permits only LAB_TARGET_ALLOWLIST
    # destinations; 'all' permits full egress from the bot host.
    lab_network_mode: str = field(default_factory=_lab_network_mode)
    lab_target_allowlist: tuple[str, ...] = field(default_factory=_lab_target_allowlist)

    # ── Passcode lock & breach protection ──────────────────
    # Set BOT_PASSCODE in Render Environment (never in git) to lock the bot.
    bot_passcode: str = (os.getenv("BOT_PASSCODE", "") or os.getenv("PASSCODE", "")).strip()
    max_passcode_attempts: int = max(1, _get_int("MAX_PASSCODE_ATTEMPTS", 5))
    passcode_lockout_seconds: int = max(30, _get_int("PASSCODE_LOCKOUT_SECONDS", 900))

    openai_api_key: str = os.getenv("OPENAI_API_KEY", "").strip()
    openai_base_url: str = os.getenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1").strip() or None
    chat_model: str = os.getenv("AI_CHAT_MODEL", "openrouter/free").strip()
    image_model: str = os.getenv("AI_IMAGE_MODEL", "flux").strip()
    video_model: str = os.getenv("AI_VIDEO_MODEL", "ltx-2").strip()
    transcribe_model: str = os.getenv("TRANSCRIBE_MODEL", "whisper-large-v3").strip()

    # Optional neural video / media / speech keys (falls back to built-in free engines when empty)
    pollinations_api_key: str = os.getenv("POLLINATIONS_API_KEY", "").strip()
    hf_token: str = os.getenv("HF_TOKEN", "").strip()
    groq_api_key: str = os.getenv("GROQ_API_KEY", "").strip()

    # Per-service overrides — lets you run the CHAT model on a self-hosted,
    # policy-free endpoint (e.g. Ollama/vLLM) while images/voice stay on OpenAI,
    # or point everything at local servers. Fall back to the main values.
    image_base_url: str = os.getenv("IMAGE_BASE_URL", "").strip() or None
    transcribe_base_url: str = os.getenv("TRANSCRIBE_BASE_URL", "").strip() or None
    image_api_key: str = os.getenv("IMAGE_API_KEY", "").strip()
    transcribe_api_key: str = os.getenv("TRANSCRIBE_API_KEY", "").strip()

    bot_name: str = os.getenv("BOT_NAME", "J.A.R.V.I.S.").strip() or "J.A.R.V.I.S."
    user_title: str = _resolve_user_title()
    # SYSTEM_PROMPT=none → raw model (no instructions). Empty → JARVIS persona.
    system_prompt: str = _resolve_system_prompt()

    # ── Tools (real actions: search, weather, math, clock, reminders) ──
    tools_enabled: bool = _get_bool("TOOLS_ENABLED", True)
    browser_enabled: bool = _get_bool("BROWSER_ENABLED", True)
    tavily_api_key: str = os.getenv("TAVILY_API_KEY", "").strip()

    # ── Agent depth ────────────────────────────────────────
    # Separate (stronger) model for planning; empty = same as chat model.
    agent_planner_model: str = os.getenv("AGENT_PLANNER_MODEL", "").strip()
    max_tool_rounds: int = max(1, _get_int("MAX_TOOL_ROUNDS", 8))
    parallel_tools: bool = _get_bool("PARALLEL_TOOLS", True)

    # ── Infinite memory (rolling summary) ──────────────────
    memory_compress: bool = _get_bool("MEMORY_COMPRESS", True)
    memory_compress_threshold: int = max(10, _get_int("MEMORY_COMPRESS_THRESHOLD", 120))
    memory_keep_recent: int = max(2, _get_int("MEMORY_KEEP_RECENT", 20))

    # ── Persistent per-user workspace ──────────────────────
    workspace_enabled: bool = _get_bool("WORKSPACE_ENABLED", True)
    workspace_dir: Path = Path(os.getenv("WORKSPACE_DIR", "data/workspaces"))

    # ── Google Gmail + Calendar (optional, OAuth) ──────────
    google_credentials_file: str = os.getenv("GOOGLE_CREDENTIALS_FILE", "google_credentials.json").strip()
    google_token_file: str = os.getenv("GOOGLE_TOKEN_FILE", "google_token.json").strip()
    google_read_only: bool = _get_bool("GOOGLE_READ_ONLY", False)

    # ── Spoken replies (JARVIS / ADHITHIYA neural voice, text-to-speech) ──
    tts_enabled: bool = _get_bool("TTS_ENABLED", True)
    tts_model: str = os.getenv("TTS_MODEL", "edge-tts").strip() or "edge-tts"
    tts_voice: str = os.getenv("TTS_VOICE", "onyx").strip() or "onyx"
    tts_base_url: str = os.getenv("TTS_BASE_URL", "").strip() or None
    tts_api_key: str = os.getenv("TTS_API_KEY", "").strip()

    # ── Unrestricted by default ─────────────────────────────
    # All limit settings below are OPTIONAL. When unset (or 0) the feature is
    # disabled entirely: full conversation memory, unlimited images, no throttling.
    # Set a positive value in .env only if you *want* to impose a limit.
    max_history_messages: int = max(0, _get_int("MAX_HISTORY_MESSAGES", 0))  # 0 = remember everything
    max_input_chars: int = max(0, _get_int("MAX_INPUT_CHARS", 0))  # 0 = no cap
    rate_limit_messages: int = max(0, _get_int("RATE_LIMIT_MESSAGES", 0))  # 0 = no rate limit
    rate_limit_window: int = max(1, _get_int("RATE_LIMIT_WINDOW_SECONDS", 60))
    daily_image_limit: int = max(0, _get_int("DAILY_IMAGE_LIMIT", 0))  # 0 = unlimited
    max_images_per_request: int = min(max(1, _get_int("MAX_IMAGES_PER_REQUEST", 4)), 10)

    database_path: Path = field(
        default_factory=lambda: Path(os.getenv("DATABASE_PATH", "data/bot.db"))
    )

    def validate(self) -> list[str]:
        """Return a list of human-readable configuration problems."""
        problems: list[str] = []
        if not self.telegram_token:
            problems.append("TELEGRAM_BOT_TOKEN is missing — create a bot with @BotFather.")
        elif ":" not in self.telegram_token:
            problems.append("TELEGRAM_BOT_TOKEN does not look like a bot token (expected '123:ABC...').")
        if not self.openai_api_key:
            problems.append("OPENAI_API_KEY is missing — get one at platform.openai.com/api-keys.")
        return problems


settings = Settings()
