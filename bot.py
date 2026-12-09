"""Telegram bot that watches a BSC factory contract for `DistributorCreated`
events and reports the token contract + amount of tokens funded into the
freshly-deployed distributor.

Two background workers run side by side:

1. Chain monitor — polls `eth_getLogs` for new `DistributorCreated` events
   from the factory and pushes alerts to `TELEGRAM_CHAT_ID`.
2. Telegram listener — long-polls `getUpdates` and serves commands
   (`/menu`, `/check`, `/status`, `/lang`, `/help`, `/id`) plus inline
   button callbacks. `TELEGRAM_WHITELIST` limits who may use the bot and
   `TELEGRAM_ADMINS` who may change its settings. Each user has their own
   zh/en preference.
3. Housekeeping — claim-window reminders to the broadcast targets and
   health alerts to the admins.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv
from web3 import Web3
from web3.exceptions import BlockNotFound, TransactionNotFound
from web3.middleware import ExtraDataToPOAMiddleware
from web3.types import EventData, LogReceipt, RPCEndpoint

from i18n import LANG_LABEL, LANGS, t

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("distributor-bot")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Known factory contracts watched by default. Multiple deployments/versions
# can be tracked at once; FACTORY_ADDRESS may also be a comma-separated list.
DEFAULT_FACTORIES = [
    "0x000310fa98E36191ec79de241d72C6CA093EAfD3",
    "0x00306cEFc385c8767cA580913a3F88319a343FC0",
]
DEFAULT_FACTORY = ",".join(DEFAULT_FACTORIES)
# Free, keyless RPCs: used when <CHAIN>_RPC_URL is not set, and instead of
# one that refuses its API key (see _build_chain_ctx). publicnode is the only
# public BSC endpoint that serves eth_getLogs reliably (the official
# bsc-dataseed nodes answer every eth_getLogs with "limit exceeded"). Its
# limits shape the log polling below: at most 10 addresses and 10,000 blocks
# per eth_getLogs, and an address is required. The Boost factories are
# deployed at the same addresses on Ethereum and Base.
DEFAULT_RPCS = {
    "bsc": "https://bsc-rpc.publicnode.com",
    "eth": "https://ethereum-rpc.publicnode.com",
    "base": "https://base-rpc.publicnode.com",
}
DEFAULT_EXPLORERS = {
    "bsc": {
        "tx": "https://bscscan.com/tx/",
        "addr": "https://bscscan.com/address/",
        "token": "https://bscscan.com/token/",
    },
    "eth": {
        "tx": "https://etherscan.io/tx/",
        "addr": "https://etherscan.io/address/",
        "token": "https://etherscan.io/token/",
    },
    "base": {
        "tx": "https://basescan.org/tx/",
        "addr": "https://basescan.org/address/",
        "token": "https://basescan.org/token/",
    },
}
# Token page with a price chart, linked from every alert ({token} = the token
# contract). <CHAIN>_CHART_URL overrides it; set it empty to drop the button.
DEFAULT_CHART_URLS = {
    "bsc": "https://web3.okx.com/token/bsc/{token}",
    "eth": "https://web3.okx.com/token/ethereum/{token}",
    "base": "https://web3.okx.com/token/base/{token}",
}
DEFAULT_DISPLAY_NAMES = {
    "bsc": "BSC",
    "eth": "Ethereum",
    "base": "Base",
    "arb": "Arbitrum",
    "polygon": "Polygon",
    "op": "Optimism",
}

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
# Connection errors name the endpoint without a scheme: "Max retries exceeded
# with url: /v2/<KEY> (Caused by ...)" and "HTTPSConnectionPool(host='...')".
_URL_PATH_RE = re.compile(r"(\burl: )/[^\s'\"<>]*")
_HOST_RE = re.compile(r"(\bhost=')[^']*(')")
# A path segment or query value this long in an RPC URL is an API key
# (Alchemy, Ankr, NodeReal, QuickNode... put theirs in the path).
_URL_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{16,}")
_REDACT_KEYS: list[str] = []


def _register_redaction(secret: str) -> None:
    if secret and secret not in _REDACT_KEYS:
        _REDACT_KEYS.append(secret)


def _register_url_secrets(url: str) -> None:
    """Redact a key written straight into an RPC URL instead of passed via
    {API_KEY} / RPC_API_KEY: long path segments and query values, and a
    password."""
    parts = urlsplit(url)
    for token in _URL_TOKEN_RE.findall(f"{parts.path}?{parts.query}"):
        _register_redaction(token)
    if parts.password:
        _register_redaction(parts.password)


def _redact(text: str) -> str:
    out = text
    for secret in _REDACT_KEYS:
        out = out.replace(secret, "***")
    return out


def _scrub_for_user(text: str) -> str:
    """Scrub RPC URLs / keys from user-facing error messages.

    `requests` exceptions like ``403 Client Error: Forbidden for url:
    https://rpc.example.com/<KEY>`` would otherwise leak the endpoint
    and credential into a Telegram reply, which can be screenshotted.
    Plain text: use `_error_for_user` for a Telegram (HTML) message.
    """
    text = _URL_PATH_RE.sub(r"\1<rpc>", _URL_RE.sub("<rpc>", _redact(text)))
    return _HOST_RE.sub(r"\1<rpc>\2", text)


def _rpc_error_text(exc: BaseException) -> str:
    """The node's own error message, when there is one.

    Some RPCs send JSON-RPC errors with an HTTP error status — publicnode
    answers 403 to more than 10 addresses or to blocks older than its history
    — and `requests` reduces those to "403 Client Error: Forbidden for url".
    The JSON-RPC error in the response body says what actually went wrong.
    """
    response = getattr(exc, "response", None)
    if isinstance(exc, requests.HTTPError) and response is not None:
        try:
            body = response.json()
        except ValueError:
            body = None
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict) and err.get("message"):
            return f"HTTP {response.status_code}: {err['message']}"
        # Ankr: {"error": "message: API key not found, ..."}; others put a
        # bare message, or plain text, in the body.
        if isinstance(err, str) and err.strip():
            return f"HTTP {response.status_code}: {err.strip()}"
        if isinstance(body, dict) and isinstance(body.get("message"), str):
            return f"HTTP {response.status_code}: {body['message'].strip()}"
        text = (getattr(response, "text", "") or "").strip()
        if body is None and text and len(text) <= 200 and not text.startswith("<"):
            return f"HTTP {response.status_code}: {text}"
    return str(exc)


# The RPC refused the request for want of a (valid) API key or access, as
# opposed to being down, slow or rate-limiting
_RPC_KEY_REFUSED_RE = re.compile(
    r"unauthori[sz]ed|api[ _-]?key|access key|authenticat|invalid (?:key|token)"
    r"|project id|forbidden|access denied|permission denied|not allowed|whitelist",
    re.I,
)


def _is_key_refusal(exc: BaseException) -> bool:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return True
    return bool(_RPC_KEY_REFUSED_RE.search(_rpc_error_text(exc)))


def _error_for_user(exc: BaseException, limit: int = 300) -> str:
    """`exc` for a Telegram (HTML) message: the node's own message when there
    is one, without RPC URLs or keys, cut to `limit` characters and escaped
    (a bare "<rpc>" would make Telegram reject the whole message)."""
    text = _scrub_for_user(_rpc_error_text(exc)) or type(exc).__name__
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    return html.escape(text, quote=False)


# RPC failures worth explaining in plain words to whoever ran /check
_RPC_HISTORY_RE = re.compile(
    r"archive|missing trie node|pruned|historical state|state (?:is )?not available", re.I,
)
_RPC_RATE_LIMIT_RE = re.compile(r"\b429\b|rate.?limit|too many requests|capacity|quota", re.I)
_RPC_TIMEOUT_RE = re.compile(r"timed? ?out", re.I)


def rpc_error_message(exc: BaseException, lang: str) -> str:
    """A /check failure for the user: known causes (history beyond the
    node's, timeouts, rate limits, unreachable node) in plain words, anything
    else as the node's own scrubbed message."""
    raw = _rpc_error_text(exc)
    if _RPC_HISTORY_RE.search(raw):
        key = "rpc_err_history"
    elif isinstance(exc, requests.Timeout) or _RPC_TIMEOUT_RE.search(raw):
        key = "rpc_err_timeout"
    elif _RPC_RATE_LIMIT_RE.search(raw):
        key = "rpc_err_rate_limit"
    elif isinstance(exc, requests.ConnectionError):
        key = "rpc_err_unreachable"
    else:
        return t(lang, "rpc_error", err=_error_for_user(exc))
    log.info("RPC error shown as %s: %s", key, _scrub_for_user(raw))
    return t(lang, key)


def _clean_env_value(raw: str) -> str:
    """Strip whitespace and accidental angle-bracket wrapping.

    Some Railway / dashboard paste flows end up with values like
    ``<https://rpc.ankr.com/...>`` instead of the bare URL, which makes
    `requests` reject the URL with "No connection adapters were found
    for '<https...>'". Tolerate the wrapping so the bot still boots.
    """
    s = raw.strip()
    while s.startswith("<") and s.endswith(">") and len(s) >= 2:
        s = s[1:-1].strip()
    return s


def _chain_env(
    key: str,
    suffix: str,
    *,
    legacy_fallback: bool = False,
    default: str = "",
) -> str:
    """Read `<KEY>_<SUFFIX>`, then optionally fall back to bare `<SUFFIX>`."""
    val = _clean_env_value(os.getenv(f"{key.upper()}_{suffix}", ""))
    if val:
        return val
    if legacy_fallback:
        legacy = _clean_env_value(os.getenv(suffix, ""))
        if legacy:
            return legacy
    return default


@dataclass(frozen=True)
class ChainCtx:
    key: str
    display_name: str
    w3: Web3
    # One or more factory contracts to watch for `DistributorCreated`. Multiple
    # factories (e.g. different deployment versions) can be tracked at once.
    factory_addresses: tuple[str, ...]
    # Maps a DistributorCreated topic0 (lowercase) -> web3 event class able to
    # decode that signature. Lets the bot accept both V1 and V2 events.
    factory_event_decoders: dict[str, Any]
    explorer_tx: str
    explorer_addr: str
    explorer_token: str
    state_file: Path
    distributors_file: Path
    # Persisted negative cache: addresses whose TimeSet event collided with
    # ours but that aren't OKX Boost distributors (no `token()` getter).
    non_distributors_file: Path
    # Price-chart page template ({token}), "" for none
    chart_url: str = ""
    # Host of the RPC endpoint (no path or key), to tell the user about its limits
    rpc_host: str = ""
    # The variable whose RPC refused its key, when the free default is used
    # instead ("" when the configured RPC, or the default, is used as such)
    rpc_fallback_from: str = ""

    @property
    def health_file(self) -> Path:
        """Persisted last Boost event (see note_boost_event)."""
        return self.state_file.with_name(f".health.{self.key}.json")

    @property
    def reminders_file(self) -> Path:
        """Persisted claim-window reminders (see schedule_claim_reminders)."""
        return self.state_file.with_name(f".reminders.{self.key}.json")

    @property
    def factory_addresses_lc(self) -> frozenset[str]:
        """Lowercased factory addresses for fast membership checks."""
        return frozenset(a.lower() for a in self.factory_addresses)

    @property
    def factory_display(self) -> str:
        """Human-readable list of the watched factory addresses."""
        return ", ".join(self.factory_addresses)


TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def _parse_chat_ids(raw: str) -> list[str]:
    """Comma-separated default broadcast targets. Each kept as a string so
    Telegram receives the exact id (negative ints for groups/channels)."""
    return [x.strip() for x in raw.split(",") if x.strip()]


DEFAULT_CHAT_IDS = _parse_chat_ids(TELEGRAM_CHAT_ID)
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "180"))  # default 3 min
BLOCK_LOOKBACK = int(os.getenv("BLOCK_LOOKBACK", "20"))
MAX_BLOCK_RANGE = int(os.getenv("MAX_BLOCK_RANGE", "1000"))
# When the saved block progress is older than the history the RPC keeps (free
# nodes answer "Archive requests require a personal token"), skip ahead to
# the oldest block it still serves and tell the admins, instead of retrying
# the refused blocks until someone sends /skip. 0 = hold and retry.
AUTO_SKIP_HISTORY = os.getenv("AUTO_SKIP_HISTORY", "1").strip().lower() not in (
    "0", "false", "no", "off",
)
# Only scan blocks at least this many blocks behind the head. Guards against
# reorgs and against load-balanced public RPCs whose backends trail the head a
# little: those either reject a range past their own head or quietly return
# nothing for it, and the second case would skip events for good.
CONFIRMATIONS = max(0, int(os.getenv("CONFIRMATIONS", "3")))
MIN_POLL_INTERVAL = float(os.getenv("MIN_POLL_INTERVAL", "5"))
MAX_POLL_INTERVAL = float(os.getenv("MAX_POLL_INTERVAL", "3600"))


def _parse_decimal(raw: str, default: str) -> Decimal:
    try:
        return Decimal(raw)
    except (InvalidOperation, ValueError):
        log.warning("Invalid decimal %r, falling back to %s", raw, default)
        return Decimal(default)


# Skip broadcasts whose funding amount is below this threshold (in token units,
# already divided by 10**decimals). Set to 0 to disable filtering.
MIN_TOKEN_AMOUNT: Decimal = _parse_decimal(
    os.getenv("MIN_TOKEN_AMOUNT", "30000"), "30000"
)
USER_LANG_FILE = Path(os.getenv("USER_LANG_FILE", ".user_lang.json"))
RUNTIME_CONFIG_FILE = Path(os.getenv("RUNTIME_CONFIG_FILE", ".runtime_config.json"))
SUBSCRIBERS_FILE = Path(os.getenv("SUBSCRIBERS_FILE", ".subscribers.json"))

# Per-chain state files use this dir + the chain key.
STATE_DIR = Path(os.getenv("STATE_DIR", ".")).resolve()

# Two promo cards appended to every broadcast as inline buttons. Override
# (or blank out) any of them via env vars.
FOOTER_BTN1_TEXT = os.getenv("FOOTER_BTN1_TEXT", "Okx钱包 45%返佣开通联系@xiaoc888")
FOOTER_BTN1_URL = os.getenv("FOOTER_BTN1_URL", "https://t.me/xiaoc888")
FOOTER_BTN2_TEXT = os.getenv("FOOTER_BTN2_TEXT", "Boost数据看板")
FOOTER_BTN2_URL = os.getenv("FOOTER_BTN2_URL", "https://dune.com/0xxiaoc/okx-dex-boost")

# Optional one-shot backfill on startup: scan this many blocks back from head
# to populate the distributor store so existing distributors are watched for
# TimeSet events. 0 disables (only NEW DistributorCreated events are tracked).
BACKFILL_BLOCKS = int(os.getenv("BACKFILL_BLOCKS", "0"))

# When a TimeSet event arrives from a distributor we've never seen (bot was
# down, or it was created before BACKFILL_BLOCKS), scan the factory's
# DistributorCreated history this many blocks backward from the TimeSet
# block to recover the original token/owner/operator/funding tx. Set to 0
# to disable the reverse trace (the distributor will still be persisted
# with just the token address from `distributor.token()`).
REVERSE_LOOKUP_BLOCKS = int(os.getenv("REVERSE_LOOKUP_BLOCKS", "200000"))

# Cap on addresses sent in a single eth_getLogs call. publicnode rejects more
# than 10 ("A maximum of 10 addresses is allowed"); raise it on an RPC that
# takes bigger address arrays to cut the number of calls per poll. When the
# RPC refuses the count anyway, the chain lowers it for the rest of the run
# (see get_logs_chunked).
LOGS_ADDRESS_CHUNK = max(1, int(os.getenv("LOGS_ADDRESS_CHUNK", "10")))

# How TimeSet (claim window) events are found:
#   auto    — query the TimeSet topic across the whole chain, which also catches
#             distributors the bot never saw created (offline, before
#             BACKFILL_BLOCKS, or from a factory not in FACTORY_ADDRESS). Many
#             RPCs, publicnode included, answer that eth_getLogs needs an
#             address: the chain then polls its known distributors instead and
#             re-checks every TIMESET_TOPIC_REFUSED_PAUSE. Other errors retry
#             the range; after TIMESET_TOPIC_MAX_FAILURES in a row the chain
#             polls known distributors for TIMESET_TOPIC_PAUSE, then re-checks.
#   address — query only the distributors in the store, LOGS_ADDRESS_CHUNK per
#             call, in the same eth_getLogs as Withdrawn.
TIMESET_SCAN = os.getenv("TIMESET_SCAN", "auto").strip().lower()
if TIMESET_SCAN not in ("auto", "address"):
    log.warning("TIMESET_SCAN=%r is not supported, falling back to 'auto'", TIMESET_SCAN)
    TIMESET_SCAN = "auto"
TIMESET_TOPIC_MAX_FAILURES = 3
TIMESET_TOPIC_PAUSE = 600.0
TIMESET_TOPIC_REFUSED_PAUSE = 3600.0

# After this many failed polls in a row, log a hint that the RPC probably
# doesn't serve eth_getLogs (and repeat it every RPC_FAILURE_HINT_EVERY).
RPC_FAILURE_HINT_AFTER = 3
RPC_FAILURE_HINT_EVERY = 100

DEFAULT_LANG = os.getenv("DEFAULT_LANG", "zh").strip().lower()
if DEFAULT_LANG not in LANGS:
    log.warning("DEFAULT_LANG=%r is not supported, falling back to 'zh'", DEFAULT_LANG)
    DEFAULT_LANG = "zh"


def _parse_id_list(raw: str) -> set[int]:
    out: set[int] = set()
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            out.add(int(token))
        except ValueError:
            log.warning("Ignoring invalid Telegram user id: %r", token)
    return out


WHITELIST = _parse_id_list(os.getenv("TELEGRAM_WHITELIST", ""))
# Users who may change settings (/interval, /minamount, /skip, /activate...).
# Defaults to TELEGRAM_WHITELIST, so a whitelist-only setup keeps working as
# before. With neither set, anyone can use the read-only commands and nobody
# can change settings from Telegram.
ADMINS = _parse_id_list(os.getenv("TELEGRAM_ADMINS", "")) or set(WHITELIST)

# Two on-chain signatures of DistributorCreated are supported:
#   V1 (legacy): DistributorCreated(address,address,address,address)
#   V2 (current): DistributorCreated(address,address,address,address,uint256)
# V2 added an `initialTotalAmount` arg, which changed topic0. Both are matched
# so distributors from either factory version are detected.
DISTRIBUTOR_CREATED_TOPIC_V1 = (
    "0xe31b7f4b4f3b6042afb5723869d989be921bea013625e326792f25a623ea6c20"
)
DISTRIBUTOR_CREATED_TOPIC_V2 = (
    "0xcf9068cf0507f6c18ee38fd73ba24a528f514f0e73ad08229b6db0541071d48d"
)
# Used in eth_getLogs topic filters (topics[0] accepts a list = OR match).
DISTRIBUTOR_CREATED_TOPICS = [
    DISTRIBUTOR_CREATED_TOPIC_V2,
    DISTRIBUTOR_CREATED_TOPIC_V1,
]
TRANSFER_TOPIC = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)
TIMESET_TOPIC = (
    "0xc9b314c8a07c5f83e76af625ee63e74d2ec57a51f82a471792a9799bda395e40"
)
WITHDRAWN_TOPIC = (
    "0x7084f5476618d8e60b11ef0d7d3f06914655adb8793e28ff7f018d4c76d505d5"
)

ERC20_ABI = json.loads(
    """[
    {"constant":true,"inputs":[],"name":"name","outputs":[{"name":"","type":"string"}],"type":"function"},
    {"constant":true,"inputs":[],"name":"symbol","outputs":[{"name":"","type":"string"}],"type":"function"},
    {"constant":true,"inputs":[],"name":"decimals","outputs":[{"name":"","type":"uint8"}],"type":"function"}
    ]"""
)

# Minimal ABI used to ask an unknown distributor which token it serves.
DISTRIBUTOR_TOKEN_ABI = json.loads(
    """[
    {"inputs":[],"name":"token","outputs":[{"name":"","type":"address"}],"stateMutability":"view","type":"function"}
    ]"""
)

# Minimal ABI to read an ERC20 balance. Used as a funding-amount fallback for
# TimeSet events, whose logs carry no amount of their own.
ERC20_BALANCE_ABI = json.loads(
    """[
    {"constant":true,"inputs":[{"name":"","type":"address"}],"name":"balanceOf","outputs":[{"name":"","type":"uint256"}],"type":"function"}
    ]"""
)

DISTRIBUTOR_CREATED_ABI_V1 = {
    "anonymous": False,
    "inputs": [
        {"indexed": True, "name": "owner", "type": "address"},
        {"indexed": True, "name": "operator", "type": "address"},
        {"indexed": False, "name": "token", "type": "address"},
        {"indexed": False, "name": "distributorAddress", "type": "address"},
    ],
    "name": "DistributorCreated",
    "type": "event",
}

DISTRIBUTOR_CREATED_ABI_V2 = {
    "anonymous": False,
    "inputs": [
        {"indexed": True, "name": "owner", "type": "address"},
        {"indexed": True, "name": "operator", "type": "address"},
        {"indexed": False, "name": "token", "type": "address"},
        {"indexed": False, "name": "distributorAddress", "type": "address"},
        {"indexed": False, "name": "initialTotalAmount", "type": "uint256"},
    ],
    "name": "DistributorCreated",
    "type": "event",
}

TX_HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")
CHAIN_KEY_RE = re.compile(r"^[a-z0-9_-]+$")
DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
BOT_STARTED_AT = time.time()
LAST_BLOCK_LOCK = threading.Lock()
LAST_BLOCK_SEEN: dict[str, int] = {}
# chain_key -> True when a /skip command asked the monitor to fast-forward
# its last_block to the chain head, dropping any unscanned backlog. The
# monitor thread consumes (and clears) the flag at the top of its loop.
SKIP_REQUEST: dict[str, bool] = {}


def request_skip_to_head(chain_key: str) -> None:
    """Mark `chain_key` so its monitor loop jumps last_block to head."""
    with LAST_BLOCK_LOCK:
        SKIP_REQUEST[chain_key] = True


def consume_skip_request(chain_key: str) -> bool:
    """Return True (and clear the flag) if a skip was requested for `chain_key`."""
    with LAST_BLOCK_LOCK:
        return SKIP_REQUEST.pop(chain_key, False)


# Pause between polls while the monitor is catching up on a backlog.
CATCHUP_PAUSE = 1.0


@dataclass
class _ScanState:
    """Per-chain polling health, written by the monitor and read by /status."""

    # Whole-chain TimeSet query (TIMESET_SCAN=auto): consecutive failures
    # other than "address required", whether the RPC answered that an address
    # is required, and the time.monotonic() until which only known
    # distributors are polled (0 = not paused).
    topic_failures: int = 0
    topic_refused: bool = False
    topic_paused_until: float = 0.0
    # Addresses per eth_getLogs, once the RPC refused LOGS_ADDRESS_CHUNK
    # (0 = LOGS_ADDRESS_CHUNK)
    address_chunk: int = 0
    # Blocks per eth_getLogs, once the RPC refused MAX_BLOCK_RANGE
    # (0 = MAX_BLOCK_RANGE)
    block_range: int = 0
    # This run's skip past history the RPC no longer keeps, for /status:
    # (first block, last block, time.time() of the latest skip)
    history_skipped: tuple[int, int, float] | None = None
    # Consecutive failed polls and the latest error (user-safe)
    poll_failures: int = 0
    last_error: str = ""
    # time.time() of the first failure in the current run of failures, and
    # whether the admins were told about it (see HEALTH_FAILURE_ALERT)
    failing_since: float = 0.0
    failure_alerted: bool = False
    # The last poll reached the chain head (no backlog left)
    caught_up: bool = False


_SCAN_STATE: dict[str, _ScanState] = {}
_scan_state_lock = threading.Lock()


def _scan_state(chain_key: str) -> _ScanState:
    with _scan_state_lock:
        return _SCAN_STATE.setdefault(chain_key, _ScanState())


# ---------------------------------------------------------------------------
# Runtime config (persisted, mutable at runtime via Telegram commands)
# ---------------------------------------------------------------------------


_config_lock = threading.Lock()
_runtime_config: dict[str, Any] = {
    "poll_interval": POLL_INTERVAL,
    "min_token_amount": MIN_TOKEN_AMOUNT,
}


def _load_runtime_config() -> None:
    if not RUNTIME_CONFIG_FILE.exists():
        return
    try:
        data = json.loads(RUNTIME_CONFIG_FILE.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not load runtime config: %s", exc)
        return
    interval = data.get("poll_interval")
    if isinstance(interval, (int, float)):
        clamped = max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, float(interval)))
        with _config_lock:
            _runtime_config["poll_interval"] = clamped
    min_amount = data.get("min_token_amount")
    if isinstance(min_amount, (int, float, str)):
        try:
            value = Decimal(str(min_amount))
        except (ArithmeticError, ValueError):
            value = None
        if value is not None and value >= 0:
            with _config_lock:
                _runtime_config["min_token_amount"] = value


def _save_runtime_config() -> None:
    try:
        serialisable = {
            k: (str(v) if isinstance(v, Decimal) else v)
            for k, v in _runtime_config.items()
        }
        RUNTIME_CONFIG_FILE.write_text(json.dumps(serialisable))
    except OSError as exc:
        log.warning("Could not persist runtime config: %s", exc)


def get_poll_interval() -> float:
    with _config_lock:
        return float(_runtime_config["poll_interval"])


def set_poll_interval(seconds: float) -> float:
    """Clamp and persist a new poll interval. Returns the value actually set."""
    value = max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, float(seconds)))
    with _config_lock:
        _runtime_config["poll_interval"] = value
        _save_runtime_config()
    log.info("Poll interval changed to %.1fs", value)
    return value


def get_min_token_amount() -> Decimal:
    """Current broadcast threshold (in token units). 0 means no filtering."""
    with _config_lock:
        return _runtime_config["min_token_amount"]


def set_min_token_amount(value: Decimal) -> Decimal:
    """Persist a new min-amount threshold (clamped to >= 0). Returns it."""
    value = value if value > 0 else Decimal(0)
    with _config_lock:
        _runtime_config["min_token_amount"] = value
        _save_runtime_config()
    log.info("Min token amount changed to %s", value)
    return value


def parse_duration(raw: str) -> float | None:
    """Parse '30', '30s', '3m', '1h', '7d' into seconds. None on failure."""
    m = DURATION_RE.match(raw)
    if not m:
        return None
    n = float(m.group(1))
    suffix = (m.group(2) or "s").lower()
    if suffix == "s":
        return n
    if suffix == "m":
        return n * 60
    if suffix == "h":
        return n * 3600
    if suffix == "d":
        return n * 86400
    return None


def _duration_env(name: str, default: str) -> float:
    """A duration setting like 30m, 6h or 7d, in seconds (0 = off)."""
    raw = os.getenv(name, "").strip() or default
    value = parse_duration(raw)
    if value is None:
        log.warning("%s=%r is not a duration like 30m, 6h or 7d; using %s", name, raw, default)
        value = parse_duration(default) or 0.0
    return value


def format_duration(seconds: float) -> str:
    s = int(round(seconds))
    if s % 3600 == 0 and s >= 3600:
        return f"{s // 3600}h"
    if s % 60 == 0 and s >= 60:
        return f"{s // 60}m"
    return f"{s}s"


# ---------------------------------------------------------------------------
# Per-user language store
# ---------------------------------------------------------------------------


_user_lang: dict[int, str] = {}
_user_lang_lock = threading.Lock()


def _load_user_lang() -> None:
    if not USER_LANG_FILE.exists():
        return
    try:
        data = json.loads(USER_LANG_FILE.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not load user lang file: %s", exc)
        return
    for k, v in data.items():
        try:
            uid = int(k)
        except ValueError:
            continue
        if v in LANGS:
            _user_lang[uid] = v


def _save_user_lang() -> None:
    try:
        USER_LANG_FILE.write_text(
            json.dumps({str(k): v for k, v in _user_lang.items()})
        )
    except OSError as exc:
        log.warning("Could not persist user lang: %s", exc)


def get_user_lang(user_id: int | None) -> str:
    if user_id is None:
        return DEFAULT_LANG
    with _user_lang_lock:
        return _user_lang.get(user_id, DEFAULT_LANG)


def set_user_lang(user_id: int, lang: str) -> None:
    if lang not in LANGS:
        return
    with _user_lang_lock:
        _user_lang[user_id] = lang
        _save_user_lang()


# ---------------------------------------------------------------------------
# Distributor store: chain_key -> addr_lc -> {token, owner, operator, block, tx}
# Built from DistributorCreated events (live + optional backfill). Used to
# watch the right addresses for TimeSet events and to look up which token
# a TimeSet belongs to. Persisted per-chain so a distributor address that
# happens to collide across chains stays cleanly separated.
# ---------------------------------------------------------------------------


_distributors: dict[str, dict[str, dict[str, Any]]] = {}
_distributors_lock = threading.Lock()

# Negative cache for the reverse lookup: addresses that emitted a TimeSet log
# but turned out not to expose `token()` (i.e. unrelated contracts with a
# colliding event signature). Cached per-chain AND persisted to disk so we
# don't pay an eth_call to re-confirm they're not distributors — neither on
# every poll cycle nor (crucially) after every restart. On busy chains like
# Arbitrum the colliding set is large, so replaying it each boot dominated
# RPC usage.
_non_distributor_cache: dict[str, set[str]] = {}
_non_distributor_lock = threading.Lock()


def _load_non_distributors_for(ctx: ChainCtx) -> None:
    """Load `ctx`'s persisted negative cache into memory."""
    bucket: set[str] = set()
    path = ctx.non_distributors_file
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not load non-distributors file %s: %s", path, exc)
            data = []
        if isinstance(data, list):
            bucket = {str(a).lower() for a in data}
    with _non_distributor_lock:
        _non_distributor_cache[ctx.key] = bucket


def _save_non_distributors_for(ctx: ChainCtx) -> None:
    with _non_distributor_lock:
        addrs = sorted(_non_distributor_cache.get(ctx.key, set()))
    try:
        ctx.non_distributors_file.write_text(json.dumps(addrs))
    except OSError as exc:
        log.warning("Could not persist non-distributors for %s: %s", ctx.key, exc)


def _is_non_distributor(ctx_key: str, addr: str) -> bool:
    with _non_distributor_lock:
        bucket = _non_distributor_cache.get(ctx_key)
        return bucket is not None and addr.lower() in bucket


def _mark_non_distributor(ctx: ChainCtx, addr: str) -> None:
    with _non_distributor_lock:
        bucket = _non_distributor_cache.setdefault(ctx.key, set())
        if addr.lower() in bucket:
            return
        bucket.add(addr.lower())
    _save_non_distributors_for(ctx)


def _load_distributors_for(ctx: ChainCtx) -> None:
    """Load `ctx`'s distributors file into the in-memory store.

    Auto-migrates the legacy chain-less `.distributors.json` file into the
    chain-scoped path the first time the bot boots in multi-chain mode.
    """
    path = ctx.distributors_file
    legacy = Path(os.getenv("DISTRIBUTORS_FILE", ".distributors.json"))
    if not path.exists() and ctx.key == "bsc" and legacy.exists() and legacy != path:
        try:
            path.write_text(legacy.read_text())
            log.info("Migrated legacy distributors file %s -> %s", legacy, path)
        except OSError as exc:
            log.warning("Could not migrate legacy distributors file: %s", exc)

    bucket: dict[str, dict[str, Any]] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not load distributors file %s: %s", path, exc)
            data = {}
        if isinstance(data, dict):
            for addr, info in data.items():
                if not isinstance(info, dict):
                    continue
                raw_amount = info.get("amount_raw")
                raw_block = info.get("block")
                bucket[addr.lower()] = {
                    "token": info.get("token", ""),
                    "owner": info.get("owner", ""),
                    "operator": info.get("operator", ""),
                    "block": int(raw_block) if raw_block is not None else 0,
                    "tx": info.get("tx", ""),
                    "amount_raw": int(raw_amount) if raw_amount is not None else None,
                }
    with _distributors_lock:
        _distributors[ctx.key] = bucket


def _save_distributors_for(ctx: ChainCtx) -> None:
    try:
        ctx.distributors_file.write_text(json.dumps(_distributors.get(ctx.key, {})))
    except OSError as exc:
        log.warning("Could not persist distributors for %s: %s", ctx.key, exc)


def add_distributor(ctx: ChainCtx, address: str, info: dict[str, Any]) -> bool:
    """Add to the per-chain store. Returns True if newly added."""
    key = address.lower()
    with _distributors_lock:
        bucket = _distributors.setdefault(ctx.key, {})
        if key in bucket:
            return False
        bucket[key] = info
    _save_distributors_for(ctx)
    return True


def update_distributor(ctx: ChainCtx, address: str, extras: dict[str, Any]) -> None:
    """Merge new fields into an existing stored distributor and persist."""
    key = address.lower()
    with _distributors_lock:
        rec = _distributors.get(ctx.key, {}).get(key)
        if rec is None:
            return
        rec.update(extras)
    _save_distributors_for(ctx)


def get_distributor(ctx: ChainCtx, address: str) -> dict[str, Any] | None:
    with _distributors_lock:
        bucket = _distributors.get(ctx.key) or {}
        return bucket.get(address.lower())


def list_distributor_addresses(ctx: ChainCtx) -> list[str]:
    """Confirmed distributors: the only ones Withdrawn alerts are sent for,
    and the Withdrawn poll's address list while TimeSet is scanned chain-wide.

    Confirmed = tied back to a factory `DistributorCreated` event, so
    `owner` is known. Records
    with no owner come from the address-less TimeSet scan discovering a
    contract whose creation we couldn't locate — either an unrelated
    contract with a colliding event signature, or a real distributor
    created before the reverse-lookup window. Neither can have a
    Withdrawn event meaningfully attributed to them, and excluding them
    stops false positives from growing this poll (and its getLogs cost)
    without bound. Their TimeSet claim-window alerts are unaffected.
    """
    with _distributors_lock:
        bucket = _distributors.get(ctx.key) or {}
        return [
            Web3.to_checksum_address(a)
            for a, info in bucket.items()
            if info.get("owner")
        ]


def list_all_distributor_addresses(ctx: ChainCtx) -> list[str]:
    """Every stored distributor, confirmed or not: the address list of the
    combined TimeSet + Withdrawn poll when TimeSet isn't scanned chain-wide.
    Unconfirmed records only arise from the chain-wide scan, so in that mode
    this list grows with DistributorCreated events alone."""
    with _distributors_lock:
        bucket = _distributors.get(ctx.key) or {}
        return [Web3.to_checksum_address(a) for a in bucket]


def is_confirmed_distributor(ctx: ChainCtx, address: str) -> bool:
    """True when `address` is tied to a factory DistributorCreated event."""
    info = get_distributor(ctx, address)
    return bool(info and info.get("owner"))


def distributor_count(ctx: ChainCtx) -> int:
    with _distributors_lock:
        return len(_distributors.get(ctx.key) or {})


def _log_position(raw: LogReceipt) -> tuple[int, int]:
    return int(raw["blockNumber"]), int(raw["logIndex"])


def _log_key(raw: LogReceipt) -> tuple[int, str, int]:
    """Identity of a log, used to skip logs already handled on a retry.
    Block number first, so `_forget_handled` can drop finished blocks."""
    return int(raw["blockNumber"]), _to_hex(raw["transactionHash"]), int(raw["logIndex"])


def _forget_handled(handled: set[tuple[int, str, int]], up_to_block: int) -> None:
    """Drop the handled logs of blocks the monitor has finished with. Logs of
    later blocks stay: a failed attempt may have alerted them already, and a
    retry can end before them (an RPC backend reporting a lower head)."""
    handled.difference_update([k for k in handled if k[0] <= up_to_block])


# An RPC refusing the number of addresses in one eth_getLogs, like
# publicnode's "A maximum of 10 addresses is allowed".
_ADDRESS_LIMIT_RE = re.compile(
    r"(?:max(?:imum)?|limit(?:ed)?|at most|up to)\D{0,12}?(\d+)\s*address", re.I,
)
_TOO_MANY_ADDRESSES_RE = re.compile(r"too many address", re.I)


def _address_limit(err: str) -> int | None:
    """When an RPC error refuses the number of addresses in an eth_getLogs,
    the number it allows (0 when it doesn't say). None for other errors."""
    m = _ADDRESS_LIMIT_RE.search(err)
    if m:
        return int(m.group(1))
    return 0 if _TOO_MANY_ADDRESSES_RE.search(err) else None


def _address_chunk(ctx: ChainCtx) -> int:
    """Addresses per eth_getLogs on this chain."""
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        return state.address_chunk or LOGS_ADDRESS_CHUNK


def _lower_address_chunk(ctx: ChainCtx, sent: int, exc: Exception) -> bool:
    """After an eth_getLogs naming `sent` addresses failed with `exc`: if the
    RPC refused that many addresses, send fewer from now on and return True
    (the caller retries). False for any other error."""
    limit = _address_limit(_rpc_error_text(exc)) if sent > 1 else None
    if limit is None:
        return False
    size = limit if 0 < limit < sent else sent // 2
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        if state.address_chunk:
            size = min(size, state.address_chunk)
        state.address_chunk = size
    log.warning(
        "[%s] The RPC refused %d addresses in one eth_getLogs (%s); sending %d "
        "per call from now on. Set LOGS_ADDRESS_CHUNK=%d to start there.",
        ctx.key, sent, _scrub_for_user(_rpc_error_text(exc)), size, size,
    )
    return True


# An RPC refusing the block span of an eth_getLogs: publicnode's "query
# exceeds max block range 10000" (and "exceed maximum block range: 50000"
# past 50000), geth's "exceed maximum block range: 5000", Alchemy's "up to a
# 2K block range", QuickNode's "limited to a 10,000 range", drpc's "ranges
# over 100 blocks are not supported", Infura's "query returned more than
# 10000 results"...
_BLOCK_RANGE_RE = re.compile(
    r"(?:exceed|max(?:imum)?|limit|too (?:large|wide|big|many)|at most|up to"
    r"|over|more than)[^.;]{0,40}?\bblocks?\b"
    r"|\bblock range\b[^.;]{0,30}?(?:too (?:large|wide|big)|exceed|limit|allowed"
    r"|at most|up to|max)"
    r"|\b(?:blocks?|range) (?:is )?too (?:large|wide|big)"
    r"|limited to (?:an? )?[\d,]+k? (?:blocks? )?range"
    r"|more than [\d,]+ results",
    re.I,
)
_RPC_CODE_RE = re.compile(r"""['"]?code['"]?\s*[:=]\s*-?\d+""")
# Whole numbers in an error message ("10000", "10,000", "2K"), not the
# digits of a hex value or a version
_NUMBER_RE = re.compile(r"(?<![\w.])(\d[\d,]*\d|\d)(k?)(?!\w|\.\d)", re.I)


def _block_range_limit(err: str, span: int) -> int | None:
    """When an RPC error refuses an eth_getLogs over `span` blocks, the span
    to ask for next: the largest number under `span` that the error names
    (its limit), else half of `span`. None for any other error, including
    history the RPC no longer keeps and rate limits that mention blocks."""
    if (
        not _BLOCK_RANGE_RE.search(err)
        or _RPC_HISTORY_RE.search(err)
        or _RPC_RATE_LIMIT_RE.search(err)
    ):
        return None
    sizes = [
        int(digits.replace(",", "")) * (1000 if k else 1)
        for digits, k in _NUMBER_RE.findall(_RPC_CODE_RE.sub("", err))
    ]
    below = [n for n in sizes if 0 < n < span]
    return max(below) if below else max(1, span // 2)


def _block_range(ctx: ChainCtx) -> int:
    """Blocks per eth_getLogs on this chain."""
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        return state.block_range or max(1, MAX_BLOCK_RANGE)


def _lower_block_range(ctx: ChainCtx, span: int, exc: Exception) -> bool:
    """After an eth_getLogs over `span` blocks failed with `exc`: if the RPC
    refused that many blocks, ask for fewer from now on and return True (the
    caller retries). False for any other error."""
    text = _rpc_error_text(exc)
    size = _block_range_limit(text, span) if span > 1 else None
    if size is None:
        return False
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        if state.block_range:
            size = min(size, state.block_range)
        state.block_range = size
    log.warning(
        "[%s] The RPC refused eth_getLogs over %d blocks (%s); asking for %d "
        "per call from now on. Set MAX_BLOCK_RANGE=%d to start there.",
        ctx.key, span, _scrub_for_user(text), size, size,
    )
    return True


def _get_logs(
    ctx: ChainCtx, flt: dict[str, Any], from_block: int, to_block: int,
) -> list[LogReceipt]:
    """eth_getLogs with filter `flt` over blocks [from_block, to_block], in as
    many calls as the chain's block span needs. A span the RPC refuses is
    lowered and the call retried (see _lower_block_range); any other failure
    raises."""
    out: list[LogReceipt] = []
    start = from_block
    while start <= to_block:
        end = min(to_block, start + _block_range(ctx) - 1)
        try:
            out.extend(ctx.w3.eth.get_logs({**flt, "fromBlock": start, "toBlock": end}))
        except Exception as exc:  # noqa: BLE001
            if not _lower_block_range(ctx, end - start + 1, exc):
                raise
            continue
        start = end + 1
    return out


def get_logs_chunked(
    ctx: ChainCtx,
    addresses: list[str],
    topic0s: list[str],
    from_block: int,
    to_block: int,
) -> list[LogReceipt]:
    """eth_getLogs over `addresses`, `_address_chunk` addresses per call, for
    logs whose topic0 is any of `topic0s`. Returns them in chain order.

    When the RPC refuses the number of addresses (or the block span, see
    _get_logs), it shrinks and the call is retried. Any other failure raises
    rather than returning a partial result, so a caller never advances past
    logs it didn't get to see.
    """
    out: list[LogReceipt] = []
    pending = list(addresses)
    while pending:
        chunk = pending[:_address_chunk(ctx)]
        try:
            out.extend(_get_logs(
                ctx, {"address": chunk, "topics": [topic0s]}, from_block, to_block,
            ))
        except Exception as exc:  # noqa: BLE001
            if not _lower_address_chunk(ctx, len(chunk), exc):
                raise
            continue
        pending = pending[len(chunk):]
    out.sort(key=_log_position)
    return out


# ---------------------------------------------------------------------------
# Subscribers: extra chat_ids that receive broadcast alerts on top of
# TELEGRAM_CHAT_ID. Whitelisted users opt a chat in via /activate.
# ---------------------------------------------------------------------------


_subscribers: set[int] = set()
_subscribers_lock = threading.Lock()


def _load_subscribers() -> None:
    if not SUBSCRIBERS_FILE.exists():
        return
    try:
        data = json.loads(SUBSCRIBERS_FILE.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not load subscribers: %s", exc)
        return
    if not isinstance(data, list):
        return
    for x in data:
        try:
            _subscribers.add(int(x))
        except (ValueError, TypeError):
            continue


def _save_subscribers() -> None:
    try:
        SUBSCRIBERS_FILE.write_text(json.dumps(sorted(_subscribers)))
    except OSError as exc:
        log.warning("Could not persist subscribers: %s", exc)


def add_subscriber(chat_id: int) -> bool:
    with _subscribers_lock:
        if chat_id in _subscribers:
            return False
        _subscribers.add(chat_id)
        _save_subscribers()
    return True


def remove_subscriber(chat_id: int) -> bool:
    with _subscribers_lock:
        if chat_id not in _subscribers:
            return False
        _subscribers.discard(chat_id)
        _save_subscribers()
    return True


def list_subscribers() -> list[int]:
    with _subscribers_lock:
        return sorted(_subscribers)


# ---------------------------------------------------------------------------
# Misc helpers
# ---------------------------------------------------------------------------


def must_have_telegram_creds() -> None:
    if not TELEGRAM_TOKEN or not DEFAULT_CHAT_IDS:
        log.error(
            "Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID. Copy .env.example to "
            ".env and fill them in (or set them in Railway). TELEGRAM_CHAT_ID "
            "may be a single id or a comma-separated list."
        )
        sys.exit(1)


def load_last_block(ctx: ChainCtx, default: int) -> int:
    """Load the last processed block for `ctx`, migrating legacy file if needed."""
    path = ctx.state_file
    legacy = Path(os.getenv("STATE_FILE", ".bot_state.json"))
    if not path.exists() and ctx.key == "bsc" and legacy.exists() and legacy != path:
        try:
            path.write_text(legacy.read_text())
            log.info("Migrated legacy state file %s -> %s", legacy, path)
        except OSError as exc:
            log.warning("Could not migrate legacy state file: %s", exc)

    if path.exists():
        try:
            return int(json.loads(path.read_text())["last_block"])
        except (ValueError, KeyError, json.JSONDecodeError):
            log.warning("State file %s corrupt, ignoring.", path)
    return default


def save_last_block(ctx: ChainCtx, block: int) -> None:
    try:
        ctx.state_file.write_text(json.dumps({"last_block": block}))
    except OSError as exc:
        log.warning("Could not persist state to %s: %s", ctx.state_file, exc)


def short_addr(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}"


def format_amount(raw: int, decimals: int) -> str:
    if decimals == 0:
        return f"{raw:,}"
    value = Decimal(raw) / (Decimal(10) ** decimals)
    quantized = value.quantize(Decimal(1)) if value == value.to_integral() else value.normalize()
    return f"{quantized:,f}"


def _to_hex(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    s = str(value).lower()
    return s if s.startswith("0x") else "0x" + s


DISPLAY_TZ = timezone(timedelta(hours=8))


def format_block_time(unix_ts: int) -> str:
    return datetime.fromtimestamp(unix_ts, tz=DISPLAY_TZ).strftime(
        "%Y-%m-%d %H:%M:%S UTC+8"
    )


def format_threshold(value: Decimal) -> str:
    """Render the min-amount threshold trimmed of trailing zeros."""
    if value == value.to_integral():
        return f"{int(value):,}"
    return f"{value.normalize():,f}"


def format_uptime(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


# ---------------------------------------------------------------------------
# Telegram primitives
# ---------------------------------------------------------------------------


def _telegram_base() -> str:
    return f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"


def telegram_send(
    chat_id: str | int,
    text: str,
    *,
    reply_to: int | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to is not None:
        payload["reply_to_message_id"] = reply_to
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        r = requests.post(f"{_telegram_base()}/sendMessage", json=payload, timeout=15)
        if r.status_code != 200:
            log.error("Telegram error %s: %s", r.status_code, r.text)
    except requests.RequestException as exc:
        log.error("Telegram request failed: %s", exc)


def telegram_edit(
    chat_id: int,
    message_id: int,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        r = requests.post(f"{_telegram_base()}/editMessageText", json=payload, timeout=15)
        if r.status_code != 200:
            log.error("Telegram edit error %s: %s", r.status_code, r.text)
    except requests.RequestException as exc:
        log.error("Telegram edit request failed: %s", exc)


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _plain_text(text: str) -> str:
    """A Telegram HTML message as plain text, for places that don't parse
    HTML (callback toasts would show the tags)."""
    return html.unescape(_HTML_TAG_RE.sub("", text))


def telegram_answer_callback(callback_id: str, text: str = "") -> None:
    try:
        requests.post(
            f"{_telegram_base()}/answerCallbackQuery",
            # Toasts are plain text, at most 200 characters
            json={"callback_query_id": callback_id, "text": _plain_text(text)[:200]},
            timeout=15,
        )
    except requests.RequestException as exc:
        log.warning("answerCallbackQuery failed: %s", exc)


_chat_title_cache: dict[int, tuple[str, float]] = {}
CHAT_TITLE_TTL = 3600  # 1h — names are stable; restart-or-TTL refreshes


def _fetch_chat_title(chat_id: int) -> str | None:
    try:
        r = requests.get(
            f"{_telegram_base()}/getChat",
            params={"chat_id": chat_id},
            timeout=15,
        )
    except requests.RequestException as exc:
        log.debug("getChat request failed for %s: %s", chat_id, exc)
        return None
    if r.status_code != 200:
        log.debug("getChat %s returned %s: %s", chat_id, r.status_code, r.text[:200])
        return None
    data = r.json()
    if not data.get("ok"):
        return None
    result = data.get("result") or {}
    title = result.get("title")
    if title:
        return title
    parts = []
    if result.get("first_name"):
        parts.append(result["first_name"])
    if result.get("last_name"):
        parts.append(result["last_name"])
    if parts:
        return " ".join(parts)
    if result.get("username"):
        return f"@{result['username']}"
    return None


def get_chat_title(chat_id: Any) -> str | None:
    try:
        cid = int(chat_id)
    except (ValueError, TypeError):
        return None
    cached = _chat_title_cache.get(cid)
    now = time.time()
    if cached and now - cached[1] < CHAT_TITLE_TTL:
        return cached[0]
    title = _fetch_chat_title(cid)
    if title:
        _chat_title_cache[cid] = (title, now)
        return title
    return cached[0] if cached else None


def format_chat_label(chat_id: Any) -> str:
    """Return 'Group Name (<code>id</code>)' or '<code>id</code>' fallback."""
    title = get_chat_title(chat_id)
    if title:
        return f"{html.escape(title)} (<code>{chat_id}</code>)"
    return f"<code>{chat_id}</code>"


USER_COMMANDS = [
    {"command": "menu", "description": "菜单 / Menu"},
    {"command": "check", "description": "查询交易 / Check a tx"},
    {"command": "status", "description": "运行状态 / Status"},
    {"command": "lang", "description": "切换语言 / Switch language"},
    {"command": "id", "description": "我的 ID / My IDs"},
    {"command": "help", "description": "帮助 / Help"},
]
ADMIN_MENU_COMMANDS = [
    {"command": "activate", "description": "开启推送 / Activate alerts here"},
    {"command": "deactivate", "description": "停止推送 / Deactivate alerts here"},
    {"command": "subs", "description": "推送目标 / Alert targets"},
    {"command": "preview", "description": "预览推送 / Preview alerts"},
    {"command": "interval", "description": "查询频率 / Poll interval"},
    {"command": "minamount", "description": "最低代币数量 / Min token amount"},
    {"command": "skip", "description": "跳到最新区块 / Skip to latest block"},
]


def _set_commands(commands: list[dict[str, str]], scope: dict[str, Any] | None = None) -> str:
    """setMyCommands; returns "" on success, else Telegram's error."""
    payload: dict[str, Any] = {"commands": commands}
    if scope is not None:
        payload["scope"] = scope
    try:
        r = requests.post(f"{_telegram_base()}/setMyCommands", json=payload, timeout=15)
    except requests.RequestException as exc:
        return str(exc)
    return "" if r.status_code == 200 else r.text[:200]


def set_admin_commands(user_id: int) -> None:
    """Show the settings commands in `user_id`'s private chat with the bot.
    Telegram refuses this until the admin has opened that chat (/start)."""
    err = _set_commands(
        USER_COMMANDS + ADMIN_MENU_COMMANDS, {"type": "chat", "chat_id": user_id},
    )
    if err:
        log.info(
            "Admin %s: settings commands not added to their command menu yet "
            "(%s); they appear once the admin sends /start to the bot.",
            user_id, err,
        )


def telegram_set_my_commands() -> None:
    """Register the / popup command list (bilingual descriptions): the
    read-only commands for everyone, plus the settings ones for admins."""
    err = _set_commands(USER_COMMANDS)
    if err:
        log.warning("setMyCommands failed: %s", err)
    for admin in sorted(ADMINS):
        set_admin_commands(admin)


ALERT_TOKEN_BTN = "🔍 代币 Token"
ALERT_CHART_BTN = "📈 K线 Chart"


def alert_keyboard(
    ctx: ChainCtx | None = None, token: str | None = None,
) -> dict[str, Any] | None:
    """Buttons under an alert: the token's explorer and chart pages (when
    the alert names a token), then the two footer cards."""
    rows: list[list[dict[str, str]]] = []
    if ctx is not None and token:
        links = []
        if ctx.explorer_token:
            links.append({"text": ALERT_TOKEN_BTN, "url": f"{ctx.explorer_token}{token}"})
        if ctx.chart_url:
            links.append({
                "text": ALERT_CHART_BTN,
                "url": ctx.chart_url.replace("{token}", token.lower()),
            })
        if links:
            rows.append(links)
    if FOOTER_BTN1_TEXT and FOOTER_BTN1_URL:
        rows.append([{"text": FOOTER_BTN1_TEXT, "url": FOOTER_BTN1_URL}])
    if FOOTER_BTN2_TEXT and FOOTER_BTN2_URL:
        rows.append([{"text": FOOTER_BTN2_TEXT, "url": FOOTER_BTN2_URL}])
    return {"inline_keyboard": rows} if rows else None


def broadcast_alert(text: str, reply_markup: dict[str, Any] | None = None) -> None:
    """Send an alert to TELEGRAM_CHAT_ID and every subscriber, with
    `reply_markup` (alert_keyboard() when None)."""
    targets: list[Any] = []
    seen: set[str] = set()

    def _add(target: Any) -> None:
        key = str(target).strip()
        if not key or key in seen:
            return
        seen.add(key)
        targets.append(target)

    for cid in DEFAULT_CHAT_IDS:
        _add(cid)
    for sub in list_subscribers():
        _add(sub)

    if not targets:
        log.warning(
            "Broadcast suppressed: no TELEGRAM_CHAT_ID and no subscribers."
        )
        return
    keyboard = reply_markup if reply_markup is not None else alert_keyboard()
    for chat_id in targets:
        telegram_send(chat_id, text, reply_markup=keyboard)


# ---------------------------------------------------------------------------
# Inline keyboards
# ---------------------------------------------------------------------------


def main_menu_keyboard(lang: str, admin: bool = False) -> dict[str, Any]:
    """The /menu buttons; the poll-interval one only for admins."""
    status = {"text": t(lang, "btn_status"), "callback_data": "status"}
    help_btn = {"text": t(lang, "btn_help"), "callback_data": "help"}
    check = {"text": t(lang, "btn_check"), "callback_data": "check_hint"}
    lang_btn = {"text": t(lang, "btn_lang"), "callback_data": "lang_menu"}
    close = {"text": t(lang, "btn_close"), "callback_data": "close"}
    if admin:
        interval = {"text": t(lang, "btn_interval"), "callback_data": "interval_menu"}
        rows = [[status, help_btn], [check, interval], [lang_btn, close]]
    else:
        rows = [[status, help_btn], [check, lang_btn], [close]]
    return {"inline_keyboard": rows}


def skip_confirm_keyboard(lang: str, target: str) -> dict[str, Any]:
    """Confirm / cancel buttons for /skip (`target`: a chain key or "*")."""
    return {
        "inline_keyboard": [[
            {"text": t(lang, "btn_skip_confirm"), "callback_data": f"skip_ok:{target}"},
            {"text": t(lang, "btn_cancel"), "callback_data": "skip_no"},
        ]]
    }


def lang_menu_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": LANG_LABEL["zh"], "callback_data": "set_lang:zh"},
                {"text": LANG_LABEL["en"], "callback_data": "set_lang:en"},
            ],
            [{"text": "⬅️", "callback_data": "menu"}],
        ]
    }


INTERVAL_PRESETS = (30, 60, 180, 300, 900, 1800, 3600)  # 30s,1m,3m,5m,15m,30m,1h


def interval_menu_keyboard() -> dict[str, Any]:
    row1 = [
        {"text": format_duration(s), "callback_data": f"set_interval:{s}"}
        for s in INTERVAL_PRESETS[:4]
    ]
    row2 = [
        {"text": format_duration(s), "callback_data": f"set_interval:{s}"}
        for s in INTERVAL_PRESETS[4:]
    ]
    return {
        "inline_keyboard": [
            row1,
            row2,
            [{"text": "⬅️", "callback_data": "menu"}],
        ]
    }


# ---------------------------------------------------------------------------
# /check chain picker — when the user pastes a tx hash without specifying a
# chain, we stash the hash under a short token (since callback_data is
# capped at 64 bytes and the full 0x...64hex hash plus prefix doesn't fit)
# and offer an inline keyboard to pick the chain.
# ---------------------------------------------------------------------------


_PENDING_TX_CAP = 1024
_pending_tx: dict[str, str] = {}
_pending_tx_lock = threading.Lock()


def _stash_tx(tx_hash: str) -> str:
    """Store the tx hash and return a short id usable in callback_data."""
    short = secrets.token_urlsafe(6)
    with _pending_tx_lock:
        if len(_pending_tx) >= _PENDING_TX_CAP:
            # Drop the oldest ~10% so stashing stays O(1) amortised.
            drop = max(1, _PENDING_TX_CAP // 10)
            for k in list(_pending_tx.keys())[:drop]:
                _pending_tx.pop(k, None)
        _pending_tx[short] = tx_hash
    return short


def _pop_tx(short_id: str) -> str | None:
    with _pending_tx_lock:
        return _pending_tx.pop(short_id, None)


def chain_picker_keyboard(
    chains: dict[str, ChainCtx], short_id: str, lang: str,
) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    keys = list(chains.keys())
    for i in range(0, len(keys), 2):
        row = [
            {
                "text": chains[k].display_name,
                "callback_data": f"check:{k}:{short_id}",
            }
            for k in keys[i:i + 2]
        ]
        rows.append(row)
    rows.append([{"text": t(lang, "btn_cancel"), "callback_data": f"check_cancel:{short_id}"}])
    return {"inline_keyboard": rows}


# ---------------------------------------------------------------------------
# Token metadata (cached)
# ---------------------------------------------------------------------------


_token_meta_cache: dict[str, dict[str, dict[str, Any]]] = {}
_token_meta_lock = threading.Lock()


def get_token_meta(ctx: ChainCtx, token: str) -> dict[str, Any]:
    addr_key = token.lower()
    with _token_meta_lock:
        bucket = _token_meta_cache.setdefault(ctx.key, {})
        cached = bucket.get(addr_key)
    if cached is not None:
        return cached
    contract = ctx.w3.eth.contract(
        address=Web3.to_checksum_address(token), abi=ERC20_ABI,
    )
    meta = {"symbol": "?", "name": "?", "decimals": 18}
    for key in ("symbol", "name", "decimals"):
        try:
            meta[key] = getattr(contract.functions, key)().call()
        except Exception as exc:  # noqa: BLE001 - tolerate non-conforming tokens
            log.debug("[%s] token %s %s() failed: %s", ctx.key, token, key, exc)
    with _token_meta_lock:
        _token_meta_cache.setdefault(ctx.key, {})[addr_key] = meta
    return meta


# ---------------------------------------------------------------------------
# Event decoding & formatting
# ---------------------------------------------------------------------------


def find_funding_amount(
    receipt_logs: Iterable[LogReceipt], token: str, distributor: str
) -> int | None:
    token_lc = token.lower()
    distributor_lc = distributor.lower()
    transfer_topic = TRANSFER_TOPIC.lower()
    for entry in receipt_logs:
        if entry["address"].lower() != token_lc:
            continue
        topics = entry["topics"]
        if len(topics) < 3:
            continue
        if _to_hex(topics[0]) != transfer_topic:
            continue
        to_addr = "0x" + _to_hex(topics[2])[-40:]
        if to_addr != distributor_lc:
            continue
        data_hex = _to_hex(entry["data"])
        return int(data_hex, 16) if data_hex != "0x" else 0
    return None


def format_distributor_alert(
    ctx: ChainCtx,
    *,
    lang: str,
    title_key: str,
    owner: str,
    operator: str,
    token: str,
    distributor: str,
    block_number: int,
    tx_hash: str,
    receipt_logs: Iterable[LogReceipt],
) -> str:
    meta = get_token_meta(ctx, token)
    symbol = meta["symbol"]
    name = meta["name"]
    decimals = meta["decimals"]

    amount_raw = find_funding_amount(receipt_logs, token, distributor)
    if amount_raw is not None:
        amount_str = f"{format_amount(amount_raw, decimals)} {symbol}"
    else:
        amount_str = t(lang, "no_funding")

    chain_label = html.escape(ctx.display_name)
    return (
        f"{t(lang, title_key)} <code>[{chain_label}]</code>\n"
        f"<b>{t(lang, 'field_token')}:</b> {name} ({symbol})\n"
        f"<b>{t(lang, 'field_token_contract')}:</b> "
        f"<a href=\"{ctx.explorer_token}{token}\">{token}</a>\n"
        f"<b>{t(lang, 'field_amount')}:</b> {amount_str}\n"
        f"<b>{t(lang, 'field_distributor')}:</b> "
        f"<a href=\"{ctx.explorer_addr}{distributor}\">{short_addr(distributor)}</a>\n"
        f"<b>{t(lang, 'field_owner')}:</b> "
        f"<a href=\"{ctx.explorer_addr}{owner}\">{short_addr(owner)}</a>\n"
        f"<b>{t(lang, 'field_operator')}:</b> "
        f"<a href=\"{ctx.explorer_addr}{operator}\">{short_addr(operator)}</a>\n"
        f"<b>{t(lang, 'field_block')}:</b> {block_number}\n"
        f"<b>{t(lang, 'field_tx')}:</b> "
        f"<a href=\"{ctx.explorer_tx}{tx_hash}\">{short_addr(tx_hash)}</a>"
    )


BILINGUAL_SEPARATOR = "\n\n──────────\n\n"


def format_broadcast_alert(
    ctx: ChainCtx,
    *,
    lang: str,
    token: str,
    amount_raw: int | None,
    meta: dict[str, Any],
    tx_hash: str,
    block_time: str,
) -> str:
    name = html.escape(str(meta["name"]))
    symbol_raw = str(meta["symbol"])
    symbol = html.escape(symbol_raw)
    decimals = meta["decimals"]

    if amount_raw is not None:
        amount_str = f"{format_amount(amount_raw, decimals)} {symbol}"
    else:
        amount_str = t(lang, "no_funding")

    return t(
        lang, "broadcast_alert",
        chain_name=html.escape(ctx.display_name),
        token_name=name,
        token_symbol=symbol,
        token_contract=token,
        amount=amount_str,
        tx_url=f"{ctx.explorer_tx}{tx_hash}",
        time=block_time,
    )


def format_bilingual_broadcast_alert(
    ctx: ChainCtx,
    *,
    token: str,
    amount_raw: int | None,
    meta: dict[str, Any],
    tx_hash: str,
    block_time: str,
) -> str:
    parts = [
        format_broadcast_alert(
            ctx,
            lang=lang,
            token=token,
            amount_raw=amount_raw,
            meta=meta,
            tx_hash=tx_hash,
            block_time=block_time,
        )
        for lang in LANGS
    ]
    return BILINGUAL_SEPARATOR.join(parts)


def decode_distributor_created(ctx: ChainCtx, raw: LogReceipt) -> EventData:
    """Decode a DistributorCreated log using whichever signature (V1 or V2)
    matches its topic0. Raises ValueError on an unrecognised topic0."""
    topics = raw.get("topics") or []
    if not topics:
        raise ValueError("log has no topics")
    topic0 = _to_hex(topics[0]).lower()
    event_cls = ctx.factory_event_decoders.get(topic0)
    if event_cls is None:
        raise ValueError(f"unknown DistributorCreated topic0 {topic0}")
    return event_cls().process_log(raw)


def _block_timestamp(ctx: ChainCtx, block_number: int) -> int | None:
    try:
        return int(ctx.w3.eth.get_block(block_number)["timestamp"])
    except Exception as exc:  # noqa: BLE001
        log.warning("[%s] Could not fetch block timestamp: %s", ctx.key, exc)
        return None


# Events mined longer ago than this are recorded (distributors, claim windows,
# reminders) but not pushed: after downtime the bot catches up on the blocks
# it missed, and weeks-old news would read as new. A claim window that hasn't
# opened yet is still pushed: when it opens is news. 0 = push everything.
MAX_ALERT_AGE = _duration_env("MAX_ALERT_AGE", "24h")


def _too_old_to_alert(ctx: ChainCtx, kind: str, block_ts: int | None, tx_hash: str) -> bool:
    """Whether an event mined at `block_ts` is past MAX_ALERT_AGE (logged)."""
    if MAX_ALERT_AGE <= 0 or block_ts is None:
        return False
    age = time.time() - block_ts
    if age <= MAX_ALERT_AGE:
        return False
    log.info(
        "[%s] Not alerting %s from %s (%s ago, over MAX_ALERT_AGE) tx=%s",
        ctx.key, kind, format_block_time(block_ts), humanize_span(age, "en"), tx_hash,
    )
    return True


def handle_event(ctx: ChainCtx, event: EventData) -> None:
    args = event["args"]
    tx_hash = _to_hex(event["transactionHash"])
    receipt = ctx.w3.eth.get_transaction_receipt(tx_hash)

    token = args["token"]
    distributor = args["distributorAddress"]
    amount_raw = find_funding_amount(receipt["logs"], token, distributor)
    # The event now carries the funded amount directly; fall back to it when
    # no matching Transfer log was found in the receipt.
    if amount_raw is None:
        amount_raw = args.get("initialTotalAmount")
    meta = get_token_meta(ctx, token)

    # Always remember the distributor → token mapping so we can correlate
    # later events (TimeSet, etc.) — even if this distributor is below the
    # broadcast threshold.
    add_distributor(ctx, distributor, {
        "token": token,
        "owner": args["owner"],
        "operator": args["operator"],
        "block": event["blockNumber"],
        "tx": tx_hash,
        "amount_raw": amount_raw,
    })
    block_ts = _block_timestamp(ctx, event["blockNumber"])
    note_boost_event(ctx, "created", event["blockNumber"], tx_hash, block_ts)

    if amount_raw is None:
        amount_human = Decimal(0)
    else:
        amount_human = Decimal(amount_raw) / (Decimal(10) ** int(meta["decimals"]))

    min_amount = get_min_token_amount()
    if min_amount > 0 and amount_human < min_amount:
        log.info(
            "[%s] Filtered DistributorCreated: amount=%s %s < threshold=%s tx=%s",
            ctx.key, amount_human, meta["symbol"], min_amount, tx_hash,
        )
        return
    if _too_old_to_alert(ctx, "DistributorCreated", block_ts, tx_hash):
        return

    block_time = format_block_time(block_ts) if block_ts is not None else "?"
    msg = format_bilingual_broadcast_alert(
        ctx,
        token=token,
        amount_raw=amount_raw,
        meta=meta,
        tx_hash=tx_hash,
        block_time=block_time,
    )
    log.info(
        "[%s] DistributorCreated token=%s distributor=%s amount=%s tx=%s",
        ctx.key, token, distributor, amount_human, tx_hash,
    )
    broadcast_alert(msg, alert_keyboard(ctx, token))


# ---------------------------------------------------------------------------
# TimeSet (claim window) handling
# ---------------------------------------------------------------------------


def decode_timeset(raw_log: LogReceipt) -> tuple[int, int] | None:
    """TimeSet has two non-indexed uint64 args concatenated in `data`."""
    data_hex = _to_hex(raw_log["data"])[2:]  # strip 0x
    if len(data_hex) < 128:
        return None
    try:
        start_time = int(data_hex[0:64], 16)
        end_time = int(data_hex[64:128], 16)
    except ValueError:
        return None
    return start_time, end_time


def lookup_distributor_token(ctx: ChainCtx, distributor: str) -> str | None:
    """Resolve a distributor's underlying token, store first then on-chain."""
    info = get_distributor(ctx, distributor)
    if info and info.get("token"):
        return info["token"]
    try:
        contract = ctx.w3.eth.contract(
            address=Web3.to_checksum_address(distributor),
            abi=DISTRIBUTOR_TOKEN_ABI,
        )
        return contract.functions.token().call()
    except Exception as exc:  # noqa: BLE001
        log.debug("[%s] token() call failed for %s: %s", ctx.key, distributor, exc)
        return None


def get_token_balance(ctx: ChainCtx, token: str, holder: str) -> int | None:
    """Read `holder`'s on-chain balance of `token`, or None on failure.

    Used as a funding-amount fallback for TimeSet events: their logs carry no
    amount, and the creation tx may not include the funding Transfer (e.g. the
    distributor was funded in a separate, later transaction), so the amount
    recovered at discovery time is often unknown.
    """
    try:
        contract = ctx.w3.eth.contract(
            address=Web3.to_checksum_address(token),
            abi=ERC20_BALANCE_ABI,
        )
        balance = contract.functions.balanceOf(
            Web3.to_checksum_address(holder)
        ).call()
        return int(balance)
    except Exception as exc:  # noqa: BLE001
        log.debug(
            "[%s] balanceOf(%s) on token %s failed: %s",
            ctx.key, holder, token, exc,
        )
        return None


def _reverse_scan_for_creation(
    ctx: ChainCtx, distributor: str, end_block: int,
) -> dict[str, Any] | None:
    """Walk backwards through factory DistributorCreated logs to find the
    creation event matching `distributor`. Returns the decoded extras
    (owner/operator/block/tx/amount_raw) or None when not found.
    """
    if REVERSE_LOOKUP_BLOCKS <= 0:
        return None

    distributor_lc = distributor.lower()
    lowest = max(0, end_block - REVERSE_LOOKUP_BLOCKS)
    cursor = end_block
    while cursor >= lowest:
        from_block = max(lowest, cursor - _block_range(ctx) + 1)
        try:
            logs = get_logs_chunked(
                ctx, list(ctx.factory_addresses), DISTRIBUTOR_CREATED_TOPICS,
                from_block, cursor,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "[%s] Reverse-scan getLogs failed (%s-%s): %s",
                ctx.key, from_block, cursor, exc,
            )
            return None

        for raw in logs:
            try:
                event = decode_distributor_created(ctx, raw)
            except Exception:  # noqa: BLE001
                continue
            if event["args"]["distributorAddress"].lower() != distributor_lc:
                continue
            args = event["args"]
            tx_hash = _to_hex(event["transactionHash"])
            try:
                receipt = ctx.w3.eth.get_transaction_receipt(tx_hash)
                amount_raw = find_funding_amount(
                    receipt["logs"], args["token"], distributor,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "[%s] Reverse-scan receipt fetch failed for %s: %s",
                    ctx.key, tx_hash, exc,
                )
                amount_raw = None
            return {
                "owner": args["owner"],
                "operator": args["operator"],
                "block": event["blockNumber"],
                "tx": tx_hash,
                "amount_raw": amount_raw,
            }

        if from_block == 0 or cursor <= from_block:
            break
        cursor = from_block - 1

    return None


def discover_distributor(
    ctx: ChainCtx, distributor: str, block_hint: int,
) -> dict[str, Any] | None:
    """Reverse-trace an unknown distributor on TimeSet arrival.

    Steps:
      1. Confirm the contract exposes a `token()` getter (else it's some
         unrelated contract whose event signature collides with ours —
         remember it via the negative cache).
      2. Best-effort scan factory `DistributorCreated` logs backwards to
         recover the original owner/operator/funding tx/funding amount.
      3. Persist the (possibly partial) info into `_distributors` so
         future TimeSet/Withdrawn events for this distributor are
         handled normally and the JSON store survives a restart.
    """
    existing = get_distributor(ctx, distributor)
    if existing is not None:
        if existing.get("amount_raw") is not None:
            return existing
        # Record exists but the funding amount is unknown (created before the
        # bot tracked it, or an earlier partial discovery). TimeSet/Withdrawn
        # logs carry no amount, so backfill it from the creation tx.
        extras = _reverse_scan_for_creation(ctx, distributor, block_hint)
        if extras is not None:
            update_distributor(ctx, distributor, extras)
        return existing
    if _is_non_distributor(ctx.key, distributor):
        return None

    token = lookup_distributor_token(ctx, distributor)
    if not token:
        _mark_non_distributor(ctx, distributor)
        log.debug(
            "[%s] %s does not expose token() — not an OKX Boost distributor",
            ctx.key, distributor,
        )
        return None

    info: dict[str, Any] = {
        "token": token,
        "owner": None,
        "operator": None,
        "block": None,
        "tx": None,
        "amount_raw": None,
    }
    extras = _reverse_scan_for_creation(ctx, distributor, block_hint)
    if extras is not None:
        info.update(extras)
        log.info(
            "[%s] Reverse-traced distributor %s → token=%s tx=%s amount_raw=%s",
            ctx.key, distributor, token, info["tx"], info["amount_raw"],
        )
    else:
        log.info(
            "[%s] Discovered distributor %s → token=%s "
            "(creation tx not found within %d blocks)",
            ctx.key, distributor, token, REVERSE_LOOKUP_BLOCKS,
        )

    add_distributor(ctx, distributor, info)
    return info


def _format_amount_str(meta: dict[str, Any], amount_raw: int | None) -> str:
    """Render an amount as `<value> <SYMBOL>`, or `—` when unknown.

    The symbol is HTML-escaped because it comes from on-chain ERC20
    metadata which can technically contain `<` / `>` / `&`.
    """
    if amount_raw is None:
        return "—"
    decimals = int(meta.get("decimals", 18))
    symbol = html.escape(str(meta.get("symbol", "?")))
    return f"{format_amount(amount_raw, decimals)} {symbol}"


def humanize_span(seconds: float, lang: str) -> str:
    """'2 天 3 小时' / '2d 3h': the two largest units of a duration, to the
    nearest minute (a window opening in 3 days less a second is '3d')."""
    s = max(0.0, float(seconds))
    s = int(round(s / 60.0)) * 60 if s >= 60 else int(s)
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        parts = [("span_day", days), ("span_hour", hours)]
    elif hours:
        parts = [("span_hour", hours), ("span_minute", minutes)]
    elif minutes:
        parts = [("span_minute", minutes)]
    else:
        return t(lang, "span_under_minute")
    return " ".join(t(lang, key, n=n) for key, n in parts if n)


def claim_window_notes(start: int, end: int, now: float, lang: str) -> tuple[str, str]:
    """Notes after a claim window's start and end times, relative to `now`:
    ' (in 2h)' + ' (lasts 7d)', ' (started)' + ' (6d left)', '' + ' (ended)'."""
    if now < start:
        return (t(lang, "rel_in", span=humanize_span(start - now, lang)),
                t(lang, "rel_lasts", span=humanize_span(end - start, lang)))
    if now < end:
        return t(lang, "rel_started"), t(lang, "rel_left", span=humanize_span(end - now, lang))
    return "", t(lang, "rel_ended")


def format_timeset_alert(
    ctx: ChainCtx,
    *,
    lang: str,
    template_key: str = "timeset_alert",
    token: str | None,
    meta: dict[str, Any],
    distributor: str,
    start_time: int,
    end_time: int,
    tx_hash: str,
    amount_raw: int | None = None,
    now: float | None = None,
) -> str:
    name = html.escape(str(meta.get("name", "?")))
    symbol = html.escape(str(meta.get("symbol", "?")))
    token_label = token or t(lang, "timeset_unknown_token")
    start_rel, end_rel = claim_window_notes(
        start_time, end_time, time.time() if now is None else now, lang,
    )
    return t(
        lang, template_key,
        chain_name=html.escape(ctx.display_name),
        token_name=name,
        token_symbol=symbol,
        token_contract=token_label,
        amount=_format_amount_str(meta, amount_raw),
        distributor=distributor,
        start_time=format_block_time(start_time),
        end_time=format_block_time(end_time),
        start_rel=start_rel,
        end_rel=end_rel,
        tx_url=f"{ctx.explorer_tx}{tx_hash}",
    )


def format_bilingual_timeset_alert(
    ctx: ChainCtx,
    *,
    template_key: str = "timeset_alert",
    token: str | None,
    meta: dict[str, Any],
    distributor: str,
    start_time: int,
    end_time: int,
    tx_hash: str,
    amount_raw: int | None = None,
    now: float | None = None,
) -> str:
    parts = [
        format_timeset_alert(
            ctx,
            lang=lang,
            template_key=template_key,
            token=token,
            meta=meta,
            distributor=distributor,
            start_time=start_time,
            end_time=end_time,
            tx_hash=tx_hash,
            amount_raw=amount_raw,
            now=now,
        )
        for lang in LANGS
    ]
    return BILINGUAL_SEPARATOR.join(parts)


def handle_timeset(ctx: ChainCtx, raw_log: LogReceipt) -> None:
    distributor = raw_log["address"]
    info = get_distributor(ctx, distributor)
    if info is None:
        info = discover_distributor(ctx, distributor, raw_log["blockNumber"])
        if info is None:
            log.debug(
                "[%s] TimeSet from %s — not an OKX Boost distributor, skip",
                ctx.key, distributor,
            )
            return

    decoded = decode_timeset(raw_log)
    if decoded is None:
        log.warning("[%s] Could not decode TimeSet log from %s", ctx.key, distributor)
        return
    start_time, end_time = decoded
    tx_hash = _to_hex(raw_log["transactionHash"])
    token = info["token"]
    meta = get_token_meta(ctx, token)
    block_ts = _block_timestamp(ctx, raw_log["blockNumber"])
    note_boost_event(ctx, "timeset", raw_log["blockNumber"], tx_hash, block_ts)

    # Apply the same broadcast threshold as DistributorCreated/Withdrawn so
    # small claim windows don't spam the channel. TimeSet logs carry no amount,
    # so prefer the amount recovered at discovery time; when that's unknown
    # (distributor funded in a separate tx, created beyond the reverse-lookup
    # window, or via an unconfigured factory) fall back to its current on-chain
    # balance before deciding.
    amount_raw = info.get("amount_raw")
    if amount_raw is None:
        amount_raw = get_token_balance(ctx, token, distributor)
        if amount_raw is not None:
            update_distributor(ctx, distributor, {"amount_raw": amount_raw})

    min_amount = get_min_token_amount()
    if min_amount > 0:
        if amount_raw is not None:
            amount_human = Decimal(amount_raw) / (Decimal(10) ** int(meta["decimals"]))
            if amount_human < min_amount:
                log.info(
                    "[%s] Filtered TimeSet: amount=%s %s < threshold=%s tx=%s",
                    ctx.key, amount_human, meta["symbol"], min_amount, tx_hash,
                )
                # An earlier window of this round, alerted before, is gone.
                drop_claim_reminders(ctx, distributor)
                return
        else:
            # Amount genuinely unknown: don't treat it as 0 and silently drop a
            # claim window we simply can't size — broadcast rather than miss it.
            log.info(
                "[%s] TimeSet amount unknown for %s — broadcasting despite "
                "threshold=%s tx=%s",
                ctx.key, distributor, min_amount, tx_hash,
            )
    # An old claim time is still news only while the window has yet to open;
    # one already open (or over) is old news, and so are its reminders.
    if start_time <= time.time() and _too_old_to_alert(ctx, "TimeSet", block_ts, tx_hash):
        drop_claim_reminders(ctx, distributor)
        return

    msg = format_bilingual_timeset_alert(
        ctx,
        token=token,
        meta=meta,
        distributor=distributor,
        start_time=start_time,
        end_time=end_time,
        tx_hash=tx_hash,
        amount_raw=amount_raw,
    )
    log.info(
        "[%s] TimeSet token=%s distributor=%s start=%d end=%d tx=%s",
        ctx.key, token, distributor, start_time, end_time, tx_hash,
    )
    schedule_claim_reminders(
        ctx, distributor=distributor, token=token, amount_raw=amount_raw,
        start=start_time, end=end_time, tx_hash=tx_hash,
    )
    broadcast_alert(msg, alert_keyboard(ctx, token))


# ---------------------------------------------------------------------------
# Withdrawn (owner pulls funds back from a distributor — round cancelled)
# ---------------------------------------------------------------------------


def decode_withdrawn(raw_log: LogReceipt) -> tuple[str, int] | None:
    """Withdrawn(address to, uint256 amount) — both non-indexed.

    The data field is two 32-byte words: zero-padded address followed by
    uint256. Decoded without `eth_abi` to mirror `decode_timeset`.
    """
    data_hex = _to_hex(raw_log["data"])[2:]  # strip 0x
    if len(data_hex) < 128:
        return None
    try:
        to_int = int(data_hex[0:64], 16)
        amount = int(data_hex[64:128], 16)
    except ValueError:
        return None
    to_addr = Web3.to_checksum_address("0x" + f"{to_int:040x}")
    return to_addr, amount


def format_withdrawn_alert(
    ctx: ChainCtx,
    *,
    lang: str,
    template_key: str = "withdrawn_alert",
    token: str | None,
    meta: dict[str, Any],
    distributor: str,
    to_address: str,
    amount_raw: int,
    tx_hash: str,
    block_time: str,
) -> str:
    name = html.escape(str(meta.get("name", "?")))
    symbol = html.escape(str(meta.get("symbol", "?")))
    token_label = token or t(lang, "timeset_unknown_token")
    decimals = int(meta.get("decimals", 18))
    return t(
        lang, template_key,
        chain_name=html.escape(ctx.display_name),
        token_name=name,
        token_symbol=symbol,
        token_contract=token_label,
        amount=f"{format_amount(amount_raw, decimals)} {symbol}",
        to_address=to_address,
        distributor=distributor,
        time=block_time,
        tx_url=f"{ctx.explorer_tx}{tx_hash}",
    )


def format_bilingual_withdrawn_alert(
    ctx: ChainCtx,
    *,
    template_key: str = "withdrawn_alert",
    token: str | None,
    meta: dict[str, Any],
    distributor: str,
    to_address: str,
    amount_raw: int,
    tx_hash: str,
    block_time: str,
) -> str:
    parts = [
        format_withdrawn_alert(
            ctx,
            lang=lang,
            template_key=template_key,
            token=token,
            meta=meta,
            distributor=distributor,
            to_address=to_address,
            amount_raw=amount_raw,
            tx_hash=tx_hash,
            block_time=block_time,
        )
        for lang in LANGS
    ]
    return BILINGUAL_SEPARATOR.join(parts)


def handle_withdrawn(ctx: ChainCtx, raw_log: LogReceipt) -> None:
    distributor = raw_log["address"]
    info = get_distributor(ctx, distributor)
    if info is None:
        log.warning(
            "[%s] Withdrawn from unknown distributor %s — skip (not in store)",
            ctx.key, distributor,
        )
        return

    decoded = decode_withdrawn(raw_log)
    if decoded is None:
        log.warning(
            "[%s] Could not decode Withdrawn log from %s", ctx.key, distributor,
        )
        return
    to_addr, amount_raw = decoded
    tx_hash = _to_hex(raw_log["transactionHash"])
    token = info["token"]
    meta = get_token_meta(ctx, token)
    block_ts = _block_timestamp(ctx, raw_log["blockNumber"])
    note_boost_event(ctx, "withdrawn", raw_log["blockNumber"], tx_hash, block_ts)
    update_reminders_after_withdrawal(ctx, distributor, token)

    amount_human = Decimal(amount_raw) / (Decimal(10) ** int(meta["decimals"]))
    min_amount = get_min_token_amount()
    if min_amount > 0 and amount_human < min_amount:
        log.info(
            "[%s] Filtered Withdrawn: amount=%s %s < threshold=%s tx=%s",
            ctx.key, amount_human, meta["symbol"], min_amount, tx_hash,
        )
        return
    if _too_old_to_alert(ctx, "Withdrawn", block_ts, tx_hash):
        return

    block_time = format_block_time(block_ts) if block_ts is not None else "?"
    msg = format_bilingual_withdrawn_alert(
        ctx,
        token=token,
        meta=meta,
        distributor=distributor,
        to_address=to_addr,
        amount_raw=amount_raw,
        tx_hash=tx_hash,
        block_time=block_time,
    )
    log.info(
        "[%s] Withdrawn token=%s distributor=%s to=%s amount=%s tx=%s",
        ctx.key, token, distributor, to_addr, amount_human, tx_hash,
    )
    broadcast_alert(msg, alert_keyboard(ctx, token))


# ---------------------------------------------------------------------------
# Claim reminders: one more alert when a claim window opens and one shortly
# before it closes, for every round whose "claim time set" alert went out.
# Persisted per chain, so a restart neither loses nor repeats them.
# ---------------------------------------------------------------------------

REMINDER_KINDS = ("start", "end")


def _parse_reminder_kinds(raw: str) -> frozenset[str]:
    kinds = {x.strip().lower() for x in raw.split(",") if x.strip()}
    unknown = kinds.difference(REMINDER_KINDS)
    if unknown:
        log.warning("CLAIM_REMINDERS: ignoring %s (use start, end or both)", sorted(unknown))
    return frozenset(kinds.intersection(REMINDER_KINDS))


# Which reminders to send: "start" (claiming is open) and/or "end" (closes
# soon). Empty sends none.
CLAIM_REMINDERS = _parse_reminder_kinds(os.getenv("CLAIM_REMINDERS", "start,end"))
# How long before a claim window closes the "ends soon" reminder goes out
CLAIM_END_REMINDER = _duration_env("CLAIM_END_REMINDER", "1h")
# A reminder more than this late (the bot was down at the time) is dropped
REMINDER_GRACE = 1800.0
# How often due reminders and quiet chains are checked
HOUSEKEEPING_EVERY = 30.0

_reminders: dict[str, dict[str, dict[str, Any]]] = {}
_reminders_lock = threading.Lock()


def _load_reminders_for(ctx: ChainCtx) -> None:
    bucket: dict[str, dict[str, Any]] = {}
    path = ctx.reminders_file
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not load reminders file %s: %s", path, exc)
            data = {}
        if isinstance(data, dict):
            for dist, entry in data.items():
                try:
                    bucket[str(dist).lower()] = {
                        "token": str(entry["token"]),
                        "amount_raw": (
                            None if entry.get("amount_raw") is None
                            else int(entry["amount_raw"])
                        ),
                        "start": int(entry["start"]),
                        "end": int(entry["end"]),
                        "tx": str(entry.get("tx") or ""),
                        "start_sent": bool(entry.get("start_sent")),
                        "end_sent": bool(entry.get("end_sent")),
                    }
                except (KeyError, TypeError, ValueError):
                    continue
    with _reminders_lock:
        _reminders[ctx.key] = bucket


def _save_reminders_for(ctx: ChainCtx) -> None:
    with _reminders_lock:
        data = json.dumps(_reminders.get(ctx.key) or {})
    try:
        ctx.reminders_file.write_text(data)
    except OSError as exc:
        log.warning("Could not persist reminders for %s: %s", ctx.key, exc)


def schedule_claim_reminders(
    ctx: ChainCtx,
    *,
    distributor: str,
    token: str,
    amount_raw: int | None,
    start: int,
    end: int,
    tx_hash: str,
    now: float | None = None,
) -> None:
    """Remember a claim window whose alert just went out, for its reminders.
    A moment already past is left out: the claim-time alert itself says the
    window started or is about to close. A later TimeSet of the same
    distributor replaces its window."""
    now = time.time() if now is None else now
    end_due = end - CLAIM_END_REMINDER
    start_sent = "start" not in CLAIM_REMINDERS or start <= now
    end_sent = (
        "end" not in CLAIM_REMINDERS
        or CLAIM_END_REMINDER <= 0
        or end <= start
        or end_due <= now
        # A window shorter than CLAIM_END_REMINDER: the "open" reminder
        # already says how long is left.
        or (end_due <= start and not start_sent)
    )
    key = distributor.lower()
    with _reminders_lock:
        bucket = _reminders.setdefault(ctx.key, {})
        if start_sent and end_sent:
            if bucket.pop(key, None) is None:
                return
        else:
            bucket[key] = {
                "token": token,
                "amount_raw": amount_raw,
                "start": int(start),
                "end": int(end),
                "tx": tx_hash,
                "start_sent": start_sent,
                "end_sent": end_sent,
            }
    _save_reminders_for(ctx)


def drop_claim_reminders(ctx: ChainCtx, distributor: str) -> None:
    """Forget the reminders of `distributor`, if it has any."""
    with _reminders_lock:
        if (_reminders.get(ctx.key) or {}).pop(distributor.lower(), None) is None:
            return
    log.info("[%s] Claim reminders of %s dropped: its window changed", ctx.key, distributor)
    _save_reminders_for(ctx)


def update_reminders_after_withdrawal(ctx: ChainCtx, distributor: str, token: str) -> None:
    """Funds left `distributor`: its reminders show what is left, or are
    dropped when nothing is. Kept as they are when the balance is unknown."""
    key = distributor.lower()
    with _reminders_lock:
        if key not in (_reminders.get(ctx.key) or {}):
            return
    balance = get_token_balance(ctx, token, distributor)
    if balance is None:
        return
    with _reminders_lock:
        bucket = _reminders.get(ctx.key) or {}
        entry = bucket.get(key)
        if entry is None:
            return
        if balance == 0:
            del bucket[key]
        else:
            entry["amount_raw"] = balance
    log.info(
        "[%s] Funds withdrawn from %s: %s", ctx.key, distributor,
        "reminders dropped (empty)" if balance == 0 else f"reminders now show {balance}",
    )
    _save_reminders_for(ctx)


def _take_due_reminders(ctx: ChainCtx, now: float) -> list[tuple[str, dict[str, Any]]]:
    """The reminders of `ctx` due at `now`, as (kind, entry + "distributor"),
    marked sent. One more than REMINDER_GRACE late, or switched off since it
    was scheduled, is dropped unsent."""
    due: list[tuple[str, dict[str, Any]]] = []
    changed = False
    with _reminders_lock:
        bucket = _reminders.get(ctx.key) or {}
        for dist, entry in list(bucket.items()):
            for kind, at in (
                ("start", entry["start"]),
                ("end", entry["end"] - CLAIM_END_REMINDER),
            ):
                if entry[f"{kind}_sent"] or now < at:
                    continue
                entry[f"{kind}_sent"] = True
                changed = True
                enabled = kind in CLAIM_REMINDERS and (kind == "start" or CLAIM_END_REMINDER > 0)
                if enabled and now - at <= REMINDER_GRACE and now < entry["end"]:
                    due.append((kind, {**entry, "distributor": dist}))
                elif enabled:
                    log.info(
                        "[%s] Dropped the %s reminder of %s: %d s late",
                        ctx.key, kind, dist, int(now - at),
                    )
            if (entry["start_sent"] and entry["end_sent"]) or now >= entry["end"]:
                del bucket[dist]
                changed = True
    if changed:
        _save_reminders_for(ctx)
    return due


def format_claim_reminder(
    ctx: ChainCtx,
    *,
    lang: str,
    kind: str,
    token: str,
    meta: dict[str, Any],
    amount_raw: int | None,
    distributor: str,
    start: int,
    end: int,
    now: float,
) -> str:
    _start_rel, end_rel = claim_window_notes(start, end, now, lang)
    return t(
        lang, "reminder_start" if kind == "start" else "reminder_end",
        chain_name=html.escape(ctx.display_name),
        token_name=html.escape(str(meta.get("name", "?"))),
        token_symbol=html.escape(str(meta.get("symbol", "?"))),
        token_contract=token,
        amount=_format_amount_str(meta, amount_raw),
        distributor=distributor,
        end_time=format_block_time(end),
        end_rel=end_rel,
    )


def format_bilingual_claim_reminder(ctx: ChainCtx, **kwargs: Any) -> str:
    return BILINGUAL_SEPARATOR.join(
        format_claim_reminder(ctx, lang=lang, **kwargs) for lang in LANGS
    )


def send_claim_reminder(
    ctx: ChainCtx, kind: str, entry: dict[str, Any], now: float,
) -> None:
    token = entry["token"]
    meta = get_token_meta(ctx, token)
    amount_raw = entry.get("amount_raw")
    min_amount = get_min_token_amount()
    if amount_raw is not None and min_amount > 0:
        amount_human = Decimal(amount_raw) / (Decimal(10) ** int(meta["decimals"]))
        if amount_human < min_amount:
            log.info(
                "[%s] Filtered %s reminder: amount=%s %s < threshold=%s",
                ctx.key, kind, amount_human, meta["symbol"], min_amount,
            )
            return
    distributor = Web3.to_checksum_address(entry["distributor"])
    msg = format_bilingual_claim_reminder(
        ctx, kind=kind, token=token, meta=meta, amount_raw=amount_raw,
        distributor=distributor, start=entry["start"], end=entry["end"], now=now,
    )
    log.info(
        "[%s] Claim %s reminder token=%s distributor=%s", ctx.key, kind, token, distributor,
    )
    broadcast_alert(msg, alert_keyboard(ctx, token))


def run_claim_reminders(chains: dict[str, ChainCtx], now: float | None = None) -> None:
    now = time.time() if now is None else now
    for ctx in chains.values():
        for kind, entry in _take_due_reminders(ctx, now):
            try:
                send_claim_reminder(ctx, kind, entry, now)
            except Exception as exc:  # noqa: BLE001
                log.exception(
                    "[%s] Could not send the %s reminder of %s: %s",
                    ctx.key, kind, entry["distributor"], exc,
                )


# ---------------------------------------------------------------------------
# Health alerts: direct messages to the admins when a chain's polls keep
# failing (and once they recover), and when a caught-up chain has seen no
# Boost event for a long time — the factory may have been replaced. The last
# event is persisted so a restart doesn't reset that clock.
# ---------------------------------------------------------------------------

# Polls failing for this long are reported (0 = never)
HEALTH_FAILURE_ALERT = _duration_env("HEALTH_FAILURE_ALERT", "15m")
# No Boost event for this long is reported (0 = never)
HEALTH_IDLE_ALERT = _duration_env("HEALTH_IDLE_ALERT", "7d")

_health: dict[str, dict[str, Any]] = {}
_health_lock = threading.Lock()


def _load_health_for(ctx: ChainCtx) -> None:
    rec: dict[str, Any] = {}
    path = ctx.health_file
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not load health file %s: %s", path, exc)
            data = {}
        if isinstance(data, dict):
            rec = data
    fresh = not isinstance(rec.get("last_event_at"), (int, float))
    if fresh:
        # First run: count the quiet time from now, not from the epoch.
        rec["last_event_at"] = time.time()
    with _health_lock:
        _health[ctx.key] = rec
    if fresh:
        _save_health_for(ctx)


def _save_health_for(ctx: ChainCtx) -> None:
    with _health_lock:
        data = json.dumps(_health.get(ctx.key) or {})
    try:
        ctx.health_file.write_text(data)
    except OSError as exc:
        log.warning("Could not persist health for %s: %s", ctx.key, exc)


def get_health(ctx: ChainCtx) -> dict[str, Any]:
    with _health_lock:
        return dict(_health.get(ctx.key) or {})


def note_boost_event(
    ctx: ChainCtx, kind: str, block: int, tx_hash: str, block_ts: int | None,
) -> None:
    """Remember the newest Boost event of `ctx`, alerted or filtered out."""
    with _health_lock:
        rec = _health.setdefault(ctx.key, {})
        if rec.get("block") is not None and int(rec["block"]) > int(block):
            return
        rec.update({
            "last_event_at": float(block_ts) if block_ts is not None else time.time(),
            "kind": kind,
            "block": int(block),
            "tx": tx_hash,
        })
    _save_health_for(ctx)


def notify_admins(key: str, **kwargs: Any) -> None:
    """Direct-message every admin in their own language. A callable kwarg
    is called with that language."""
    def render(lang: str) -> str:
        return t(lang, key, **{k: v(lang) if callable(v) else v for k, v in kwargs.items()})

    summary = _plain_text(render("en")).replace("\n", " ")
    if not ADMINS:
        log.warning("No TELEGRAM_ADMINS to send this to: %s", summary)
        return
    log.info("Telling %d admin(s): %s", len(ADMINS), summary)
    for admin in sorted(ADMINS):
        telegram_send(admin, render(get_user_lang(admin)))


# (i18n key, kwargs) for the admins about how the chains came up, e.g. an
# RPC that refused its key; sent by main() once the bot is set up.
_STARTUP_NOTICES: list[tuple[str, dict[str, Any]]] = []


def send_startup_notices() -> None:
    while _STARTUP_NOTICES:
        key, kwargs = _STARTUP_NOTICES.pop(0)
        notify_admins(key, **kwargs)


def check_idle_chains(chains: dict[str, ChainCtx], now: float | None = None) -> None:
    """Tell the admins about a chain that has been quiet for
    HEALTH_IDLE_ALERT, once per HEALTH_IDLE_ALERT of quiet."""
    if HEALTH_IDLE_ALERT <= 0:
        return
    now = time.time() if now is None else now
    for ctx in chains.values():
        state = _scan_state(ctx.key)
        with _scan_state_lock:
            # A backlog may still hold events; failures are reported apart.
            healthy = state.caught_up and not state.poll_failures
        if not healthy:
            continue
        with _health_lock:
            rec = _health.setdefault(ctx.key, {})
            last = float(rec.get("last_event_at") or now)
            alerted = float(rec.get("idle_alerted_at") or 0)
            if now - last < HEALTH_IDLE_ALERT:
                continue
            if alerted > last and now - alerted < HEALTH_IDLE_ALERT:
                continue
            rec["idle_alerted_at"] = now
        _save_health_for(ctx)
        notify_admins(
            "health_idle",
            chain=html.escape(ctx.display_name),
            span=lambda lang, idle=now - last: humanize_span(idle, lang),
            env=f"{ctx.key.upper()}_FACTORY_ADDRESS",
        )


def housekeeping_loop(chains: dict[str, ChainCtx]) -> None:
    """Send due claim reminders and report quiet chains, forever."""
    while True:
        try:
            run_claim_reminders(chains)
            check_idle_chains(chains)
        except Exception as exc:  # noqa: BLE001
            log.exception("Housekeeping error: %s", exc)
        time.sleep(HOUSEKEEPING_EVERY)


# ---------------------------------------------------------------------------
# /check
# ---------------------------------------------------------------------------


def check_transaction(ctx: ChainCtx, tx_hash: str, lang: str) -> str:
    if not TX_HASH_RE.fullmatch(tx_hash):
        return t(lang, "check_invalid")

    try:
        chain_id: Any = ctx.w3.eth.chain_id
    except Exception:  # noqa: BLE001
        chain_id = "?"
    try:
        head_block: Any = ctx.w3.eth.block_number
    except Exception:  # noqa: BLE001
        head_block = "?"

    try:
        receipt = ctx.w3.eth.get_transaction_receipt(tx_hash)
    except TransactionNotFound:
        return t(
            lang, "check_not_found",
            chain_name=html.escape(ctx.display_name),
            tx=tx_hash, chain=chain_id, head=head_block,
        )
    except Exception as exc:  # noqa: BLE001
        return rpc_error_message(exc, lang)

    if receipt is None:
        return t(lang, "check_pending", tx=tx_hash)
    if receipt.get("status") != 1:
        return t(
            lang, "check_reverted",
            tx=tx_hash, url=f"{ctx.explorer_tx}{tx_hash}",
        )

    factory_lcs = ctx.factory_addresses_lc
    created_topics = {tp.lower() for tp in DISTRIBUTOR_CREATED_TOPICS}
    timeset_topic = TIMESET_TOPIC.lower()
    withdrawn_topic = WITHDRAWN_TOPIC.lower()

    created_matches = []
    timeset_matches = []
    withdrawn_matches = []
    for raw in receipt["logs"]:
        topics = raw.get("topics") or []
        if not topics:
            continue
        topic0 = _to_hex(topics[0]).lower()
        if topic0 in created_topics and raw["address"].lower() in factory_lcs:
            try:
                created_matches.append(decode_distributor_created(ctx, raw))
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "[%s] Could not decode DistributorCreated log: %s",
                    ctx.key, exc,
                )
        elif topic0 == timeset_topic:
            timeset_matches.append(raw)
        elif topic0 == withdrawn_topic:
            withdrawn_matches.append(raw)

    if not created_matches and not timeset_matches and not withdrawn_matches:
        return t(
            lang, "check_no_event",
            chain_name=html.escape(ctx.display_name),
            tx=tx_hash,
            url=f"{ctx.explorer_tx}{tx_hash}",
        )

    parts: list[str] = []
    for ev in created_matches:
        args = ev["args"]
        parts.append(
            format_distributor_alert(
                ctx,
                lang=lang,
                title_key="hit_title",
                owner=args["owner"],
                operator=args["operator"],
                token=args["token"],
                distributor=args["distributorAddress"],
                block_number=ev["blockNumber"],
                tx_hash=tx_hash,
                receipt_logs=receipt["logs"],
            )
        )
    for raw in timeset_matches:
        decoded = decode_timeset(raw)
        if decoded is None:
            continue
        start_time, end_time = decoded
        distributor = raw["address"]
        token = lookup_distributor_token(ctx, distributor)
        meta = (
            get_token_meta(ctx, token)
            if token
            else {"name": "?", "symbol": "?", "decimals": 18}
        )
        info = discover_distributor(ctx, distributor, raw["blockNumber"])
        parts.append(
            format_timeset_alert(
                ctx,
                lang=lang,
                template_key="timeset_hit",
                token=token,
                meta=meta,
                distributor=distributor,
                start_time=start_time,
                end_time=end_time,
                tx_hash=tx_hash,
                amount_raw=info.get("amount_raw") if info else None,
            )
        )
    for raw in withdrawn_matches:
        decoded = decode_withdrawn(raw)
        if decoded is None:
            continue
        to_addr, amount_raw = decoded
        distributor = raw["address"]
        token = lookup_distributor_token(ctx, distributor)
        meta = (
            get_token_meta(ctx, token)
            if token
            else {"name": "?", "symbol": "?", "decimals": 18}
        )
        try:
            block_ts = int(ctx.w3.eth.get_block(raw["blockNumber"])["timestamp"])
            block_time = format_block_time(block_ts)
        except Exception:  # noqa: BLE001
            block_time = "?"
        parts.append(
            format_withdrawn_alert(
                ctx,
                lang=lang,
                template_key="withdrawn_hit",
                token=token,
                meta=meta,
                distributor=distributor,
                to_address=to_addr,
                amount_raw=amount_raw,
                tx_hash=tx_hash,
                block_time=block_time,
            )
        )
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Status text
# ---------------------------------------------------------------------------


def _status_section(ctx: ChainCtx, lang: str) -> str:
    try:
        head_block = str(ctx.w3.eth.block_number)
    except Exception as exc:  # noqa: BLE001
        head_block = f"err: {_error_for_user(exc)}"
    try:
        chain_id = str(ctx.w3.eth.chain_id)
    except Exception:  # noqa: BLE001
        chain_id = "?"
    with LAST_BLOCK_LOCK:
        seen = LAST_BLOCK_SEEN.get(ctx.key, 0)
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        paused_for = state.topic_paused_until - time.monotonic()
        refused = state.topic_refused
        chunk = state.address_chunk or LOGS_ADDRESS_CHUNK
        block_range = state.block_range
        history_skipped = state.history_skipped
        poll_failures = state.poll_failures
        last_error = state.last_error
    if TIMESET_SCAN == "auto" and paused_for <= 0:
        timeset_mode = t(lang, "status_timeset_chain")
    else:
        timeset_mode = t(lang, "status_timeset_known", chunk=chunk)
        if TIMESET_SCAN == "auto":
            timeset_mode += t(
                lang,
                "status_timeset_refused" if refused else "status_timeset_paused",
                min=int(paused_for // 60) + 1,
            )
    text = (
        f"<b>[{html.escape(ctx.display_name)}]</b>\n"
        f"  <b>{t(lang, 'status_factory')}:</b> <code>{ctx.factory_display}</code>\n"
        f"  <b>{t(lang, 'status_chain')}:</b> <code>{chain_id}</code>\n"
        f"  <b>{t(lang, 'status_head')}:</b> <code>{head_block}</code>\n"
        f"  <b>{t(lang, 'status_last_processed')}:</b> <code>{seen}</code>\n"
        f"  <b>{t(lang, 'status_distributors')}:</b> "
        f"<code>{distributor_count(ctx)}</code>\n"
        f"  <b>{t(lang, 'status_timeset')}:</b> {timeset_mode}"
    )
    if ctx.rpc_fallback_from:
        text += "\n  " + t(
            lang, "status_rpc_fallback",
            rpc=html.escape(ctx.rpc_host), env=ctx.rpc_fallback_from,
        )
    if block_range:
        text += "\n  " + t(lang, "status_block_range", n=block_range, max=MAX_BLOCK_RANGE)
    if history_skipped:
        first, last, _when = history_skipped
        text += "\n  " + t(
            lang, "status_history_skipped",
            first=first, last=last, n=f"{last - first + 1:,}",
        )
    if poll_failures:
        text += (
            f"\n  ⚠️ <b>{t(lang, 'status_poll_errors', n=poll_failures)}:</b> "
            f"<code>{html.escape(last_error[:300], quote=False)}</code>"
        )
    return text


def build_status_text(
    chains: dict[str, ChainCtx], lang: str, user_id: int,
) -> str:
    sections = [_status_section(ctx, lang) for ctx in chains.values()]
    uptime = format_uptime(int(time.time() - BOT_STARTED_AT))
    user_lang_label = LANG_LABEL.get(get_user_lang(user_id), get_user_lang(user_id))

    interval = get_poll_interval()
    min_amount = get_min_token_amount()
    threshold = (
        format_threshold(min_amount)
        if min_amount > 0
        else t(lang, "status_open")
    )
    chain_keys = ", ".join(chains.keys()) or "—"
    footer = (
        f"<b>{t(lang, 'status_chains')}:</b> <code>{chain_keys}</code>\n"
        f"<b>{t(lang, 'status_uptime')}:</b> {uptime}\n"
        f"<b>{t(lang, 'status_interval')}:</b> {format_duration(interval)}\n"
        f"<b>{t(lang, 'status_min_amount')}:</b> {threshold}\n"
        f"<b>{t(lang, 'status_whitelist')}:</b> "
        f"{len(WHITELIST) if WHITELIST else t(lang, 'status_open')}\n"
        f"<b>{t(lang, 'status_admins')}:</b> "
        f"{len(ADMINS) if ADMINS else t(lang, 'status_none')}\n"
        f"<b>{t(lang, 'status_lang')}:</b> {user_lang_label}"
    )
    return t(lang, "status_title") + "\n\n" + "\n\n".join(sections) + "\n\n" + footer


SAMPLE_TOKEN = "0xDf24f8c21Cb404B3031a450D8e049D6E39FC1fA5"
SAMPLE_DISTRIBUTOR = "0x9C957C50be4C2020eDe91f3965AaA9bE30de9643"
SAMPLE_TIMESET_DIST = "0x72565f6b567b492047610512352584eb6d2b0c37"
SAMPLE_TX = "0x72e7b61f8ac3415468fbabeaea3e215bf86cc8ee6a1ace096091883fe001d2d1"
SAMPLE_META = {"name": "Sample Token", "symbol": "SAMPLE", "decimals": 18}
SAMPLE_AMOUNT_RAW = 20_000_000 * 10**18


def build_preview_messages(ctx: ChainCtx, lang: str) -> list[str]:
    now = int(time.time())
    label = t(lang, "preview_label")

    distributor_msg = format_bilingual_broadcast_alert(
        ctx,
        token=SAMPLE_TOKEN,
        amount_raw=SAMPLE_AMOUNT_RAW,
        meta=SAMPLE_META,
        tx_hash=SAMPLE_TX,
        block_time=format_block_time(now),
    )
    timeset_msg = format_bilingual_timeset_alert(
        ctx,
        template_key="timeset_alert",
        token=SAMPLE_TOKEN,
        meta=SAMPLE_META,
        distributor=SAMPLE_TIMESET_DIST,
        start_time=now + 3 * 86400,
        end_time=now + 17 * 86400,
        tx_hash=SAMPLE_TX,
        amount_raw=SAMPLE_AMOUNT_RAW,
    )
    reminder_msg = format_bilingual_claim_reminder(
        ctx,
        kind="start",
        token=SAMPLE_TOKEN,
        meta=SAMPLE_META,
        amount_raw=SAMPLE_AMOUNT_RAW,
        distributor=SAMPLE_TIMESET_DIST,
        start=now,
        end=now + 14 * 86400,
        now=now,
    )
    return [
        f"{label}\n{distributor_msg}",
        f"{label}\n{timeset_msg}",
        f"{label}\n{reminder_msg}",
    ]


def build_id_text(lang: str, user_id: int, chat_id: int) -> str:
    return (
        f"{t(lang, 'id_title')}\n"
        f"<b>{t(lang, 'id_label')}:</b> <code>{user_id}</code>\n"
        f"<b>{t(lang, 'chat_label')}:</b> <code>{chat_id}</code>"
    )


def build_interval_text(lang: str) -> str:
    current = get_poll_interval()
    return t(
        lang, "interval_current",
        seconds=int(current),
        pretty=format_duration(current),
        min=format_duration(MIN_POLL_INTERVAL),
        max=format_duration(MAX_POLL_INTERVAL),
    )


def parse_token_amount(raw: str) -> Decimal | None:
    """Parse a min-amount argument like '30000', '30,000', '30k', '1.5m'.

    Returns a non-negative Decimal, or None when the input is not a valid
    number. '0' is valid and disables filtering.
    """
    cleaned = raw.strip().lower().replace(",", "").replace("_", "")
    if not cleaned:
        return None
    multiplier = Decimal(1)
    if cleaned[-1] in ("k", "m"):
        multiplier = Decimal(1000) if cleaned[-1] == "k" else Decimal(1_000_000)
        cleaned = cleaned[:-1]
    try:
        value = Decimal(cleaned) * multiplier
    except (ArithmeticError, ValueError):
        return None
    if value < 0:
        return None
    return value


def build_minamount_text(lang: str) -> str:
    current = get_min_token_amount()
    current_label = (
        format_threshold(current) if current > 0 else t(lang, "status_open")
    )
    return t(lang, "minamount_current", current=current_label)


def build_help_text(chains: dict[str, ChainCtx], lang: str, admin: bool) -> str:
    text = t(lang, "help", chains=_chain_keys_label(chains))
    if admin:
        text += "\n\n" + t(lang, "help_admin")
    return text


def latest_known_tx(chains: dict[str, ChainCtx]) -> tuple[str, str] | None:
    """(chain key, tx hash) of the newest Boost transaction the bot knows
    of, for the /check example: the last event seen, else the newest stored
    distributor. None when it knows of none."""
    for ctx in chains.values():
        best_block, best_tx = -1, None
        rec = get_health(ctx)
        if rec.get("tx") and rec.get("block") is not None:
            best_block, best_tx = int(rec["block"]), str(rec["tx"])
        with _distributors_lock:
            for info in (_distributors.get(ctx.key) or {}).values():
                block, tx = info.get("block"), info.get("tx")
                if tx and block and int(block) > best_block:
                    best_block, best_tx = int(block), str(tx)
        if best_tx and TX_HASH_RE.fullmatch(best_tx):
            return ctx.key, best_tx
    return None


def history_note(chains: dict[str, ChainCtx], lang: str) -> str:
    """The free publicnode RPC only keeps about 6 weeks: say so where users
    learn to /check."""
    if any(c.rpc_host.endswith("publicnode.com") for c in chains.values()):
        return "\n" + t(lang, "check_history_note")
    return ""


# tx hash -> (the RPC still serves it, time.monotonic() of the check)
_example_checks: dict[str, tuple[bool, float]] = {}
EXAMPLE_RECHECK = 3600.0


def _example_tx_ok(ctx: ChainCtx, tx_hash: str) -> bool:
    """Whether the RPC still has `tx_hash`, so /check on it works: the newest
    tx the bot knows may be older than the node's history (publicnode: about
    6 weeks). Rechecked hourly."""
    cached = _example_checks.get(tx_hash)
    if cached is not None and time.monotonic() - cached[1] < EXAMPLE_RECHECK:
        return cached[0]
    try:
        ok = ctx.w3.eth.get_transaction_receipt(tx_hash) is not None
    except Exception as exc:  # noqa: BLE001
        log.info(
            "[%s] /check example %s left out: %s",
            ctx.key, tx_hash, _scrub_for_user(_rpc_error_text(exc)),
        )
        ok = False
    _example_checks[tx_hash] = (ok, time.monotonic())
    return ok


def build_check_hint(chains: dict[str, ChainCtx], lang: str) -> str:
    found = latest_known_tx(chains)
    if found and not _example_tx_ok(chains[found[0]], found[1]):
        found = None
    example = (
        "\n" + t(lang, "check_example", cmd=f"/check {found[0]} {found[1]}")
        if found else ""
    )
    return t(
        lang, "menu_check_hint",
        chains=_chain_keys_label(chains),
        example=example,
        note=history_note(chains, lang),
    )


def build_skip_confirm_text(targets: list[ChainCtx], lang: str) -> tuple[str, bool]:
    """The /skip confirmation, and whether there is anything to skip."""
    lines = [t(lang, "skip_confirm_title")]
    anything = False
    for c in targets:
        with LAST_BLOCK_LOCK:
            seen = LAST_BLOCK_SEEN.get(c.key)
        try:
            head: int | None = int(c.w3.eth.block_number)
        except Exception:  # noqa: BLE001
            head = None
        name = html.escape(c.display_name)
        if seen is None or head is None:
            lines.append(t(lang, "skip_confirm_line_unknown", chain=name))
            anything = True  # can't tell: leave it to the admin
            continue
        pending = max(0, head - CONFIRMATIONS - seen)
        anything = anything or pending > 0
        lines.append(t(
            lang, "skip_confirm_line", chain=name, seen=seen, head=head, n=f"{pending:,}",
        ))
    lines.append("")
    lines.append(t(lang, "skip_confirm_warning"))
    return "\n".join(lines), anything


def perform_skip(targets: list[ChainCtx], lang: str) -> str:
    """Ask the monitors of `targets` to jump to the head; returns the reply."""
    lines = [t(lang, "skip_title")]
    for c in targets:
        request_skip_to_head(c.key)
        try:
            head = str(c.w3.eth.block_number)
        except Exception:  # noqa: BLE001
            head = "?"
        lines.append(t(lang, "skip_line", chain=html.escape(c.display_name), head=head))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Telegram dispatch
# ---------------------------------------------------------------------------


# Commands and buttons that change the bot's settings
ADMIN_ONLY_COMMANDS = frozenset({
    "/activate", "/deactivate", "/subs", "/preview", "/interval",
    "/minamount", "/min", "/skip", "/synclatest",
})
ADMIN_ONLY_CALLBACKS = ("interval_menu", "set_interval:", "skip_ok:", "skip_no")
# Pasted hex that isn't a whole tx hash: an address, or a cut-off hash
_ADDRESS_ONLY_RE = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_HEX_FRAGMENT_RE = re.compile(r"0x[0-9a-fA-F]{6,}")


def is_whitelisted(user_id: int) -> bool:
    return not WHITELIST or user_id in WHITELIST or user_id in ADMINS


def is_admin(user_id: int) -> bool:
    return user_id in ADMINS


def _is_private(chat: dict[str, Any]) -> bool:
    if chat.get("type"):
        return chat["type"] == "private"
    try:
        return int(chat.get("id", 0)) > 0
    except (TypeError, ValueError):
        return False


def admin_only_text(lang: str) -> str:
    text = t(lang, "admin_only")
    if not ADMINS:
        text += t(lang, "admin_only_setup")
    return text


def _chain_keys_label(chains: dict[str, ChainCtx]) -> str:
    return ", ".join(chains.keys())


def _resolve_chain_arg(
    chains: dict[str, ChainCtx], arg: str,
) -> tuple[ChainCtx | None, str]:
    """Split `<chain> <rest>` from `arg`. Returns (ctx-or-None, rest)."""
    if not arg:
        return None, ""
    head, _, rest = arg.partition(" ")
    head_lc = head.strip().lower()
    if head_lc in chains:
        return chains[head_lc], rest.strip()
    return None, arg


def handle_command(
    chains: dict[str, ChainCtx],
    default_chain: str,
    message: dict[str, Any],
) -> None:
    user = message.get("from") or {}
    user_id = user.get("id")
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()
    msg_id = message.get("message_id")

    if user_id is None or chat_id is None or not text:
        return
    if not is_whitelisted(user_id):
        log.info(
            "Ignored message from non-whitelisted user %s (%s): %r",
            user_id, user.get("username"), text[:64],
        )
        if _is_private(chat):
            # Say why nothing works and what to send the admin; groups
            # stay quiet.
            telegram_send(
                chat_id, t(get_user_lang(user_id), "no_access", user_id=user_id),
                reply_to=msg_id,
            )
        return

    lang = get_user_lang(user_id)
    admin = is_admin(user_id)
    head, _, rest = text.partition(" ")
    cmd = head.split("@", 1)[0].lower()
    arg = rest.strip()

    if cmd in ADMIN_ONLY_COMMANDS and not admin:
        telegram_send(chat_id, admin_only_text(lang), reply_to=msg_id)
        return

    if cmd == "/start":
        if admin and _is_private(chat):
            # Telegram only takes an admin's command menu once they opened
            # the chat, which they just did.
            set_admin_commands(user_id)
        telegram_send(
            chat_id, t(lang, "start"),
            reply_to=msg_id, reply_markup=main_menu_keyboard(lang, admin),
        )
        return

    if cmd == "/help":
        telegram_send(chat_id, build_help_text(chains, lang, admin), reply_to=msg_id)
        return

    if cmd == "/menu":
        telegram_send(
            chat_id,
            t(lang, "menu_title", chains=_chain_keys_label(chains)),
            reply_to=msg_id,
            reply_markup=main_menu_keyboard(lang, admin),
        )
        return

    if cmd == "/lang":
        telegram_send(
            chat_id,
            t(lang, "lang_choose"),
            reply_to=msg_id,
            reply_markup=lang_menu_keyboard(),
        )
        return

    if cmd == "/id":
        telegram_send(chat_id, build_id_text(lang, user_id, chat_id), reply_to=msg_id)
        return

    if cmd == "/status":
        telegram_send(
            chat_id, build_status_text(chains, lang, user_id), reply_to=msg_id,
        )
        return

    if cmd == "/activate":
        target = chat_id
        if arg:
            try:
                target = int(arg.split()[0])
            except ValueError:
                telegram_send(chat_id, t(lang, "activate_invalid"), reply_to=msg_id)
                return
        if add_subscriber(target):
            telegram_send(
                chat_id, t(lang, "activate_success", chat=target), reply_to=msg_id,
            )
        else:
            telegram_send(
                chat_id, t(lang, "activate_already", chat=target), reply_to=msg_id,
            )
        return

    if cmd == "/deactivate":
        target = chat_id
        if arg:
            try:
                target = int(arg.split()[0])
            except ValueError:
                telegram_send(chat_id, t(lang, "activate_invalid"), reply_to=msg_id)
                return
        if remove_subscriber(target):
            telegram_send(
                chat_id, t(lang, "deactivate_success", chat=target), reply_to=msg_id,
            )
        else:
            telegram_send(
                chat_id, t(lang, "deactivate_not_active", chat=target), reply_to=msg_id,
            )
        return

    if cmd == "/subs":
        subs = list_subscribers()
        lines = [t(lang, "subs_title")]
        if DEFAULT_CHAT_IDS:
            lines.append(t(lang, "subs_default_header"))
            for cid in DEFAULT_CHAT_IDS:
                lines.append(f"  • {format_chat_label(cid)}")
        if subs:
            lines.append(t(lang, "subs_extra"))
            for s in subs:
                lines.append(f"  • {format_chat_label(s)}")
        else:
            lines.append(t(lang, "subs_empty"))
        telegram_send(chat_id, "\n".join(lines), reply_to=msg_id)
        return

    if cmd == "/preview":
        ctx, _rest = _resolve_chain_arg(chains, arg)
        if arg and ctx is None:
            telegram_send(
                chat_id,
                t(lang, "preview_unknown_chain",
                  chain=html.escape(arg.split()[0]),
                  chains=_chain_keys_label(chains)),
                reply_to=msg_id,
            )
            return
        if ctx is None:
            ctx = chains[default_chain]
        keyboard = alert_keyboard(ctx, SAMPLE_TOKEN)
        for m in build_preview_messages(ctx, lang):
            telegram_send(chat_id, m, reply_markup=keyboard)
        return

    if cmd == "/check":
        if not arg:
            telegram_send(
                chat_id,
                t(lang, "check_usage", chains=_chain_keys_label(chains))
                + history_note(chains, lang),
                reply_to=msg_id,
            )
            return
        ctx, rest = _resolve_chain_arg(chains, arg)
        if ctx is not None:
            # Explicit chain — run directly.
            if not rest:
                telegram_send(
                    chat_id,
                    t(lang, "check_usage", chains=_chain_keys_label(chains)),
                    reply_to=msg_id,
                )
                return
            m = TX_HASH_RE.search(rest)
            target = m.group(0) if m else rest
            result = check_transaction(ctx, target.lower(), lang)
            telegram_send(chat_id, result, reply_to=msg_id)
            return
        # No chain prefix — if there's a tx hash anywhere in arg, show the
        # chain picker so the user can tap to choose. Otherwise it's
        # genuinely an unknown chain key.
        m = TX_HASH_RE.search(arg)
        if m:
            tx = m.group(0).lower()
            short = _stash_tx(tx)
            telegram_send(
                chat_id,
                t(lang, "check_pick_chain", tx=tx),
                reply_to=msg_id,
                reply_markup=chain_picker_keyboard(chains, short, lang),
            )
            return
        telegram_send(
            chat_id,
            t(lang, "check_unknown_chain",
              chain=html.escape(arg.split()[0]),
              chains=_chain_keys_label(chains)),
            reply_to=msg_id,
        )
        return

    if cmd == "/interval":
        if not arg:
            telegram_send(
                chat_id, build_interval_text(lang),
                reply_to=msg_id, reply_markup=interval_menu_keyboard(),
            )
            return
        secs = parse_duration(arg)
        if secs is None:
            telegram_send(
                chat_id,
                t(lang, "interval_invalid",
                  min=format_duration(MIN_POLL_INTERVAL),
                  max=format_duration(MAX_POLL_INTERVAL)),
                reply_to=msg_id,
            )
            return
        if secs < MIN_POLL_INTERVAL or secs > MAX_POLL_INTERVAL:
            telegram_send(
                chat_id,
                t(lang, "interval_out_of_range",
                  min=format_duration(MIN_POLL_INTERVAL),
                  max=format_duration(MAX_POLL_INTERVAL)),
                reply_to=msg_id,
            )
            return
        applied = set_poll_interval(secs)
        telegram_send(
            chat_id,
            t(lang, "interval_set",
              seconds=int(applied), pretty=format_duration(applied)),
            reply_to=msg_id,
        )
        return

    if cmd in ("/minamount", "/min"):
        if not arg:
            telegram_send(
                chat_id, build_minamount_text(lang), reply_to=msg_id,
            )
            return
        value = parse_token_amount(arg)
        if value is None:
            telegram_send(
                chat_id, t(lang, "minamount_invalid"), reply_to=msg_id,
            )
            return
        applied = set_min_token_amount(value)
        if applied > 0:
            telegram_send(
                chat_id,
                t(lang, "minamount_set", amount=format_threshold(applied)),
                reply_to=msg_id,
            )
        else:
            telegram_send(
                chat_id, t(lang, "minamount_disabled"), reply_to=msg_id,
            )
        return

    if cmd in ("/skip", "/synclatest"):
        # Fast-forward the monitor to the chain head, dropping the backlog —
        # once the admin confirms. `/skip` with no arg applies to every
        # chain; `/skip <chain>` to one.
        ctx, _rest = _resolve_chain_arg(chains, arg)
        if arg and ctx is None:
            telegram_send(
                chat_id,
                t(lang, "skip_unknown_chain",
                  chain=html.escape(arg.split()[0]),
                  chains=_chain_keys_label(chains)),
                reply_to=msg_id,
            )
            return
        targets = [ctx] if ctx is not None else list(chains.values())
        confirm_text, anything = build_skip_confirm_text(targets, lang)
        if not anything:
            telegram_send(chat_id, t(lang, "skip_nothing"), reply_to=msg_id)
            return
        telegram_send(
            chat_id, confirm_text, reply_to=msg_id,
            reply_markup=skip_confirm_keyboard(lang, ctx.key if ctx is not None else "*"),
        )
        return

    if cmd.startswith("/"):
        telegram_send(chat_id, t(lang, "unknown_cmd"), reply_to=msg_id)
        return

    # Not a command — if the message contains a tx hash, offer the chain
    # picker so the user can tap to choose which chain to query.
    m = TX_HASH_RE.search(text)
    if m:
        tx = m.group(0).lower()
        short = _stash_tx(tx)
        telegram_send(
            chat_id,
            t(lang, "check_pick_chain", tx=tx),
            reply_to=msg_id,
            reply_markup=chain_picker_keyboard(chains, short, lang),
        )
        return
    if _is_private(chat):
        # Something else in a private chat: say what the bot can do with it.
        # In groups the bot only speaks when spoken to.
        if _ADDRESS_ONLY_RE.search(text):
            key = "address_not_tx"
        elif _HEX_FRAGMENT_RE.search(text):
            key = "hash_incomplete"
        else:
            key = "text_hint"
        telegram_send(chat_id, t(lang, key), reply_to=msg_id)


def _delete_message(chat_id: int, message_id: int) -> None:
    try:
        requests.post(
            f"{_telegram_base()}/deleteMessage",
            json={"chat_id": chat_id, "message_id": message_id},
            timeout=15,
        )
    except requests.RequestException as exc:
        log.warning("deleteMessage failed: %s", exc)


def handle_callback_query(
    chains: dict[str, ChainCtx], callback: dict[str, Any],
) -> None:
    callback_id = callback.get("id")
    user = callback.get("from") or {}
    user_id = user.get("id")
    data = callback.get("data") or ""
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    message_id = message.get("message_id")

    if not callback_id:
        return
    if user_id is None or not is_whitelisted(user_id):
        telegram_answer_callback(callback_id, t(get_user_lang(user_id), "no_access_toast"))
        return
    if chat_id is None or message_id is None:
        telegram_answer_callback(callback_id)
        return

    lang = get_user_lang(user_id)
    admin = is_admin(user_id)
    if not admin and data.startswith(ADMIN_ONLY_CALLBACKS):
        # A menu an admin opened in a group can be tapped by anyone there.
        telegram_answer_callback(callback_id, t(lang, "admin_only_toast"))
        return

    if data == "menu":
        telegram_answer_callback(callback_id)
        telegram_edit(
            chat_id, message_id,
            t(lang, "menu_title", chains=_chain_keys_label(chains)),
            reply_markup=main_menu_keyboard(lang, admin),
        )
        return

    if data == "help":
        telegram_answer_callback(callback_id)
        telegram_edit(
            chat_id, message_id, build_help_text(chains, lang, admin),
            reply_markup=main_menu_keyboard(lang, admin),
        )
        return

    if data == "status":
        telegram_answer_callback(callback_id)
        telegram_edit(
            chat_id, message_id, build_status_text(chains, lang, user_id),
            reply_markup=main_menu_keyboard(lang, admin),
        )
        return

    if data == "check_hint":
        telegram_answer_callback(callback_id)
        telegram_edit(
            chat_id, message_id, build_check_hint(chains, lang),
            reply_markup=main_menu_keyboard(lang, admin),
        )
        return

    if data == "lang_menu":
        telegram_answer_callback(callback_id)
        telegram_edit(
            chat_id, message_id, t(lang, "lang_choose"),
            reply_markup=lang_menu_keyboard(),
        )
        return

    if data == "interval_menu":
        telegram_answer_callback(callback_id)
        telegram_edit(
            chat_id, message_id, build_interval_text(lang),
            reply_markup=interval_menu_keyboard(),
        )
        return

    if data.startswith("set_interval:"):
        try:
            secs = float(data.split(":", 1)[1])
        except ValueError:
            telegram_answer_callback(callback_id)
            return
        applied = set_poll_interval(secs)
        telegram_answer_callback(
            callback_id,
            t(lang, "interval_set",
              seconds=int(applied), pretty=format_duration(applied)),
        )
        telegram_edit(
            chat_id, message_id, build_interval_text(lang),
            reply_markup=interval_menu_keyboard(),
        )
        return

    if data.startswith("set_lang:"):
        new_lang = data.split(":", 1)[1]
        if new_lang in LANGS:
            set_user_lang(user_id, new_lang)
        telegram_answer_callback(callback_id, t(new_lang, "lang_set"))
        telegram_edit(
            chat_id, message_id,
            t(new_lang, "menu_title", chains=_chain_keys_label(chains)),
            reply_markup=main_menu_keyboard(new_lang, admin),
        )
        return

    if data.startswith("skip_ok:"):
        target = data.split(":", 1)[1]
        if target == "*":
            targets = list(chains.values())
        elif target in chains:
            targets = [chains[target]]
        else:
            telegram_answer_callback(callback_id)
            return
        telegram_answer_callback(callback_id, t(lang, "skip_done_toast"))
        telegram_edit(chat_id, message_id, perform_skip(targets, lang))
        return

    if data == "skip_no":
        telegram_answer_callback(callback_id, t(lang, "skip_canceled"))
        telegram_edit(chat_id, message_id, t(lang, "skip_canceled"))
        return

    if data.startswith("check:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            telegram_answer_callback(callback_id)
            return
        _, chain_key, short_id = parts
        ctx = chains.get(chain_key)
        tx_hash = _pop_tx(short_id)
        if ctx is None or tx_hash is None:
            telegram_answer_callback(callback_id, t(lang, "check_expired"))
            telegram_edit(chat_id, message_id, t(lang, "check_expired"))
            return
        telegram_answer_callback(
            callback_id,
            t(lang, "checking", chain=ctx.display_name),
        )
        try:
            result = check_transaction(ctx, tx_hash, lang)
        except Exception as exc:  # noqa: BLE001
            log.exception("check_transaction error: %s", exc)
            result = rpc_error_message(exc, lang)
        telegram_edit(chat_id, message_id, result)
        return

    if data.startswith("check_cancel:"):
        _, _, short_id = data.partition(":")
        _pop_tx(short_id)
        telegram_answer_callback(callback_id, t(lang, "check_canceled"))
        _delete_message(chat_id, message_id)
        return

    if data == "close":
        telegram_answer_callback(callback_id)
        _delete_message(chat_id, message_id)
        return

    telegram_answer_callback(callback_id)


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------


def _record_distributor_only(ctx: ChainCtx, event: EventData) -> None:
    """Add a distributor to the store without broadcasting (used by backfill)."""
    args = event["args"]
    add_distributor(ctx, args["distributorAddress"], {
        "token": args["token"],
        "owner": args["owner"],
        "operator": args["operator"],
        "block": event["blockNumber"],
        "tx": _to_hex(event["transactionHash"]),
    })


def backfill_distributors(
    ctx: ChainCtx, head_block: int, blocks_back: int,
) -> None:
    if blocks_back <= 0:
        return
    start = max(0, head_block - blocks_back)
    log.info(
        "[%s] Backfilling distributors from block %s to %s (range=%d)",
        ctx.key, start, head_block, blocks_back,
    )
    cursor = start
    added_before = distributor_count(ctx)
    while cursor <= head_block:
        end = min(head_block, cursor + _block_range(ctx) - 1)
        try:
            logs = get_logs_chunked(
                ctx, list(ctx.factory_addresses), DISTRIBUTOR_CREATED_TOPICS,
                cursor, end,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "[%s] Backfill chunk %s-%s failed: %s",
                ctx.key, cursor, end, exc,
            )
            cursor = end + 1
            continue
        for raw in logs:
            try:
                event = decode_distributor_created(ctx, raw)
            except Exception as exc:  # noqa: BLE001
                log.warning("[%s] Backfill: failed to decode log: %s", ctx.key, exc)
                continue
            _record_distributor_only(ctx, event)
        cursor = end + 1
    total = distributor_count(ctx)
    log.info(
        "[%s] Backfill complete: %d new distributors (total %d)",
        ctx.key, total - added_before, total,
    )


def _scan_range(
    ctx: ChainCtx,
    from_block: int,
    to_block: int,
    handled: set[tuple[int, str, int]],
) -> None:
    """Find and handle every event in blocks [from_block, to_block].

    Raises when an eth_getLogs call (or a DistributorCreated handler) fails,
    so the caller keeps last_block where it was and retries the whole range:
    an RPC hiccup delays alerts instead of dropping them. Logs handled on an
    earlier attempt are listed in `handled` and are not alerted twice.
    """
    # 1. DistributorCreated from the factories
    created = get_logs_chunked(
        ctx, list(ctx.factory_addresses), DISTRIBUTOR_CREATED_TOPICS,
        from_block, to_block,
    )
    for raw in created:
        key = _log_key(raw)
        if key in handled:
            continue
        try:
            event = decode_distributor_created(ctx, raw)
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] Failed to decode log: %s", ctx.key, exc)
        else:
            handle_event(ctx, event)
        handled.add(key)

    # 2. TimeSet (claim window) and 3. Withdrawn (owner pulled funds back,
    #    this round is dead). Withdrawn is only alerted for confirmed
    #    distributors (see list_distributor_addresses).
    timeset_logs = _get_timeset_logs_by_topic(ctx, from_block, to_block)
    if timeset_logs is not None:
        # Handle the whole-chain TimeSet logs first: distributors they
        # discover join the store in time for this range's Withdrawn poll.
        _handle_distributor_logs(ctx, timeset_logs, handled)
        withdrawn = get_logs_chunked(
            ctx, list_distributor_addresses(ctx), [WITHDRAWN_TOPIC],
            from_block, to_block,
        )
        _handle_distributor_logs(ctx, withdrawn, handled)
    else:
        # Known distributors only: one eth_getLogs per address chunk returns
        # both events (topic0 TimeSet OR Withdrawn).
        logs = get_logs_chunked(
            ctx, list_all_distributor_addresses(ctx),
            [TIMESET_TOPIC, WITHDRAWN_TOPIC], from_block, to_block,
        )
        _handle_distributor_logs(ctx, logs, handled)


# An RPC answering that eth_getLogs must name an address, like publicnode's
# "Please specify an address in your request".
_ADDRESS_REQUIRED_RE = re.compile(
    r"specify (?:an? |the )?address|address (?:is |are )?(?:required|mandatory)"
    r"|requires? (?:an? )?address|must (?:specify|include|provide) (?:an? )?address",
    re.I,
)


def _get_timeset_logs_by_topic(
    ctx: ChainCtx, from_block: int, to_block: int,
) -> list[LogReceipt] | None:
    """Query TimeSet across the whole chain by topic alone.

    Returns None when the chain should poll its known distributors instead:
    TIMESET_SCAN=address, or the whole-chain query is paused. An RPC that
    answers that an address is required (publicnode does) pauses it for
    TIMESET_TOPIC_REFUSED_PAUSE. Any other error (timeout, rate limit...) is
    raised so the whole range is retried and no claim window is skipped; only
    after TIMESET_TOPIC_MAX_FAILURES in a row does the range fall back to the
    known distributors, pausing the query for TIMESET_TOPIC_PAUSE.
    """
    if TIMESET_SCAN != "auto":
        return None
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        if time.monotonic() < state.topic_paused_until:
            return None
    try:
        logs = _get_logs(ctx, {"topics": [TIMESET_TOPIC]}, from_block, to_block)
    except Exception as exc:  # noqa: BLE001
        text = _rpc_error_text(exc)
        err = _scrub_for_user(text) or type(exc).__name__
        if _ADDRESS_REQUIRED_RE.search(text):
            with _scan_state_lock:
                first = not state.topic_refused
                state.topic_refused = True
                state.topic_failures = 0
                state.topic_paused_until = time.monotonic() + TIMESET_TOPIC_REFUSED_PAUSE
            log.log(
                logging.WARNING if first else logging.DEBUG,
                "[%s] The RPC requires an address in eth_getLogs (%s): TimeSet "
                "is polled only for the %d distributors in the store, so claim "
                "windows of distributors the bot never saw created are missed. "
                "Re-checking the whole-chain query in %d min.",
                ctx.key, err, distributor_count(ctx), TIMESET_TOPIC_REFUSED_PAUSE // 60,
            )
            return None
        with _scan_state_lock:
            state.topic_refused = False
            state.topic_failures += 1
            failures = state.topic_failures
            if failures >= TIMESET_TOPIC_MAX_FAILURES:
                state.topic_paused_until = time.monotonic() + TIMESET_TOPIC_PAUSE
        if failures < TIMESET_TOPIC_MAX_FAILURES:
            # Most likely transient: fail the poll so the whole range is
            # retried, rather than skip the range's claim windows.
            raise
        log.warning(
            "[%s] The whole-chain TimeSet query failed %d times in a row (%s): "
            "polling the %d known distributors for blocks %s-%s and for the "
            "next %d min.",
            ctx.key, failures, err, distributor_count(ctx), from_block, to_block,
            TIMESET_TOPIC_PAUSE // 60,
        )
        return None
    with _scan_state_lock:
        state.topic_failures = 0
        state.topic_refused = False
        state.topic_paused_until = 0.0
    return logs


def _handle_distributor_logs(
    ctx: ChainCtx, logs: list[LogReceipt], handled: set[tuple[int, str, int]],
) -> None:
    """Dispatch TimeSet / Withdrawn logs (in chain order) to their handlers."""
    timeset_topic = TIMESET_TOPIC.lower()
    withdrawn_topic = WITHDRAWN_TOPIC.lower()
    for raw in logs:
        key = _log_key(raw)
        if key in handled:
            continue
        topics = raw.get("topics") or []
        topic0 = _to_hex(topics[0]) if topics else ""
        try:
            if topic0 == timeset_topic:
                handle_timeset(ctx, raw)
            elif topic0 == withdrawn_topic and is_confirmed_distributor(
                ctx, raw["address"],
            ):
                handle_withdrawn(ctx, raw)
        except Exception as exc:  # noqa: BLE001
            log.exception(
                "[%s] Error handling log %s#%s: %s", ctx.key, key[1], key[2], exc,
            )
        handled.add(key)


def _mark_caught_up(ctx: ChainCtx) -> None:
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        state.caught_up = True


def _record_poll_ok(ctx: ChainCtx, caught_up: bool) -> None:
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        recovered = state.poll_failures
        alerted = state.failure_alerted
        down_for = time.time() - state.failing_since if state.failing_since else 0.0
        state.poll_failures = 0
        state.last_error = ""
        state.failing_since = 0.0
        state.failure_alerted = False
        state.caught_up = caught_up
    if recovered >= RPC_FAILURE_HINT_AFTER:
        log.info("[%s] Polling recovered after %d failed attempts", ctx.key, recovered)
    if alerted:
        notify_admins(
            "health_recovered",
            chain=html.escape(ctx.display_name),
            span=lambda lang: humanize_span(down_for, lang),
            old=lambda lang: (
                t(lang, "recovered_old_events", span=humanize_span(MAX_ALERT_AGE, lang))
                if MAX_ALERT_AGE > 0 else ""
            ),
        )


def _record_poll_failure(ctx: ChainCtx, exc: Exception, last_block: int) -> None:
    err = _scrub_for_user(_rpc_error_text(exc)) or type(exc).__name__
    now = time.time()
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        state.poll_failures += 1
        state.last_error = err
        state.caught_up = False
        failures = state.poll_failures
        if not state.failing_since:
            state.failing_since = now
        failing_for = now - state.failing_since
        tell_admins = (
            HEALTH_FAILURE_ALERT > 0
            and not state.failure_alerted
            and failing_for >= HEALTH_FAILURE_ALERT
        )
        if tell_admins:
            state.failure_alerted = True
    log.exception("[%s] Chain monitor error: %s", ctx.key, exc)
    if tell_admins:
        notify_admins(
            "health_failing",
            chain=html.escape(ctx.display_name),
            span=lambda lang: humanize_span(failing_for, lang),
            n=failures,
            block=last_block,
            err=html.escape(err[:300], quote=False),
        )
    if failures == RPC_FAILURE_HINT_AFTER or (
        failures > RPC_FAILURE_HINT_AFTER and failures % RPC_FAILURE_HINT_EVERY == 0
    ):
        default_rpc = DEFAULT_RPCS.get(ctx.key, "")
        log.error(
            "[%s] %d polls in a row have failed (last error: %s); alerts are "
            "held after block %s until one succeeds. If the RPC rejects "
            "eth_getLogs (the official bsc-dataseed nodes answer 'limit "
            "exceeded' to every one), point %s_RPC_URL at an endpoint that "
            "serves it%s. If that block is older than the RPC's log history "
            "(publicnode's BSC node keeps about 6 weeks, its ETH and Base nodes "
            "much less) and the bot didn't skip ahead by itself "
            "(AUTO_SKIP_HISTORY), send /skip %s to resume from the head. If it "
            "refuses the block range in words the bot doesn't recognize, lower "
            "MAX_BLOCK_RANGE (publicnode: at most 10000).",
            ctx.key, failures, err, last_block, ctx.key.upper(),
            f", or delete it to use the free {default_rpc}" if default_rpc else "",
            ctx.key,
        )


def _is_history_error(exc: BaseException) -> bool:
    """Whether the RPC refused because the blocks are older than the history
    it keeps ("Archive requests require a personal token", "pruned"...)."""
    return bool(_RPC_HISTORY_RE.search(_rpc_error_text(exc)))


def _probe_w3(ctx: ChainCtx) -> Web3:
    """A Web3 on the chain's RPC that doesn't retry failed requests: web3
    retries an HTTP error five times (about 2 s), and probing for history the
    RPC no longer keeps gets one refusal after another."""
    uri = getattr(ctx.w3.provider, "endpoint_uri", None)
    if not uri:
        return ctx.w3
    return Web3(Web3.HTTPProvider(
        uri, request_kwargs={"timeout": 30}, exception_retry_configuration=None,
    ))


def _serves_logs(w3: Web3, ctx: ChainCtx, block: int) -> bool | None:
    """Whether the RPC still serves logs for `block`: True, False when it
    answers that the block is history it no longer keeps, None on any other
    error."""
    try:
        w3.eth.get_logs({
            "fromBlock": block,
            "toBlock": block,
            "address": ctx.factory_addresses[0],
        })
    except Exception as exc:  # noqa: BLE001
        return False if _is_history_error(exc) else None
    return True


def _oldest_served_block(ctx: ChainCtx, refused: int, head: int) -> int | None:
    """The oldest block after `refused` whose logs the RPC serves, found by
    bisection between `refused` (history it no longer keeps) and `head`. None
    when that doesn't hold (`refused` is served after all, or `head` isn't) or
    a probe fails for another reason."""
    w3 = _probe_w3(ctx)
    if head <= refused or _serves_logs(w3, ctx, refused) is not False:
        return None
    if _serves_logs(w3, ctx, head) is not True:
        return None
    lo, hi = refused, head
    while hi - lo > 1:
        mid = (lo + hi) // 2
        served = _serves_logs(w3, ctx, mid)
        if served is None:
            return None
        if served:
            hi = mid
        else:
            lo = mid
    return hi


# Blocks to start past the oldest one the RPC serves, at least: its history
# moves on while the bot looks for where it starts, and a load-balanced RPC's
# backends needn't agree on it to the block.
HISTORY_SKIP_MARGIN = 20
# Skips this close together are one gap: the admins hear about the first only.
HISTORY_SKIP_QUIET = 1800.0


def _skip_unserved_history(ctx: ChainCtx, last_block: int, safe_head: int) -> int | None:
    """After a poll from last_block + 1 failed because the RPC no longer keeps
    that history: the block to continue after, past the blocks it can't serve,
    with the admins told what was skipped. None to keep last_block and retry
    (the oldest block it serves couldn't be found)."""
    first = last_block + 1
    oldest = _oldest_served_block(ctx, first, safe_head)
    if oldest is None:
        log.warning(
            "[%s] The RPC refuses blocks from %s as history it doesn't keep, but "
            "the oldest block it serves couldn't be found; retrying.",
            ctx.key, first,
        )
        return None
    head = safe_head
    try:
        head = max(safe_head, ctx.w3.eth.block_number - CONFIRMATIONS)
    except Exception:  # noqa: BLE001
        pass
    margin = max(HISTORY_SKIP_MARGIN, (head - oldest) // 100) + 2 * (head - safe_head)
    resume_from = min(head, oldest + margin)
    skipped = resume_from - first
    span_s: float | None = None
    if head > resume_from:
        t_from = _block_timestamp(ctx, resume_from)
        t_head = _block_timestamp(ctx, head)
        if t_from is not None and t_head is not None and t_head > t_from:
            span_s = (t_head - t_from) / (head - resume_from) * skipped
    now = time.time()
    state = _scan_state(ctx.key)
    with _scan_state_lock:
        prev = state.history_skipped
        joined = prev is not None and prev[1] == last_block and now - prev[2] < HISTORY_SKIP_QUIET
        state.history_skipped = (prev[0] if joined else first, resume_from - 1, now)
    log.warning(
        "[%s] The RPC no longer keeps logs for blocks %s-%s (%d blocks%s): "
        "skipped them, resuming from block %s. Their events can't be alerted. "
        "To keep the full history, use an archive RPC; AUTO_SKIP_HISTORY=0 "
        "holds and retries instead.",
        ctx.key, first, resume_from - 1, skipped,
        f", about {humanize_span(span_s, 'en')}" if span_s else "", resume_from,
    )
    if not joined:
        notify_admins(
            "history_skipped",
            chain=html.escape(ctx.display_name),
            first=first,
            last=resume_from - 1,
            n=f"{skipped:,}",
            span=lambda lang: (
                t(lang, "history_span", span=humanize_span(span_s, lang)) if span_s else ""
            ),
            resume=resume_from,
            env=_env_source(ctx.key, "RPC_URL", ctx.key == "bsc"),
        )
    return resume_from - 1


def chain_monitor(ctx: ChainCtx) -> None:
    while True:
        try:
            head = ctx.w3.eth.block_number
            break
        except Exception as exc:  # noqa: BLE001
            # A worker that dies stops the whole bot: keep trying instead
            # (the admins hear about it after HEALTH_FAILURE_ALERT).
            _record_poll_failure(ctx, exc, load_last_block(ctx, default=0))
            time.sleep(get_poll_interval())
    safe_head = max(0, head - CONFIRMATIONS)
    last_block = load_last_block(ctx, default=max(0, safe_head - BLOCK_LOOKBACK))
    with LAST_BLOCK_LOCK:
        LAST_BLOCK_SEEN[ctx.key] = last_block
    log.info(
        "[%s] Watching factories %s on chain id %s, starting from block %s "
        "(head=%s, confirmations=%d, TimeSet scan=%s, %d addresses per eth_getLogs)",
        ctx.key, ctx.factory_display, ctx.w3.eth.chain_id, last_block, head,
        CONFIRMATIONS, TIMESET_SCAN, LOGS_ADDRESS_CHUNK,
    )

    if BACKFILL_BLOCKS > 0:
        try:
            backfill_distributors(ctx, safe_head, BACKFILL_BLOCKS)
        except Exception as exc:  # noqa: BLE001
            log.exception("[%s] Backfill failed: %s", ctx.key, exc)

    log.info("[%s] Tracking %d distributors at startup", ctx.key, distributor_count(ctx))

    # Logs already handled in blocks past last_block: a poll that fails
    # halfway never sends the same alert twice when its blocks are retried.
    handled: set[tuple[int, str, int]] = set()
    while True:
        interval = get_poll_interval()
        try:
            head = ctx.w3.eth.block_number
            safe_head = max(0, head - CONFIRMATIONS)
            if consume_skip_request(ctx.key) and safe_head > last_block:
                # /skip — drop the backlog and resume from the chain head.
                log.info(
                    "[%s] Skip requested: fast-forwarding last_block %s -> %s",
                    ctx.key, last_block, safe_head,
                )
                last_block = safe_head
                save_last_block(ctx, last_block)
                _forget_handled(handled, last_block)
                with LAST_BLOCK_LOCK:
                    LAST_BLOCK_SEEN[ctx.key] = last_block
                _mark_caught_up(ctx)
                time.sleep(interval)
                continue
            if safe_head <= last_block:
                _mark_caught_up(ctx)
                time.sleep(interval)
                continue

            from_block = last_block + 1
            to_block = min(safe_head, from_block + _block_range(ctx) - 1)
            _scan_range(ctx, from_block, to_block, handled)

            last_block = to_block
            save_last_block(ctx, last_block)
            _forget_handled(handled, last_block)
            with LAST_BLOCK_LOCK:
                LAST_BLOCK_SEEN[ctx.key] = last_block
            _record_poll_ok(ctx, caught_up=last_block >= safe_head)
        except BlockNotFound:
            time.sleep(interval)
        except KeyboardInterrupt:
            return
        except Exception as exc:  # noqa: BLE001
            resume = None
            if AUTO_SKIP_HISTORY and _is_history_error(exc):
                try:
                    resume = _skip_unserved_history(ctx, last_block, safe_head)
                except Exception as skip_exc:  # noqa: BLE001
                    # Never let this end the worker (that stops the bot)
                    log.warning("[%s] Skipping unserved history failed: %s", ctx.key, skip_exc)
            if resume is not None:
                last_block = resume
                save_last_block(ctx, last_block)
                _forget_handled(handled, last_block)
                with LAST_BLOCK_LOCK:
                    LAST_BLOCK_SEEN[ctx.key] = last_block
                continue
            _record_poll_failure(ctx, exc, last_block)
            time.sleep(interval * 2)
        else:
            # Still behind (downtime, a long /interval, or fast blocks — BSC
            # makes ~400 per 3 minutes): keep scanning instead of waiting a
            # full interval per MAX_BLOCK_RANGE.
            time.sleep(interval if last_block >= safe_head else CATCHUP_PAUSE)


def telegram_listener(
    chains: dict[str, ChainCtx], default_chain: str,
) -> None:
    offset: int | None = None
    log.info(
        "Telegram listener started (whitelist=%s, admins=%s, default_lang=%s, chains=%s)",
        sorted(WHITELIST) if WHITELIST else "OPEN — accepting all users",
        sorted(ADMINS) if ADMINS else "none",
        DEFAULT_LANG,
        list(chains.keys()),
    )
    if not ADMINS:
        log.warning(
            "No TELEGRAM_ADMINS (or TELEGRAM_WHITELIST) set: nobody can change "
            "settings from Telegram (/interval, /minamount, /skip, /activate...) "
            "and health alerts only go to this log. Set TELEGRAM_ADMINS to your "
            "Telegram user id (the bot's /id command shows it)."
        )
    while True:
        try:
            params: dict[str, Any] = {
                "timeout": 30,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            }
            if offset is not None:
                params["offset"] = offset
            r = requests.get(
                f"{_telegram_base()}/getUpdates",
                params=params,
                timeout=60,
            )
            data = r.json()
            if not data.get("ok"):
                log.warning("getUpdates failed: %s", data)
                time.sleep(5)
                continue
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    if "message" in upd:
                        handle_command(chains, default_chain, upd["message"])
                    elif "callback_query" in upd:
                        handle_callback_query(chains, upd["callback_query"])
                except Exception as exc:  # noqa: BLE001
                    log.exception("Update handler error: %s", exc)
        except KeyboardInterrupt:
            return
        except requests.RequestException as exc:
            log.warning("Telegram poll error: %s", exc)
            time.sleep(5)
        except Exception as exc:  # noqa: BLE001
            log.exception("Telegram listener error: %s", exc)
            time.sleep(5)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


RPC_CONNECT_ATTEMPTS = int(os.getenv("RPC_CONNECT_ATTEMPTS", "3"))
RPC_CONNECT_BACKOFF = float(os.getenv("RPC_CONNECT_BACKOFF", "2"))


def _connect_with_retry(key: str, rpc_url: str) -> tuple[Web3 | None, str, bool]:
    """Try to connect: (the Web3 or None, the last error, whether the RPC
    refused the request for want of a valid API key).

    Calls `eth.chain_id` rather than `is_connected()` so the actual RPC
    error (HTTP status, body) is preserved in the log message — many
    hosted RPCs (Ankr free tier, etc.) return 403/429/maintenance pages
    that `is_connected()` swallows into a bare False. A refused key is not
    retried: it won't be accepted a few seconds later either.
    """
    last_err = ""
    for attempt in range(1, RPC_CONNECT_ATTEMPTS + 1):
        w3 = Web3(Web3.HTTPProvider(
            rpc_url,
            request_kwargs={"timeout": 30},
            # The chain id never changes, but web3 re-sends eth_chainId twice
            # before every eth_call (token(), balanceOf(), symbol()...) to
            # validate it. Cache it so free RPC rate limits go to real queries.
            cache_allowed_requests=True,
            cacheable_requests={RPCEndpoint("eth_chainId")},
        ))
        # BSC is a proof-of-authority chain whose block extraData is far
        # longer than the 32 bytes web3 accepts: without this, get_block()
        # raises ExtraDataLengthError and alerts show "?" as the time.
        w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
        try:
            chain_id = w3.eth.chain_id
        except Exception as exc:  # noqa: BLE001
            last_err = _scrub_for_user(_rpc_error_text(exc)) or type(exc).__name__
            if _is_key_refusal(exc):
                return None, last_err, True
            log.warning(
                "[%s] RPC connect attempt %d/%d failed: %s",
                key, attempt, RPC_CONNECT_ATTEMPTS, last_err,
            )
            if attempt < RPC_CONNECT_ATTEMPTS:
                time.sleep(RPC_CONNECT_BACKOFF * attempt)
            continue
        log.info(
            "[%s] Connected (chain id=%s) to RPC: %s",
            key, chain_id, _redact(rpc_url),
        )
        return w3, "", False
    log.error(
        "[%s] Cannot reach RPC at %s after %d attempts: %s",
        key, _redact(rpc_url), RPC_CONNECT_ATTEMPTS, last_err,
    )
    return None, last_err, False


def _env_source(key: str, suffix: str, legacy: bool) -> str:
    """The variable `_chain_env` takes <SUFFIX> from: <KEY>_<SUFFIX>, or the
    bare legacy one when only that is set."""
    name = f"{key.upper()}_{suffix}"
    if (
        legacy
        and not _clean_env_value(os.getenv(name, ""))
        and _clean_env_value(os.getenv(suffix, ""))
    ):
        return suffix
    return name


def _build_chain_ctx(key: str) -> ChainCtx | None:
    """Build a `ChainCtx` from env. Returns None if the chain can't be
    brought up (bad config or RPC unreachable) so the caller can skip it
    instead of killing the whole bot.

    `bsc` falls back to the legacy bare vars for backward compatibility.
    """
    if not CHAIN_KEY_RE.fullmatch(key):
        log.error("Invalid chain key %r — must match %s", key, CHAIN_KEY_RE.pattern)
        return None
    legacy = key == "bsc"

    # The configured RPC, if any; the chain's free default otherwise, and
    # also when the configured one refuses its API key (or has none).
    default_rpc = DEFAULT_RPCS.get(key, "")
    url_var = _env_source(key, "RPC_URL", legacy)
    key_var = _env_source(key, "RPC_API_KEY", legacy)
    rpc_template = _chain_env(key, "RPC_URL", legacy_fallback=legacy)
    if not rpc_template and not default_rpc:
        log.error("[%s] No RPC URL configured — set %s_RPC_URL", key, key.upper())
        return None
    api_key = _chain_env(key, "RPC_API_KEY", legacy_fallback=legacy)
    if api_key:
        _register_redaction(api_key)
    missing_key = "{API_KEY}" in rpc_template and not api_key
    rpc_url = ""
    if rpc_template and not missing_key:
        rpc_url = rpc_template.replace("{API_KEY}", api_key) if api_key else rpc_template
        _register_url_secrets(rpc_url)
    # Where the key lives: in the URL itself, or in the API key variable
    fix_var = key_var if "{API_KEY}" in rpc_template else url_var

    factory_raw = _chain_env(
        key, "FACTORY_ADDRESS",
        legacy_fallback=legacy,
        default=DEFAULT_FACTORY,
    )
    factory_addresses: list[str] = []
    for part in (factory_raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            checksummed = Web3.to_checksum_address(part)
        except (ValueError, TypeError) as exc:
            log.error("[%s] Invalid FACTORY_ADDRESS %r: %s", key, part, exc)
            return None
        if checksummed not in factory_addresses:
            factory_addresses.append(checksummed)
    if not factory_addresses:
        log.error("[%s] No valid FACTORY_ADDRESS configured", key)
        return None

    explorers = DEFAULT_EXPLORERS.get(key, {})
    explorer_tx = _chain_env(
        key, "EXPLORER_TX",
        legacy_fallback=legacy,
        default=explorers.get("tx", ""),
    )
    explorer_addr = _chain_env(
        key, "EXPLORER_ADDR",
        legacy_fallback=legacy,
        default=explorers.get("addr", ""),
    )
    explorer_token = _chain_env(
        key, "EXPLORER_TOKEN",
        legacy_fallback=legacy,
        default=explorers.get("token", ""),
    )
    if not (explorer_tx and explorer_addr and explorer_token):
        log.warning(
            "[%s] No explorer URLs — alert links will be broken. "
            "Set %s_EXPLORER_TX / _ADDR / _TOKEN.",
            key, key.upper(),
        )

    display_name = _chain_env(
        key, "DISPLAY_NAME",
        default=DEFAULT_DISPLAY_NAMES.get(key, key.upper()),
    )
    # Unlike other settings an empty value means something here: no button.
    raw_chart = os.getenv(f"{key.upper()}_CHART_URL")
    chart_url = (
        DEFAULT_CHART_URLS.get(key, "") if raw_chart is None
        else _clean_env_value(raw_chart)
    )
    if chart_url and "{token}" not in chart_url:
        chart_url += "{token}"

    w3: Web3 | None = None
    refusal = ""  # why the configured RPC can't be used: its key
    if rpc_url:
        w3, err, key_refused = _connect_with_retry(key, rpc_url)
        if w3 is None and not key_refused:
            return None
        refusal = err if w3 is None else ""
    elif missing_key:
        refusal = f"{{API_KEY}} in {url_var} but {key_var} is empty"
    fallback_from = ""
    if w3 is None:
        if refusal:
            why = (
                f"[{key}] The RPC in {url_var} refused the request ({refusal}): "
                f"its API key is wrong, expired or missing."
            )
            if not default_rpc:
                log.error("%s Fix the key in %s and redeploy.", why, fix_var)
                return None
            log.error(
                "%s Using the free %s instead. Fix the key in %s and redeploy "
                "to switch back, or delete %s to stay on the free one.",
                why, default_rpc, fix_var, url_var,
            )
            fallback_from = url_var
        else:
            log.info("[%s] %s not set: using the free %s", key, url_var, default_rpc)
        w3, _err, _refused = _connect_with_retry(key, default_rpc)
        if w3 is None:
            return None
        rpc_url = default_rpc
        if fallback_from:
            _STARTUP_NOTICES.append(("rpc_fallback", {
                "chain": html.escape(display_name),
                "env": url_var,
                "fix": fix_var,
                "err": html.escape(refusal[:300], quote=False),
                "rpc": default_rpc,
            }))

    # The decoder contracts only need a valid address to bind the ABI; log
    # decoding (process_log) is address-independent, so the first factory is
    # fine for both V1 and V2 events regardless of which factory emitted them.
    decoder_addr = factory_addresses[0]
    factory_v1 = w3.eth.contract(
        address=decoder_addr, abi=[DISTRIBUTOR_CREATED_ABI_V1],
    )
    factory_v2 = w3.eth.contract(
        address=decoder_addr, abi=[DISTRIBUTOR_CREATED_ABI_V2],
    )
    factory_event_decoders = {
        DISTRIBUTOR_CREATED_TOPIC_V1.lower(): factory_v1.events.DistributorCreated,
        DISTRIBUTOR_CREATED_TOPIC_V2.lower(): factory_v2.events.DistributorCreated,
    }

    state_file = STATE_DIR / f".bot_state.{key}.json"
    distributors_file = STATE_DIR / f".distributors.{key}.json"
    non_distributors_file = STATE_DIR / f".non_distributors.{key}.json"

    return ChainCtx(
        key=key,
        display_name=display_name,
        w3=w3,
        factory_addresses=tuple(factory_addresses),
        factory_event_decoders=factory_event_decoders,
        explorer_tx=explorer_tx,
        explorer_addr=explorer_addr,
        explorer_token=explorer_token,
        state_file=state_file,
        distributors_file=distributors_file,
        non_distributors_file=non_distributors_file,
        chart_url=chart_url,
        rpc_host=(urlsplit(rpc_url).hostname or "").lower(),
        rpc_fallback_from=fallback_from,
    )


def _load_chains() -> tuple[dict[str, ChainCtx], str]:
    raw = os.getenv("CHAINS", "").strip()
    if raw:
        keys = [k.strip().lower() for k in raw.split(",") if k.strip()]
    else:
        log.info("CHAINS not set — running in single-chain mode (bsc).")
        keys = ["bsc"]

    seen: list[str] = []
    for k in keys:
        if k not in seen:
            seen.append(k)

    chains: dict[str, ChainCtx] = {}
    for key in seen:
        ctx = _build_chain_ctx(key)
        if ctx is not None:
            chains[key] = ctx

    skipped = [k for k in seen if k not in chains]
    if skipped:
        log.warning(
            "Skipped %d chain(s) that failed to initialize: %s. "
            "Bot will continue with the chains that did connect.",
            len(skipped), skipped,
        )
    if not chains:
        log.error(
            "No chains could be initialized (configured: %s). Exiting so "
            "the platform can restart us; fix the config and redeploy.",
            seen,
        )
        sys.exit(1)

    requested_default = os.getenv("DEFAULT_CHAIN", "").strip().lower()
    first_active = next(iter(chains))
    default_chain = requested_default or first_active
    if default_chain not in chains:
        log.warning(
            "DEFAULT_CHAIN=%r is not active, using %r instead.",
            requested_default or first_active, first_active,
        )
        default_chain = first_active

    log.info("Active chains: %s (default: %s)", list(chains.keys()), default_chain)
    return chains, default_chain


def main() -> None:
    must_have_telegram_creds()
    _load_user_lang()
    _load_runtime_config()
    _load_subscribers()

    chains, default_chain = _load_chains()
    for ctx in chains.values():
        _load_distributors_for(ctx)
        _load_non_distributors_for(ctx)
        _load_reminders_for(ctx)
        _load_health_for(ctx)
    send_startup_notices()

    telegram_set_my_commands()

    threads = [
        threading.Thread(
            target=chain_monitor, args=(ctx,),
            name=f"chain-monitor-{ctx.key}", daemon=True,
        )
        for ctx in chains.values()
    ]
    threads.append(
        threading.Thread(
            target=telegram_listener, args=(chains, default_chain),
            name="tg-listener", daemon=True,
        )
    )
    threads.append(
        threading.Thread(
            target=housekeeping_loop, args=(chains,),
            name="housekeeping", daemon=True,
        )
    )
    for th in threads:
        th.start()

    try:
        while True:
            for th in threads:
                if not th.is_alive():
                    log.error("Worker %s died, exiting so the platform can restart us.", th.name)
                    sys.exit(1)
            time.sleep(10)
    except KeyboardInterrupt:
        log.info("Bye.")


if __name__ == "__main__":
    main()
