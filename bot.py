"""
Q Movie Hub — Telegram File Delivery Bot
==========================================
Single-file, production-grade deployment build for free-tier cloud platforms
(Render.com, Koyeb, Railway, Fly.io, etc.).

Two async tasks run concurrently inside one event loop:
  ① aiogram long-polling  — handles all Telegram traffic
  ② aiohttp web server    — binds to $PORT so the platform health-check passes

Self-healing error recovery, branded messages, and deep-link parsing are
all preserved from the original architecture.

Requirements: Python 3.9+
"""

import asyncio
import logging
import os
import signal
import sys
from logging.handlers import RotatingFileHandler

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import CommandStart

# python-dotenv is optional — loaded only when present (local dev convenience).
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


# ===========================================================================
# SECTION 1 — LOGGING
# ===========================================================================

def _setup_logging() -> logging.Logger:
    """
    Dual-sink logger:
      • stdout  → INFO and above  (visible in Render / Koyeb log streams)
      • file    → DEBUG and above (rotating, 5 MB × 3 files, local fallback)
    """
    logger = logging.getLogger("qmoviehub")
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console — cloud log aggregators pick this up automatically.
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    # Rotating file — useful when SSH-ing into the instance for deeper debug.
    try:
        fh = RotatingFileHandler(
            "qmoviehub_bot.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        # Read-only filesystem on some free tiers — skip silently.
        logger.warning("Could not open log file; logging to console only.")

    return logger


logger = _setup_logging()


# ===========================================================================
# SECTION 2 — CONFIGURATION  (merged from config.py)
# ===========================================================================

def _require_env(name: str) -> str:
    """Read an environment variable; exit immediately if it is missing."""
    value = os.getenv(name, "").strip()
    if not value:
        logger.critical(
            "Required environment variable '%s' is not set. "
            "Add it in your platform's dashboard (Environment → Add Variable).",
            name,
        )
        sys.exit(1)
    return value


# ── Required ────────────────────────────────────────────────────────────────
BOT_TOKEN: str = _require_env("BOT_TOKEN")

# ── Optional / tunable ──────────────────────────────────────────────────────
# Port the dummy web server listens on.
# Render injects $PORT automatically; default 8080 covers everything else.
WEB_PORT: int = int(os.getenv("PORT", "8080"))

# Seconds before aiogram gives up on a single Telegram HTTP call.
REQUEST_TIMEOUT: int = int(os.getenv("REQUEST_TIMEOUT", "30"))

logger.info("Configuration loaded ✅  WEB_PORT=%s", WEB_PORT)


# ===========================================================================
# SECTION 3 — BRAND CONSTANTS
# ===========================================================================

_FOOTER = (
    "\n\n"
    "🎬 <b>Downloaded via Q Movie Hub</b>\n"
    "🔍 Search for <b>\"Q Movie Hub\"</b> on the <b>Google Play Store</b> "
    "and install our app for unlimited high-speed movie downloads!"
)

MSG_WELCOME = (
    "👋 <b>Welcome to Q Movie Hub Bot!</b>\n\n"
    "This bot is the high-speed delivery engine behind the "
    "<b>Q Movie Hub</b> app. 🎬\n\n"
    "To download a movie, please open the <b>Q Movie Hub app</b> "
    "on your Android device, tap any movie, and the app will send "
    "you here instantly with your file ready to go! 🚀"
    + _FOOTER
)

MSG_UNAVAILABLE = (
    "⚠️ <b>Oops! This movie file is currently unavailable.</b>\n\n"
    "The file may have been removed or the link has expired.\n"
    "Please try again from the app, or search for another movie.\n\n"
    "We're sorry for the inconvenience! 🙏"
    + _FOOTER
)

MSG_VIDEO_CAPTION = (
    "✅ <b>Here is your movie!</b> Enjoy watching. 🍿"
    + _FOOTER
)


# ===========================================================================
# SECTION 4 — TELEGRAM HANDLERS
# ===========================================================================

def _register_handlers(dp: Dispatcher) -> None:
    """Attach all command/message handlers to the Dispatcher."""

    # ── /start  (no deep-link payload) ──────────────────────────────────────
    @dp.message(CommandStart(deep_link=False))
    async def on_start_plain(message) -> None:
        """User opened the bot directly — show branded welcome."""
        user = message.from_user
        logger.info(
            "Plain /start | user_id=%s username=%s",
            getattr(user, "id", "?"),
            getattr(user, "username", "?"),
        )
        try:
            await message.answer(MSG_WELCOME, parse_mode=ParseMode.HTML)
        except TelegramForbiddenError:
            logger.warning("User %s has blocked the bot.", getattr(user, "id", "?"))
        except TelegramAPIError as exc:
            logger.error("API error on plain /start: %s", exc)

    # ── /start <file_id>  (deep-link) ───────────────────────────────────────
    @dp.message(CommandStart(deep_link=True))
    async def on_start_with_file(message) -> None:
        """
        Deep-link handler: /start <file_id>

        Flow:
          1. Extract file_id from the message payload.
          2. Send the video using that Telegram file_id (zero re-upload cost).
          3. On any error, reply with a polite branded 'unavailable' message.
        """
        user = message.from_user
        uid  = getattr(user, "id", "?")

        # Extract payload — aiogram guarantees text = "/start <payload>"
        parts   = (message.text or "").split(maxsplit=1)
        file_id = parts[1].strip() if len(parts) == 2 else ""

        logger.info("Deep-link /start | user_id=%s | file_id=%s", uid, file_id or "<empty>")

        if not file_id:
            # Payload somehow empty even though deep_link=True matched.
            await message.answer(MSG_WELCOME, parse_mode=ParseMode.HTML)
            return

        await _deliver_video(message, file_id, uid)


async def _deliver_video(message, file_id: str, uid) -> None:
    """
    Core delivery coroutine.  Isolated so the retry path stays clean.

    Error handling matrix:
      TelegramRetryAfter   → sleep exactly `retry_after` seconds, retry once
      TelegramBadRequest   → invalid/expired file_id  → 'unavailable' reply
      TelegramForbiddenError → user blocked bot       → log only
      TelegramNetworkError  → transient network glitch → 'unavailable' reply
      TelegramServerError   → Telegram 5xx            → 'unavailable' reply
      TelegramAPIError      → any other Telegram error → 'unavailable' reply
      Exception             → absolute safety net     → 'unavailable' reply
    """
    try:
        await message.answer_video(
            video=file_id,
            caption=MSG_VIDEO_CAPTION,
            parse_mode=ParseMode.HTML,
            supports_streaming=True,   # lets Telegram start playing before full download
        )
        logger.info("✅ Video delivered | user_id=%s | file_id=%s", uid, file_id)

    except TelegramRetryAfter as exc:
        # Flood-control: Telegram explicitly tells us how long to wait.
        logger.warning("Flood control for user %s — sleeping %ss.", uid, exc.retry_after)
        await asyncio.sleep(exc.retry_after)
        try:
            await message.answer_video(
                video=file_id,
                caption=MSG_VIDEO_CAPTION,
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
            )
            logger.info("✅ Video delivered (after retry) | user_id=%s", uid)
        except TelegramAPIError as retry_exc:
            logger.error("Retry also failed for user %s: %s", uid, retry_exc)
            await _send_unavailable(message, uid)

    except TelegramBadRequest as exc:
        # Almost always means the file_id is invalid or from a different bot.
        logger.warning("Bad file_id '%s' for user %s: %s", file_id, uid, exc)
        await _send_unavailable(message, uid)

    except TelegramForbiddenError:
        logger.warning("User %s has blocked the bot; cannot deliver.", uid)

    except TelegramNetworkError as exc:
        logger.error("Network error for user %s: %s", uid, exc)
        await _send_unavailable(message, uid)

    except TelegramServerError as exc:
        logger.error("Telegram server error for user %s: %s", uid, exc)
        await _send_unavailable(message, uid)

    except TelegramAPIError as exc:
        logger.error("Unexpected API error for user %s: %s", uid, exc)
        await _send_unavailable(message, uid)

    except Exception as exc:
        # Final safety net — the bot must NEVER propagate an unhandled exception.
        logger.exception("Unhandled exception for user %s: %s", uid, exc)
        await _send_unavailable(message, uid)


async def _send_unavailable(message, uid) -> None:
    """Send the branded 'file unavailable' reply, swallowing any secondary error."""
    try:
        await message.answer(MSG_UNAVAILABLE, parse_mode=ParseMode.HTML)
    except TelegramAPIError as exc:
        logger.error("Could not send unavailable notice to user %s: %s", uid, exc)


# ===========================================================================
# SECTION 5 — DUMMY WEB SERVER  (keeps Render / Koyeb health-checks happy)
# ===========================================================================

async def _run_web_server() -> None:
    """
    Extremely lightweight aiohttp web server.

    Why this exists:
      Free-tier platforms (Render, Koyeb, Railway…) expect a process to bind
      a TCP port within ~60 seconds and respond to HTTP pings, or they will
      kill and restart the deployment. This tiny server satisfies that contract
      without adding any meaningful overhead to the bot.

    Endpoints:
      GET /        → 200 "Bot is running"   (root health-check)
      GET /health  → 200 "OK"               (explicit health endpoint)
    """

    async def health(request: web.Request) -> web.Response:
        return web.Response(
            text=(
                "✅ Q Movie Hub Bot is running!\n"
                "Telegram polling is active and ready to serve users."
            ),
            content_type="text/plain",
        )

    async def ping(request: web.Request) -> web.Response:
        return web.Response(text="OK", content_type="text/plain")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", ping)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, host="0.0.0.0", port=WEB_PORT)
    await site.start()

    logger.info("🌐 Web server listening on 0.0.0.0:%s", WEB_PORT)

    # Keep this coroutine alive forever (cancelled only on shutdown).
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        logger.info("Web server shutting down...")
        await runner.cleanup()


# ===========================================================================
# SECTION 6 — BOT LIFECYCLE HOOKS
# ===========================================================================

async def _on_startup(bot: Bot) -> None:
    me = await bot.get_me()
    logger.info("🚀 Bot started! @%s (id=%s)", me.username, me.id)


async def _on_shutdown(bot: Bot) -> None:
    logger.info("🛑 Closing Telegram session...")
    await bot.session.close()
    logger.info("Session closed.")


# ===========================================================================
# SECTION 7 — MAIN ENTRY POINT  (concurrent polling + web server)
# ===========================================================================

async def main() -> None:
    """
    Runs two tasks concurrently in the same event loop:

        ┌─────────────────────────────────────────┐
        │  asyncio.gather()                        │
        │  ├── aiogram polling task                │
        │  │     handles all Telegram updates      │
        │  └── aiohttp web server task             │
        │        responds to platform health pings │
        └─────────────────────────────────────────┘

    If either task raises an unhandled exception, it is logged and the
    process exits — systemd / platform restart policy takes over from there.
    """
    logger.info("Initialising Q Movie Hub Bot (Render/Koyeb build)...")

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    dp = Dispatcher()
    dp.startup.register(_on_startup)
    dp.shutdown.register(_on_shutdown)
    _register_handlers(dp)

    # ── Graceful shutdown on SIGINT / SIGTERM ───────────────────────────────
    loop = asyncio.get_event_loop()
    stop_event = asyncio.Event()

    def _signal_handler():
        logger.info("Shutdown signal received — stopping gracefully.")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except (NotImplementedError, RuntimeError):
            pass  # Windows / restricted environments — skip safely

    # ── Build the two concurrent tasks ─────────────────────────────────────
    polling_task = asyncio.create_task(
        dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=True,   # discard stale messages from downtime
        ),
        name="aiogram-polling",
    )

    web_task = asyncio.create_task(
        _run_web_server(),
        name="aiohttp-web",
    )

    logger.info("Both tasks started. Bot is fully operational. 🎬")

    # Wait until a shutdown signal fires OR either task dies unexpectedly.
    done, pending = await asyncio.wait(
        [polling_task, web_task, asyncio.create_task(stop_event.wait())],
        return_when=asyncio.FIRST_COMPLETED,
    )

    # Log any task that ended with an exception.
    for task in done:
        if task.get_name() in ("aiogram-polling", "aiohttp-web"):
            exc = task.exception()
            if exc:
                logger.critical("Task '%s' crashed: %s", task.get_name(), exc, exc_info=exc)

    # Cancel remaining tasks cleanly.
    for task in pending:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    await _on_shutdown(bot)
    logger.info("Shutdown complete.")


# ===========================================================================
# BOOTSTRAP
# ===========================================================================

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Process stopped.")
