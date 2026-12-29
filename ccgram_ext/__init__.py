"""ccgram-ext: out-of-tree ccgram extensions (see ccgram docs/extension-seam.md).

Features: reaction-triggered actions; topic identity icons; simple topic names;
the /backlog Telegram Mini App view.

Loaded by ccgram's extension seam via the ``ccgram.extensions`` entry
point group. Presence in the environment + a ``[reactions]`` table in
``~/.ccgram/toolbar.toml`` = active; either missing = inert.
"""

from __future__ import annotations

import structlog
from telegram.ext import CommandHandler, MessageReactionHandler

from .icons import icons_command, on_topic_bound
from .naming import handler as names_handler
from .naming import on_topic_bound as on_topic_bound_name
from .reactions import handle_reaction_update, on_message_delivered
from .telegram_miniapp_backlog import backlog_command, register_routes

logger = structlog.get_logger()


def register(api) -> None:
    """Extension entry point: reactions, topic icons, names, the backlog view."""
    api.on("message.delivered", on_message_delivered)
    api.register_ptb_handler(
        MessageReactionHandler(handle_reaction_update), "message_reaction"
    )
    api.on("topic.bound", on_topic_bound)
    api.on("topic.bound", on_topic_bound_name)
    api.register_ptb_handler(names_handler(), "message")
    api.register_ptb_handler(CommandHandler("icons", icons_command), "message")
    api.register_ptb_handler(CommandHandler("backlog", backlog_command), "message")
    if hasattr(api, "register_miniapp_routes"):
        api.register_miniapp_routes(register_routes)
    else:
        logger.warning("ccgram-ext: core has no miniapp seam, /backlog page disabled")
    logger.info("ccgram-ext: reactions + topic icons + names + backlog registered")
