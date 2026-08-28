"""Multi-JID (multi-account) tests for the XMPP adapter.

The adapter runs one slixmpp client per configured JID. These tests cover
account construction from the three config surfaces, inbound routing (a reply
leaves from the JID the user talked to), and the guards that keep two of our
own accounts from answering each other or double-handling a MUC room.

Run: python -m pytest tests/test_multi_account.py -v
"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest.mock
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# -----------------------------------------------------------------
# Mock gateway / tools so adapter.py imports cleanly
# -----------------------------------------------------------------

gw_config = unittest.mock.MagicMock()
sys.modules["gateway"] = unittest.mock.MagicMock()
sys.modules["gateway.config"] = gw_config
gw_config.Platform = type("Platform", (), {"__init__": lambda self, *a, **k: None})
gw_config.PlatformConfig = type("PlatformConfig", (), {"__init__": lambda self, *a, **k: None})

sys.modules["gateway.platforms"] = unittest.mock.MagicMock()
gw_base = unittest.mock.MagicMock()
sys.modules["gateway.platforms.base"] = gw_base


class _FakeMessageEvent:
    def __init__(self, *, text="", message_type=None, source=None, raw_message=None,
                 message_id=None, reply_to_message_id=None, reply_to_text=None):
        self.text = text
        self.message_type = message_type
        self.source = source
        self.raw_message = raw_message
        self.message_id = message_id
        self.reply_to_message_id = reply_to_message_id
        self.reply_to_text = reply_to_text


gw_base.MessageEvent = _FakeMessageEvent
gw_base.MessageType = type("MessageType", (), {"TEXT": "text"})
gw_base.ProcessingOutcome = type("ProcessingOutcome", (), {"SUCCESS": 0, "FAILURE": 1, "CANCELLED": 2})
gw_base.SendResult = type("SendResult", (), {"__init__": lambda s, **kw: s.__dict__.update(kw) or None})

captured_handle_calls: list = []


async def _capture_handle_message(self, event):
    captured_handle_calls.append(event)


gw_base.BasePlatformAdapter = type("BasePlatformAdapter", (), {
    "__init__": lambda s, *a, **k: setattr(s, "config", a[0] if a else None) or None,
    "handle_message": _capture_handle_message,
    "build_source": lambda s, **kw: MagicMock(**kw),
    "_mark_disconnected": lambda s: None,
    "_mark_connected": lambda s: None,
    "fatal_error_message": lambda s: None,
})

sys.modules["gateway.platforms.models"] = unittest.mock.MagicMock()
sys.modules["gateway.util"] = unittest.mock.MagicMock()
sys.modules["tools"] = unittest.mock.MagicMock()
sys.modules["tools.clarify_gateway"] = unittest.mock.MagicMock()

if "adapter" in sys.modules:
    del sys.modules["adapter"]
for _key in list(sys.modules):
    if _key.startswith("adapter."):
        del sys.modules[_key]

import adapter  # noqa: E402

XMPP_ENV = [
    "XMPP_JID", "XMPP_PASSWORD", "XMPP_HOST", "XMPP_PORT", "XMPP_MUC_ROOMS",
    "XMPP_MUC_NICK", "XMPP_ALLOWED_USERS", "XMPP_ALLOW_ALL_USERS",
    "XMPP_OMEMO_ENABLED", "XMPP_OMEMO_STORAGE_PATH", "XMPP_ACCOUNTS",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Start (and leave) every test with a known-empty XMPP environment."""
    for name in list(os.environ):
        if name.startswith("XMPP_"):
            monkeypatch.delenv(name, raising=False)
    for name in XMPP_ENV:
        monkeypatch.delenv(name, raising=False)
    captured_handle_calls.clear()
    yield
    captured_handle_calls.clear()
    # _apply_yaml_config writes os.environ directly, which monkeypatch does not
    # roll back — clear it here so nothing leaks into other test modules.
    for name in list(os.environ):
        if name.startswith("XMPP_"):
            del os.environ[name]


class Config:
    def __init__(self, extra=None):
        self.extra = extra or {}


def _fake_client(bare: str) -> MagicMock:
    client = MagicMock()
    client.boundjid.bare = bare
    client.plugins = {}
    client.__getitem__ = lambda s, k: client.plugins.get(k)
    client.make_message = MagicMock(return_value=MagicMock())
    client.send_message = MagicMock(return_value=MagicMock())
    return client


def _wire(a, plugins=("xep_0085",)):
    """Give every account a fake connected client."""
    for account in a.accounts:
        account.client = _fake_client(account.bare)
        account.registered_plugins = set(plugins)
    return a


class _FakeJID(str):
    """A str that also exposes slixmpp's .bare / .resource attributes."""

    @property
    def bare(self):
        return self.split("/", 1)[0]

    @property
    def resource(self):
        return self.split("/", 1)[1] if "/" in self else ""


def _stanza(**fields):
    fields = dict(fields)
    if "from_jid" in fields:
        fields["from_jid"] = _FakeJID(fields["from_jid"])

    class _FakeStanza:
        def __getitem__(self, k):
            return fields.get(k, "")

        def get(self, k, default=None):
            return fields.get(k, default)

        def get_from(self):
            return fields.get("from_jid", "")

        def get_plugin(self, name, check=False):
            return fields.get(f"plugin_{name}")
    return _FakeStanza()


# -----------------------------------------------------------------
# Account construction
# -----------------------------------------------------------------

def test_single_jid_config_yields_one_account():
    a = adapter.XmppAdapter(Config({"jid": "bot@example.org", "password": "pw"}))
    assert len(a.accounts) == 1
    assert a.accounts[0].primary is True
    assert a.accounts[0].bare == "bot@example.org"
    # The pre-multi-JID attributes still describe the primary account.
    assert a.client is None
    assert a._self_bare == "bot@example.org"


def test_extra_accounts_from_yaml_extra():
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org",
        "password": "pw",
        "accounts": [
            {"jid": "mom-bot@example.org", "password": "pw2"},
            {"jid": "dad-bot@example.org", "password": "pw3",
             "muc_rooms": ["team@conference.example.org"], "muc_nick": "dad"},
        ],
    }))
    assert [acc.bare for acc in a.accounts] == [
        "bot@example.org", "mom-bot@example.org", "dad-bot@example.org",
    ]
    assert a.accounts[2].muc_rooms[0].room == "team@conference.example.org"
    assert a.accounts[2].muc_rooms[0].nick == "dad"


def test_extra_accounts_from_json_env(monkeypatch):
    monkeypatch.setenv("XMPP_JID", "bot@example.org")
    monkeypatch.setenv("XMPP_PASSWORD", "pw")
    monkeypatch.setenv("XMPP_ACCOUNTS", json.dumps([
        {"jid": "second@example.org", "password": "pw2"},
    ]))
    a = adapter.XmppAdapter(Config())
    assert [acc.bare for acc in a.accounts] == ["bot@example.org", "second@example.org"]


def test_extra_accounts_from_numbered_env(monkeypatch):
    monkeypatch.setenv("XMPP_JID", "bot@example.org")
    monkeypatch.setenv("XMPP_PASSWORD", "pw")
    monkeypatch.setenv("XMPP_JID_2", "second@example.org")
    monkeypatch.setenv("XMPP_PASSWORD_2", "pw2")
    monkeypatch.setenv("XMPP_MUC_ROOMS_2", "room@conference.example.org")
    monkeypatch.setenv("XMPP_JID_3", "third@example.org")
    monkeypatch.setenv("XMPP_PASSWORD_3", "pw3")
    a = adapter.XmppAdapter(Config())
    assert [acc.bare for acc in a.accounts] == [
        "bot@example.org", "second@example.org", "third@example.org",
    ]
    assert a.accounts[1].muc_rooms[0].room == "room@conference.example.org"


def test_malformed_json_accounts_are_ignored(monkeypatch):
    monkeypatch.setenv("XMPP_ACCOUNTS", "not json at all")
    a = adapter.XmppAdapter(Config({"jid": "bot@example.org", "password": "pw"}))
    assert len(a.accounts) == 1


def test_incomplete_and_duplicate_accounts_are_skipped():
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org",
        "password": "pw",
        "accounts": [
            {"jid": "nopassword@example.org"},
            {"password": "orphan"},
            {"jid": "bot@example.org", "password": "pw"},      # duplicate of primary
            {"jid": "good@example.org", "password": "pw2"},
        ],
    }))
    assert [acc.bare for acc in a.accounts] == ["bot@example.org", "good@example.org"]


def test_extra_account_defaults_nick_to_localpart():
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw", "muc_nick": "hermes",
        "accounts": [{"jid": "mom-bot@example.org", "password": "pw2"}],
    }))
    # A shared "hermes" nick would collide if both accounts joined one room.
    assert a.accounts[0].muc_nick == "hermes"
    assert a.accounts[1].muc_nick == "mom-bot"


def test_each_account_gets_its_own_omemo_storage(tmp_path):
    base = tmp_path / "xmpp_omemo.json"
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "omemo_storage_path": str(base),
        "accounts": [
            {"jid": "second@example.org", "password": "pw2"},
            {"jid": "third@example.org", "password": "pw3",
             "omemo_storage_path": str(tmp_path / "explicit.json")},
        ],
    }))
    paths = [acc.omemo_storage_path for acc in a.accounts]
    # OMEMO identities are per-JID; sharing one file would clobber them.
    assert len(set(paths)) == 3
    assert paths[0] == str(base)
    assert "second_example_org" in paths[1]
    assert paths[2] == str(tmp_path / "explicit.json")


def test_per_account_allow_list_overrides_global():
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "allowed_users": "sam@example.org",
        "accounts": [{"jid": "mom-bot@example.org", "password": "pw2",
                      "allowed_users": ["mom@example.org"]}],
    }))
    primary, mom = a.accounts
    assert primary.allowed_users == {"sam@example.org"}
    assert mom.allowed_users == {"mom@example.org"}
    assert a._is_authorized(chat_type="dm", chat_id="mom@example.org",
                            user_jid="mom@example.org", account=mom) is True
    assert a._is_authorized(chat_type="dm", chat_id="mom@example.org",
                            user_jid="mom@example.org", account=primary) is False


# -----------------------------------------------------------------
# Routing
# -----------------------------------------------------------------

@pytest.fixture
def two_accounts():
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "allow_all_users": "true",
        "accounts": [{"jid": "second@example.org", "password": "pw2"}],
    }))
    return _wire(a)


@pytest.mark.asyncio
async def test_reply_goes_out_from_the_account_that_received_it(two_accounts):
    a = two_accounts
    primary, second = a.accounts

    await a._on_message(_stanza(type="chat", body="hi", from_jid="user@example.org", id="m1"), second)
    assert len(captured_handle_calls) == 1

    result = await a.send(chat_id="user@example.org", content="pong")
    assert result.success is True
    second.client.make_message.assert_called_once()
    primary.client.make_message.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_chat_falls_back_to_primary_account(two_accounts):
    a = two_accounts
    await a.send(chat_id="stranger@example.org", content="hello")
    a.accounts[0].client.make_message.assert_called_once()
    a.accounts[1].client.make_message.assert_not_called()


@pytest.mark.asyncio
async def test_explicit_account_prefix_selects_the_sender(two_accounts):
    a = two_accounts
    result = await a.send(chat_id="second@example.org::user@example.org", content="cron says hi")
    assert result.success is True
    a.accounts[1].client.make_message.assert_called_once()
    # The prefix is stripped before the stanza is addressed.
    assert a.accounts[1].client.make_message.call_args.kwargs["mto"] == "user@example.org"
    a.accounts[0].client.make_message.assert_not_called()


@pytest.mark.asyncio
async def test_metadata_can_select_the_sending_account(two_accounts):
    a = two_accounts
    await a.send(chat_id="user@example.org", content="hi",
                 metadata={"xmpp_account": "second@example.org"})
    a.accounts[1].client.make_message.assert_called_once()


def test_resolve_prefers_the_only_account_allow_listing_the_user():
    a = _wire(adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "accounts": [{"jid": "mom-bot@example.org", "password": "pw2",
                      "allowed_users": ["mom@example.org"]}],
    })))
    account, chat_id = a._resolve("mom@example.org")
    assert account.bare == "mom-bot@example.org"
    assert chat_id == "mom@example.org"


@pytest.mark.asyncio
async def test_typing_indicator_follows_the_route(two_accounts):
    a = two_accounts
    await a._on_message(_stanza(type="chat", body="hi", from_jid="user@example.org"), a.accounts[1])
    await a.send_typing("user@example.org")
    a.accounts[1].client.make_message.assert_called_once()
    a.accounts[0].client.make_message.assert_not_called()


# -----------------------------------------------------------------
# Guards against self-talk and double handling
# -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_message_from_our_other_account_is_ignored(two_accounts):
    a = two_accounts
    # Without this guard two Hermes JIDs would answer each other forever.
    await a._on_message(
        _stanza(type="chat", body="hello there", from_jid="second@example.org"),
        a.accounts[0],
    )
    assert captured_handle_calls == []


@pytest.mark.asyncio
async def test_muc_room_is_handled_by_exactly_one_account():
    a = _wire(adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "allow_all_users": "true",
        "muc_rooms": "team@conference.example.org",
        "accounts": [{"jid": "second@example.org", "password": "pw2",
                      "muc_rooms": ["team@conference.example.org"]}],
    })))
    primary, second = a.accounts
    assert a._muc_owner["team@conference.example.org"] == "bot@example.org"

    room_stanza = lambda: _stanza(
        type="groupchat", body="room hello",
        from_jid="team@conference.example.org/alice", id="g1",
    )
    await a._on_message(room_stanza(), primary)
    await a._on_message(room_stanza(), second)
    # Both clients see the stanza; only the owning account acts on it.
    assert len(captured_handle_calls) == 1


@pytest.mark.asyncio
async def test_muc_message_from_our_own_nick_is_ignored():
    a = _wire(adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "allow_all_users": "true",
        "muc_nick": "hermes",
        "muc_rooms": "team@conference.example.org/hermes",
    })))
    await a._on_message(
        _stanza(type="groupchat", body="echo",
                from_jid="team@conference.example.org/hermes"),
        a.accounts[0],
    )
    assert captured_handle_calls == []


def test_only_the_owning_account_joins_a_shared_room():
    a = _wire(adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "muc_rooms": "team@conference.example.org",
        "accounts": [{"jid": "second@example.org", "password": "pw2",
                      "muc_rooms": ["team@conference.example.org"]}],
    })))
    for account in a.accounts:
        account.client.plugin = {"xep_0045": MagicMock()}
        account.session_ready = asyncio.Event()
        account.registered_plugins = set()
        account.client.get_roster = unittest.mock.AsyncMock()
    asyncio.run(a._on_session_start(None, a.accounts[0]))
    asyncio.run(a._on_session_start(None, a.accounts[1]))
    a.accounts[0].client.plugin["xep_0045"].join_muc.assert_called_once()
    a.accounts[1].client.plugin["xep_0045"].join_muc.assert_not_called()


# -----------------------------------------------------------------
# Lifecycle
# -----------------------------------------------------------------

def test_handlers_are_bound_as_real_coroutine_functions():
    """slixmpp awaits a handler only when iscoroutinefunction() says so."""
    a = adapter.XmppAdapter(Config({"jid": "bot@example.org", "password": "pw"}))
    bound = adapter.XmppAdapter._bind(a._on_message, a.accounts[0])
    assert asyncio.iscoroutinefunction(bound)


@pytest.mark.asyncio
async def test_adapter_stays_up_while_one_account_connects(monkeypatch):
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "accounts": [{"jid": "broken@example.org", "password": "bad"}],
    }))
    fatal: list = []
    a._set_fatal_error = lambda *args, **kwargs: fatal.append(args)

    async def fake_connect(account):
        if account.bare == "broken@example.org":
            return ("xmpp_connect_failed", "nope", True)
        account.connected = True
        return None

    monkeypatch.setattr(a, "_connect_account", fake_connect)
    assert await a.connect() is True
    assert fatal == []


@pytest.mark.asyncio
async def test_connect_fails_only_when_every_account_fails(monkeypatch):
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "accounts": [{"jid": "broken@example.org", "password": "bad"}],
    }))
    fatal: list = []
    a._set_fatal_error = lambda *args, **kwargs: fatal.append(args)

    async def fake_connect(account):
        return ("xmpp_connect_failed", "nope", True)

    monkeypatch.setattr(a, "_connect_account", fake_connect)
    assert await a.connect() is False
    assert fatal and fatal[0][0] == "xmpp_connect_failed"
    assert "bot@example.org" in fatal[0][1]


@pytest.mark.asyncio
async def test_disconnect_tears_down_every_account(two_accounts):
    a = two_accounts
    clients = [acc.client for acc in a.accounts]
    await a.disconnect()
    for client in clients:
        client.disconnect.assert_called_once()
    assert all(acc.client is None for acc in a.accounts)


@pytest.mark.asyncio
async def test_adapter_marked_down_only_when_all_accounts_drop(two_accounts):
    a = two_accounts
    marks: list = []
    a._mark_disconnected = lambda: marks.append(True)
    for account in a.accounts:
        account.connected = True

    await a._on_disconnected(None, a.accounts[1])
    assert marks == []
    await a._on_disconnected(None, a.accounts[0])
    assert marks == [True]


# -----------------------------------------------------------------
# Config helpers
# -----------------------------------------------------------------

def test_validate_config_accepts_accounts_only(monkeypatch):
    monkeypatch.setenv("XMPP_ACCOUNTS", json.dumps([
        {"jid": "only@example.org", "password": "pw"},
    ]))
    assert adapter.validate_config(Config()) is True


def test_env_enablement_promotes_first_account_when_no_primary(monkeypatch):
    monkeypatch.setenv("XMPP_ACCOUNTS", json.dumps([
        {"jid": "first@example.org", "password": "pw1"},
        {"jid": "second@example.org", "password": "pw2"},
    ]))
    data = adapter._env_enablement()
    assert data["jid"] == "first@example.org"
    assert [a["jid"] for a in data["accounts"]] == ["second@example.org"]


def test_apply_yaml_config_exports_accounts_to_env(monkeypatch):
    extra = adapter._apply_yaml_config({}, {
        "jid": "bot@example.org",
        "password": "pw",
        "accounts": [
            {"jid": "second@example.org", "password": "pw2",
             "muc_rooms": ["a@conference.example.org", "b@conference.example.org"]},
        ],
    })
    assert extra["accounts"][0]["jid"] == "second@example.org"
    exported = json.loads(os.environ["XMPP_ACCOUNTS"])
    # List-valued keys are flattened so the env round-trip stays lossless.
    assert exported[0]["muc_rooms"] == "a@conference.example.org,b@conference.example.org"


def test_accounts_only_config_promotes_first_account(monkeypatch):
    """No XMPP_JID at all: the first configured account becomes the primary."""
    monkeypatch.setenv("XMPP_ACCOUNTS", json.dumps([
        {"jid": "first@example.org", "password": "pw1"},
        {"jid": "second@example.org", "password": "pw2"},
    ]))
    a = adapter.XmppAdapter(Config())
    assert [acc.bare for acc in a.accounts] == ["first@example.org", "second@example.org"]
    assert a.accounts[0].primary is True
    assert a.jid == "first@example.org"
    assert a._password == "pw1"


# -----------------------------------------------------------------
# Chat-id qualification
# -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_inbound_chat_id_is_qualified_per_account(two_accounts):
    """Two bots, one user: Hermes must see two conversations, not one."""
    a = two_accounts
    await a._on_message(_stanza(type="chat", body="to bot A", from_jid="sam@example.org", id="1"),
                        a.accounts[0])
    await a._on_message(_stanza(type="chat", body="to bot B", from_jid="sam@example.org", id="2"),
                        a.accounts[1])
    chat_ids = [e.source.chat_id for e in captured_handle_calls]
    assert chat_ids == [
        "bot@example.org::sam@example.org",
        "second@example.org::sam@example.org",
    ]
    # The user id stays a plain JID — only the chat id carries the account.
    assert captured_handle_calls[0].source.user_id == "sam@example.org"


@pytest.mark.asyncio
async def test_single_account_chat_ids_are_never_qualified():
    a = _wire(adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw", "allow_all_users": "true",
    })))
    await a._on_message(_stanza(type="chat", body="hi", from_jid="sam@example.org", id="1"),
                        a.accounts[0])
    assert captured_handle_calls[0].source.chat_id == "sam@example.org"


@pytest.mark.asyncio
async def test_reply_to_a_qualified_chat_id_round_trips(two_accounts):
    """The id Hermes got back must address the right account and peer."""
    a = two_accounts
    await a._on_message(_stanza(type="chat", body="hi", from_jid="sam@example.org", id="1"),
                        a.accounts[1])
    qualified = captured_handle_calls[0].source.chat_id

    result = await a.send(chat_id=qualified, content="pong")
    assert result.success is True
    a.accounts[1].client.make_message.assert_called_once()
    # The account prefix never reaches the wire.
    assert a.accounts[1].client.make_message.call_args.kwargs["mto"] == "sam@example.org"
    a.accounts[0].client.make_message.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_account_prefix_falls_back_to_routing(two_accounts):
    a = two_accounts
    result = await a.send(chat_id="ghost@example.org::user@example.org", content="hi")
    assert result.success is True
    # Unknown prefix is stripped and the target resolved normally.
    assert a.accounts[0].client.make_message.call_args.kwargs["mto"] == "user@example.org"


def test_qualified_ids_only_appear_with_several_accounts():
    single = adapter.XmppAdapter(Config({"jid": "bot@example.org", "password": "pw"}))
    assert single.multi_account is False
    assert single._qualified(single.accounts[0], "sam@example.org") == "sam@example.org"


# -----------------------------------------------------------------
# Inheritance from account #1
# -----------------------------------------------------------------

def test_extra_account_inherits_primary_settings():
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "host": "xmpp.example.org", "port": 5223,
        "allowed_users": "sam@example.org",
        "allow_all_users": "true",
        "omemo_enabled": False,
        "accounts": [{"jid": "second@example.org", "password": "pw2"}],
    }))
    second = a.accounts[1]
    assert second.host == "xmpp.example.org"
    assert second.port == 5223
    assert second.allowed_users == {"sam@example.org"}
    assert second.allow_all_users is True
    assert second.omemo_enabled is False
    # MUC rooms are never inherited — sharing a room has to be deliberate.
    assert second.muc_rooms == []


def test_extra_account_explicit_values_win():
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "host": "xmpp.example.org", "port": 5223, "allow_all_users": "true",
        "accounts": [{"jid": "second@other.org", "password": "pw2",
                      "host": "xmpp.other.org", "port": 5222,
                      "allow_all_users": False, "allowed_users": ["mom@other.org"]}],
    }))
    second = a.accounts[1]
    assert (second.host, second.port) == ("xmpp.other.org", 5222)
    assert second.allow_all_users is False
    assert second.allowed_users == {"mom@other.org"}


def test_account_password_can_come_from_an_env_var(monkeypatch):
    """config.yaml can name an env var instead of inlining the secret."""
    monkeypatch.setenv("SECOND_BOT_PASSWORD", "from-env")
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "accounts": [{"jid": "second@example.org", "password_env": "SECOND_BOT_PASSWORD"}],
    }))
    assert a.accounts[1].password == "from-env"


def test_account_with_unset_password_env_is_skipped(monkeypatch):
    monkeypatch.delenv("MISSING_PASSWORD", raising=False)
    a = adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "accounts": [{"jid": "second@example.org", "password_env": "MISSING_PASSWORD"}],
    }))
    assert len(a.accounts) == 1


def test_route_by_domain_before_falling_back_to_primary():
    a = _wire(adapter.XmppAdapter(Config({
        "jid": "bot@example.org", "password": "pw",
        "accounts": [{"jid": "bot@other.org", "password": "pw2"}],
    })))
    # Nobody has talked to this peer yet, but one account lives on its server.
    account, chat_id = a._resolve("stranger@other.org")
    assert account.bare == "bot@other.org"
    assert chat_id == "stranger@other.org"
    # Unknown domain still lands on account #1.
    assert a._resolve("stranger@elsewhere.org")[0].bare == "bot@example.org"


# -----------------------------------------------------------------
# Adapter-level attributes are views onto account #1
# -----------------------------------------------------------------

def test_single_account_attributes_are_views_on_account_one():
    a = adapter.XmppAdapter(Config({"jid": "bot@example.org", "password": "pw"}))
    account = a.accounts[0]
    a.muc_nick = "renamed"
    assert account.muc_nick == "renamed"
    account.allowed_users = {"sam@example.org"}
    assert a.allowed_users == {"sam@example.org"}
    a._self_bare = "other@example.org"
    # .bare is derived from .jid, so there is only ever one copy to update.
    assert account.jid == "other@example.org"
    assert a._self_bare == "other@example.org"
