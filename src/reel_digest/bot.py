"""Telegram adapter: long polling, allowlist, and translation to `Service` calls.

Keep this file thin. Everything a Discord or Signal adapter would share lives in service.py.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .config import Config
from .service import COMMANDS, Service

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
    from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.ext import (
        Application,
        CallbackQueryHandler,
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

    def send_buttons(chat_id: int, text: str, buttons: list[tuple[str, str]]) -> None:
        """Thread-safe: a question with one button per row."""
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton(label, callback_data=data)] for label, data in buttons]
        )
        asyncio.run_coroutine_threadsafe(
            app.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup), state["loop"]
        )

    service = Service(config, send, send_buttons=send_buttons)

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

    async def on_idea(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # The raw text, not context.args, so line breaks in a long idea survive.
        if not allowed(update) or not update.effective_message:
            return
        text = update.effective_message.text or ""
        rest = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ""
        await reply(update, service.cmd_idea(update.effective_chat.id, rest))

    async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not allowed(update) or not update.effective_message:
            return
        msg = update.effective_message
        media = msg.voice or msg.audio
        if media is None:
            return
        if (media.file_size or 0) > TELEGRAM_MAX_DOWNLOAD:
            await reply(update, "That voice note is over Telegram's 20 MB bot download limit.")
            return
        incoming = config.jobs_dir / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        dest = incoming / f"voice-{media.file_unique_id}.ogg"
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(dest)
        service.on_voice(update.effective_chat.id, dest)

    async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        await query.answer()
        if not allowed(update) or update.effective_chat is None:
            return
        text = service.on_choice(update.effective_chat.id, query.data or "")
        await query.edit_message_text(text)

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("telegram handler error: %s", config.redact(repr(context.error)))

    async def post_init(application: Application) -> None:
        state["loop"] = asyncio.get_running_loop()
        service.start()
        await application.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])
        me = await application.bot.get_me()
        log.info("bot @%s running; %d allowed user(s)", me.username, len(config.allowed_user_ids))

    async def post_shutdown(application: Application) -> None:
        service.stop()

    app.post_init = post_init
    app.post_shutdown = post_shutdown
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(
        CommandHandler(["start", "help"], command(lambda c, args: service.cmd_help(args)))
    )
    app.add_handler(CommandHandler("idea", on_idea))
    app.add_handler(CommandHandler("ideas", command(lambda chat, args: service.cmd_ideas(args))))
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
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, on_voice))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    # Long polling: no inbound ports. Telegram keeps undelivered updates for 24 hours, and
    # they are processed in order on start-up.
    app.run_polling(allowed_updates=["message", "callback_query"], drop_pending_updates=False)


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
