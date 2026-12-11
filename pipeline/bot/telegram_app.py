"""python-telegram-bot (v22, async) adapter for the capture bot.

Long polling only, so no public URL is needed. Every update passes an
allowlist guard first: updates from any chat other than
TELEGRAM_ALLOWED_CHAT_ID are logged (chat id only) and dropped.

The handlers only translate Telegram updates into ``CaptureBot`` calls and
send back the replies; they are plain async functions that tests drive with
fake update/context objects.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import timezone
from pathlib import Path
from typing import Iterable, Optional

from pipeline.bot.core import HELP, CaptureBot
from pipeline.capture import Photo

log = logging.getLogger(__name__)

MAX_MESSAGE_LEN = 4000  # Telegram's limit is 4096


class ConfigError(RuntimeError):
    """Missing or invalid bot settings."""


def parse_allowed_chat_ids(raw: Optional[str]) -> frozenset[int]:
    """TELEGRAM_ALLOWED_CHAT_ID: one chat id (comma-separated list tolerated)."""
    ids = set()
    for part in (raw or "").replace(" ", "").split(","):
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            raise ConfigError(f"TELEGRAM_ALLOWED_CHAT_ID must be a numeric chat id, got {part!r}")
    return frozenset(ids)


def load_settings(env: Optional[dict] = None) -> tuple[str, frozenset[int]]:
    """(token, allowed chat ids) from the environment (config.py loads .env)."""
    env = os.environ if env is None else env
    token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    missing = []
    if not token:
        missing.append("TELEGRAM_BOT_TOKEN (create a bot with @BotFather)")
    allowed = parse_allowed_chat_ids(env.get("TELEGRAM_ALLOWED_CHAT_ID"))
    if not allowed:
        missing.append("TELEGRAM_ALLOWED_CHAT_ID (your chat id; see `fishing-log bot --whoami`)")
    if missing:
        raise ConfigError("Missing bot settings in .env: " + "; ".join(missing))
    return token, allowed


class RedactFilter(logging.Filter):
    """Replace secrets (the bot token) in log records."""

    def __init__(self, secrets: Iterable[str]):
        super().__init__()
        self.secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        redacted = msg
        for s in self.secrets:
            redacted = redacted.replace(s, "<redacted>")
        if redacted != msg:
            record.msg, record.args = redacted, None
        return True


def setup_logging(token: str, level: int = logging.INFO) -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=level)
    # httpx logs every request URL, and Telegram URLs contain the token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    redact = RedactFilter([token])
    for handler in logging.getLogger().handlers:
        handler.addFilter(redact)


def _chunks(text: str, size: int = MAX_MESSAGE_LEN) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


class TelegramHandlers:
    def __init__(self, core: CaptureBot, allowed_chat_ids: frozenset[int],
                 data_dir: Optional[Path] = None):
        self.core = core
        self.allowed = allowed_chat_ids
        self._data_dir = data_dir

    @property
    def data_dir(self) -> Path:
        if self._data_dir is not None:
            return Path(self._data_dir)
        import config
        return Path(config.DATA_DIR)

    # -- allowlist ------------------------------------------------------

    def is_allowed(self, update) -> bool:
        chat = getattr(update, "effective_chat", None)
        return chat is not None and chat.id in self.allowed

    async def guard(self, update, context) -> None:
        """Group -1 handler: stop processing updates from other chats."""
        if not self.is_allowed(update):
            from telegram.ext import ApplicationHandlerStop

            chat = getattr(update, "effective_chat", None)
            log.warning("Ignoring update from unauthorized chat id %s",
                        chat.id if chat else "?")
            raise ApplicationHandlerStop

    # -- replies --------------------------------------------------------

    async def _reply(self, update, replies: list[str]) -> None:
        for text in replies:
            for chunk in _chunks(text):
                await update.effective_message.reply_text(chunk)

    async def _typing(self, update, context) -> None:
        try:
            await context.bot.send_chat_action(update.effective_chat.id, "typing")
        except Exception:  # noqa: BLE001 - cosmetic
            pass

    # -- handlers -------------------------------------------------------

    async def on_help(self, update, context) -> None:
        if not self.is_allowed(update):
            return
        await self._reply(update, [HELP])

    async def on_status(self, update, context) -> None:
        if not self.is_allowed(update):
            return
        await self._reply(update, await asyncio.to_thread(
            self.core.cmd_status, update.effective_chat.id))

    async def on_retry(self, update, context) -> None:
        if not self.is_allowed(update):
            return
        await self._typing(update, context)
        await self._reply(update, await asyncio.to_thread(
            self.core.cmd_retry, update.effective_chat.id))

    async def on_cancel(self, update, context) -> None:
        if not self.is_allowed(update):
            return
        await self._reply(update, await asyncio.to_thread(
            self.core.cmd_cancel, update.effective_chat.id))

    async def _command_text(self, update, context, core_fn) -> None:
        """/ask and /log: the text after the command goes to ``core_fn``."""
        if not self.is_allowed(update):
            return
        msg = update.effective_message
        parts = (msg.text or "").split(maxsplit=1)   # "/ask@bot question" -> question
        await self._typing(update, context)
        replies = await asyncio.to_thread(
            core_fn, update.effective_chat.id, msg.message_id,
            parts[1] if len(parts) > 1 else "", msg.date)
        await self._reply(update, replies)

    async def on_ask(self, update, context) -> None:
        await self._command_text(update, context, self.core.cmd_ask)

    async def on_log(self, update, context) -> None:
        await self._command_text(update, context, self.core.cmd_log)

    async def on_go(self, update, context) -> None:
        """/go [when] [spot]: go/no-go recommendation (deterministic, no model)."""
        if not self.is_allowed(update):
            return
        msg = update.effective_message
        parts = (msg.text or "").split(maxsplit=1)
        await self._typing(update, context)
        await self._reply(update, await asyncio.to_thread(
            self.core.cmd_go, update.effective_chat.id,
            parts[1] if len(parts) > 1 else "", msg.date))

    async def on_forget(self, update, context) -> None:
        if not self.is_allowed(update):
            return
        await self._reply(update, await asyncio.to_thread(
            self.core.cmd_forget, update.effective_chat.id))

    async def on_text(self, update, context) -> None:
        if not self.is_allowed(update):
            return
        msg = update.effective_message
        await self._typing(update, context)
        replies = await asyncio.to_thread(
            self.core.handle_text, update.effective_chat.id, msg.message_id, msg.text, msg.date)
        await self._reply(update, replies)

    async def on_location(self, update, context) -> None:
        if not self.is_allowed(update):
            return
        msg = update.effective_message
        loc = msg.location
        replies = await asyncio.to_thread(
            self.core.handle_location, update.effective_chat.id, msg.message_id,
            loc.latitude, loc.longitude, msg.date)
        await self._reply(update, replies)

    async def on_photo(self, update, context) -> None:
        """Photos (compressed) and images sent as files (keep EXIF)."""
        if not self.is_allowed(update):
            return
        msg = update.effective_message
        if msg.photo:
            item, ext = msg.photo[-1], ".jpg"  # largest size
        elif msg.document is not None:
            item = msg.document
            ext = Path(msg.document.file_name or "").suffix.lower() or ".jpg"
        else:
            return
        when = msg.date.astimezone(timezone.utc)
        rel = Path("photos") / f"{when:%Y}" / f"{when:%m}" / f"{item.file_unique_id}{ext}"
        dest = self.data_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        tg_file = await context.bot.get_file(item.file_id)
        await tg_file.download_to_drive(dest)
        photo = Photo(path=rel.as_posix(), file_unique_id=item.file_unique_id,
                      caption=msg.caption)
        if msg.caption:
            await self._typing(update, context)
        replies = await asyncio.to_thread(
            self.core.handle_photo, update.effective_chat.id, msg.message_id, photo,
            msg.caption, msg.date)
        await self._reply(update, replies)

    async def on_error(self, update, context) -> None:
        err = context.error
        log.error("Error handling update: %s: %s", type(err).__name__, err)
        if update is not None and self.is_allowed(update) and \
                getattr(update, "effective_message", None) is not None:
            try:
                await update.effective_message.reply_text(
                    f"Something went wrong ({type(err).__name__}). Your draft is kept; "
                    "try /retry or /status.")
            except Exception:  # noqa: BLE001
                pass


def build_application(token: str, handlers: TelegramHandlers):
    """The PTB Application with the allowlist guard and all handlers registered."""
    from telegram import Update
    from telegram.ext import (
        ApplicationBuilder, CommandHandler, MessageHandler, TypeHandler, filters,
    )

    app = ApplicationBuilder().token(token).build()
    allowed = filters.Chat(chat_id=list(handlers.allowed))
    new_msg = filters.UpdateType.MESSAGE  # ignore edits (incl. live-location updates)
    app.add_handler(TypeHandler(Update, handlers.guard), group=-1)
    app.add_handler(CommandHandler(["start", "help"], handlers.on_help, filters=allowed))
    app.add_handler(CommandHandler("status", handlers.on_status, filters=allowed))
    app.add_handler(CommandHandler("retry", handlers.on_retry, filters=allowed))
    app.add_handler(CommandHandler("cancel", handlers.on_cancel, filters=allowed))
    app.add_handler(CommandHandler("ask", handlers.on_ask, filters=allowed & new_msg))
    app.add_handler(CommandHandler("log", handlers.on_log, filters=allowed & new_msg))
    app.add_handler(CommandHandler("forget", handlers.on_forget, filters=allowed))
    app.add_handler(CommandHandler("go", handlers.on_go, filters=allowed & new_msg))
    app.add_handler(MessageHandler(allowed & new_msg & filters.LOCATION, handlers.on_location))
    app.add_handler(MessageHandler(
        allowed & new_msg & (filters.PHOTO | filters.Document.IMAGE), handlers.on_photo))
    app.add_handler(MessageHandler(
        allowed & new_msg & filters.TEXT & ~filters.COMMAND, handlers.on_text))
    app.add_error_handler(handlers.on_error)
    return app


def run(core: Optional[CaptureBot] = None, env: Optional[dict] = None) -> None:
    """Start long polling (blocks until Ctrl-C)."""
    from telegram import Update

    token, allowed = load_settings(env)
    setup_logging(token)
    if core is None:
        from pipeline.pal.conversation import Pal

        core = CaptureBot(pal=Pal())
    handlers = TelegramHandlers(core, allowed)
    app = build_application(token, handlers)
    log.info("Fishing-log bot polling; allowed chat ids: %s; merge window %s",
             sorted(allowed), handlers.core.merge_window)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


def whoami(token: str, timeout: int = 60) -> list[tuple[int, str]]:
    """Wait for messages to the bot and return (chat id, name) pairs.

    Uses getUpdates directly, so it must run while the bot itself is stopped.
    """
    import requests

    resp = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                        params={"timeout": timeout}, timeout=timeout + 10)
    try:
        data = resp.json()
    except ValueError:
        raise ConfigError(f"Telegram returned HTTP {resp.status_code}")
    if not data.get("ok"):
        raise ConfigError(f"Telegram error: {data.get('description', 'unknown')}")
    seen: dict[int, str] = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            seen[chat["id"]] = chat.get("username") or chat.get("first_name") or chat.get("title") or ""
    return list(seen.items())
