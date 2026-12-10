"""Telegram adapter: long polling, allowlist, and translation to `Service` calls.

Keep this file thin. Everything a Discord or Signal adapter would share lives in service.py.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .config import Config
from .service import HELP, Service

log = logging.getLogger(__name__)

TELEGRAM_MAX_DOWNLOAD = 20 * 1024 * 1024  # Bot API getFile limit
TELEGRAM_MAX_TEXT = 4096


def _chunks(text: str, size: int = TELEGRAM_MAX_TEXT) -> list[str]:
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > 0 else size
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return [*out, text] if text else out


def run_bot(config: Config) -> None:
    from telegram import Update
    from telegram.ext import (
        Application,
        CommandHandler,
        ContextTypes,
        MessageHandler,
        filters,
    )

    app = Application.builder().token(config.telegram_bot_token).build()
    state: dict[str, asyncio.AbstractEventLoop] = {}

    def send(chat_id: int, text: str) -> None:
        """Thread-safe: the worker thread calls this too."""
        loop = state["loop"]
        for chunk in _chunks(text):
            asyncio.run_coroutine_threadsafe(
                app.bot.send_message(chat_id=chat_id, text=chunk), loop
            )

    service = Service(config, send)

    def allowed(update: Update) -> bool:
        user = update.effective_user
        if service.is_allowed(user.id if user else None):
            return True
        log.info("ignored message from user id %s", user.id if user else "unknown")
        return False

    async def reply(update: Update, text: str) -> None:
        if update.effective_message:
            for chunk in _chunks(text):
                await update.effective_message.reply_text(chunk)

    async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Works for anyone, so new users can find the ID to put in the allowlist.
        if update.effective_user:
            await reply(update, str(update.effective_user.id))

    def command(fn):
        async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if allowed(update):
                await reply(update, fn(update.effective_chat.id, list(context.args or [])))

        return handler

    async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not allowed(update) or not update.effective_message:
            return
        service.on_text(update.effective_chat.id, update.effective_message.text or "")

    async def on_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not allowed(update) or not update.effective_message:
            return
        msg = update.effective_message
        media = msg.video or msg.document
        if media is None:
            return
        if (media.file_size or 0) > TELEGRAM_MAX_DOWNLOAD:
            await reply(update, "That video is over Telegram's 20 MB bot download limit.")
            return
        incoming = config.jobs_dir / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        suffix = Path(getattr(media, "file_name", None) or "video.mp4").suffix or ".mp4"
        dest = incoming / f"{media.file_unique_id}{suffix}"
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(dest)
        service.on_video(update.effective_chat.id, dest, msg.caption or "")

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("telegram handler error: %s", config.redact(repr(context.error)))

    async def post_init(application: Application) -> None:
        state["loop"] = asyncio.get_running_loop()
        service.start()
        me = await application.bot.get_me()
        log.info("bot @%s running; %d allowed user(s)", me.username, len(config.allowed_user_ids))

    async def post_shutdown(application: Application) -> None:
        service.stop()

    app.post_init = post_init
    app.post_shutdown = post_shutdown
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CommandHandler(["start", "help"], command(lambda chat, args: HELP)))
    app.add_handler(CommandHandler("recent", command(lambda chat, args: service.cmd_recent(args))))
    app.add_handler(
        CommandHandler("categories", command(lambda chat, args: service.cmd_categories()))
    )
    app.add_handler(
        CommandHandler("summary", command(lambda chat, args: service.cmd_summary(args)))
    )
    app.add_handler(CommandHandler("move", command(service.cmd_move)))
    app.add_handler(CommandHandler("undo", command(lambda chat, args: service.cmd_undo(chat))))
    app.add_handler(CommandHandler("status", command(lambda chat, args: service.cmd_status())))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, on_video))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    # Long polling: no inbound ports. Telegram keeps undelivered updates for 24 hours, and
    # they are processed in order on start-up.
    app.run_polling(allowed_updates=["message"], drop_pending_updates=False)


def run_setup_bot(config: Config) -> None:
    """Answers /whoami and nothing else, so you can fill in ALLOWED_TELEGRAM_USER_IDS."""
    from telegram import Update
    from telegram.ext import Application, ContextTypes, MessageHandler, filters

    async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_user and update.effective_message:
            await update.effective_message.reply_text(
                f"Your user ID is {update.effective_user.id}. Put it in "
                "ALLOWED_TELEGRAM_USER_IDS and restart without --setup."
            )

    app = Application.builder().token(config.telegram_bot_token).build()
    app.add_handler(MessageHandler(filters.ALL, whoami))
    log.info("setup mode: replying with the sender's user ID to every message; Ctrl+C to stop")
    app.run_polling(allowed_updates=["message"], drop_pending_updates=True)
