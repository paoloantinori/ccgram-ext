"""Telegram Mini App view of the session project's Backlog.md (read-only).

``/backlog`` in a bound topic DMs a WebApp button, as core's ``/dashboard``
does. The page comes from the messenger-neutral ``backlog-glance`` engine;
everything Telegram-specific (the command, the routes, the initData check,
the WebApp adapter script) lives here.

Two routes on the core Mini App server: the shell page checks the path
token only and carries no project data; the data route also requires
initData matching the token's user, and serves only the backlog found from
the window's working directory, never a path taken from the request.
"""

from __future__ import annotations

import asyncio
import os
from importlib.resources import files
from typing import TYPE_CHECKING

import structlog
from aiohttp import web
from backlog_glance.loader import BacklogConfigError, find_backlog, load
from backlog_glance.page import render
from ccgram import session_query, window_query
from ccgram.config import config
from ccgram.handlers.messaging_pipeline.message_sender import safe_reply
from ccgram.miniapp.auth import InvalidTokenError, sign_token
from ccgram.telegram_client import PTBTelegramClient
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.error import Forbidden, TelegramError

if TYPE_CHECKING:
    from ccgram.extensions import MiniappContext
    from telegram.ext import ContextTypes

logger = structlog.get_logger()

BACKLOG_PATH = "/backlog/{token}"
BACKLOG_API_PATH = "/api/backlog/{token}"
INIT_DATA_HEADER = "X-Telegram-Init-Data"
TELEGRAM_SCRIPT = '<script src="https://telegram.org/js/telegram-web-app.js"></script>'
NO_BACKLOG = {"backlog": None}


def build_backlog_button(window_id: str, user_id: int) -> InlineKeyboardButton | None:
    """Return the Backlog WebApp button, or None when the Mini App is disabled."""
    base_url = config.miniapp_base_url
    if not base_url:
        return None
    token = sign_token(
        bot_token=config.telegram_bot_token, window_id=window_id, user_id=user_id
    )
    url = f"{base_url.rstrip('/')}{BACKLOG_PATH.format(token=token)}"
    return InlineKeyboardButton("Backlog", web_app=WebAppInfo(url=url))


def _servable(cwd: str | None) -> str | None:
    """Return ``cwd`` only when it is absolute.

    A blank or relative cwd would resolve against the bridge's own working
    directory and could serve an unrelated backlog: nothing to serve.
    """
    return cwd if cwd and os.path.isabs(cwd) else None


def _window_cwd(window_id: str) -> str | None:
    view = window_query.view_window(window_id)
    return _servable(view.cwd if view is not None else None)


async def backlog_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """DM the current bound topic's backlog button to its authorized user."""
    user = update.effective_user
    message = update.message
    chat = update.effective_chat
    if not user or not config.is_user_allowed(user.id) or message is None:
        return

    thread_id = message.message_thread_id
    if chat is None or thread_id is None:
        await safe_reply(message, "❌ Use /backlog inside a bound forum topic.")
        return

    window_id = session_query.resolve_window_for_topic(user.id, thread_id, chat.id)
    if window_id is None:
        await safe_reply(message, "❌ This topic is not bound to any session.")
        return

    button = build_backlog_button(window_id, user.id)
    if button is None:
        await safe_reply(message, "❌ The Mini App backlog is disabled.")
        return

    cwd = _window_cwd(window_id)
    if cwd is None or await asyncio.to_thread(find_backlog, cwd) is None:
        await safe_reply(message, "This project has no backlog.")
        return

    client = PTBTelegramClient(context.bot)
    try:
        await client.send_message(
            chat_id=user.id,
            text="Open the backlog for this session:",
            reply_markup=InlineKeyboardMarkup([[button]]),
        )
    except Forbidden:
        await safe_reply(
            message,
            "❌ I can't message you privately yet. Start a private chat with me "
            "using /start, then retry /backlog.",
        )
    except TelegramError:
        await safe_reply(message, "❌ The backlog send failed. Please retry /backlog.")


def _backlog_data(cwd: str) -> dict:
    backlog_dir = find_backlog(cwd)
    if backlog_dir is None:
        return NO_BACKLOG
    try:
        return load(backlog_dir).to_dict()
    except BacklogConfigError as exc:
        logger.warning("backlog config unreadable", error=str(exc))
        return NO_BACKLOG


def register_routes(app: web.Application, ctx: MiniappContext) -> None:
    """Add the shell and data routes to the Mini App server."""
    # Everything that can fail runs before the first route is added.
    adapter = (
        files(__package__) / "assets" / "telegram_miniapp_backlog_adapter.js"
    ).read_text(encoding="utf-8")
    head_extra = f"{TELEGRAM_SCRIPT}\n<script>{adapter}</script>"

    async def shell(request: web.Request) -> web.Response:
        token = request.match_info["token"]
        try:
            ctx.verify_token(token)
        except InvalidTokenError:
            return web.Response(status=403, text="invalid or expired token")
        page = render(
            data_url=BACKLOG_API_PATH.format(token=token), head_extra=head_extra
        )
        return web.Response(text=page, content_type="text/html")

    async def data(request: web.Request) -> web.Response:
        token = request.match_info["token"]
        try:
            payload = ctx.authorize(
                token, request.headers.get(INIT_DATA_HEADER) or None
            )
        except InvalidTokenError:
            return web.Response(status=403, text="invalid or expired token")
        cwd = _servable(ctx.window_cwd(payload.window_id))
        try:
            body = await asyncio.to_thread(_backlog_data, cwd) if cwd else NO_BACKLOG
        except Exception:  # logged here; the body never carries a path
            logger.exception("backlog load failed", window_id=payload.window_id)
            return web.Response(status=500, text="the backlog could not be loaded")
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    app.router.add_get(BACKLOG_PATH, shell)
    app.router.add_get(BACKLOG_API_PATH, data)
