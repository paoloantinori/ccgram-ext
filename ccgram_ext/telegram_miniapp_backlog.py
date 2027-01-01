"""Telegram Mini App view of the session project's Backlog.md (read-only).

``/backlog`` in a bound topic replies in that topic with a button carrying a
direct link to the bot's Main Mini App (``t.me/<bot>?startapp=<code>``), which
Telegram opens over the topic itself. A ``web_app`` button would have to go
to the private chat: the Bot API allows those only there. The bot's Main Mini
App must be set in BotFather to ``<miniapp base url>/backlog/launch``.

The link carries the signed token itself. ``startapp`` takes at most 512
characters (Bot API 6.8) from ``A-Z a-z 0-9 _ -``, and the token's two
base64url parts are exactly that alphabet except for the dot between them:
the link holds ``base64url(body) + base64url(signature)``, and the dot comes
back by length on arrival (the HMAC signature covers a fixed number of
characters). Nothing is held in memory for a link to work, so it stays valid
for its hour across bridge restarts.

Two routes on the core Mini App server: the launch page carries no project
data; the data route requires a valid token and initData matching the user
the token was minted for, and serves only the backlog found from the
window's working directory, never a path taken from the request.

The page comes from the messenger-neutral ``backlog-glance`` engine;
everything Telegram-specific (the command, the routes, the initData check,
the WebApp adapter script) lives here.
"""

from __future__ import annotations

import asyncio
import os
import re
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
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update

if TYPE_CHECKING:
    from ccgram.extensions import MiniappContext
    from telegram.ext import ContextTypes

logger = structlog.get_logger()

LAUNCH_PATH = "/backlog/launch"
LAUNCH_API_PREFIX = "/api/backlog/launch/"
INIT_DATA_HEADER = "X-Telegram-Init-Data"
TELEGRAM_SCRIPT = '<script src="https://telegram.org/js/telegram-web-app.js"></script>'
# startapp's length cap, Bot API 6.8.
STARTAPP_MAX = 512
NO_BACKLOG = {"backlog": None}


# startapp may not carry a dot: the link holds body and signature
# concatenated, and the dot comes back at the signature's fixed length.
# Both are measured from the signer itself, so a core change of algorithm
# keeps them true. A token with a realistic window id stays near 130
# characters, far under startapp's cap (STARTAPP_MAX, Bot API 6.8).
try:
    _probe = sign_token(bot_token="startapp-probe", window_id="w", user_id=0)
except InvalidTokenError as exc:
    raise RuntimeError(
        f"ccgram-ext backlog: cannot probe the token signer: {exc}"
    ) from exc
_SIG_B64_LEN = len(_probe.partition(".")[2])


def startapp_code(token: str) -> str:
    """The token as the link carries it: body and signature, no dot."""
    body, _, sig = token.partition(".")
    return body + sig


if not re.fullmatch(r"[A-Za-z0-9_-]+", startapp_code(_probe)):
    # A raise, not an assert: it must survive python -O. A core token format
    # that no longer recodes into startapp's alphabet has to stop the boot,
    # or every link dies silently on the phone.
    raise RuntimeError(
        "ccgram token format no longer fits startapp (dot or foreign alphabet)"
    )


def _token_from_startapp(code: str) -> str:
    """Reinsert the dot at the fixed signature length."""
    return f"{code[:-_SIG_B64_LEN]}.{code[-_SIG_B64_LEN:]}"


def build_backlog_link(window_id: str, user_id: int, bot_username: str) -> str | None:
    """Return the direct link that opens the backlog, or None when the Mini App is disabled."""
    if not config.miniapp_base_url:
        return None
    token = sign_token(
        bot_token=config.telegram_bot_token, window_id=window_id, user_id=user_id
    )
    code = startapp_code(token)
    # Telegram refuses the whole button past startapp's cap; a mint that
    # outgrows it must fail here, loudly, not at send time.
    if len(code) > STARTAPP_MAX:
        raise RuntimeError(f"backlog startapp code too long: {len(code)}")
    return f"https://t.me/{bot_username}?startapp={code}"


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

    # Last, so a token is minted only for a reply that carries it.
    link = build_backlog_link(window_id, user.id, context.bot.username)
    if link is None:
        await safe_reply(message, "❌ The Mini App backlog is disabled.")
        return

    button = InlineKeyboardButton("Open the backlog", url=link)
    await safe_reply(
        message,
        "Backlog of this session (the link works for an hour, bridge restarts included):",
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
        try:
            payload = ctx.authorize(
                _token_from_startapp(request.match_info["code"]),
                request.headers.get(INIT_DATA_HEADER) or None,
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
