"""Behavioral tests for the Telegram Mini App backlog view."""

from __future__ import annotations

import hashlib
import hmac
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from ccgram.extensions import MiniappContext
from ccgram.miniapp.auth import authorize_api_request, sign_token, verify_token
from telegram.ext import CommandHandler

import ccgram_ext
import ccgram_ext.telegram_miniapp_backlog as M

BOT_TOKEN = "123456:TEST-bot-token-for-miniapp"
WINDOW_ID = "@1"
USER_ID = 42
SAMPLE = Path(__file__).parent / "fixtures" / "sample"


def make_init_data(*, bot_token: str, user_id: int) -> str:
    """Signed Telegram WebApp initData, as in ccgram's tests/ccgram/miniapp/_helpers.py."""
    params = {
        "auth_date": str(int(time.time())),
        "user": f'{{"id":{int(user_id)},"first_name":"Test"}}',
        "query_id": "AAH",
    }
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    return urlencode({**params, "hash": h})


class _RecordingLogger:
    def __init__(self):
        self.warnings = []
        self.exceptions = []

    def warning(self, event, **kw):
        self.warnings.append(event)

    def info(self, event, **kw):
        pass

    def exception(self, event, **kw):
        self.exceptions.append(kw.get("window_id"))


@pytest.fixture
def token():
    return sign_token(bot_token=BOT_TOKEN, window_id=WINDOW_ID, user_id=USER_ID)


@pytest.fixture
def init_data():
    return make_init_data(bot_token=BOT_TOKEN, user_id=USER_ID)


@pytest.fixture
def init_data_other_user():
    return make_init_data(bot_token=BOT_TOKEN, user_id=USER_ID + 1)


@pytest.fixture
def cwds():
    return {}


@pytest.fixture
def cwd_is(cwds):
    def set_cwd(path):
        cwds[WINDOW_ID] = str(path)

    return set_cwd


@pytest.fixture
async def client(cwds):
    ctx = MiniappContext(
        verify_token=lambda t: verify_token(t, bot_token=BOT_TOKEN),
        authorize=lambda t, i: authorize_api_request(
            bot_token=BOT_TOKEN, token=t, init_data=i
        ),
        window_cwd=cwds.get,
    )
    app = web.Application()
    M.register_routes(app, ctx)
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_shell_valid_token_has_adapter_and_no_data(client, token):
    r = await client.get(f"/backlog/{token}")
    body = await r.text()
    assert (
        r.status == 200 and "telegram-web-app.js" in body and 'id="bg-data"' not in body
    )
    assert f"/api/backlog/{token}" in body
    assert "BacklogGlanceConfig" in body


async def test_shell_bad_token_403(client):
    assert (await client.get("/backlog/nope")).status == 403


async def test_data_requires_init_data(client, token, cwd_is):
    cwd_is(SAMPLE)
    assert (await client.get(f"/api/backlog/{token}")).status == 403


async def test_data_wrong_user_403(client, token, init_data_other_user, cwd_is):
    cwd_is(SAMPLE)
    r = await client.get(
        f"/api/backlog/{token}", headers={"X-Telegram-Init-Data": init_data_other_user}
    )
    assert r.status == 403


async def test_data_from_subdirectory(client, token, init_data, cwd_is):
    cwd_is(SAMPLE / "src" / "deep")
    r = await client.get(
        f"/api/backlog/{token}", headers={"X-Telegram-Init-Data": init_data}
    )
    assert r.status == 200 and (await r.json())["project_name"] == "sample"
    assert r.headers["Cache-Control"] == "no-store"


async def test_data_no_backlog(client, token, init_data, cwd_is, tmp_path):
    cwd_is(tmp_path)
    r = await client.get(
        f"/api/backlog/{token}", headers={"X-Telegram-Init-Data": init_data}
    )
    assert await r.json() == {"backlog": None}


async def test_data_unknown_window_is_null(client, token, init_data):
    r = await client.get(
        f"/api/backlog/{token}", headers={"X-Telegram-Init-Data": init_data}
    )
    assert r.status == 200 and await r.json() == {"backlog": None}


async def test_data_broken_config_is_null(client, token, init_data, cwd_is, tmp_path):
    (tmp_path / "backlog").mkdir()
    (tmp_path / "backlog" / "config.yml").write_text("- not a mapping\n")
    cwd_is(tmp_path)
    r = await client.get(
        f"/api/backlog/{token}", headers={"X-Telegram-Init-Data": init_data}
    )
    assert r.status == 200 and await r.json() == {"backlog": None}


async def test_data_relative_cwd_is_null(client, token, init_data, cwd_is, monkeypatch):
    monkeypatch.chdir(SAMPLE / "src")  # "." would find the sample backlog
    cwd_is(".")
    r = await client.get(
        f"/api/backlog/{token}", headers={"X-Telegram-Init-Data": init_data}
    )
    assert r.status == 200 and await r.json() == {"backlog": None}


async def test_data_load_failure_is_a_bare_500(
    client, token, init_data, cwd_is, monkeypatch
):
    def boom(backlog_dir):
        raise RuntimeError(f"cannot read {backlog_dir}")

    log = _RecordingLogger()
    monkeypatch.setattr(M, "load", boom)
    monkeypatch.setattr(M, "logger", log)
    cwd_is(SAMPLE)
    r = await client.get(
        f"/api/backlog/{token}", headers={"X-Telegram-Init-Data": init_data}
    )
    body = await r.text()
    assert r.status == 500 and body == "the backlog could not be loaded"
    assert "sample" not in body and str(SAMPLE) not in body
    assert log.exceptions == [WINDOW_ID]


async def test_request_cannot_choose_the_path(
    client, token, init_data, cwd_is, tmp_path
):
    cwd_is(tmp_path)
    r = await client.get(
        f"/api/backlog/{token}?dir={SAMPLE}",
        headers={"X-Telegram-Init-Data": init_data},
    )
    assert await r.json() == {"backlog": None}


class _NoSendBot:
    async def send_message(self, **kw):  # pragma: no cover
        raise AssertionError("no private message expected")


class _RecordingBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=1)


@pytest.fixture
def command_env(monkeypatch):
    replies = []

    async def fake_reply(message, text, **kw):
        replies.append(text)

    cwds = {}
    monkeypatch.setattr(
        M,
        "config",
        SimpleNamespace(
            is_user_allowed=lambda uid: uid == USER_ID,
            miniapp_base_url="https://miniapp.example/",
            telegram_bot_token=BOT_TOKEN,
        ),
    )
    monkeypatch.setattr(M, "safe_reply", fake_reply)
    monkeypatch.setattr(
        M.session_query, "resolve_window_for_topic", lambda u, t, c: WINDOW_ID
    )
    monkeypatch.setattr(
        M.window_query,
        "view_window",
        lambda w: SimpleNamespace(cwd=cwds[w]) if w in cwds else None,
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=USER_ID),
        effective_chat=SimpleNamespace(id=-100),
        message=SimpleNamespace(message_thread_id=7),
    )
    return SimpleNamespace(replies=replies, cwds=cwds, update=update)


async def test_command_without_backlog_replies_in_topic(command_env, tmp_path):
    command_env.cwds[WINDOW_ID] = str(tmp_path)
    await M.backlog_command(command_env.update, SimpleNamespace(bot=_NoSendBot()))
    assert command_env.replies == ["This project has no backlog."]


async def test_command_with_empty_cwd_replies_in_topic(command_env):
    command_env.cwds[WINDOW_ID] = ""
    await M.backlog_command(command_env.update, SimpleNamespace(bot=_NoSendBot()))
    assert command_env.replies == ["This project has no backlog."]


async def test_command_with_relative_cwd_replies_in_topic(command_env, monkeypatch):
    monkeypatch.chdir(SAMPLE / "src")  # "." would find the sample backlog
    command_env.cwds[WINDOW_ID] = "."
    await M.backlog_command(command_env.update, SimpleNamespace(bot=_NoSendBot()))
    assert command_env.replies == ["This project has no backlog."]


async def test_command_with_backlog_sends_private_button(command_env):
    command_env.cwds[WINDOW_ID] = str(SAMPLE / "src")
    bot = _RecordingBot()
    await M.backlog_command(command_env.update, SimpleNamespace(bot=bot))
    assert command_env.replies == []
    [sent] = bot.sent
    assert sent["chat_id"] == USER_ID
    assert sent["text"] == "Open the backlog for this session:"
    [[button]] = sent["reply_markup"].inline_keyboard
    assert button.text == "Backlog"
    assert button.web_app.url.startswith("https://miniapp.example/backlog/")


def test_button_absent_without_base_url(monkeypatch):
    monkeypatch.setattr(
        M, "config", SimpleNamespace(miniapp_base_url="", telegram_bot_token=BOT_TOKEN)
    )
    assert M.build_backlog_button(WINDOW_ID, USER_ID) is None


def test_register_survives_an_older_core(monkeypatch):
    log = _RecordingLogger()
    monkeypatch.setattr(ccgram_ext, "logger", log)
    handlers = []
    api = SimpleNamespace(
        on=lambda *a: None, register_ptb_handler=lambda h, t: handlers.append(h)
    )
    ccgram_ext.register(api)  # must not raise
    assert any(
        isinstance(h, CommandHandler) and "backlog" in h.commands for h in handlers
    )
    assert len(log.warnings) == 1 and "miniapp seam" in log.warnings[0]


def test_register_adds_routes_on_a_seam_core():
    registrars = []
    api = SimpleNamespace(
        on=lambda *a: None,
        register_ptb_handler=lambda *a: None,
        register_miniapp_routes=registrars.append,
    )
    ccgram_ext.register(api)
    assert registrars == [M.register_routes]
