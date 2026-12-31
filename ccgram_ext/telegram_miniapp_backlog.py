"""Telegram Mini App view of the session project's Backlog.md (read-only).

``/backlog`` in a bound topic replies in that topic with a button carrying a
direct link to the bot's Main Mini App (``t.me/<bot>?startapp=<code>``), which
Telegram opens over the topic itself. A ``web_app`` button would have to go
to the private chat: the Bot API allows those only there. The bot's Main Mini
App must be set in BotFather to ``<miniapp base url>/backlog/launch``.

The link carries a short random code, not the signed token: ``startapp``
takes only letters, digits, ``_`` and ``-``, with a length limit Telegram
does not document, while the token is about 200 characters with a dot. The
code maps to the token in memory for the token's lifetime, so a bridge
restart retires every outstanding link.

Two routes on the core Mini App server: the launch page carries no project
data; the data route requires a known code and initData matching the user
the token was minted for, and serves only the backlog found from the
window's working directory, never a path taken from the request.

The page comes from the messenger-neutral ``backlog-glance`` engine;
everything Telegram-specific (the command, the routes, the initData check,
the WebApp adapter script) lives here.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from importlib.resources import files
from typing import TYPE_CHECKING

import structlog
from aiohttp import web
from backlog_glance.loader import BacklogConfigError, find_backlog, load
from backlog_glance.page import render
from ccgram import session_query, window_query
from ccgram.config import config
from ccgram.handlers.messaging_pipeline.message_sender import safe_reply
from ccgram.miniapp.auth import DEFAULT_TOKEN_TTL, InvalidTokenError, sign_token
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update

if TYPE_CHECKING:
    from ccgram.extensions import MiniappContext
    from telegram.ext import ContextTypes

logger = structlog.get_logger()

LAUNCH_PATH = "/backlog/launch"
LAUNCH_API_PREFIX = "/api/backlog/launch/"
INIT_DATA_HEADER = "X-Telegram-Init-Data"
TELEGRAM_SCRIPT = '<script src="https://telegram.org/js/telegram-web-app.js"></script>'
NO_BACKLOG = {"backlog": None}


# code -> (signed token, expiry as epoch seconds). The expiry only drives the
# pruning: the token carries its own, which ctx.authorize enforces.
_launch_codes: dict[str, tuple[str, float]] = {}


def issue_launch_code(token: str, now: float | None = None) -> str:
    """Store ``token`` under a new short code and drop the expired ones."""
    now = time.time() if now is None else now
    for stale in [c for c, (_, exp) in _launch_codes.items() if exp <= now]:
        del _launch_codes[stale]
    code = secrets.token_urlsafe(16)  # 22 characters from A-Z a-z 0-9 _ -
    _launch_codes[code] = (token, now + DEFAULT_TOKEN_TTL)
    return code


def build_backlog_link(window_id: str, user_id: int, bot_username: str) -> str | None:
    """Return the direct link that opens the backlog, or None when the Mini App is disabled."""
    if not config.miniapp_base_url:
        return None
    token = sign_token(
        bot_token=config.telegram_bot_token, window_id=window_id, user_id=user_id
    )
    return f"https://t.me/{bot_username}?startapp={issue_launch_code(token)}"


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
    """Reply in the bound topic with a button that opens its project's backlog."""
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

    cwd = _window_cwd(window_id)
    if cwd is None or await asyncio.to_thread(find_backlog, cwd) is None:
        await safe_reply(message, "This project has no backlog.")
        return

    # Last, so a link code is minted only for a reply that carries it.
    link = build_backlog_link(window_id, user.id, context.bot.username)
    if link is None:
        await safe_reply(message, "❌ The Mini App backlog is disabled.")
        return

    button = InlineKeyboardButton("Open the backlog", url=link)
    await safe_reply(
        message,
        "Backlog of this session (the link works for an hour):",
        reply_markup=InlineKeyboardMarkup([[button]]),
    )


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
    """Add the launch and data routes to the Mini App server."""
    # Everything that can fail runs before the first route is added.
    adapter = (
        files(__package__) / "assets" / "telegram_miniapp_backlog_adapter.js"
    ).read_text(encoding="utf-8")
    head_extra = f"{TELEGRAM_SCRIPT}\n<script>{adapter}</script>"

    # Empty for the adapter to complete with the start parameter in the browser.
    launch_page = render(data_url=LAUNCH_API_PREFIX, head_extra=head_extra)

    async def launch(request: web.Request) -> web.Response:
        return web.Response(
            text=launch_page,
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def data(request: web.Request) -> web.Response:
        entry = _launch_codes.get(request.match_info["code"])
        if entry is None:
            return web.Response(status=403, text="invalid or expired link")
        try:
            payload = ctx.authorize(
                entry[0], request.headers.get(INIT_DATA_HEADER) or None
            )
        except InvalidTokenError:
            return web.Response(status=403, text="invalid or expired link")
        cwd = _servable(ctx.window_cwd(payload.window_id))
        try:
            body = await asyncio.to_thread(_backlog_data, cwd) if cwd else NO_BACKLOG
        except Exception:  # logged here; the body never carries a path
            logger.exception("backlog load failed", window_id=payload.window_id)
            return web.Response(status=500, text="the backlog could not be loaded")
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    app.router.add_get(LAUNCH_PATH, launch)
    # An empty code still reaches the handler, which refuses it with 403.
    app.router.add_get(LAUNCH_API_PREFIX + "{code:[^/]*}", data)
