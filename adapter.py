"""XMPP (Jabber) platform adapter.

Built on slixmpp. Connects to any XMPP server, supports 1:1 chats and MUC
groupchat, and uses XEP-0363 (HTTP File Upload) for attachments.

Encryption posture (ADR-0002): TLS-to-server is always on. When
`omemo_enabled` is true (the default) and slixmpp-omemo is installed,
outbound 1:1 and MUC private messages are encrypted with OMEMO where the
recipient has published device keys. Inbound OMEMO messages are decrypted
automatically.

Packaged as a third-party Hermes platform plugin.
"""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from slixmpp.clientxmpp import ClientXMPP
from slixmpp.jid import JID  # type: ignore[import-untyped]
from slixmpp.plugins import register_plugin  # type: ignore[import-untyped]
from slixmpp.stanza import Message  # type: ignore[import-untyped]

# ----------------------------------------------------------------
# slixmpp-omemo imports — guarded but present at runtime on this host
# ----------------------------------------------------------------

if TYPE_CHECKING:
    from omemo.storage import Just, Maybe, Nothing, Storage  # type: ignore[import-untyped]
    from omemo.types import DeviceInformation, JSONType  # type: ignore[import-untyped]
    from slixmpp_omemo import TrustLevel, XEP_0384  # type: ignore[import-untyped]

try:
    from slixmpp_omemo import TrustLevel, XEP_0384
    from omemo.storage import Just, Maybe, Nothing, Storage
    from omemo.types import DeviceInformation, JSONType

    SLIXMPP_OMEMO_AVAILABLE = True
except ImportError:
    SLIXMPP_OMEMO_AVAILABLE = False
    XEP_0384 = None  # type: ignore[misc]
    Storage = None   # type: ignore[misc]
    JSONType = None  # type: ignore[misc]

from gateway.config import Platform, PlatformConfig  # pyright: ignore[reportMissingImports]
from gateway.platforms.base import (  # pyright: ignore[reportMissingImports]
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    ProcessingOutcome,
    SendResult,
)

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------
# Lazy dependency helper for slixmpp
# ----------------------------------------------------------------

def check_xmpp_requirements() -> bool:
    """Confirm the [xmpp] extra is installed."""
    try:
        import slixmpp as _slixmpp
    except ImportError:
        return False
    return True


# ----------------------------------------------------------------
# OMEMO storage (JSON file backed)
# ----------------------------------------------------------------

if SLIXMPP_OMEMO_AVAILABLE:
    class _StorageImpl(Storage):  # type: ignore[misc]
        """Simple JSON-file backed OMEMO storage."""

        def __init__(self, json_file_path: Path) -> None:
            super().__init__()  # type: ignore[misc]
            self._path = json_file_path
            self._data: Dict[str, Any] = {}
            try:
                with open(self._path, encoding="utf-8") as f:
                    self._data = json.load(f)
            except Exception:
                pass

        async def _load(self, key: str) -> Any:  # type: ignore[override]
            if key in self._data:
                return Just(self._data[key])
            return Nothing()

        async def _store(self, key: str, value: Any) -> None:  # type: ignore[override]
            self._data[key] = value
            self._save()

        async def _delete(self, key: str) -> None:
            self._data.pop(key, None)
            self._save()

        def _save(self) -> None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2)

    class _XEP_0384Impl(XEP_0384):  # type: ignore[misc,valid-type]
        """Concrete OMEMO plugin with BTBV and JSON-file storage."""

        default_config = {
            "fallback_message": "This message is OMEMO encrypted.",
            "json_file_path": None,
        }

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[misc]
            self.__storage = None  # type: ignore[var-annotated]

        def plugin_init(self) -> None:
            if not self.json_file_path:  # type: ignore[attr-defined]
                raise Exception("OMEMO JSON file path not specified.")
            self.__storage = _StorageImpl(Path(self.json_file_path))  # type: ignore[attr-defined]
            super().plugin_init()  # type: ignore[misc]

        @property
        def storage(self):
            return self.__storage

        @property
        def _btbv_enabled(self) -> bool:
            return True

        async def _devices_blindly_trusted(  # type: ignore[override]
            self,
            blindly_trusted,
            identifier,
        ) -> None:
            logger.info("OMEMO: blindly trusted %d device(s) [%s]", len(blindly_trusted), identifier)

        async def _prompt_manual_trust(  # type: ignore[override]
            self,
            manually_trusted,
            identifier,
        ) -> None:
            # BTBV is enabled so this is rare. Log and auto-distrust to avoid blocking.
            session_manager = await self.get_session_manager()
            for device in manually_trusted:
                logger.warning(
                    "OMEMO: manual trust required for %s %s — distrusting to avoid block",
                    device.bare_jid,
                    device.device_id
                )
                await session_manager.set_trust(
                    device.bare_jid,
                    device.identity_key,
                    TrustLevel.DISTRUSTED.value
                )

        async def get_session_manager(self):  # type: ignore[override]
            """Return a usable OMEMO session manager, recovering from failed init.

            slixmpp-omemo caches the in-flight initialization task. If that task
            fails once (for example, a server times out while fetching a twomemo
            device list), later decrypt/encrypt attempts await the same failed
            task forever. That makes one transient PubSub hiccup poison OMEMO
            until the whole gateway restarts. Reset the cached task on failure.

            Some servers/clients still behave much better with legacy OMEMO
            (oldmemo) than OMEMO:2 (twomemo). If initialization fails while
            touching the twomemo namespace, fall back to an oldmemo-only session
            manager so existing Conversations/Gajim-style devices can still
            decrypt instead of getting a useless "message from myself" blob.
            """
            try:
                return await super().get_session_manager()  # type: ignore[misc]
            except Exception as exc:
                self._reset_failed_session_manager()
                if "urn:xmpp:omemo:2" in str(exc):
                    logger.warning(
                        "OMEMO: twomemo initialization failed (%s); falling back to legacy OMEMO only",
                        exc,
                    )
                    try:
                        manager = await self._create_oldmemo_only_session_manager()
                        setattr(self, "_XEP_0384__session_manager", manager)
                        self.xmpp.event("omemo_initialized")  # type: ignore[attr-defined]
                        return manager
                    except Exception:
                        self._reset_failed_session_manager()
                        logger.exception("OMEMO: legacy fallback initialization failed")
                raise

        def _reset_failed_session_manager(self) -> None:
            task = getattr(self, "_XEP_0384__session_manager_task", None)
            if task is not None and not getattr(task, "done", lambda: True)():
                task.cancel()
            setattr(self, "_XEP_0384__session_manager_task", None)
            setattr(self, "_XEP_0384__session_manager", None)

        async def _create_oldmemo_only_session_manager(self):
            from slixmpp_omemo.xep_0384 import _make_session_manager  # type: ignore[import-untyped]
            from oldmemo.oldmemo import Oldmemo  # type: ignore[import-untyped]

            session_manager_cls = _make_session_manager(self.xmpp, self)  # type: ignore[attr-defined]
            manager = session_manager_cls.__new__(session_manager_cls)
            storage = self.storage
            if storage is None:
                raise RuntimeError("OMEMO storage is not initialized")
            backend = Oldmemo(storage)
            name_map = {
                "__backends": [backend],
                "__storage": storage,
                "__own_bare_jid": self.xmpp.boundjid.bare,  # type: ignore[attr-defined]
                "__undecided_trust_level_name": TrustLevel.UNDECIDED.value,
                "__synchronizing": False,
            }
            for name, value in name_map.items():
                setattr(manager, f"_SessionManager{name}", value)
            own_device_id = (await storage.load_primitive("/own_device_id", int)).from_just()
            setattr(manager, "_SessionManager__own_device_id", own_device_id)
            return manager

else:
    _StorageImpl = None  # type: ignore[misc,assignment]
    _XEP_0384Impl = None  # type: ignore[misc,assignment]

# ----------------------------------------------------------------
# MUC room helpers
# ----------------------------------------------------------------

@dataclass
class _MucRoom:
    """A configured MUC room the adapter joins on connect."""
    room: str
    nick: Optional[str] = None


def _parse_muc_rooms(value: str, default_nick: Optional[str]) -> List[_MucRoom]:
    rooms: List[_MucRoom] = []
    for entry in (value or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "/" in entry:
            room, _, nick = entry.partition("/")
            rooms.append(_MucRoom(room=room.strip(), nick=nick.strip() or default_nick))
        else:
            rooms.append(_MucRoom(room=entry, nick=default_nick))
    return rooms


# ----------------------------------------------------------------
# Accounts (multi-JID support)
# ----------------------------------------------------------------

@dataclass
class _Account:
    """One XMPP account the adapter is logged in as.

    The adapter runs a separate slixmpp client per account, so a single
    gateway process can be reachable on several JIDs at once. Everything that
    used to be adapter-wide connection state (client handle, session event,
    registered plugins, MUC membership, OMEMO storage) lives here, per
    account.

    Extra accounts resolve their inherited settings once, at construction
    time, so an account always carries its own effective configuration.
    """

    jid: str
    password: str
    host: Optional[str] = None
    port: int = 5222
    muc_nick: str = "hermes"
    muc_rooms: List[_MucRoom] = field(default_factory=list)
    allowed_users: set = field(default_factory=set)
    allow_all_users: bool = False
    omemo_enabled: bool = True
    omemo_storage_path: str = ""
    primary: bool = False

    # Runtime state, populated by connect()
    client: Optional[Any] = None
    process_task: Optional[Any] = None
    session_ready: Optional[asyncio.Event] = None
    registered_plugins: set = field(default_factory=set)
    known_mucs: set = field(default_factory=set)
    known_dms: set = field(default_factory=set)
    omemo_initialized: Optional[asyncio.Event] = None
    omemo_initialized_occurred: bool = False
    connected: bool = False

    def __post_init__(self) -> None:
        if self.omemo_initialized is None:
            self.omemo_initialized = asyncio.Event()
        if not self.known_mucs:
            self.known_mucs = {r.room for r in self.muc_rooms}

    @property
    def bare(self) -> str:
        return self.jid.split("/", 1)[0] if "/" in self.jid else self.jid

    @property
    def label(self) -> str:
        return self.bare or "<unconfigured>"


# Separator qualifying a chat id with the account that owns it:
# "bot@example.org::user@example.org". ':' is not legal in a JID localpart or
# domain (RFC 7622), so "::" can never occur inside a bare JID and is safe as a
# delimiter. Qualified ids are only produced when more than one account is
# configured, so single-JID deployments see exactly the chat ids they always did.
ACCOUNT_SEPARATOR = "::"


def _account_view(field_name: str) -> property:
    """Expose a field of account #1 as a plain adapter attribute.

    This adapter grew up single-account: ``self.client``, ``self.jid``,
    ``self._registered_plugins`` and friends are read (and in tests written) as
    ordinary attributes, and the gateway relies on some of them. Rather than
    keeping a second copy that can drift out of sync with the account record,
    every such name is a view onto account #1.
    """

    def getter(self: Any) -> Any:
        return getattr(self._accounts[0], field_name)

    def setter(self: Any, value: Any) -> None:
        setattr(self._accounts[0], field_name, value)

    return property(getter, setter)


def _parse_accounts_config(value: Any) -> List[Dict[str, Any]]:
    """Normalise an ``accounts`` config value into a list of mappings.

    Accepts a list of mappings (config.yaml), a single mapping, or a JSON
    array string (the ``XMPP_ACCOUNTS`` env var). Bad input is logged and
    skipped rather than taking the gateway down at import time.
    """
    if not value:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except ValueError:
            logger.warning("xmpp: accounts value is not valid JSON, ignoring it")
            return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, (list, tuple)):
        logger.warning("xmpp: accounts config must be a list, got %s", type(value).__name__)
        return []
    accounts: List[Dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            accounts.append(dict(item))
        else:
            logger.warning("xmpp: ignoring non-mapping account entry %r", item)
    return accounts


# Numbered env vars for extra accounts: XMPP_JID_2 / XMPP_PASSWORD_2, ...
_NUMBERED_ACCOUNT_ENV = (
    ("XMPP_JID_", "jid"),
    ("XMPP_PASSWORD_", "password"),
    ("XMPP_HOST_", "host"),
    ("XMPP_PORT_", "port"),
    ("XMPP_MUC_ROOMS_", "muc_rooms"),
    ("XMPP_MUC_NICK_", "muc_nick"),
    ("XMPP_ALLOWED_USERS_", "allowed_users"),
    ("XMPP_ALLOW_ALL_USERS_", "allow_all_users"),
    ("XMPP_OMEMO_ENABLED_", "omemo_enabled"),
    ("XMPP_OMEMO_STORAGE_PATH_", "omemo_storage_path"),
)


def _numbered_accounts_from_env(env: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Collect ``XMPP_JID_2`` / ``XMPP_PASSWORD_2`` style account definitions.

    Any index is accepted; entries come back ordered numerically so an .env
    file reads the way it was written.
    """
    source = os.environ if env is None else env
    found: Dict[int, Dict[str, Any]] = {}
    for name, value in source.items():
        for prefix, key in _NUMBERED_ACCOUNT_ENV:
            if not name.startswith(prefix):
                continue
            suffix = name[len(prefix):]
            if not suffix.isdigit():
                continue
            found.setdefault(int(suffix), {})[key] = value
            break
    return [found[index] for index in sorted(found)]


def _omemo_path_for(base_path: str, jid: str) -> str:
    """Derive a per-account OMEMO storage path from the primary account's.

    OMEMO device keys are per-JID: two accounts sharing one storage file
    would clobber each other's identity, so every extra account gets a
    sibling file tagged with its JID.
    """
    slug = re.sub(r"[^A-Za-z0-9]+", "_", str(jid)).strip("_") or "account"
    path = Path(base_path)
    return str(path.with_name(f"{path.stem}.{slug}{path.suffix or '.json'}"))


# ----------------------------------------------------------------
# Adapter
# ----------------------------------------------------------------

class XmppAdapter(BasePlatformAdapter):
    """slixmpp-backed adapter satisfying BasePlatformAdapter."""

    # Per-stanza body length cap (Unicode code-points). XMPP itself defines no
    # protocol-level body limit and slixmpp exposes no negotiated stanza-size
    # value, so this is a conservative default that every common server
    # (Prosody, ejabberd, etc.) accepts with room to spare for OMEMO/base64
    # inflation and XML escaping. Overridable via config/env. The host's
    # streaming consumer reads this attribute (getattr ... "MAX_MESSAGE_LENGTH")
    # and the adapter's own send paths chunk against it too.
    MAX_MESSAGE_LENGTH = 10000

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("xmpp"))
        extra = config.extra or {}

        # Allow operators to tune the per-message length cap. A server with a
        # tighter `max_stanza_size` (or a desire for shorter messages) can lower
        # it; nobody should need to raise it much. Falls back to the class
        # default on any bad value. Guarded on isinstance(dict) so MagicMock
        # configs in tests don't yield a bogus MagicMock-derived int.
        _max_len_raw = None
        if isinstance(extra, dict):
            _max_len_raw = extra.get("max_message_length") or os.getenv("XMPP_MAX_MESSAGE_LENGTH")
        if _max_len_raw:
            try:
                _max_len = int(_max_len_raw)
                if _max_len > 0:
                    self.MAX_MESSAGE_LENGTH = _max_len
            except (TypeError, ValueError):
                logger.warning("xmpp: invalid max_message_length %r, using default", _max_len_raw)

        # Account #1 comes from the classic single-account config keys. These
        # are locals, not attributes: the adapter-level names (self.jid,
        # self.host, ...) are views onto account #1 (see _account_view), so
        # they only work once self._accounts exists.
        jid = str(extra.get("jid") or os.getenv("XMPP_JID", ""))
        password = str(extra.get("password") or os.getenv("XMPP_PASSWORD", ""))
        host = extra.get("host") or os.getenv("XMPP_HOST") or None
        port = int(extra.get("port") or os.getenv("XMPP_PORT", 5222))
        muc_nick = extra.get("muc_nick") or os.getenv("XMPP_MUC_NICK") or self._default_nick()
        muc_rooms = _parse_muc_rooms(
            str(extra.get("muc_rooms") or os.getenv("XMPP_MUC_ROOMS", "")), muc_nick
        )

        # Allow-list
        allow_all_raw = str(extra.get("allow_all_users", os.getenv("XMPP_ALLOW_ALL_USERS", "")))
        allow_all_users = allow_all_raw.strip().lower() in ("1", "true", "yes")
        allowed_env = str(extra.get("allowed_users") or os.getenv("XMPP_ALLOWED_USERS", "")).strip()
        allowed_users = {j.strip() for j in allowed_env.split(",") if j.strip()}

        # OMEMO
        omemo_cfg = extra.get("omemo", {})
        omemo_enabled = (
            omemo_cfg.get("enabled")
            if isinstance(omemo_cfg, dict) and isinstance(omemo_cfg.get("enabled"), bool)
            else (extra.get("omemo_enabled", os.getenv("XMPP_OMEMO_ENABLED", "true")) in (True, "true", "1"))
        )
        omemo_storage_path = str(
            (omemo_cfg.get("storage_path") if isinstance(omemo_cfg, dict) else None)
            or extra.get("omemo_storage_path")
            or os.getenv("XMPP_OMEMO_STORAGE_PATH", "")
        ) or str(Path(os.getenv("HERMES_HOME", os.path.expanduser("~/.hermes"))) / "xmpp_omemo.json")

        # ------------------------------------------------------------------
        # Accounts. Account #1 doubles as the defaults for every additional
        # one. Extra accounts come from `accounts:` in config.yaml, the
        # XMPP_ACCOUNTS JSON env var, or numbered XMPP_JID_2 / XMPP_PASSWORD_2
        # env pairs. A single-JID setup ends up with exactly one account and
        # behaves as it always did.
        # ------------------------------------------------------------------
        self._accounts: List[_Account] = [
            _Account(
                jid=jid,
                password=password,
                host=host,
                port=port,
                muc_nick=muc_nick,
                muc_rooms=muc_rooms,
                allowed_users=allowed_users,
                allow_all_users=allow_all_users,
                omemo_enabled=omemo_enabled,
                omemo_storage_path=omemo_storage_path,
                primary=True,
            )
        ]
        account_dicts: List[Dict[str, Any]] = []
        if isinstance(extra, dict):
            account_dicts.extend(_parse_accounts_config(extra.get("accounts")))
        account_dicts.extend(_parse_accounts_config(os.getenv("XMPP_ACCOUNTS", "")))
        account_dicts.extend(_numbered_accounts_from_env())
        for raw_account in account_dicts:
            account = self._build_account(raw_account, self._accounts[0])
            if account is not None:
                self._accounts.append(account)

        # An accounts-only configuration (no XMPP_JID at all) leaves an empty
        # placeholder as account #1 — promote the first real account instead so
        # the adapter never tries to log in as "".
        if not self._accounts[0].bare and len(self._accounts) > 1:
            self._accounts.pop(0)
            self._accounts[0].primary = True

        # chat_id → account JID, learned from inbound traffic so a reply leaves
        # from the same JID the user actually talked to.
        self._chat_routes: Dict[str, str] = {}
        # Each MUC room is owned by the first account configured to join it:
        # with two of our accounts in one room every message would otherwise be
        # handled — and answered — twice.
        self._muc_owner: Dict[str, str] = {}
        for account in self._accounts:
            for room in account.muc_rooms:
                if account.bare:
                    self._muc_owner.setdefault(room.room, account.bare)

        if len(self._accounts) > 1:
            logger.info(
                "xmpp: %d accounts configured: %s",
                len(self._accounts),
                ", ".join(a.label for a in self._accounts),
            )

        # Reaction state: message_id → original stanza (for lifecycle hooks)
        self._pending_reactions: Dict[str, Any] = {}
        self._reactions_enabled: bool = os.getenv("XMPP_REACTIONS", "true").lower() not in {"false", "0", "no"}

    # -----------------------------------------------------------------
    # Accounts
    # -----------------------------------------------------------------

    def _build_account(self, raw: Dict[str, Any], primary: _Account) -> Optional[_Account]:
        """Build one extra account from a config mapping.

        Unset values are inherited from account #1 and resolved here, so every
        account ends up carrying its own effective configuration. MUC rooms are
        never inherited — two JIDs joining the same room is a deliberate choice,
        not a default. Returns None (with a warning) for entries that are
        unusable or duplicate an account we already have.
        """
        jid = str(raw.get("jid") or "").strip()
        password = str(raw.get("password") or "").strip()
        if not password:
            # config.yaml can name an env var instead of inlining the secret.
            env_name = str(raw.get("password_env") or "").strip()
            if env_name:
                password = os.getenv(env_name, "").strip()
                if not password:
                    logger.warning(
                        "xmpp: password_env %s is empty or unset for account %s",
                        env_name, jid or "<no jid>",
                    )
        if not jid or not password:
            logger.warning(
                "xmpp: skipping account entry without both jid and password: %s",
                jid or "<no jid>",
            )
            return None
        bare = self._bare(jid)
        if any(bare == existing.bare for existing in self._accounts):
            logger.warning("xmpp: duplicate account %s ignored", bare)
            return None

        # Extra accounts default to their own localpart as MUC nick so two of
        # our JIDs can sit in the same room without colliding on "hermes".
        nick = str(raw.get("muc_nick") or "").strip() or bare.split("@", 1)[0] or primary.muc_nick
        muc_rooms = _parse_muc_rooms(_csv(raw.get("muc_rooms")), nick)

        if raw.get("allowed_users") not in (None, ""):
            allowed_users = {
                j.strip() for j in _csv(raw.get("allowed_users")).split(",") if j.strip()
            }
        else:
            allowed_users = set(primary.allowed_users)
        if raw.get("allow_all_users") not in (None, ""):
            value = raw["allow_all_users"]
            allow_all_users = value if isinstance(value, bool) else _truthy(value)
        else:
            allow_all_users = primary.allow_all_users

        if raw.get("omemo_enabled") not in (None, ""):
            value = raw["omemo_enabled"]
            omemo_enabled = value if isinstance(value, bool) else _truthy(value)
        else:
            omemo_enabled = primary.omemo_enabled
        omemo_storage_path = str(raw.get("omemo_storage_path") or "").strip() or _omemo_path_for(
            primary.omemo_storage_path, bare
        )
        if any(omemo_storage_path == a.omemo_storage_path for a in self._accounts):
            logger.warning(
                "xmpp: account %s shares an OMEMO storage path with another account; "
                "device keys will collide — give it its own omemo_storage_path",
                bare,
            )

        try:
            port = int(raw.get("port") or primary.port)
        except (TypeError, ValueError):
            logger.warning("xmpp: invalid port for account %s, using %s", bare, primary.port)
            port = primary.port

        return _Account(
            jid=jid,
            password=password,
            host=str(raw.get("host") or "").strip() or primary.host,
            port=port,
            muc_nick=nick,
            muc_rooms=muc_rooms,
            allowed_users=allowed_users,
            allow_all_users=allow_all_users,
            omemo_enabled=omemo_enabled,
            omemo_storage_path=omemo_storage_path,
        )

    @property
    def accounts(self) -> List[_Account]:
        """Every configured account; index 0 is the primary one."""
        return self._accounts

    @property
    def primary_account(self) -> _Account:
        return self._accounts[0]

    @property
    def multi_account(self) -> bool:
        return len(self._accounts) > 1

    def _account_by_jid(self, jid: Any) -> Optional[_Account]:
        if not jid:
            return None
        bare = self._bare(str(jid))
        for account in self._accounts:
            if account.bare == bare:
                return account
        return None

    def _self_bares(self) -> set:
        """Bare JIDs of every account we are logged in as.

        Used by the inbound guard: with several of our own JIDs online, two
        Hermes accounts would otherwise answer each other forever.
        """
        return {a.bare for a in self._accounts if a.bare}

    def _our_nicks_in(self, room_bare: str) -> set:
        """Nicknames our accounts use in a given MUC room."""
        nicks = {
            room.nick or account.muc_nick
            for account in self._accounts
            for room in account.muc_rooms
            if room.room == room_bare
        }
        if not nicks:
            nicks = {a.muc_nick for a in self._accounts if a.muc_nick}
        return {n for n in nicks if n}

    # -----------------------------------------------------------------
    # Routing between accounts
    # -----------------------------------------------------------------

    def _split_target(self, chat_id: Any) -> tuple:
        """Split an ``account_jid::chat_id`` qualified chat id."""
        if not isinstance(chat_id, str) or ACCOUNT_SEPARATOR not in chat_id:
            return None, chat_id
        account_jid, _, target = chat_id.partition(ACCOUNT_SEPARATOR)
        account = self._account_by_jid(account_jid.strip())
        if account is None:
            logger.warning("xmpp: unknown account %r in chat id %r", account_jid, chat_id)
            return None, (target.strip() or chat_id)
        return account, target.strip()

    def _resolve(self, chat_id: Any, metadata: Optional[Dict[str, Any]] = None) -> tuple:
        """Map an outbound chat id to (account, plain chat id).

        Order of preference:
          1. an explicit ``account_jid::chat_id`` prefix,
          2. an explicit account in the message metadata,
          3. the account that last exchanged messages with this peer/room,
          4. the account configured to join that MUC,
          5. the account whose allow-list contains the peer,
          6. an account on the same domain as the peer,
          7. account #1.
        """
        account, target = self._split_target(chat_id)
        if account is not None:
            return account, target
        if not self.multi_account:
            return self._accounts[0], target
        if isinstance(metadata, dict):
            account = self._account_by_jid(
                metadata.get("xmpp_account") or metadata.get("account")
            )
            if account is not None:
                return account, target
        routed = self._account_by_jid(self._chat_routes.get(target))
        if routed is not None:
            return routed, target
        for candidate in self._accounts:
            if target in candidate.known_mucs:
                return candidate, target
        owner = self._account_by_jid(self._muc_owner.get(target))
        if owner is not None:
            return owner, target
        bare = self._bare(str(target))
        for candidate in self._accounts:
            if bare in candidate.allowed_users:
                return candidate, target
        if "@" in bare:
            domain = bare.split("@", 1)[-1]
            for candidate in self._accounts:
                if candidate.bare.split("@", 1)[-1] == domain:
                    return candidate, target
        logger.debug(
            "xmpp: no account owns %s, falling back to %s", target, self._accounts[0].label
        )
        return self._accounts[0], target

    def _qualified(self, account: _Account, chat_id: str) -> str:
        """The chat id as Hermes sees it.

        With several JIDs online the same peer can talk to more than one of
        them, so the owning account is encoded into the chat id. That keeps
        Hermes sessions separate per bot JID and makes replies route back
        deterministically instead of following whoever spoke last.
        Single-account setups keep the bare chat id they always had.
        """
        if not self.multi_account:
            return chat_id
        return f"{account.bare}{ACCOUNT_SEPARATOR}{chat_id}"

    # The attributes below are single-account views onto account #1. They keep
    # the pre-multi-JID API (and the gateway's health checks) working
    # unchanged; per-account code uses the _Account fields directly.

    client = _account_view("client")
    jid = _account_view("jid")
    _password = _account_view("password")
    host = _account_view("host")
    port = _account_view("port")
    muc_nick = _account_view("muc_nick")
    muc_rooms = _account_view("muc_rooms")
    allowed_users = _account_view("allowed_users")
    allow_all_users = _account_view("allow_all_users")
    _known_mucs = _account_view("known_mucs")
    _known_dms = _account_view("known_dms")
    _registered_plugins = _account_view("registered_plugins")
    _session_ready = _account_view("session_ready")
    _process_task = _account_view("process_task")
    _omemo_enabled = _account_view("omemo_enabled")
    _omemo_storage_path = _account_view("omemo_storage_path")
    _omemo_initialized = _account_view("omemo_initialized")
    _omemo_initialized_occurred = _account_view("omemo_initialized_occurred")

    @property
    def _self_bare(self) -> str:
        return self._accounts[0].bare

    @_self_bare.setter
    def _self_bare(self, value: str) -> None:
        # _Account derives .bare from .jid, so there is only ever one copy.
        self._accounts[0].jid = value

    # -----------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------

    async def connect(self, *, is_reconnect: bool = False, accounts: Optional[List[_Account]] = None) -> bool:
        # ``is_reconnect`` is part of the BasePlatformAdapter.connect contract:
        # the gateway's reconnect watcher (gateway/run.py) rebuilds a fresh
        # adapter after a fatal error and calls ``connect(is_reconnect=True)``.
        # The adapter MUST accept the kwarg or that recovery path raises
        # TypeError and XMPP can never reconnect. We currently build fresh
        # slixmpp clients every call, so the flag is accepted but not used.
        # ``accounts`` restricts the connect to a subset (the one-shot sender
        # only needs the single account that owns the target chat).
        del is_reconnect
        targets = list(accounts) if accounts else list(self._accounts)
        failures: List[tuple] = []
        connected: List[_Account] = []
        for account in targets:
            error = await self._connect_account(account)
            if error is None:
                connected.append(account)
            else:
                failures.append((account, error))

        if not connected:
            if failures:
                account, (code, message, retryable) = failures[0]
                self._set_fatal_error(
                    code, self._account_error(account, message), retryable=retryable
                )
            return False

        # One bad JID must not take the gateway down while other accounts are
        # healthy — log it loudly and carry on with what did connect.
        for account, (code, message, _retryable) in failures:
            logger.error(
                "xmpp: account %s failed to connect (%s: %s); continuing with %s",
                account.label, code, message,
                ", ".join(a.label for a in connected),
            )
        self._mark_connected()
        return True

    async def _connect_account(self, account: _Account) -> Optional[tuple]:
        """Bring up one slixmpp client.

        Returns None on success, or a ``(code, message, retryable)`` tuple so
        the caller can decide whether a single failure is fatal for the
        adapter as a whole.
        """
        client = ClientXMPP(account.jid, account.password)
        account.registered_plugins = set()
        # Plugins - core
        for plugin in ("xep_0030", "xep_0045", "xep_0066", "xep_0085", "xep_0115", "xep_0199", "xep_0203", "xep_0363"):
            try:
                client.register_plugin(plugin)
                account.registered_plugins.add(plugin)
            except Exception:
                logger.warning(
                    "xmpp: [%s] failed to register slixmpp plugin %s", account.label, plugin
                )

        # Plugins - first-class features (XEP-0394, 0444, 0004, 0050, 0461, 0447)
        # Lazy-load: if slixmpp doesn't have them the adapter continues without them.
        for plugin in ("xep_0394", "xep_0444", "xep_0004", "xep_0050", "xep_0461", "xep_0446", "xep_0447", "xep_0308", "xep_0424"):
            try:
                client.register_plugin(plugin)
                account.registered_plugins.add(plugin)
                logger.debug("xmpp: [%s] registered slixmpp plugin %s", account.label, plugin)
            except Exception:
                logger.warning("xmpp: [%s] slixmpp plugin %s not available", account.label, plugin)

        # OMEMO plugin registration. Storage is per account: OMEMO device keys
        # belong to a JID, so accounts must never share one storage file.
        omemo_ok = False
        if account.omemo_enabled and SLIXMPP_OMEMO_AVAILABLE:
            try:
                register_plugin(_XEP_0384Impl)
                client.register_plugin(
                    "xep_0384",
                    {"json_file_path": account.omemo_storage_path},
                )
                account.registered_plugins.add("xep_0384")
                client.add_event_handler(
                    "omemo_initialized", self._bind(self._on_omemo_initialized, account)
                )
                omemo_ok = True
            except Exception:
                logger.exception("xmpp: [%s] failed to register OMEMO plugin", account.label)
        elif account.omemo_enabled and not SLIXMPP_OMEMO_AVAILABLE:
            logger.warning(
                "xmpp: OMEMO enabled but slixmpp-omemo not installed. "
                "Install with: uv pip install slixmpp-omemo omemo"
            )

        # TLS
        client.use_starttls = True  # type: ignore[attr-defined,reportAttributeAccessIssue]
        client.force_starttls = True  # type: ignore[attr-defined,reportAttributeAccessIssue]

        client.add_event_handler("session_start", self._bind(self._on_session_start, account))
        # slixmpp dispatches MUC stanzas to BOTH "message" and
        # "groupchat_message", so registering _on_message for both would run it
        # twice for every group-chat message. Register "message" only — it
        # already covers private (chat/normal) and groupchat stanzas.
        client.add_event_handler("message", self._bind(self._on_message, account))
        client.add_event_handler("disconnected", self._bind(self._on_disconnected, account))
        client.add_event_handler("failed_auth", self._bind(self._on_failed_auth, account))

        account.client = client
        account.session_ready = asyncio.Event()
        account.omemo_initialized = asyncio.Event()
        account.omemo_initialized_occurred = False

        connect_kwargs: Dict[str, Any] = {}
        if account.host:
            connect_kwargs["address"] = (account.host, account.port)

        try:
            ok = client.connect(**connect_kwargs)
        except TypeError:
            ok = client.connect()
        if ok is False:
            account.client = None
            account.connected = False
            return ("xmpp_connect_failed", "XMPP connect() returned False", True)

        loop = asyncio.get_event_loop()
        account.process_task = loop.create_task(self._run_process(account))
        account.connected = True

        if omemo_ok:
            logger.info(
                "XMPP adapter: [%s] OMEMO enabled (storage: %s)",
                account.label, account.omemo_storage_path,
            )
        else:
            logger.warning(
                "XMPP adapter [%s] is running without OMEMO. Messages are encrypted in "
                "transit (TLS) but visible to your XMPP server operator.",
                account.label,
            )
        return None

    @staticmethod
    def _bind(handler: Any, account: _Account) -> Any:
        """Bind a per-account coroutine handler for slixmpp.

        slixmpp inspects the handler with ``iscoroutinefunction`` to decide
        whether to await it, so the wrapper has to be a real coroutine
        function — a lambda returning a coroutine would silently never run.
        """
        async def _handler(event: Any) -> None:
            await handler(event, account)

        return _handler

    def _account_error(self, account: _Account, message: str) -> str:
        """Prefix an error with the account it came from (multi-account only)."""
        if len(self._accounts) > 1:
            return f"[{account.label}] {message}"
        return message

    async def disconnect(self) -> None:
        for account in self._accounts:
            if account.client is not None:
                try:
                    account.client.disconnect()
                except Exception:
                    logger.exception("xmpp: [%s] error during disconnect()", account.label)
            if account.process_task is not None:
                account.process_task.cancel()
                account.process_task = None
            account.client = None
            account.connected = False
        self._mark_disconnected()

    async def _run_process(self, account: Optional[_Account] = None) -> None:
        """slixmpp's process loop, one task per account."""
        account = account or self._accounts[0]
        if account.client is None:
            return
        try:
            await account.client.disconnected
        except asyncio.CancelledError:
            # slixmpp's event may not yield during disconnect, so force a
            # disconnect to unblock any internal awaits before the task unwinds.
            if account.client is not None:
                try:
                    account.client.disconnect()
                except Exception:
                    pass
            raise  # re-raise so the task is properly marked cancelled
        except Exception:
            logger.exception("xmpp: [%s] process loop crashed", account.label)

    async def _on_session_start(self, _event: Any, account: Optional[_Account] = None) -> None:
        account = account or self._accounts[0]
        client = account.client
        if client is None:
            return
        client.send_presence()
        try:
            await client.get_roster()
        except Exception:
            logger.exception("xmpp: [%s] get_roster failed", account.label)
        for room in account.muc_rooms:
            # Only the owning account joins a room; a second one of our JIDs in
            # the same MUC would see (and answer) every message twice.
            owner = self._muc_owner.get(room.room)
            if owner and account.bare and owner != account.bare:
                logger.debug(
                    "xmpp: [%s] not joining %s (owned by %s)",
                    account.label, room.room, owner,
                )
                continue
            try:
                client.plugin["xep_0045"].join_muc(room.room, room.nick or account.muc_nick)
            except Exception:
                logger.exception("xmpp: [%s] failed to join MUC %s", account.label, room.room)
        if account.session_ready is not None:
            account.session_ready.set()
        # Register ad-hoc commands now that session is active
        try:
            await self._setup_adhoc_commands(account)
        except Exception:
            logger.debug("xmpp: ad-hoc command setup failed", exc_info=True)

    async def _on_disconnected(self, _event: Any, account: Optional[_Account] = None) -> None:
        account = account or self._accounts[0]
        account.connected = False
        # The adapter is only down once every account is down.
        if not any(a.connected for a in self._accounts):
            self._mark_disconnected()

    async def _on_failed_auth(self, _event: Any, account: Optional[_Account] = None) -> None:
        account = account or self._accounts[0]
        account.connected = False
        message = "XMPP authentication failed — check XMPP_JID/XMPP_PASSWORD"
        if any(a.connected for a in self._accounts):
            logger.error("xmpp: [%s] %s", account.label, message)
            return
        self._set_fatal_error(
            "xmpp_auth_failed",
            self._account_error(account, message),
            retryable=False,
        )

    async def _on_omemo_initialized(self, _event: Any, account: Optional[_Account] = None) -> None:
        account = account or self._accounts[0]
        logger.info("OMEMO: initialized for %s", account.label)
        account.omemo_initialized_occurred = True
        if account.omemo_initialized is not None:
            account.omemo_initialized.set()

    # -----------------------------------------------------------------
    # Inbound
    # -----------------------------------------------------------------

    async def _on_message(self, stanza: Any, account: Optional[_Account] = None) -> None:
        account = account or self._accounts[0]
        try:
            stanza_type = stanza["type"]
            if stanza_type in ("error", "headline"):
                return
            if stanza_type not in ("chat", "groupchat", "normal"):
                return

            from_jid = stanza.get_from()
            from_full = str(from_jid)
            from_bare = getattr(from_jid, "bare", None) or self._bare(from_full)
            from_resource = getattr(from_jid, "resource", "") or ""

            # Never answer ourselves — and with several accounts online
            # "ourselves" means any of our JIDs, or two Hermes accounts would
            # keep replying to each other forever.
            if from_bare in self._self_bares():
                return

            # In a MUC the stanza's `from` is room@host/nick, so the bare-JID
            # check above never matches our own JID. Reflected messages (and
            # MUC history replay on join) carry our own nick as the resource —
            # skip them, otherwise the bot replies to itself in an endless loop.
            if stanza_type == "groupchat":
                # A room is handled by exactly one account (see _muc_owner), so
                # drop the copy delivered to any other account.
                owner = self._muc_owner.get(from_bare)
                if owner and account.bare and owner != account.bare:
                    logger.debug(
                        "xmpp: [%s] ignoring %s message owned by %s",
                        account.label, from_bare, owner,
                    )
                    return
                if from_resource and from_resource in self._our_nicks_in(from_bare):
                    return
                # MUC history replay carries a delay stamp; ignore old messages.
                try:
                    if stanza.get_plugin("delay", check=True) is not None:
                        return
                except (AttributeError, TypeError):
                    pass

            body = stanza["body"] or ""
            stanza_to_dispatch = stanza

            # OMEMO decryption
            client_local = account.client
            if client_local is not None and "xep_0384" in account.registered_plugins and SLIXMPP_OMEMO_AVAILABLE:
                xep_0384 = client_local["xep_0384"]
                if xep_0384.is_encrypted(stanza):
                    try:
                        decrypted_stanza, device_info = await xep_0384.decrypt_message(stanza)
                        body = decrypted_stanza.get("body", "") or ""
                        stanza_to_dispatch = decrypted_stanza
                        logger.debug(
                            "OMEMO: decrypted message from %s (device %s)",
                            from_bare, device_info.device_id
                        )
                    except Exception as exc:
                        logger.warning("OMEMO: failed to decrypt message from %s: %s", from_bare, exc)
                        return

            if not body:
                return

            if stanza_type == "groupchat":
                chat_type = "group"
                chat_id = from_bare
                user_name = from_resource or None
                user_id = self._muc_real_jid(stanza) or chat_id
            else:
                chat_type = "dm"
                chat_id = from_bare
                user_name = None
                user_id = from_bare
                # Remember this is a real 1:1 peer so we never reply to it as a
                # group, regardless of the domain's prefix (see _known_dms).
                account.known_dms.add(from_bare)

            if not self._is_authorized(
                chat_type=chat_type, chat_id=chat_id, user_jid=user_id, account=account
            ):
                logger.debug(
                    "xmpp: [%s] dropping unauthorized %s from %s in %s",
                    account.label, chat_type, user_id, chat_id,
                )
                return

            # Remember which account owns this conversation so the reply leaves
            # from the JID the user actually messaged.
            if account.bare:
                self._chat_routes[chat_id] = account.bare

            source = self.build_source(
                chat_id=self._qualified(account, chat_id),
                chat_type=chat_type,
                user_id=user_id,
                user_name=user_name,
            )
            # Extract reply context for XEP-0461
            reply_to_message_id = None
            reply_to_text = None
            if client_local is not None and stanza_to_dispatch is not None:
                try:
                    reply_elem = stanza_to_dispatch.get("reply", None)
                    if reply_elem is not None:
                        reply_to_message_id = reply_elem.get("id", None)
                        # Build fallback body from the reply for context injection
                        raw_body = stanza_to_dispatch.get("body", "") or ""
                        # If the reply has fallback markers, strip them
                        if hasattr(reply_elem, "strip_fallback_content"):
                            stripped = reply_elem.strip_fallback_content()
                            if stripped:
                                reply_to_text = stripped
                            else:
                                reply_to_text = raw_body
                        else:
                            reply_to_text = raw_body
                except Exception:
                    pass
            event = MessageEvent(
                text=body,
                message_type=MessageType.TEXT,
                source=source,
                raw_message=stanza_to_dispatch,
                message_id=stanza.get("id") or None,
                reply_to_message_id=reply_to_message_id,
                reply_to_text=reply_to_text,
            )
            await self.handle_message(event)
        except Exception:
            logger.exception("xmpp: error handling inbound stanza")

    def _muc_real_jid(self, stanza: Any) -> Optional[str]:
        try:
            muc = stanza.get("muc")
            if muc and getattr(muc, "jid", None):
                return self._bare(str(muc["jid"]))
        except Exception:
            pass
        return None

    def _muc_room_nick(self, room_bare: str, account: Optional[_Account] = None) -> Optional[str]:
        """Return the nick we joined a given MUC room under.

        Rooms may be configured with a per-room nick (room/nick); fall back to
        the account's nickname when no specific match is found.
        """
        accounts = [account] if account is not None else self._accounts
        for candidate in accounts:
            for room in candidate.muc_rooms:
                if room.room == room_bare:
                    return room.nick or candidate.muc_nick
        return (account or self._accounts[0]).muc_nick

    def _is_authorized(
        self,
        *,
        chat_type: str,
        chat_id: str,
        user_jid: str,
        account: Optional[_Account] = None,
    ) -> bool:
        account = account or self._accounts[0]
        if account.allow_all_users:
            return True
        if chat_type == "group":
            return chat_id in account.known_mucs
        if not account.allowed_users:
            return False
        return self._bare(user_jid) in account.allowed_users

    # -----------------------------------------------------------------
    # Outbound
    # -----------------------------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        image_paths: Optional[List[str]] = None,
        voice_path: Optional[str] = None,
        document_path: Optional[str] = None,
        reply_to: Optional[str] = None,
        thread_id: Optional[str] = None,
        message_id: Optional[str] = None,
        disable_web_page_preview: bool = False,
        parse_mode: Optional[str] = None,
        formatting: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        # Route to the account that owns this conversation. A single-JID setup
        # always resolves to the one primary account, so this is a no-op there.
        target = chat_id
        account, chat_id = self._resolve(chat_id, metadata)
        client_local = account.client
        if client_local is None or not getattr(self, "_running", True):
            return SendResult(success=False, error="xmpp not connected", retryable=True)

        # Forward legacy media params to dedicated methods. They get the
        # original target so an explicit "account|chat" prefix survives.
        if voice_path:
            return await self.send_voice(target, voice_path, caption=content or None)
        if document_path:
            return await self.send_document(target, document_path, caption=content or None)
        if image_paths:
            last_result: SendResult | None = None
            for path in image_paths:
                last_result = await self.send_image_file(target, path, caption=content if path == image_paths[0] else None)
                if last_result is not None and not last_result.success:
                    return last_result
            return last_result or SendResult(success=True)

        mtype = "groupchat" if self._is_muc(chat_id) else "chat"

        # OMEMO encrypt when available
        if (
            "xep_0384" in account.registered_plugins
            and SLIXMPP_OMEMO_AVAILABLE
            and mtype == "chat"
        ):
            try:
                return await self._send_encrypted(chat_id, content, account)
            except Exception as exc:
                logger.warning(
                    "OMEMO: encryption failed for %s (%s), sending plaintext", chat_id, exc
                )
                # fall through to plain send

        try:
            # Split overly long bodies into multiple stanzas. truncate_message
            # (inherited from BasePlatformAdapter) preserves code-fence
            # boundaries and adds "(1/N)" indicators.
            chunks = self._chunk_body(content)
            last_stanza = None
            last_msg_id = None
            # XEP-0085 §5.1: a message carrying a <body> SHOULD include a chat
            # state notification. Embed <active/> on body messages when the
            # plugin is available (consistent with _send_encrypted()).
            include_chat_state = "xep_0085" in account.registered_plugins
            for idx, chunk in enumerate(chunks):
                # Only the first chunk threads as a reply (XEP-0461); the rest
                # are plain follow-up messages. Build each stanza here WITHOUT
                # sending so markup (XEP-0394) can be attached before it goes
                # out; the single .send() happens at the end of the loop body.
                reply_chunk = (
                    idx == 0 and reply_to and "xep_0461" in account.registered_plugins
                )
                if reply_chunk:
                    # slixmpp 1.15 XEP-0461: make_reply(reply_to, reply_id,
                    # **msg_kwargs) where msg_kwargs feed make_message (mto/
                    # mbody required). It returns the stanza WITHOUT sending.
                    stanza = client_local["xep_0461"].make_reply(
                        JID(chat_id),
                        reply_to,
                        mto=chat_id,
                        mbody=chunk,
                        mtype=mtype,
                    )
                else:
                    stanza = client_local.make_message(
                        mto=chat_id, mbody=chunk, mtype=mtype
                    )
                if include_chat_state:
                    try:
                        stanza["chat_state"] = "active"
                    except Exception:
                        pass
                # Attach XEP-0394 markup if available (before sending).
                if "xep_0394" in account.registered_plugins and getattr(stanza, "xml", None) is not None:
                    try:
                        markup = self._build_markup(chunk)
                        if markup is not None:
                            stanza.xml.append(markup.xml)
                    except Exception:
                        logger.debug("xmpp: failed to attach markup", exc_info=True)
                stanza.send()
                last_stanza = stanza
                try:
                    last_msg_id = stanza["id"]
                except Exception:
                    pass
            return SendResult(success=True, message_id=last_msg_id, raw_response=last_stanza)
        except Exception as exc:
            logger.exception("xmpp: send failed")
            return SendResult(success=False, error=str(exc), retryable=True)

    # -----------------------------------------------------------------
    # Message chunking
    # -----------------------------------------------------------------

    def _chunk_body(self, content: str) -> List[str]:
        """Split a message body into stanza-sized chunks.

        Prefers the inherited ``truncate_message`` (preserves code-fence
        boundaries, adds "(1/N)" indicators) against ``MAX_MESSAGE_LENGTH``.
        Falls back to a simple boundary-aware splitter if that helper is
        unavailable (e.g. an older host or a stubbed base in tests). Always
        returns at least one chunk so callers can loop unconditionally; an
        empty body yields a single empty chunk.
        """
        if not content:
            return [content]
        limit = self.MAX_MESSAGE_LENGTH
        if len(content) <= limit:
            return [content]
        truncate = getattr(self, "truncate_message", None)
        if callable(truncate):
            try:
                chunks = list(truncate(content, limit))  # type: ignore[arg-type]
                if chunks:
                    return chunks
            except Exception:
                logger.debug("xmpp: truncate_message failed, using fallback splitter", exc_info=True)
        return self._fallback_split(content, limit)

    @staticmethod
    def _fallback_split(content: str, limit: int) -> List[str]:
        """Simple length-bounded splitter, preferring newline/space boundaries."""
        chunks: List[str] = []
        remaining = content
        while len(remaining) > limit:
            window = remaining[:limit]
            split_at = window.rfind("\n")
            if split_at < limit // 2:
                split_at = window.rfind(" ")
            if split_at < 1:
                split_at = limit
            chunks.append(remaining[:split_at])
            remaining = remaining[split_at:].lstrip("\n ")
        if remaining:
            chunks.append(remaining)
        return chunks or [content]

    # -----------------------------------------------------------------
    # XEP-0308 Message Correction (edit_message)
    # -----------------------------------------------------------------

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
    ) -> SendResult:
        """Edit a previously sent message using XEP-0308 Last Message Correction."""
        account, chat_id = self._resolve(chat_id)
        client_local = account.client
        if client_local is None or not getattr(self, "_running", True):
            return SendResult(success=False, error="xmpp not connected", retryable=True)

        if "xep_0308" not in account.registered_plugins:
            return SendResult(success=False, error="XEP-0308 not available")

        mtype = "groupchat" if self._is_muc(chat_id) else "chat"

        try:
            stanza = client_local["xep_0308"].build_correction(
                id_to_replace=message_id,
                mto=JID(chat_id),
                mtype=mtype,
                mbody=content,
            )

            # OMEMO encrypt for 1:1 chats (same path as send())
            if (
                "xep_0384" in account.registered_plugins
                and SLIXMPP_OMEMO_AVAILABLE
                and mtype == "chat"
            ):
                try:
                    xep_0384 = client_local["xep_0384"]
                    recipient_jid = JID(chat_id)
                    encrypted, errors = await xep_0384.encrypt_message(stanza, {recipient_jid})
                    if errors:
                        logger.info("OMEMO: edit encryption non-critical errors: %s", errors)
                    if encrypted is not None:
                        stanza = encrypted
                        # encrypt_message clear()s the stanza and rebuilds with only
                        # OMEMO elements — manually restore the <replace> element that
                        # was stripped during encryption (see slixmpp-omemo docstring:
                        # "other elements such as read markers are lost and have to be
                        # copied over manually").
                        stanza["replace"]["id"] = message_id
                        # XEP-0380 EME hint for compatibility
                        if "xep_0380" in account.registered_plugins:
                            try:
                                import oldmemo
                                ns = oldmemo.oldmemo.NAMESPACE
                                stanza["eme"]["namespace"] = ns
                                stanza["eme"]["name"] = client_local["xep_0380"].mechanisms[ns]
                            except Exception:
                                pass
                except Exception as exc:
                    logger.warning("OMEMO: edit encryption failed for %s (%s), sending plaintext", chat_id, exc)

            stanza.send()
            msg_id = None
            try:
                msg_id = stanza["id"]
            except Exception:
                pass
            return SendResult(success=True, message_id=msg_id)
        except Exception as exc:
            logger.exception("xmpp: edit_message failed")
            return SendResult(success=False, error=str(exc), retryable=True)

    # -----------------------------------------------------------------
    # XEP-0424 Message Retraction (delete_message)
    # -----------------------------------------------------------------

    async def delete_message(
        self,
        chat_id: str,
        message_id: str,
    ) -> bool:
        """Delete a previously sent message using XEP-0424 Message Retraction."""
        account, chat_id = self._resolve(chat_id)
        client_local = account.client
        if client_local is None or not getattr(self, "_running", True):
            return False

        if "xep_0424" not in account.registered_plugins:
            return False

        mtype = "groupchat" if self._is_muc(chat_id) else "chat"

        # MUC retractions require the room-assigned <stanza-id> (XEP-0359 /
        # XEP-0424 §5.1), not the client-generated message ID. The adapter
        # does not currently capture reflected room stanzas, so returning
        # False for group chats until MUC stanza-id mapping is implemented.
        if mtype == "groupchat":
            return False

        try:
            client_local["xep_0424"].send_retraction(
                mto=JID(chat_id),
                id=message_id,
                mtype=mtype,
                include_fallback=False,
            )
            return True
        except Exception as exc:
            logger.warning("xmpp: delete_message failed: %s", exc)
            return False

    # -----------------------------------------------------------------
    # XEP-0394 Message Markup helper
    # -----------------------------------------------------------------

    def _build_markup(
        self,
        body: str,
    ) -> Any:
        """Return a slixmpp Markup element with basic formatting hints.

        Supports Markdown-lite in body:
        - **bold** or __bold__ → emphasis
        - `code` or ``code`` → code span
        - ```code block``` → block-code
        """
        try:
            from slixmpp.plugins.xep_0394.stanza import Markup, Span, BlockCode, EmphasisType, CodeType
        except ImportError:
            return None
        markup = Markup(parent=None)
        spans: List[Any] = []
        import re
        for m in re.finditer(r'\*\*(.+?)\*\*|__(.+?)__', body, re.DOTALL):
            start = m.start()
            end = m.end()
            span = Span(parent=markup)
            span["start"] = start
            span["end"] = end
            span.xml.append(EmphasisType(parent=span).xml)
            spans.append(span)
        for m in re.finditer(r'`{1,2}([^`]+)`{1,2}', body, re.DOTALL):
            start = m.start()
            end = m.end()
            span = Span(parent=markup)
            span["start"] = start
            span["end"] = end
            span.xml.append(CodeType(parent=span).xml)
            spans.append(span)
        for m in re.finditer(r'```(.+?)```', body, re.DOTALL):
            start = m.start()
            end = m.end()
            bcode = BlockCode(parent=markup)
            bcode["start"] = start
            bcode["end"] = end
            spans.append(bcode)
        for s in spans:
            markup.xml.append(s.xml)
        return markup if spans else None

    async def _send_encrypted(
        self, chat_id: str, content: str, account: Optional[_Account] = None
    ) -> SendResult:
        """Send an OMEMO-encrypted 1:1 chat message, splitting long bodies.

        Each chunk is encrypted and sent as its own stanza. The result of the
        last chunk is returned; the first failing chunk short-circuits.
        """
        if account is None:
            account, chat_id = self._resolve(chat_id)
        if account.client is None:
            return SendResult(success=False, error="xmpp not connected", retryable=True)
        chunks = self._chunk_body(content)
        last_result = SendResult(success=True)
        for chunk in chunks:
            last_result = await self._send_encrypted_one(chat_id, chunk, account)
            if not last_result.success:
                return last_result
        return last_result

    async def _send_encrypted_one(
        self, chat_id: str, content: str, account: Optional[_Account] = None
    ) -> SendResult:
        """Encrypt and send a single OMEMO stanza (one chunk)."""
        if account is None:
            account, chat_id = self._resolve(chat_id)
        client_local = account.client
        if client_local is None:
            return SendResult(success=False, error="xmpp not connected", retryable=True)
        xep_0384 = client_local["xep_0384"]
        mtype = "chat"
        stanza = client_local.make_message(mto=chat_id, mtype=mtype)
        stanza["body"] = content
        stanza.set_from(client_local.boundjid)

        recipient_jid = JID(chat_id)
        message, encryption_errors = await xep_0384.encrypt_message(stanza, {recipient_jid})

        if encryption_errors:
            logger.info("OMEMO: encryption non-critical errors: %s", encryption_errors)

        if message is None:
            logger.warning("OMEMO: nothing to encrypt, falling back to plaintext")
            stanza = client_local.send_message(mto=chat_id, mbody=content, mtype=mtype, mchat_state="active")
            msg_id = None
            try:
                msg_id = stanza["id"]
            except Exception:
                pass
            return SendResult(success=True, message_id=msg_id, raw_response=stanza)

        # Explicit Message Encryption (XEP-0380) hint for compatibility.
        # Only set it when the plugin is actually registered; without it the
        # 'eme' interface doesn't exist and accessing it logs an "Unknown
        # stanza interface" warning per slixmpp.
        if "xep_0380" in account.registered_plugins:
            try:
                import oldmemo
                ns = oldmemo.oldmemo.NAMESPACE
                message["eme"]["namespace"] = ns
                message["eme"]["name"] = client_local["xep_0380"].mechanisms[ns]
            except Exception:
                pass

        # Attach XEP-0085 chat state after encryption (encrypt_message clears
        # non-OMEMO elements, so we set it on the encrypted message object).
        if "xep_0085" in account.registered_plugins:
            try:
                message["chat_state"] = "active"
            except Exception:
                pass
        message.send()
        msg_id = None
        try:
            msg_id = message["id"]
        except Exception:
            pass
        return SendResult(success=True, message_id=msg_id, raw_response=message)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        account, chat_id = self._resolve(chat_id, metadata)
        if account.client is None or "xep_0085" not in account.registered_plugins or not getattr(self, "_running", True):
            return
        mtype = "groupchat" if self._is_muc(chat_id) else "chat"
        try:
            msg = account.client.make_message(mto=chat_id, mtype=mtype)
            msg["chat_state"] = "composing"
            msg["no-store"] = True
            msg.send()
        except Exception:
            logger.debug("xmpp: send_typing failed", exc_info=True)

    async def stop_typing(self, chat_id: str) -> None:
        account, chat_id = self._resolve(chat_id)
        if account.client is None or "xep_0085" not in account.registered_plugins or not getattr(self, "_running", True):
            return
        mtype = "groupchat" if self._is_muc(chat_id) else "chat"
        try:
            msg = account.client.make_message(mto=chat_id, mtype=mtype)
            msg["chat_state"] = "active"
            msg["no-store"] = True
            msg.send()
        except Exception:
            logger.debug("xmpp: stop_typing failed", exc_info=True)

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        **kwargs,
    ) -> SendResult:
        return await self._upload_and_send(chat_id, image_path, caption)

    async def send_document(
        self,
        chat_id: str,
        path: str,
        caption: Optional[str] = None,
        **kwargs,
    ) -> SendResult:
        return await self._upload_and_send(chat_id, path, caption)

    async def send_video(
        self,
        chat_id: str,
        path: str,
        caption: Optional[str] = None,
        **kwargs,
    ) -> SendResult:
        return await self._upload_and_send(chat_id, path, caption)

    async def _upload_and_send(
        self, chat_id: str, path: str, caption: Optional[str], account: Optional[_Account] = None
    ) -> SendResult:
        if account is None:
            account, chat_id = self._resolve(chat_id)
        client_local = account.client
        if client_local is None or not getattr(self, "_running", True):
            return SendResult(success=False, error="xmpp not connected", retryable=True)
        if "xep_0363" not in account.registered_plugins:
            return SendResult(
                success=False,
                error="xmpp HTTP File Upload (XEP-0363) not available",
                retryable=False,
            )
        content_type, _ = mimetypes.guess_type(path)
        upload_kwargs: Dict[str, Any] = {
            "filename": Path(path).name,
            "input_file": path,
        }
        if content_type:
            upload_kwargs["content_type"] = content_type
        try:
            upload = client_local["xep_0363"].upload_file
            try:
                url = await upload(**upload_kwargs)
            except TypeError:
                upload_kwargs.pop("content_type", None)
                url = await upload(**upload_kwargs)
        except Exception as exc:
            logger.exception("xmpp: HTTP upload (XEP-0363) failed")
            return SendResult(success=False, error=str(exc), retryable=True)

        body = url if not caption else f"{caption}\n{url}"
        mtype = "groupchat" if self._is_muc(chat_id) else "chat"
        try:
            stanza = client_local.send_message(mto=chat_id, mbody=body, mtype=mtype)
            msg_id = None
            try:
                msg_id = stanza["id"]
            except Exception:
                pass
            return SendResult(success=True, message_id=msg_id, raw_response=stanza)
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=True)

    # -----------------------------------------------------------------
    # Lifecycle hooks (reactions)
    # -----------------------------------------------------------------

    def _reactions_allowed(self, event: MessageEvent) -> bool:
        if not self._reactions_enabled:
            return False
        sender = getattr(getattr(event, "source", None), "user_id", None)
        chat_id = getattr(getattr(event, "source", None), "chat_id", "")
        account, _chat_id = self._resolve(chat_id)
        if sender and not account.allow_all_users:
            if account.allowed_users and self._bare(sender) not in account.allowed_users:
                return False
        return True

    def _extract_reaction_target(self, event: MessageEvent) -> Optional[str]:
        return getattr(event, "message_id", None) or None

    def _send_reaction(self, chat_id: str, target_id: str, reactions: list[str]) -> None:
        """Send a reaction message with the correct type per XEP-0444 §4.

        XEP-0444 says message type SHOULD be 'chat' or 'groupchat'.
        Gajim enforces this strictly and rejects type='normal' reactions.
        """
        account, chat_id = self._resolve(chat_id)
        client_local = account.client
        if client_local is None or "xep_0444" not in account.registered_plugins:
            return
        mtype = "groupchat" if self._is_muc(chat_id) else "chat"
        msg = client_local.make_message(mto=chat_id, mtype=mtype)
        client_local["xep_0444"].set_reactions(msg, target_id, reactions)
        msg.enable("store")
        msg.send()

    def _can_react(self, chat_id: str) -> bool:
        account, _chat_id = self._resolve(chat_id)
        return account.client is not None and "xep_0444" in account.registered_plugins

    async def on_processing_start(self, event: MessageEvent) -> None:
        if not self._reactions_allowed(event):
            return
        target_id = self._extract_reaction_target(event)
        if target_id and self._can_react(event.source.chat_id):
            try:
                self._send_reaction(event.source.chat_id, target_id, ["👀"])
                self._pending_reactions[target_id] = event
            except Exception:
                logger.debug("xmpp: failed to send 👀 reaction", exc_info=True)

    async def on_processing_complete(
        self, event: MessageEvent, outcome: ProcessingOutcome
    ) -> None:
        if not self._reactions_allowed(event):
            return
        if outcome == ProcessingOutcome.CANCELLED:
            return
        target_id = self._extract_reaction_target(event)
        if not target_id or not self._can_react(event.source.chat_id):
            return
        try:
            # Remove in-progress reaction
            self._send_reaction(event.source.chat_id, target_id, [])
        except Exception:
            logger.debug("xmpp: failed to remove 👀 reaction", exc_info=True)
        try:
            if outcome == ProcessingOutcome.SUCCESS:
                self._send_reaction(event.source.chat_id, target_id, ["✅"])
            elif outcome == ProcessingOutcome.FAILURE:
                self._send_reaction(event.source.chat_id, target_id, ["❌"])
        except Exception:
            logger.debug("xmpp: failed to send final reaction", exc_info=True)
        finally:
            self._pending_reactions.pop(target_id, None)

    # -----------------------------------------------------------------
    # Clarify via XEP-0004 Data Forms
    # -----------------------------------------------------------------

    async def send_clarify(
        self,
        chat_id: str,
        question: str,
        choices: Optional[list],
        clarify_id: str,
        session_key: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        target = chat_id
        account, chat_id = self._resolve(chat_id, metadata)
        client_local = account.client
        if client_local is None:
            return SendResult(success=False, error="xmpp not connected", retryable=True)

        if not choices or "xep_0004" not in account.registered_plugins:
            # Fallback to text-based clarify
            from tools.clarify_gateway import mark_awaiting_text
            if choices:
                lines = [f"❓ {question}", ""]
                for i, choice in enumerate(choices, start=1):
                    lines.append(f"  {i}. {choice}")
                lines.append("")
                lines.append("Reply with the number, the option text, or your own answer.")
                text = "\n".join(lines)
                mark_awaiting_text(clarify_id)
            else:
                text = f"❓ {question}"
            return await self.send(chat_id=target, content=text, metadata=metadata)

        mtype = "groupchat" if self._is_muc(chat_id) else "chat"
        try:
            form = client_local["xep_0004"].make_form(
                ftype="form", title=question, instructions="Select an option and submit."
            )
            form.add_field(
                var="clarify_id",
                ftype="hidden",
                value=clarify_id,
            )
            options = [
                {"label": str(c), "value": str(c)}
                for c in (choices or [])
            ]
            options.append({"label": "Other (type your own answer)", "value": "__other__"})
            form.add_field(
                var="answer",
                ftype="list-single",
                label=question,
                options=options,
            )

            msg = client_local.make_message(mto=chat_id, mtype=mtype)
            msg["body"] = question
            msg["form"] = form
            msg.send()

            msg_id = None
            try:
                msg_id = msg["id"]
            except Exception:
                pass
            return SendResult(success=True, message_id=msg_id, raw_response=msg)
        except Exception as exc:
            logger.exception("xmpp: send_clarify with data form failed")
            return SendResult(success=False, error=str(exc), retryable=True)

    # -----------------------------------------------------------------
    # Ad-Hoc Commands (XEP-0050)
    # -----------------------------------------------------------------

    async def _setup_adhoc_commands(self, account: Optional[_Account] = None) -> None:
        account = account or self._accounts[0]
        client_local = account.client
        if client_local is None or "xep_0050" not in account.registered_plugins:
            logger.warning("xmpp: ad-hoc commands skipped (no xep_0050 plugin)")
            return
        try:
            xep_0050 = client_local["xep_0050"]
            for node, name, note in [
                ("ping",   "Ping",   "Pong! Hermes gateway is alive."),
                ("status", "Status", f"Hermes gateway running. JID: {account.jid}"),
                ("help",   "Help",   "Available: Ping, Status, Help"),
            ]:
                xep_0050.add_command(
                    jid=client_local.boundjid,
                    node=node,
                    name=name,
                    handler=lambda iq, session, _note=note: self._adhoc_simple_result(iq, session, _note),
                )
                logger.info("xmpp: registered ad-hoc command '%s' at %s", node, client_local.boundjid)
            if "xep_0115" in account.registered_plugins:
                client_local["xep_0115"].update_caps()
                logger.info("xmpp: caps updated after registering ad-hoc commands")
        except Exception:
            logger.debug("xmpp: failed to register ad-hoc commands", exc_info=True)

    def _adhoc_simple_result(self, iq: Any, session: Dict[str, Any], note: str) -> Dict[str, Any]:
        action = iq["command"]["action"] if iq else session.get("action", "execute")
        logger.info("adhoc: %s from=%s action=%s", note, iq["from"] if iq else "?", action)
        session["notes"] = [("info", note)]
        session["payload"] = None
        session["has_next"] = False
        session["next"] = None
        session["status"] = "completed"
        return session

    # -----------------------------------------------------------------
    # Voice messages via XEP-0447 SFS
    # -----------------------------------------------------------------

    async def send_voice(
        self,
        chat_id: str,
        path: str,
        **kwargs,
    ) -> SendResult:
        target = chat_id
        account, chat_id = self._resolve(chat_id)
        client_local = account.client
        if client_local is None or not getattr(self, "_running", True):
            return SendResult(success=False, error="xmpp not connected", retryable=True)
        if "xep_0447" not in account.registered_plugins or "xep_0363" not in account.registered_plugins:
            return await self._upload_and_send(target, path, caption=None)

        content_type, _ = mimetypes.guess_type(path)
        upload_kwargs: Dict[str, Any] = {
            "filename": Path(path).name,
            "input_file": path,
        }
        if content_type:
            upload_kwargs["content_type"] = content_type
        try:
            upload = client_local["xep_0363"].upload_file
            try:
                url = await upload(**upload_kwargs)
            except TypeError:
                upload_kwargs.pop("content_type", None)
                url = await upload(**upload_kwargs)
        except Exception as exc:
            logger.exception("xmpp: HTTP upload for voice failed")
            return SendResult(success=False, error=str(exc), retryable=True)

        mtype = "groupchat" if self._is_muc(chat_id) else "chat"
        try:
            sfs = client_local["xep_0447"].get_sfs(
                path=Path(path),
                uris=[url],
                media_type=content_type or "audio/ogg",
                desc="Voice message",
                disposition="inline",
            )
            msg = client_local.make_message(mto=chat_id, mtype=mtype)
            msg["body"] = "[Voice message]"
            msg["sfs"] = sfs
            msg.send()

            msg_id = None
            try:
                msg_id = msg["id"]
            except Exception:
                pass
            return SendResult(success=True, message_id=msg_id, raw_response=msg)
        except Exception as exc:
            logger.exception("xmpp: send_voice via SFS failed")
            return SendResult(success=False, error=str(exc), retryable=True)

    # -----------------------------------------------------------------
    # Misc
    # -----------------------------------------------------------------

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        account, chat_id = self._resolve(chat_id)
        chat_type = "group" if self._is_muc(chat_id) else "dm"
        info: Dict[str, Any] = {"chat_id": chat_id, "type": chat_type, "name": chat_id}
        if len(self._accounts) > 1:
            info["account"] = account.bare
        return info

    # MUC-only subdomains by strong convention. "chat." is deliberately NOT
    # here: Snikket (and others) recommend installing to chat.example.com as
    # the primary *user* domain, so alice@chat.example.com is a 1:1 contact,
    # not a room. Membership is driven by _known_mucs / _known_dms instead.
    _MUC_DOMAIN_PREFIXES = ("conference.", "muc.", "rooms.", "groups.")

    def _is_muc(self, chat_id: str) -> bool:
        # Explicit knowledge wins over any heuristic. Room/DM classification is
        # a property of the JID, not of the account that talks to it, so all
        # accounts' knowledge counts here.
        if any(chat_id in account.known_mucs for account in self._accounts):
            return True
        if any(chat_id in account.known_dms for account in self._accounts):
            return False
        domain = chat_id.split("@", 1)[-1]
        return any(domain.startswith(p) for p in self._MUC_DOMAIN_PREFIXES)

    @staticmethod
    def _bare(jid: str) -> str:
        return jid.split("/", 1)[0] if "/" in jid else jid

    @staticmethod
    def _default_nick() -> str:
        return "hermes"


# ---------------------------------------------------------------------
# Standalone helper
# ---------------------------------------------------------------------

async def send_xmpp_message(
    pconfig: PlatformConfig,
    chat_id: str,
    message: str,
    *,
    thread_id: str | None = None,
    media_files: list[str] | None = None,
    force_document: bool = False,
) -> Dict[str, Any]:
    """One-shot send used by cron jobs and the send_message tool.

    With several accounts configured, only the one that owns the target chat
    is connected — logging every JID in just to deliver one message would be
    slow and noisy. Prefix the target with ``account_jid|`` (or set an
    ``XMPP_HOME_CHANNEL`` in that form) to pick the sending account explicitly.
    """
    adapter = XmppAdapter(pconfig)
    if not check_xmpp_requirements():
        return {"success": False, "error": "slixmpp not installed"}
    account, target_chat_id = adapter._resolve(chat_id)
    try:
        ok = await adapter.connect(accounts=[account])
        if not ok:
            return {"success": False, "error": adapter.fatal_error_message() or "connect failed"}
        if account.session_ready is not None:
            try:
                await asyncio.wait_for(account.session_ready.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                logger.warning("xmpp: session_start did not fire within 10s; sending anyway")
        last_result = None
        if message:
            last_result = await adapter.send(chat_id=target_chat_id, content=message)
            if not last_result.success:
                return {"success": False, "error": last_result.error}
        for media_path in media_files or []:
            last_result = await adapter.send_document(chat_id=target_chat_id, path=media_path)
            if not last_result.success:
                return {"success": False, "error": last_result.error}
        return {
            "success": True,
            "platform": "xmpp",
            "chat_id": target_chat_id,
            "account": account.bare,
            "message_id": getattr(last_result, "message_id", None),
        }
    finally:
        await adapter.disconnect()

# ---------------------------------------------------------------------
# Registration helpers
# ---------------------------------------------------------------------

def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _csv(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return ",".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


def _env_enablement() -> Optional[dict[str, Any]]:
    jid = os.getenv("XMPP_JID", "").strip()
    password = os.getenv("XMPP_PASSWORD", "").strip()
    # Extra accounts (XMPP_ACCOUNTS JSON, or numbered XMPP_JID_2/… pairs) can
    # stand on their own: with no XMPP_JID at all, the first of them becomes
    # the primary account so an accounts-only .env still enables the platform.
    extra_accounts = _parse_accounts_config(os.getenv("XMPP_ACCOUNTS", ""))
    extra_accounts.extend(_numbered_accounts_from_env())
    if not (jid and password):
        for candidate in list(extra_accounts):
            cjid = str(candidate.get("jid") or "").strip()
            cpassword = str(candidate.get("password") or "").strip()
            if cjid and cpassword:
                jid, password = cjid, cpassword
                extra_accounts.remove(candidate)
                break
    if not (jid and password):
        return None
    data: dict[str, Any] = {"jid": jid, "password": password}
    if extra_accounts:
        data["accounts"] = extra_accounts
    for env, key in (
        ("XMPP_HOST", "host"),
        ("XMPP_PORT", "port"),
        ("XMPP_MUC_ROOMS", "muc_rooms"),
        ("XMPP_MUC_NICK", "muc_nick"),
        ("XMPP_ALLOWED_USERS", "allowed_users"),
        ("XMPP_ALLOW_ALL_USERS", "allow_all_users"),
    ):
        value = os.getenv(env, "").strip()
        if value:
            data[key] = value
    return data

def _apply_yaml_config(yaml_cfg: dict, xmpp_cfg: dict) -> Optional[dict[str, Any]]:
    raw = dict(xmpp_cfg or {})
    extra = dict(raw.get("extra") or {})
    for key in (
        "jid", "password", "host", "port", "muc_rooms", "muc_nick",
        "allowed_users", "allow_all_users", "max_message_length",
    ):
        if key in raw and key not in extra:
            extra[key] = raw[key]

    # Additional JIDs. Keep them in `extra` for the in-process adapter and
    # mirror them into XMPP_ACCOUNTS so out-of-process senders (cron, the
    # send_message tool) see the same accounts.
    accounts = _parse_accounts_config(raw.get("accounts") or extra.get("accounts"))
    if accounts:
        extra["accounts"] = accounts
        if not os.getenv("XMPP_ACCOUNTS"):
            normalised = []
            for account in accounts:
                entry = dict(account)
                if "muc_rooms" in entry:
                    entry["muc_rooms"] = _csv(entry["muc_rooms"])
                if "allowed_users" in entry:
                    entry["allowed_users"] = _csv(entry["allowed_users"])
                normalised.append(entry)
            os.environ["XMPP_ACCOUNTS"] = json.dumps(normalised)

    # Merge omemo sub-config if present
    omemo_extra = {}
    if "omemo" in raw:
        omemo_raw = raw["omemo"]
        if isinstance(omemo_raw, dict):
            omemo_extra["omemo"] = omemo_raw
    if "omemo_enabled" in raw:
        omemo_extra.setdefault("omemo", {})["enabled"] = raw["omemo_enabled"]
    if "omemo_storage_path" in raw:
        omemo_extra.setdefault("omemo", {})["storage_path"] = raw["omemo_storage_path"]
    if omemo_extra:
        extra.update(omemo_extra)

    env_map = {
        "jid": "XMPP_JID",
        "password": "XMPP_PASSWORD",
        "host": "XMPP_HOST",
        "port": "XMPP_PORT",
        "muc_rooms": "XMPP_MUC_ROOMS",
        "muc_nick": "XMPP_MUC_NICK",
        "allowed_users": "XMPP_ALLOWED_USERS",
        "allow_all_users": "XMPP_ALLOW_ALL_USERS",
        "home_channel": "XMPP_HOME_CHANNEL",
    }
    for key, env in env_map.items():
        value = raw.get(key, extra.get(key))
        if key == "home_channel" and isinstance(value, dict):
            value = value.get("chat_id")
        if value is None or os.getenv(env):
            continue
        os.environ[env] = _csv(value)
    return extra or None


def validate_config(config: PlatformConfig) -> bool:
    extra = getattr(config, "extra", {}) or {}
    if (extra.get("jid") or os.getenv("XMPP_JID")) and (
        extra.get("password") or os.getenv("XMPP_PASSWORD")
    ):
        return True
    # An accounts-only configuration (no XMPP_JID / XMPP_PASSWORD) is valid as
    # long as at least one account carries a full credential pair.
    accounts = _parse_accounts_config(extra.get("accounts") if isinstance(extra, dict) else None)
    accounts.extend(_parse_accounts_config(os.getenv("XMPP_ACCOUNTS", "")))
    accounts.extend(_numbered_accounts_from_env())
    return any(
        str(a.get("jid") or "").strip() and str(a.get("password") or "").strip()
        for a in accounts
    )


def is_connected(config: PlatformConfig) -> bool:
    return validate_config(config)


def _build_adapter(config: PlatformConfig) -> XmppAdapter:
    return XmppAdapter(config)


def register(ctx) -> None:
    ctx.register_platform(
        name="xmpp",
        label="XMPP/Jabber",
        adapter_factory=_build_adapter,
        check_fn=check_xmpp_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["XMPP_JID", "XMPP_PASSWORD"],
        install_hint="Install dependencies with: uv pip install slixmpp==1.15.0 aiohttp==3.13.4",
        env_enablement_fn=_env_enablement,
        apply_yaml_config_fn=_apply_yaml_config,
        cron_deliver_env_var="XMPP_HOME_CHANNEL",
        standalone_sender_fn=send_xmpp_message,
        allowed_users_env="XMPP_ALLOWED_USERS",
        allow_all_env="XMPP_ALLOW_ALL_USERS",
        max_message_length=10000,
        emoji="💬",
        pii_safe=False,
        allow_update_command=True,
        platform_hint=(
            "You are communicating over XMPP/Jabber. Use plain text by default. "
            "XMPP clients vary in markdown rendering, so avoid heavy markdown tables. "
            "Keep replies reasonably concise unless the user asks for detail."
        ),
    )
