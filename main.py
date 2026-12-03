"""
Backend for the Discord-controlled MT5 bot — multi-account, persistent version.

Runs two things concurrently:
  - A FastAPI server the EA(s) talk to (POST /report, GET /commands, POST /event)
  - A Discord bot you talk to (slash commands)

State (accounts, rule progress, trade history, default account) is persisted
to a local SQLite file (storage.py) so a backend restart doesn't lose it.

DEFAULT ACCOUNT: use /setdefault once — after that, account is optional on
every other command and falls back to it.

HARDCODED — not changeable via any Discord command, by design:
  CHALLENGE_RISK_PCT / FUNDED_RISK_PCT   risk % per trade, fixed by account phase
  REMOVE_COOLDOWN                        /removeaccount stays locked until the next daily reset after a loss
  MAX_LOSSES_PER_DAY                      trading blocks for the day after this many losses
  MAX_OPEN_POSITIONS                      max concurrent open positions per account
  Rule defaults (daily loss / drawdown / etc.)  set once via .env, no /setrule command

SYMBOLS: each account has its own enabled symbol list, managed from Discord
with /addsymbol, /removesymbol and /symbols. New accounts start with
EURUSD and GBPUSD; the MT5 EA appends its configured SymbolSuffix.

ENV VARS:
  BRIDGE_TOKEN         required; may list several comma/space-separated tokens
                       during rotation (new first), e.g. "new-token,old-token"
  DISCORD_TOKEN         required
  OWNER_DISCORD_ID      required
  ALERT_CHANNEL_ID      required
  GUILD_ID              optional — instant command sync while testing
  PUBLIC_BASE_URL       public HTTPS URL used for cTrader OAuth links
  CREDENTIAL_KEY        Fernet key used to encrypt cTrader OAuth tokens
  DAILY_LOSS_LIMIT / MAX_DRAWDOWN_PCT / MAX_LOT_SIZE / MAX_POSITIONS   optional, default 0 (disabled)
  DB_PATH               optional, default bot_data.db
"""

import asyncio
import html
import json
import logging
import os
import re
import secrets
import shlex
import time
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass, field
from typing import Literal, Optional
from urllib.parse import parse_qs, urlencode
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

import discord
from discord import app_commands
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi import FastAPI, Request, HTTPException
from fastapi.staticfiles import StaticFiles
import uvicorn

import copy_trading
import ctrader_oauth
from rules import RuleConfig, RuleState, evaluate
from symbols import (
    DEFAULT_SYMBOLS,
    MAX_SYMBOLS_PER_ACCOUNT,
    command_symbol,
    find_symbol,
    merge_symbols,
    parse_symbol_input,
    quote_key,
    symbol_key,
    validate_symbol,
)
import mt5_history
import mt5_provisioning
import provisioning
import storage as db


def _token_list(value: str) -> tuple[str, ...]:
    """BRIDGE_TOKEN may list several tokens (comma/space separated) so a
    token can be rotated without breaking an EA that is still using the old
    one. Put the new token first; remove the old one once the EA is updated."""
    return tuple(token for token in re.split(r"[,;\s]+", value or "") if token)


def _event_parts(message: str) -> list[str]:
    """Split an event line, respecting the quotes used for spaced symbols.

    Executors quote a broker root such as ``"US 100"`` so the symbol stays one
    token. Plain MT5 event lines contain no quotes and keep the old split.
    """
    if '"' not in message and "'" not in message:
        return message.split()
    try:
        return shlex.split(message)
    except ValueError:
        return message.split()


_BRIDGE_TOKENS = _token_list(os.environ.get("BRIDGE_TOKEN", ""))
CTRADER_CONNECTOR_TOKEN = os.environ.get("CTRADER_CONNECTOR_TOKEN", "").strip()
# Short-lived HttpOnly cookie that ties the OAuth callback to the one-time
# /addctrader link even if cTrader does not echo an OAuth ``state``.
CTRADER_COOKIE = "ctrader_connect"


def connector_token_ok(supplied) -> bool:
    """Shared secret used only by the local cTrader connector service."""
    if not CTRADER_CONNECTOR_TOKEN or not supplied:
        return False
    return secrets.compare_digest(
        str(supplied).encode("utf-8"), CTRADER_CONNECTOR_TOKEN.encode("utf-8")
    )


def bridge_token_ok(supplied, account: str = "") -> bool:
    if not supplied:
        return False
    candidate = str(supplied)
    # The cTrader connector speaks the same /report, /commands and /event
    # contract as the MT5 EA, but it is a single VPS service serving every
    # cTrader account. It authenticates with its own shared secret rather than
    # a per-account bridge token, and that secret is never accepted for MT5
    # accounts. The reverse also holds: MT5 bridge tokens are not valid for
    # cTrader accounts.
    if account.startswith("ctrader:"):
        return connector_token_ok(candidate)
    if account:
        expected_hash = db.get_bridge_token_hash(account)
        if expected_hash and provisioning.bridge_token_matches(candidate, expected_hash):
            return True
    candidate_bytes = candidate.encode("utf-8")
    return any(
        secrets.compare_digest(candidate_bytes, token.encode("utf-8"))
        for token in _BRIDGE_TOKENS
    )


def _connector_auth(request: Request) -> bool:
    token = request.headers.get("x-connector-token") or request.query_params.get("token", "")
    return connector_token_ok(token)


DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN")
OWNER_ID = int(os.environ.get("OWNER_DISCORD_ID", "0"))
ALERT_CHANNEL_ID = int(os.environ.get("ALERT_CHANNEL_ID", "0") or "0")
GUILD_ID = os.environ.get("GUILD_ID")

# --- Mobile PWA ---
MOBILE_API_TOKEN = os.environ.get("MOBILE_API_TOKEN", "").strip()
_MOBILE_CORS_ORIGINS = [
    origin.strip()
    for origin in os.environ.get(
        "MOBILE_CORS_ORIGINS",
        # Capacitor Android serves the bundled app from https://localhost and
        # calls the backend cross-origin; without these the APK's fetch fails
        # and the account list looks empty.
        "http://localhost:5173,http://127.0.0.1:5173,"
        "https://localhost,http://localhost,capacitor://localhost",
    ).split(",")
    if origin.strip()
]
# Accounts the mobile app may view but never trade. The FTMO terminal
# (1515282832) is protected by default and may only be traded if the operator
# explicitly opts it back in via MOBILE_TRADE_ACCOUNTS.
_MOBILE_READ_ONLY = {
    login.strip()
    for login in os.environ.get("MOBILE_READ_ONLY_ACCOUNTS", "1515282832").split(",")
    if login.strip()
}
_MOBILE_TRADE_ACCOUNTS = {
    login.strip()
    for login in os.environ.get("MOBILE_TRADE_ACCOUNTS", "").split(",")
    if login.strip()
}

# --- Hardcoded, not exposed to any Discord command ---
CHALLENGE_RISK_PCT = 0.5
FUNDED_RISK_PCT = 0.25
MAX_LOSSES_PER_DAY = 2
MAX_OPEN_POSITIONS = 2  # once this many positions are open on an account, no more are allowed until one closes
RISK_REWARD_RATIO = 3.25  # TP is always calculated at this multiple of the SL distance


def risk_pct_for_phase(phase: Optional[str]) -> Optional[float]:
    """Fixed risk for a phase. There are no per-account overrides."""
    if phase == "challenge":
        return CHALLENGE_RISK_PCT
    if phase == "funded":
        return FUNDED_RISK_PCT
    return None


def compute_tp(direction: str, entry: float, sl: float) -> float:
    risk_distance = abs(entry - sl)
    return entry + RISK_REWARD_RATIO * risk_distance if direction == "BUY" else entry - RISK_REWARD_RATIO * risk_distance


def format_price(value: float) -> str:
    """Plain decimal price for the EA command line and Discord messages."""
    return f"{value:.10f}".rstrip("0").rstrip(".")


_ACCESS_SECRET_RE = re.compile(
    r"(?i)((?:bridge[_-]?)?token|secret|api[_-]?key)=([^&\s\"']+)"
)


def _redact_access_text(value):
    return _ACCESS_SECRET_RE.sub(r"\1=***", value) if isinstance(value, str) else value


def install_access_log_redaction():
    """Keep ?token=... out of uvicorn's access log."""
    class TokenRedactionFilter(logging.Filter):
        def filter(self, record):
            record.msg = _redact_access_text(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(_redact_access_text(arg) for arg in record.args)
            elif isinstance(record.args, dict):
                record.args = {
                    key: _redact_access_text(value)
                    for key, value in record.args.items()
                }
            return True

    logging.getLogger("uvicorn.access").addFilter(TokenRedactionFilter())


def default_rule_config() -> RuleConfig:
    return RuleConfig(
        daily_loss_limit=float(os.environ.get("DAILY_LOSS_LIMIT", "0") or "0"),
        max_drawdown_pct=float(os.environ.get("MAX_DRAWDOWN_PCT", "0") or "0"),
        max_lot_size=float(os.environ.get("MAX_LOT_SIZE", "0") or "0"),
        max_positions=int(float(os.environ.get("MAX_POSITIONS", "0") or "0")),
    )


# The FX trading day rolls at the 5 PM New York close, which is the same
# instant brokers use for their daily candle. In Nairobi that is midnight while
# New York is on daylight saving and 01:00 during US winter — the clock hour
# moves because Nairobi has no DST but New York does. Keeping the boundary in
# New York time follows US DST automatically instead of resetting an hour early
# for half the year.
US_EASTERN = ZoneInfo("America/New_York")
MARKET_CLOSE_HOUR = 17
NAIROBI_OFFSET = timedelta(hours=3)  # EAT is fixed UTC+3, no DST


def trading_day_str(ts: Optional[float] = None) -> str:
    """Trading-day label for an instant, rolling at the 5 PM New York close.

    Adding seven hours to New York wall time advances the label's date at
    exactly 17:00 local time, the market close that starts the next daily
    session. The label is only used for equality comparisons, so the date
    attached to a session does not need to match a broker calendar.
    """
    moment = (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        if ts is not None
        else datetime.now(timezone.utc)
    )
    ny = moment.astimezone(US_EASTERN)
    return (ny + timedelta(hours=7)).date().isoformat()


def today_str() -> str:
    """Current trading day, the boundary for all daily resets."""
    return trading_day_str()


def next_daily_reset_utc(ts: float) -> datetime:
    """First 5 PM New York close strictly after ``ts``, returned in UTC."""
    ny = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(US_EASTERN)
    close = ny.replace(hour=MARKET_CLOSE_HOUR, minute=0, second=0, microsecond=0)
    if ny >= close:
        close += timedelta(days=1)
    return close.astimezone(timezone.utc)


app = FastAPI()

# Serve the built mobile PWA from /mobile when a build is present. Guarded so a
# missing dist directory can never stop the backend (and therefore the EA/API)
# from booting.
_MOBILE_DIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mobile", "dist")
if os.path.isdir(_MOBILE_DIST):
    app.mount("/mobile", StaticFiles(directory=_MOBILE_DIST, html=True), name="mobile-static")


from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

if _MOBILE_CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_MOBILE_CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )


@dataclass
class AccountState:
    login: str
    phase: Optional[str] = None
    risk_pct: Optional[float] = None
    suffix: str = "0"
    server: str = ""
    instance_status: str = "unprovisioned"
    instance_dir: str = ""
    provision_error: str = ""
    bridge_token_hash: str = ""
    last_report_ts: float = 0.0
    platform: str = "mt5"
    external_id: str = ""
    display_name: str = ""
    account_environment: str = ""
    account_type: str = ""
    grant_id: int = 0
    symbols: list[str] = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    # Copy-trading name mapping: symbol_key(foreign/master spelling) -> an
    # enabled symbol on this account. Only used to resolve copied trades.
    symbol_aliases: dict[str, str] = field(default_factory=dict)
    rule_config: RuleConfig = field(default_factory=default_rule_config)
    rule_state: RuleState = field(default_factory=RuleState)
    queue: list = field(default_factory=list)
    last_report: dict = field(default_factory=dict)
    trade_log: list = field(default_factory=list)
    last_loss_time: Optional[float] = None
    last_reset_date: str = ""
    daily_loss_count: int = 0
    loss_limit_alerted: bool = False
    recent_closed_tickets: dict = field(default_factory=dict)  # ticket -> ts, backend-side dedup
    recent_events: list = field(default_factory=list)  # (ts, message) for order confirmation


def is_blocked(acc: "AccountState") -> bool:
    # Authoritative on our own persisted count first — the EA's self-reported
    # "blocked" flag is just its in-memory state, which resets to false on any
    # EA restart (recompile, terminal restart) with no way for it to know on
    # its own that today's limit was already hit before it came back up.
    if acc.daily_loss_count >= MAX_LOSSES_PER_DAY:
        return True
    return bool(acc.last_report) and acc.last_report.get("blocked") == "1"


def is_market_closed_for(acc: "AccountState", symbol: str) -> bool:
    """True only when we have explicit zero-quote data for this symbol — fails
    open (returns False) if the EA hasn't reported that field yet, so a
    stale/missing field never blocks a trade that might actually be fine."""
    r = acc.last_report
    if not r:
        return False
    key = quote_key(symbol)
    key_ask, key_bid = f"{key}_ask", f"{key}_bid"
    if key_ask not in r or key_bid not in r:
        return False
    if str(r.get(f"{key}_stale") or "") == "1":
        return True
    try:
        ask, bid = float(r[key_ask]), float(r[key_bid])
    except (TypeError, ValueError):
        return False
    return ask <= 0 or bid <= 0


def resolve_trade_symbol(acc: "AccountState", raw: str):
    """Validate a Discord symbol against the account's enabled list.

    Matching is case-insensitive, but the stored broker spelling is returned
    so a case-sensitive suffix such as ``US100.cash`` stays correct.
    """
    symbol, error = validate_symbol(raw, allow_spaces=acc.platform == "ctrader")
    if error:
        return None, error
    stored = find_symbol(acc.symbols, symbol)
    if stored is None:
        return None, (
            f"`{symbol}` isn't enabled on `{acc.login}`. "
            f"Add it with `/addsymbol symbols:{symbol}`."
        )
    return stored, None


def prune_symbol_aliases(acc: "AccountState"):
    """Drop cached aliases whose target symbol is no longer enabled.

    The database rows are cleaned by ``storage.remove_symbol`` /
    ``storage.replace_symbols``; this keeps the hot-path cache in sync.
    """
    enabled = {symbol_key(symbol) for symbol in acc.symbols}
    acc.symbol_aliases = {
        alias: symbol for alias, symbol in acc.symbol_aliases.items()
        if symbol_key(symbol) in enabled
    }


def drop_account_symbol(acc: "AccountState", raw_symbol: str, reason: str):
    """Remove a root the executor says the broker does not offer.

    Keeping it enabled would let the app and copy engine queue orders that can
    never execute. The executor is authoritative here: MT5 reports
    ``symbol_unavailable`` when ``SymbolSelect`` fails, and the cTrader
    connector reports ``SYMBOL_UNAVAILABLE`` when its broker symbol list has no
    matching root.
    """
    stored = find_symbol(acc.symbols, raw_symbol)
    if stored is None:
        return None
    acc.symbols.remove(stored)
    db.remove_symbol(acc.login, stored)
    prune_symbol_aliases(acc)
    db.enqueue_notification(
        f"**Symbol removed from `{acc.login}`:** `{stored}` — {reason}.\n"
        f"It will no longer appear in the app or be copied. If your broker "
        f"spells it differently, add that exact name with `/addsymbol`."
    )
    return stored


def is_at_position_limit(acc: "AccountState") -> bool:
    """True if the account already has MAX_OPEN_POSITIONS open positions.
    Fails open (False) if we have no report data yet."""
    r = acc.last_report
    if not r:
        return False
    return len(parse_positions(r.get("positions", ""))) >= MAX_OPEN_POSITIONS


accounts: dict[str, AccountState] = {}
default_account: Optional[str] = None


def persist_account(acc: AccountState):
    # The MT5 provisioner owns the instance lifecycle. A terminal report can
    # race the 5s provisioning sync loop, so once the database says the
    # terminal moved past "provisioning", adopt that state instead of writing
    # a stale value back over it.
    if acc.platform == "mt5" and acc.instance_status == "provisioning":
        row = db.get_account(acc.login)
        state = (row or {}).get("instance_status") or ""
        if state and state != "provisioning":
            acc.instance_status = state
            acc.instance_dir = row.get("instance_dir") or acc.instance_dir
            acc.provision_error = row.get("provision_error") or ""
    db.upsert_account(
        acc.login, acc.phase, acc.risk_pct, acc.suffix,
        acc.rule_state.day_start_balance, acc.rule_state.peak_equity,
        acc.rule_state.already_blocked, acc.last_loss_time,
        acc.last_reset_date, acc.daily_loss_count,
        acc.server, acc.instance_status, acc.instance_dir, acc.provision_error,
        acc.bridge_token_hash, acc.last_report_ts,
        acc.platform, acc.external_id, acc.display_name, acc.account_environment,
        acc.account_type, acc.grant_id,
    )


def load_state():
    """Called once at startup — repopulates accounts, trade_log, and default_account from disk."""
    global default_account
    for row in db.load_accounts():
        acc = AccountState(login=row["login"])
        acc.phase = row["phase"]
        acc.risk_pct = row["risk_pct"]
        expected_risk = risk_pct_for_phase(acc.phase)
        if expected_risk is not None and acc.risk_pct != expected_risk:
            # Risk is fixed by phase, not stored per account. Reconcile old
            # rows here so a rule change applies to every existing account.
            acc.risk_pct = expected_risk
            risk_changed = True
        else:
            risk_changed = False
        acc.suffix = row["suffix"] or "0"
        acc.server = row.get("server") or ""
        acc.instance_status = row.get("instance_status") or "unprovisioned"
        acc.instance_dir = row.get("instance_dir") or ""
        acc.provision_error = row.get("provision_error") or ""
        acc.bridge_token_hash = row.get("bridge_token_hash") or ""
        acc.last_report_ts = float(row.get("last_report_ts") or 0)
        acc.platform = row.get("platform") or "mt5"
        acc.external_id = row.get("external_id") or ""
        acc.display_name = row.get("display_name") or ""
        if acc.platform == "mt5" and not acc.display_name and acc.server:
            acc.display_name = mt5_provisioning.mt5_display_name(acc.login, acc.server)
            label_changed = True
        else:
            label_changed = False
        acc.account_environment = row.get("account_environment") or ""
        acc.account_type = row.get("account_type") or ""
        acc.grant_id = int(row.get("grant_id") or 0)
        acc.rule_state.day_start_balance = row["day_start_balance"] or 0
        acc.rule_state.peak_equity = row["peak_equity"] or 0
        acc.rule_state.already_blocked = bool(row["already_blocked"])
        acc.last_loss_time = row["last_loss_time"]
        acc.last_reset_date = row["last_reset_date"] or ""
        acc.daily_loss_count = row["daily_loss_count"] or 0
        acc.symbols = db.load_symbols(acc.login)
        if not acc.symbols:
            # No stored list means this account predates symbol management
            # (or was created by a report before /addaccount). Seed the old
            # hardcoded defaults; removing the last symbol is refused, so an
            # empty list can never mean "the user disabled everything".
            acc.symbols = list(DEFAULT_SYMBOLS)
            db.add_symbols(acc.login, acc.symbols)
        acc.symbol_aliases = {
            symbol_key(row["alias"]): row["symbol"]
            for row in db.load_symbol_aliases(acc.login)
        }
        accounts[acc.login] = acc
        if risk_changed or label_changed:
            persist_account(acc)
        if risk_changed:
            print(f"Risk reconciled for {acc.login}: {acc.risk_pct}% ({acc.phase})")
        if label_changed:
            print(f"Display name set for {acc.login}: {acc.display_name}")

    for t in db.load_trades():
        acc = accounts.get(t["login"])
        if acc:
            acc.trade_log.append({
                "time": t["time"], "symbol": t["symbol"], "ticket": t["ticket"],
                "reason": t["reason"], "volume": t["volume"], "profit": t["profit"],
            })

    default_account = db.get_setting("default_account")
    load_copy_state()
    print(
        f"Loaded {len(accounts)} account(s) from storage. Default: {default_account}. "
        f"Copy trading: {'on' if COPY_ENABLED else 'off'}"
        + (f" (master {COPY_MASTER})" if COPY_MASTER else "")
    )


def get_or_create(login: str) -> AccountState:
    if login not in accounts:
        acc = AccountState(login=login)
        if login.startswith("ctrader:"):
            acc.platform = "ctrader"
            acc.external_id = login.split(":", 1)[1]
            acc.instance_status = "external"
        accounts[login] = acc
    return accounts[login]


def bridge_account(login: str) -> Optional[AccountState]:
    """Resolve an account for a bridge request.

    MT5 keeps the legacy tolerance for an EA that reports before it was
    registered. A cTrader login must already exist: the connector only reports
    accounts the backend handed it, so an unknown ``ctrader:`` login means the
    account was just removed (or the request is bogus). Re-creating it here
    would resurrect a deleted account on its next report.
    """
    if login.startswith("ctrader:"):
        return accounts.get(login)
    return get_or_create(login)


def resolve_account(account: Optional[str]) -> Optional[str]:
    return account or default_account


def maybe_reset_day(acc: AccountState):
    """Rolls the account's daily counters over at the 5 PM New York close."""
    today = today_str()
    if acc.last_reset_date != today:
        acc.last_reset_date = today
        acc.rule_state.day_start_balance = 0   # re-baselines itself on the next report
        acc.rule_state.already_blocked = False
        acc.daily_loss_count = 0
        acc.loss_limit_alerted = False
        # The backend's own bookkeeping just reset, but the EA's in-memory
        # tradingBlocked flag doesn't know the day rolled over — nothing else
        # tells it to. Without this, the EA stays blocked forever after its
        # first block, since BLOCK was the only command ever sent for it.
        acc.queue.append("UNBLOCK")
        persist_account(acc)


def is_in_losing_period(acc: AccountState) -> bool:
    """Locked only for the rest of the trading day the last loss happened on —
    clears at the next 5 PM New York close, the same boundary as the daily
    loss-count/rule resets. Not a rolling 24h timer."""
    if not acc.last_loss_time:
        return False
    return trading_day_str(acc.last_loss_time) == today_str()


def removal_unlocks_at(acc: AccountState) -> Optional[str]:
    """Human-readable EAT timestamp of the next market close after the last
    loss — when the removal lock clears — or None if not currently locked."""
    if not is_in_losing_period(acc):
        return None
    unlock_utc = next_daily_reset_utc(acc.last_loss_time)
    unlock_eat = unlock_utc + NAIROBI_OFFSET
    return unlock_eat.strftime("%Y-%m-%d %H:%M EAT") + " (next market close)"


def parse_form(body: bytes) -> dict:
    raw = parse_qs(body.decode())
    return {k: v[0] for k, v in raw.items()}


def parse_positions(raw: str) -> list[dict]:
    out = []
    for chunk in (c for c in raw.split("|") if c):
        parts = chunk.split(",")
        if len(parts) < 5:
            continue
        entry = {"symbol": parts[0], "ticket": parts[1], "type": parts[2],
                  "volume": parts[3], "profit": parts[4]}
        if len(parts) >= 7:
            entry["sl"] = parts[5]
            entry["tp"] = parts[6]
        if len(parts) >= 9:
            entry["entry"] = parts[7]
            entry["price"] = parts[8]
        out.append(entry)
    return out


def parse_pending(raw: str) -> list[dict]:
    out = []
    for chunk in (c for c in raw.split("|") if c):
        parts = chunk.split(",")
        if len(parts) < 6:
            continue
        out.append({
            "symbol": parts[0], "ticket": parts[1], "type": parts[2],
            "price": parts[3], "sl": parts[4], "tp": parts[5],
        })
    return out


def symbol_has_exposure(acc: "AccountState", symbol: str) -> bool:
    """True if the account has an open position or pending order whose broker
    symbol starts with this root (the EA reports symbols with the suffix)."""
    r = acc.last_report
    if not r:
        return False
    root = symbol.upper()
    for p in parse_positions(r.get("positions", "")) + parse_pending(r.get("pending", "")):
        if p["symbol"].upper().startswith(root):
            return True
    return False


# ---------------- copy trading ----------------
#
# One master account, any number of slave accounts. The engine watches the
# master's report/event stream, then queues the *same* command shape the manual
# order paths use on every slave. A slave's own EA/connector therefore keeps
# its fixed phase risk, lot sizing, TP/RR, limits, block state and symbols.
#
# Copying is opt-in only: nothing here enables itself, and an empty config is
# the default. The first report after enabling is a baseline so pre-existing
# master trades are never copied retroactively.

COPY_MASTER: Optional[str] = None
COPY_ENABLED = False
COPY_BASELINED = False
COPY_SLAVES: set[str] = set()
COPY_SEEN: set[tuple[str, str]] = set()
COPY_PENDING_CANDIDATES: dict[str, float] = {}
COPY_MISSING: dict[tuple[str, str], int] = {}
COPY_SLAVE_MISSING: dict[int, int] = {}
COPY_PENDING_MIN_AGE = 2.0     # report-only pendings must survive this long
COPY_MISSING_REPORTS = 2       # ignore a one-report glitch before closing


def load_copy_state():
    """Load persisted copy config into the hot-path cache."""
    global COPY_MASTER, COPY_ENABLED, COPY_BASELINED, COPY_SLAVES, COPY_SEEN
    cfg = db.get_copy_config()
    COPY_MASTER = (cfg.get("master_login") or "").strip() or None
    COPY_ENABLED = bool(cfg.get("enabled"))
    COPY_BASELINED = bool(cfg.get("baselined"))
    COPY_SLAVES = {row["login"] for row in db.list_copy_slaves(enabled_only=True)}
    COPY_SEEN = db.load_copy_seen(COPY_MASTER) if COPY_MASTER else set()
    COPY_PENDING_CANDIDATES.clear()
    COPY_MISSING.clear()
    COPY_SLAVE_MISSING.clear()


def copy_status_payload(limit: int = 30) -> dict:
    links = []
    if COPY_MASTER:
        for link in db.list_copy_links(COPY_MASTER, limit=limit):
            links.append({
                "id": link["id"],
                "master_ticket": link["master_ticket"],
                "master_order_ticket": link.get("master_order_ticket") or "",
                "kind": link["kind"],
                "symbol": link["symbol"],
                "side": link["side"],
                "entry": link["entry"],
                "sl": link["sl"],
                "status": link["status"],
                "reason": link["reason"],
                "created_ts": link["created_ts"],
                "legs": [
                    {
                        "slave_login": leg["slave_login"],
                        "slave_ticket": leg["slave_ticket"],
                        "status": leg["status"],
                        "detail": leg["detail"],
                    }
                    for leg in db.get_copy_legs(link["id"])
                ],
            })
    return {
        "enabled": COPY_ENABLED,
        "baselined": COPY_BASELINED,
        "master": COPY_MASTER,
        "slaves": sorted(COPY_SLAVES),
        "links": links,
        "pending_min_age": COPY_PENDING_MIN_AGE,
    }


def copy_configure(master: str, slaves, enabled: bool):
    """Validate and persist a copy configuration.

    Returns ``(ok, error)``. Existing slave positions are never touched when a
    slave is removed or the master changes; only local link bookkeeping is
    marked so a later event cannot silently re-link it.
    """
    global COPY_MASTER, COPY_ENABLED, COPY_BASELINED, COPY_SLAVES
    master = (master or "").strip()
    if not master:
        return False, "Choose a master account."
    master_acc = accounts.get(master)
    if not master_acc or master_acc.phase is None:
        return False, f"`{master}` isn't registered."

    unique: list[str] = []
    for raw in slaves or []:
        login = str(raw).strip()
        if login and login not in unique:
            unique.append(login)
    if enabled and not unique:
        return False, "Add at least one slave account before enabling copy trading."
    for login in unique:
        if login == master:
            return False, "The master account cannot also be a slave."
        slave = accounts.get(login)
        if not slave or slave.phase is None:
            return False, f"`{login}` isn't registered."
        if login in _MOBILE_READ_ONLY:
            return False, f"`{login}` is read-only and cannot be a slave."

    old_master = COPY_MASTER
    old_slaves = set(COPY_SLAVES)
    if old_master and old_master != master:
        db.close_copy_links(old_master, "orphaned", "master changed")
        db.clear_copy_seen(old_master)
    for login in old_slaves - set(unique):
        db.forget_copy_slave_legs(login)

    COPY_MASTER = master
    COPY_SLAVES = set(unique)
    COPY_ENABLED = bool(enabled)
    COPY_BASELINED = False
    db.clear_copy_slaves()
    for login in unique:
        db.add_copy_slave(login)
    db.set_copy_config(master, COPY_ENABLED, baselined=False)
    db.clear_copy_seen(master)
    COPY_SEEN.clear()
    COPY_PENDING_CANDIDATES.clear()
    COPY_MISSING.clear()
    COPY_SLAVE_MISSING.clear()
    return True, ""


def copy_forget_account(login: str):
    """Keep copy config consistent when an account is removed."""
    global COPY_MASTER, COPY_ENABLED, COPY_BASELINED, COPY_SLAVES
    if login == COPY_MASTER:
        db.close_copy_links(login, "orphaned", "master removed")
        db.clear_copy_seen(login)
        COPY_MASTER = None
        COPY_ENABLED = False
        COPY_BASELINED = False
        COPY_SEEN.clear()
        COPY_PENDING_CANDIDATES.clear()
        COPY_MISSING.clear()
        COPY_SLAVE_MISSING.clear()
        db.set_copy_config("", False, baselined=False)
    if login in COPY_SLAVES:
        COPY_SLAVES.discard(login)
        db.remove_copy_slave(login)
        db.forget_copy_slave_legs(login)


def copy_reset():
    """Forget the copy configuration without touching broker positions.

    Existing slave positions stay open and are deliberately not closed: the
    operator decides what to do with real money already on the broker.
    """
    global COPY_MASTER, COPY_ENABLED, COPY_BASELINED, COPY_SLAVES
    if COPY_MASTER:
        db.close_copy_links(COPY_MASTER, "orphaned", "copy config reset")
        db.clear_copy_seen(COPY_MASTER)
    for login in COPY_SLAVES:
        db.forget_copy_slave_legs(login)
    COPY_MASTER = None
    COPY_ENABLED = False
    COPY_BASELINED = False
    COPY_SLAVES = set()
    COPY_SEEN.clear()
    COPY_PENDING_CANDIDATES.clear()
    COPY_MISSING.clear()
    COPY_SLAVE_MISSING.clear()
    db.clear_copy_slaves()
    db.set_copy_config("", False, baselined=False)


def _copy_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _copy_report_sets(data: dict):
    """Tickets visible on the master report.

    cTrader adds ``copy_positions``/``copy_pending`` containing *all* positions
    and orders, including manual ones. MT5 already reports every non-external
    position and every adopted pending order in its normal fields.
    """
    positions = parse_positions(data.get("copy_positions") or data.get("positions", ""))
    pending = parse_pending(data.get("copy_pending") or data.get("pending", ""))
    return (
        {str(p["ticket"]): p for p in positions if p.get("ticket")},
        {str(p["ticket"]): p for p in pending if p.get("ticket")},
    )


def _copy_same_instrument(master_symbol: str, slave_symbol: str,
                          master_acc: Optional[AccountState],
                          slave_acc: AccountState) -> bool:
    master_suffix = master_acc.suffix if master_acc else "0"
    return copy_trading.slave_symbol_for(
        master_symbol, master_suffix, [slave_symbol], slave_acc.suffix,
        slave_acc.symbol_aliases,
    ) is not None


def _copy_inflight_positions(slave_login: str) -> int:
    """Queued market copies that have not reached the slave report yet."""
    legs = db.list_copy_legs_for_slave(slave_login, statuses=("queued", "pending"))
    return sum(1 for leg in legs if leg.get("link_kind") == "position")


def _copy_plan(master_acc: AccountState, slave_login: str, kind: str,
               symbol: str, side: str, entry: float, sl: float):
    """Return ``(command, error)`` for one slave."""
    slave = accounts.get(slave_login)
    if slave is None or slave.phase is None:
        return None, "account is not registered"
    if slave_login == master_acc.login:
        return None, "master account"
    if slave_login in _MOBILE_READ_ONLY:
        return None, "account is read-only"
    if is_blocked(slave):
        return None, "trading is blocked"
    open_count = (
        len(parse_positions(slave.last_report.get("positions", "")))
        if slave.last_report else 0
    )
    if open_count + _copy_inflight_positions(slave_login) >= MAX_OPEN_POSITIONS:
        return None, f"already at {MAX_OPEN_POSITIONS} positions"
    resolved = copy_trading.slave_symbol_for(
        symbol, master_acc.suffix, slave.symbols, slave.suffix,
        slave.symbol_aliases,
    )
    if not resolved:
        return None, (
            f"{symbol} is not enabled — add this account's local name with "
            f"/addsymbol, then map it with /symbolalias"
        )
    if is_market_closed_for(slave, resolved):
        return None, "market closed / no live quote"
    risk = risk_pct_for_phase(slave.phase) or slave.risk_pct
    if risk is None or risk <= 0:
        return None, "no fixed risk configured"
    try:
        command = copy_trading.order_command(
            kind, side, resolved, entry, sl, risk, RISK_REWARD_RATIO
        )
    except ValueError as exc:
        return None, str(exc)
    return command, ""


def _copy_new_link(master_acc: AccountState, kind: str, symbol: str, side: str,
                   entry: float, sl: float, master_ticket: str,
                   master_order_ticket: str = "") -> int:
    if kind == "pending" and not master_order_ticket:
        # Keep the pending order id even after the link is promoted to a
        # position: cTrader reports a different id for the resulting position,
        # and the order id is what the slave event/report can be matched to.
        master_order_ticket = master_ticket
    # Never queue a second set of slave commands for a ticket that is already
    # linked (for example an EA replay after a restart).
    stored_kind = copy_trading.link_kind(kind)
    existing = db.get_copy_link_by_master(master_acc.login, str(master_ticket), stored_kind)
    if existing is None and master_order_ticket:
        existing = db.get_copy_link_by_order(master_acc.login, str(master_order_ticket))
    if existing is not None:
        return existing["id"]
    link_id = db.create_copy_link(
        master_acc.login, str(master_ticket), stored_kind, symbol, side,
        copy_trading.format_price(entry) if entry else "",
        copy_trading.format_price(sl),
        master_order_ticket=str(master_order_ticket or ""),
    )
    if not link_id:
        return 0
    for slave_login in sorted(COPY_SLAVES):
        leg_id = db.add_copy_leg(link_id, slave_login)
        command, error = _copy_plan(
            master_acc, slave_login, kind, symbol, side, entry, sl
        )
        if not command:
            db.update_copy_leg(leg_id, status="skipped", detail=error or "not copied")
            db.enqueue_notification(
                f"**Copy skipped** `{slave_login}` — {symbol}: {error or 'not copied'}"
            )
            continue
        db.update_copy_leg(leg_id, status="queued", detail="command queued")
        slave = accounts.get(slave_login)
        if slave is not None:
            slave.queue.append(command)
    return link_id


def _copy_transition_to_position(link: dict, position_ticket: str):
    db.update_copy_link(
        link["id"], master_ticket=str(position_ticket), kind="position",
        status="open", reason="triggered",
    )
    ticket = str(position_ticket)
    db.add_copy_seen(COPY_MASTER, ticket, "position")
    COPY_SEEN.add((ticket, "position"))


def _copy_find_pending_link_for_position(master_acc: AccountState, position: dict,
                                         current_pending: dict):
    """Match a cTrader fill whose position id differs from its order id."""
    symbol = position.get("symbol") or ""
    side = str(position.get("type") or "").upper()
    for link in db.list_copy_links(master_acc.login, statuses=("open", "pending"), limit=200):
        if link["kind"] != "pending":
            continue
        if str(link["master_ticket"]) in current_pending:
            continue
        if str(link["side"]).upper() != side:
            continue
        if _copy_same_instrument(link["symbol"], symbol, master_acc, master_acc):
            return link
    return None


def _copy_close_link(link: dict, reason: str):
    for leg in db.get_copy_legs(link["id"]):
        status = leg["status"]
        if status == "open":
            slave = accounts.get(leg["slave_login"])
            ticket = leg["slave_ticket"]
            if slave is not None and ticket:
                slave.queue.append(f"CLOSE {ticket}")
                db.update_copy_leg(leg["id"], status="closing", detail=reason)
            else:
                db.update_copy_leg(leg["id"], status="cancelled", detail=reason)
        elif status == "pending":
            # The master position closed before this slave's pending filled.
            # Cancel the order instead of sending CLOSE with an order ticket.
            slave = accounts.get(leg["slave_login"])
            ticket = leg["slave_ticket"]
            if slave is not None and ticket:
                slave.queue.append(f"DELETE_PENDING {ticket}")
                db.update_copy_leg(leg["id"], status="cancelling", detail=reason)
            else:
                db.update_copy_leg(leg["id"], status="cancelled", detail=reason)
        elif status == "queued":
            db.update_copy_leg(
                leg["id"], status="cancelled",
                detail="master closed before the slave order reached the broker",
            )
    db.update_copy_link(link["id"], status="closed", reason=reason)


def _copy_cancel_link(link: dict, reason: str):
    for leg in db.get_copy_legs(link["id"]):
        status = leg["status"]
        if status == "pending":
            slave = accounts.get(leg["slave_login"])
            ticket = leg["slave_ticket"]
            if slave is not None and ticket:
                slave.queue.append(f"DELETE_PENDING {ticket}")
                db.update_copy_leg(leg["id"], status="cancelling", detail=reason)
            else:
                db.update_copy_leg(leg["id"], status="cancelled", detail=reason)
        elif status == "open":
            # The slave pending already filled; cancel becomes a close.
            slave = accounts.get(leg["slave_login"])
            ticket = leg["slave_ticket"]
            if slave is not None and ticket:
                slave.queue.append(f"CLOSE {ticket}")
                db.update_copy_leg(leg["id"], status="closing", detail=reason)
        elif status == "queued":
            db.update_copy_leg(
                leg["id"], status="cancelled",
                detail="master cancelled before the slave order was accepted",
            )
    db.update_copy_link(link["id"], status="cancelled", reason=reason)


def copy_on_master_event(acc: AccountState, parts: list[str]):
    """React to a master event before the next report arrives."""
    if not COPY_MASTER or acc.login != COPY_MASTER or not parts:
        return

    if parts[0] == "PENDING_PLACED":
        if not COPY_ENABLED:
            return
        fields = {}
        for token in parts[1:]:
            if "=" in token:
                key, value = token.split("=", 1)
                fields[key] = value
        ticket = str(fields.get("ticket") or "")
        symbol = fields.get("symbol") or ""
        type_label = fields.get("type") or ""
        side = copy_trading.pending_side(type_label)
        entry = _copy_float(fields.get("entry"))
        sl = _copy_float(fields.get("sl"))
        if ticket and ticket != "0" and symbol and entry > 0 and sl > 0:
            if (ticket, "pending") not in COPY_SEEN:
                _copy_new_link(acc, "pending", symbol, side, entry, sl, ticket)
                db.add_copy_seen(COPY_MASTER, ticket, "pending")
                COPY_SEEN.add((ticket, "pending"))
                COPY_PENDING_CANDIDATES.pop(ticket, None)
        return

    if parts[0] == "TRADE_CLOSED" and len(parts) >= 3:
        ticket = str(parts[2])
        link = (
            db.get_copy_link_by_master(COPY_MASTER, ticket)
            or db.get_copy_link_by_order(COPY_MASTER, ticket)
        )
        if link and link["status"] in ("open", "pending"):
            _copy_close_link(link, "master_closed")
        return

    if parts[0] == "PENDING_TRIGGERED" and len(parts) >= 3:
        ticket = str(parts[2])
        order_ticket = ""
        for token in parts[3:]:
            if token.startswith("order="):
                order_ticket = token.split("=", 1)[1]
        link = None
        if order_ticket:
            link = db.get_copy_link_by_order(COPY_MASTER, order_ticket)
        if link is None:
            link = db.get_copy_link_by_master(COPY_MASTER, ticket, "pending")
        if link is None:
            link = db.get_copy_link_by_master(COPY_MASTER, ticket)
        if link and link["kind"] == "pending" and link["status"] in ("open", "pending"):
            _copy_transition_to_position(link, ticket)
        return


def copy_on_report(acc: AccountState, data: dict):
    """Detect new master tickets and mirror disappearances.

    Runs on every master report. The first report after enabling only records
    the current tickets (baseline); it never copies them.
    """
    global COPY_BASELINED
    if not COPY_MASTER or acc.login != COPY_MASTER:
        return
    current_positions, current_pending = _copy_report_sets(data)

    if COPY_ENABLED and not COPY_BASELINED:
        items = (
            [(ticket, "position") for ticket in current_positions]
            + [(ticket, "pending") for ticket in current_pending]
        )
        db.add_copy_seen_many(COPY_MASTER, items)
        COPY_SEEN.update(items)
        COPY_BASELINED = True
        db.set_copy_baselined(True)
        COPY_PENDING_CANDIDATES.clear()
        return

    if COPY_ENABLED:
        for ticket, position in current_positions.items():
            if (ticket, "position") in COPY_SEEN:
                continue
            link = (
                db.get_copy_link_by_master(COPY_MASTER, ticket, "pending")
                or db.get_copy_link_by_order(COPY_MASTER, ticket)
            )
            if link is None:
                link = _copy_find_pending_link_for_position(
                    acc, position, current_pending
                )
            if link is not None and link["status"] in ("open", "pending"):
                _copy_transition_to_position(link, ticket)
                continue

            symbol = position.get("symbol") or ""
            side = str(position.get("type") or "").upper()
            sl = _copy_float(position.get("sl"))
            if symbol and side in ("BUY", "SELL") and sl > 0:
                _copy_new_link(acc, "market", symbol, side, 0.0, sl, ticket)
            else:
                db.enqueue_notification(
                    f"**Copy skipped** master position `#{ticket}` {symbol}: "
                    "no stop loss on the master trade"
                )
            db.add_copy_seen(COPY_MASTER, ticket, "position")
            COPY_SEEN.add((ticket, "position"))

        now = time.time()
        for ticket, order in current_pending.items():
            if (ticket, "pending") in COPY_SEEN:
                continue
            first_seen = COPY_PENDING_CANDIDATES.get(ticket)
            if first_seen is None:
                COPY_PENDING_CANDIDATES[ticket] = now
                continue
            if now - first_seen < COPY_PENDING_MIN_AGE:
                continue
            symbol = order.get("symbol") or ""
            side = copy_trading.pending_side(order.get("type") or "")
            entry = _copy_float(order.get("price"))
            sl = _copy_float(order.get("sl"))
            if symbol and entry > 0 and sl > 0:
                _copy_new_link(acc, "pending", symbol, side, entry, sl, ticket)
            else:
                db.enqueue_notification(
                    f"**Copy skipped** master pending `#{ticket}` {symbol}: "
                    "missing entry or stop loss"
                )
            db.add_copy_seen(COPY_MASTER, ticket, "pending")
            COPY_SEEN.add((ticket, "pending"))
            COPY_PENDING_CANDIDATES.pop(ticket, None)

        for ticket in list(COPY_PENDING_CANDIDATES):
            if ticket not in current_pending:
                COPY_PENDING_CANDIDATES.pop(ticket, None)
                db.add_copy_seen(COPY_MASTER, ticket, "pending")
                COPY_SEEN.add((ticket, "pending"))

    # Mirror disappearances even after copying is switched off: links created
    # while it was on must still close/cancel on the slave.
    for link in db.list_copy_links(
        COPY_MASTER, statuses=("open", "pending"), limit=200
    ):
        kind = link["kind"]
        ticket = str(link["master_ticket"])
        present = ticket in (current_positions if kind == "position" else current_pending)
        key = (kind, ticket)
        if present:
            COPY_MISSING.pop(key, None)
            continue
        COPY_MISSING[key] = COPY_MISSING.get(key, 0) + 1
        if COPY_MISSING[key] < COPY_MISSING_REPORTS:
            continue
        COPY_MISSING.pop(key, None)
        if kind == "pending":
            _copy_cancel_link(link, "master_cancelled")
        else:
            _copy_close_link(link, "master_closed")


def _copy_find_leg_for_event(acc: AccountState, symbol: str, side: str,
                             statuses: tuple[str, ...],
                             link_kinds: tuple[str, ...] | None = None,
                             allow_closed_link: bool = False,
                             sl: str = "", newest_first: bool = False):
    master_acc = accounts.get(COPY_MASTER) if COPY_MASTER else None
    allowed_links = ("open", "pending")
    if allow_closed_link:
        allowed_links += ("closed", "cancelled")
    legs = db.list_copy_legs_for_slave(acc.login, statuses=statuses)
    if newest_first:
        legs = list(reversed(legs))
    for leg in legs:
        if leg.get("link_status") not in allowed_links:
            continue
        if link_kinds and leg.get("link_kind") not in link_kinds:
            continue
        if side and str(leg.get("link_side") or "").upper() != side:
            continue
        if sl and not copy_trading.price_matches(leg.get("link_sl") or "", sl):
            continue
        if symbol and not _copy_same_instrument(
            leg.get("link_symbol") or "", symbol, master_acc, acc
        ):
            continue
        return leg
    return None


def copy_on_slave_event(acc: AccountState, parts: list[str]):
    """Match a slave's order events back to the link that created them."""
    if acc.login not in COPY_SLAVES or not parts:
        return

    if parts[0] == "PENDING_PLACED":
        fields = {}
        for token in parts[1:]:
            if "=" in token:
                key, value = token.split("=", 1)
                fields[key] = value
        ticket = str(fields.get("ticket") or "")
        symbol = fields.get("symbol") or ""
        side = copy_trading.pending_side(fields.get("type") or "")
        if not ticket or ticket == "0":
            return
        leg = _copy_find_leg_for_event(
            acc, symbol, side, ("queued", "cancelled", "cancelling"),
            link_kinds=("pending",), allow_closed_link=True,
            sl=fields.get("sl") or "",
        )
        if leg:
            if leg.get("slave_ticket") and str(leg["slave_ticket"]) != ticket:
                # A late event for an earlier order must not overwrite the
                # ticket that is already being tracked for this leg.
                return
            late_cancel = leg["status"] in ("cancelled", "cancelling")
            db.update_copy_leg(
                leg["id"], slave_ticket=ticket,
                status="cancelling" if late_cancel else "pending",
                detail=(
                    "master cancelled before the order was accepted"
                    if late_cancel else "pending order accepted"
                ),
            )
            if leg["status"] == "cancelled" and late_cancel:
                acc.queue.append(f"DELETE_PENDING {ticket}")
        return

    if parts[0] == "PENDING_TRIGGERED":
        symbol = parts[1] if len(parts) > 1 else ""
        ticket = str(parts[2]) if len(parts) > 2 else ""
        order_ticket = ""
        for token in parts[3:]:
            if token.startswith("order="):
                order_ticket = token.split("=", 1)[1]
        leg = None
        if order_ticket:
            leg = db.find_copy_leg_by_ticket(acc.login, order_ticket)
        if leg is None and ticket:
            leg = db.find_copy_leg_by_ticket(acc.login, ticket)
        if leg is not None and leg["status"] in ("closed", "failed", "skipped"):
            leg = None
        if leg is None:
            leg = _copy_find_leg_for_event(
                acc, symbol, "", ("queued", "pending", "cancelled", "cancelling", "closing"),
                link_kinds=("pending",), allow_closed_link=True,
            )
        if leg:
            late_close = leg["status"] in ("cancelled", "cancelling", "closing")
            db.update_copy_leg(
                leg["id"], slave_ticket=ticket or leg["slave_ticket"],
                status="closing" if late_close else "open",
                detail=(
                    "master closed before the slave pending triggered"
                    if late_close else "pending triggered"
                ),
            )
            if late_close and ticket:
                acc.queue.append(f"CLOSE {ticket}")
        return

    if parts[0] == "POSITION_OPENED":
        symbol = parts[1] if len(parts) > 1 else ""
        ticket = str(parts[2]) if len(parts) > 2 else ""
        side = str(parts[3]).upper() if len(parts) > 3 else ""
        leg = db.find_copy_leg_by_ticket(acc.login, ticket) if ticket else None
        if leg is not None and leg["status"] in ("closed", "failed", "skipped"):
            leg = None
        if leg is None:
            # An active link is the common case; never let an older cancelled
            # leg claim a position that belongs to the newest queued command.
            leg = _copy_find_leg_for_event(
                acc, symbol, side, ("queued", "pending"),
                link_kinds=("position", "pending"), newest_first=True,
            )
        if leg is None:
            # Fall back to a link that was cancelled while this order was in
            # flight, newest first for the same reason.
            leg = _copy_find_leg_for_event(
                acc, symbol, side, ("cancelled", "cancelling", "closing"),
                link_kinds=("position", "pending"), allow_closed_link=True,
                newest_first=True,
            )
        if leg:
            late_close = leg["status"] in ("cancelled", "cancelling", "closing")
            db.update_copy_leg(
                leg["id"], slave_ticket=ticket or leg["slave_ticket"],
                status="closing" if late_close else "open",
                detail=(
                    "master closed before the slave position opened"
                    if late_close else "position open"
                ),
            )
            if late_close and ticket:
                # The master was already closed/cancelled while this order was
                # in flight; don't leave an unmirrored slave position behind.
                acc.queue.append(f"CLOSE {ticket}")
        return

    if parts[0] == "TRADE_CLOSED" and len(parts) >= 3:
        leg = db.find_copy_leg_by_ticket(acc.login, str(parts[2]))
        if leg:
            reason = parts[3] if len(parts) > 3 else ""
            db.update_copy_leg(
                leg["id"], status="closed",
                detail=f"closed {reason}".strip(),
            )
        return

    if parts[0] == "ORDER_REJECTED" and len(parts) >= 2:
        symbol = parts[1]
        reason = " ".join(parts[2:])
        leg = _copy_find_leg_for_event(
            acc, symbol, "", ("queued",), link_kinds=("position", "pending")
        )
        if leg:
            db.update_copy_leg(leg["id"], status="failed", detail=reason or "rejected")
            db.enqueue_notification(
                f"**Copy failed** `{acc.login}` — {symbol}: {reason or 'rejected'}"
            )
        return


def _copy_reported_match(acc: AccountState, leg: dict, entries: dict,
                         kind: str, claimed: set[str]):
    """Find the reported ticket created by a queued/skipped copy leg."""
    master_acc = accounts.get(COPY_MASTER) if COPY_MASTER else None
    side = str(leg.get("link_side") or "").upper()
    for ticket, entry in entries.items():
        if ticket in claimed:
            continue
        if kind == "pending":
            entry_side = copy_trading.pending_side(entry.get("type") or "")
        else:
            entry_side = str(entry.get("type") or "").upper()
        if side and entry_side != side:
            continue
        if not copy_trading.price_matches(
            leg.get("link_sl") or "", entry.get("sl") or ""
        ):
            continue
        if not _copy_same_instrument(
            leg.get("link_symbol") or "", entry.get("symbol") or "", master_acc, acc
        ):
            continue
        return ticket
    return None


def copy_on_slave_report(acc: AccountState, data: dict):
    """Reconcile copy legs against what the slave actually reports.

    Events carry the exact ticket on MT5 and are usually enough on cTrader,
    but a missed event (reconnect, restart, a pending that fills between two
    reports) must not leave a leg queued forever or a closed position marked
    open. This is deliberately report-driven and never opens a trade.
    """
    if acc.login not in COPY_SLAVES:
        return
    positions = {str(p["ticket"]): p for p in parse_positions(data.get("positions", ""))}
    pending = {str(p["ticket"]): p for p in parse_pending(data.get("pending", ""))}
    legs = db.list_copy_legs_for_slave(
        acc.login, statuses=("queued", "pending", "cancelled", "open", "closing", "cancelling")
    )
    if not legs:
        return
    claimed_positions = {
        str(leg["slave_ticket"]) for leg in legs
        if leg.get("slave_ticket") and leg["status"] in ("open", "closing")
    }
    claimed_pending = {
        str(leg["slave_ticket"]) for leg in legs
        if leg.get("slave_ticket") and leg["status"] in ("pending", "cancelling")
    }
    now = time.time()

    for leg in legs:
        status = leg["status"]
        ticket = str(leg.get("slave_ticket") or "")
        link_kind = leg.get("link_kind") or ""
        link_status = leg.get("link_status") or ""
        age = now - float(leg.get("created_ts") or 0)

        if status == "queued" and link_status not in ("open", "pending"):
            # The master changed/removed after this command was queued. Do not
            # attach a later broker order to a link that is no longer active.
            db.update_copy_leg(
                leg["id"], status="cancelled",
                detail="copy link is no longer active",
            )
            continue
        if status == "cancelled" and link_status == "orphaned":
            continue

        if status in ("queued", "cancelled") and age <= 300:
            if link_kind == "pending":
                match = _copy_reported_match(acc, leg, pending, "pending", claimed_pending)
                if match:
                    late = status == "cancelled"
                    db.update_copy_leg(
                        leg["id"], slave_ticket=match,
                        status="cancelling" if late else "pending",
                        detail=(
                            "master cancelled before the order was accepted"
                            if late else "pending order accepted"
                        ),
                    )
                    claimed_pending.add(match)
                    if late:
                        acc.queue.append(f"DELETE_PENDING {match}")
                    continue
                # The EA executes a pending within its price tolerance as a
                # market order, so a near-market pending can appear as a
                # position before it was ever reported as pending.
                match = _copy_reported_match(acc, leg, positions, "position", claimed_positions)
                if match:
                    late = status == "cancelled"
                    db.update_copy_leg(
                        leg["id"], slave_ticket=match,
                        status="closing" if late else "open",
                        detail=(
                            "master cancelled before the slave position opened"
                            if late else "pending filled at market"
                        ),
                    )
                    claimed_positions.add(match)
                    if late:
                        acc.queue.append(f"CLOSE {match}")
                    continue
            elif link_kind == "position":
                match = _copy_reported_match(acc, leg, positions, "position", claimed_positions)
                if match:
                    late = status == "cancelled"
                    db.update_copy_leg(
                        leg["id"], slave_ticket=match,
                        status="closing" if late else "open",
                        detail=(
                            "master closed before the slave position opened"
                            if late else "position open"
                        ),
                    )
                    claimed_positions.add(match)
                    if late:
                        acc.queue.append(f"CLOSE {match}")
                    continue

        elif status == "queued" and age > 300:
            # The command never produced a broker order the report can match.
            # Stop counting it as in flight so future copies aren't blocked.
            db.update_copy_leg(
                leg["id"], status="failed",
                detail="no matching broker order appeared",
            )
            db.enqueue_notification(
                f"**Copy not confirmed** `{acc.login}` — "
                f"{leg.get('link_symbol') or ''}: no matching broker order appeared."
            )
            continue

        elif status in ("pending", "cancelling"):
            if ticket and ticket in pending:
                COPY_SLAVE_MISSING.pop(leg["id"], None)
                continue
            if status == "cancelling":
                db.update_copy_leg(
                    leg["id"], status="cancelled",
                    detail="pending order cancelled on slave",
                )
                claimed_pending.discard(ticket)
                continue
            # cTrader (and MT5 in some broker setups) uses a different ticket
            # for the position created when a pending fills.
            match = _copy_reported_match(acc, leg, positions, "position", claimed_positions)
            if match:
                COPY_SLAVE_MISSING.pop(leg["id"], None)
                db.update_copy_leg(
                    leg["id"], slave_ticket=match, status="open",
                    detail="pending triggered",
                )
                claimed_positions.add(match)
                claimed_pending.discard(ticket)
                continue
            misses = COPY_SLAVE_MISSING.get(leg["id"], 0) + 1
            COPY_SLAVE_MISSING[leg["id"]] = misses
            if misses >= COPY_MISSING_REPORTS:
                COPY_SLAVE_MISSING.pop(leg["id"], None)
                db.update_copy_leg(
                    leg["id"], status="cancelled",
                    detail="pending order is no longer on the slave",
                )
                claimed_pending.discard(ticket)
                db.enqueue_notification(
                    f"**Copy pending gone** `{acc.login}` — "
                    f"{leg.get('link_symbol') or ''} #{ticket or '?'} is no longer "
                    "pending on the slave."
                )
            continue

        elif status in ("open", "closing"):
            if ticket and ticket in positions:
                COPY_SLAVE_MISSING.pop(leg["id"], None)
                continue
            misses = COPY_SLAVE_MISSING.get(leg["id"], 0) + 1
            COPY_SLAVE_MISSING[leg["id"]] = misses
            if misses >= COPY_MISSING_REPORTS:
                COPY_SLAVE_MISSING.pop(leg["id"], None)
                db.update_copy_leg(
                    leg["id"], status="closed",
                    detail="position no longer on the slave",
                )
                claimed_positions.discard(ticket)


STALE_REPORT_SECONDS = 120  # alert if an account hasn't reported in this long


async def daily_reset_loop():
    """Roll daily counters at the 5 PM New York market close even when offline.

    ``maybe_reset_day`` used to run only when a report or event arrived. An
    account that was blocked and went offline across the daily boundary
    therefore kept its stale loss count and block state until the terminal
    reconnected. Doing the rollover in the background also queues ``UNBLOCK``
    immediately, so the executor is ready on its next poll instead of after
    its next report.
    """
    while True:
        try:
            for acc in list(accounts.values()):
                maybe_reset_day(acc)
        except Exception as exc:  # one bad account must not stop the clock
            print(f"(daily reset loop error: {exc})")
        await asyncio.sleep(30)


async def watchdog_loop():
    """Warns if an account's EA stops reporting — closed terminal, dropped connection, etc."""
    stale_alerted: set[str] = set()
    while True:
        await asyncio.sleep(30)
        now = time.time()
        for login, acc in accounts.items():
            last_ts = float(acc.last_report.get("_received_at", 0)) if acc.last_report else 0
            if not last_ts:
                continue
            stale = (now - last_ts) > STALE_REPORT_SECONDS
            if stale and login not in stale_alerted:
                stale_alerted.add(login)
                target = (
                    "check the cTrader connector service is still running and authenticated"
                    if acc.platform == "ctrader"
                    else "check the MT5 terminal/EA is still running and connected"
                )
                await send_alert(
                    f"**[{login}]** No report received in over {STALE_REPORT_SECONDS}s — {target}."
                )
            elif not stale and login in stale_alerted:
                stale_alerted.discard(login)
                await send_alert(f"**[{login}]** Reporting again — connection recovered.")


# ---------------- FastAPI endpoints (EA talks to these) ----------------

@app.post("/report")
async def report(request: Request):
    data = parse_form(await request.body())
    login = data.get("account", "")
    if not bridge_token_ok(data.get("token"), login):
        return PlainTextResponse("unauthorized", status_code=401)
    acc = bridge_account(login)
    if acc is None:
        return PlainTextResponse("unknown account", status_code=410)
    acc.last_report_ts = time.time()
    maybe_reset_day(acc)
    data["_received_at"] = str(time.time())
    acc.last_report = data
    acc.queue.extend(evaluate(acc.rule_config, acc.rule_state, data))

    # Self-heal: if our persisted count says this account should still be
    # blocked today but the EA's own state says it isn't (e.g. it just
    # restarted and lost its in-memory tradingBlocked flag), push the loss-limit
    # command again. It blocks new trades, closes losers and moves winners to
    # break-even, so resending it never throws away profit. Idempotent on the
    # EA/connector side — safe even if it is already blocked.
    if acc.daily_loss_count >= MAX_LOSSES_PER_DAY and data.get("blocked") != "1":
        acc.queue.append("CLOSE_LOSERS_BE")

    _record_equity_snapshot(acc, data)

    persist_account(acc)
    copy_on_report(acc, data)
    copy_on_slave_report(acc, data)
    return PlainTextResponse("ok")


# ---------------- candle cache (fed by the EA / cTrader connector) ----------------

# (login, SYMBOL, TIMEFRAME) -> (received_at, [bars])
CANDLE_CACHE: dict[tuple[str, str, str], tuple[float, list[dict]]] = {}
# (login, SYMBOL, TIMEFRAME) -> last time we asked the terminal for fresh bars
CANDLE_LAST_REQUEST: dict[tuple[str, str, str], float] = {}
CANDLE_MAX_AGE = 25.0        # serve cached bars younger than this without asking
CANDLE_REQUEST_COOLDOWN = 5.0  # never queue the same CANDLES command more often


@app.post("/candles")
async def candles_report(request: Request):
    """Receive a bar batch from the MT5 EA or the cTrader connector.

    Body: token, account, symbol, timeframe, bars
    (``time,open,high,low,close,volume`` chunks separated by ``;``).
    """
    data = parse_form(await request.body())
    login = data.get("account", "")
    if not bridge_token_ok(data.get("token"), login):
        return PlainTextResponse("unauthorized", status_code=401)
    acc = bridge_account(login)
    if acc is None:
        return PlainTextResponse("unknown account", status_code=410)

    symbol = (data.get("symbol") or "").strip().upper()
    timeframe = (data.get("timeframe") or "M15").strip().upper()
    if not symbol or not timeframe:
        return PlainTextResponse("missing symbol/timeframe", status_code=400)

    bars: list[dict] = []
    for chunk in (data.get("bars") or "").split(";"):
        parts = chunk.split(",")
        if len(parts) < 5:
            continue
        try:
            bars.append({
                "time": int(float(parts[0])),
                "open": float(parts[1]),
                "high": float(parts[2]),
                "low": float(parts[3]),
                "close": float(parts[4]),
                "volume": int(float(parts[5])) if len(parts) > 5 and parts[5] else 0,
            })
        except (TypeError, ValueError):
            continue

    if bars:
        bars.sort(key=lambda b: b["time"])
        key = (login, symbol, timeframe)
        previous = CANDLE_CACHE.get(key)
        if previous:
            # cTrader occasionally answers with a short batch (for example only
            # the newest few bars) after a rate-limit retry. Merging by bar time
            # keeps the longer history instead of truncating the cache, while
            # still letting a fresh batch correct the OHLC of the same bar.
            merged = {b["time"]: b for b in previous[1]}
            merged.update({b["time"]: b for b in bars})
            bars = [merged[t] for t in sorted(merged)]
            if len(bars) > 1000:
                bars = bars[-1000:]
        CANDLE_CACHE[key] = (time.time(), bars)
        return PlainTextResponse("ok", headers={"X-Candle-Count": str(len(bars))})
    return PlainTextResponse("no bars", status_code=400)


@app.get("/health")
async def health():
    """Liveness/readiness probe for uptime monitors (Kubernetes, systemd watchdog, etc.)."""
    return {"status": "ok"}


# ---------------- secure OAuth pages ----------------

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
}


def _setup_page(html_text: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(html_text, status_code=status_code, headers=_SECURITY_HEADERS)


# --- Mobile API helpers ---

def _mobile_auth_or_401(request: Request):
    """Return auth token if valid, else raise 401."""
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    else:
        token = request.headers.get("X-Mobile-Token", "")
    if not MOBILE_API_TOKEN or not secrets.compare_digest(token, MOBILE_API_TOKEN):
        raise ValueError("Invalid token")
    return token


def _record_equity_snapshot(acc: AccountState, data: dict):
    """Store equity/balance on each report (throttled)."""
    now = time.time()
    last = getattr(acc, "_equity_ts", 0)
    if now - last < 60:
        return
    acc._equity_ts = now
    equity = float(data.get("equity", 0) or 0)
    balance = float(data.get("balance", 0) or 0)
    db.insert_equity_snapshot(acc.login, now, equity, balance)


@app.get("/commands")
async def commands(token: str = "", account: str = ""):
    if not bridge_token_ok(token, account):
        return PlainTextResponse("unauthorized", status_code=401)
    acc = bridge_account(account)
    if acc is None:
        return PlainTextResponse("unknown account", status_code=410)
    pending, acc.queue = acc.queue, []
    # Always send the enabled symbol list and account limits so the EA knows
    # which quotes to report and can size/adopt manual pending orders with
    # the same hardcoded risk rules. The EA ignores unchanged symbols, so the
    # cost of repeating these on every poll is negligible.
    lines = [
        f"SYMBOLS {','.join(acc.symbols)}",
        f"RISK {acc.risk_pct or 0}",
        f"MAXPOS {MAX_OPEN_POSITIONS}",
        f"RRR {RISK_REWARD_RATIO}",
    ]
    if acc.platform == "mt5":
        # A copy master must leave manual market positions open so they can be
        # reported and copied. Every other account keeps the auto-close rule.
        lines.append(
            f"COPYMASTER {1 if COPY_ENABLED and acc.login == COPY_MASTER else 0}"
        )
    lines.extend(pending)
    return PlainTextResponse("\n".join(lines))


REASON_LABELS = {"SL": "Hit Stop Loss", "TP": "Hit Take Profit",
                  "EA": "Closed by Bot", "MANUAL": "Closed Manually"}


@app.post("/event")
async def event(request: Request):
    data = parse_form(await request.body())
    login = data.get("account", "")
    if not bridge_token_ok(data.get("token"), login):
        return PlainTextResponse("unauthorized", status_code=401)
    message = data.get("message", "")
    acc = bridge_account(login)
    if acc is None:
        return PlainTextResponse("unknown account", status_code=410)
    maybe_reset_day(acc)

    parts = _event_parts(message)
    now_evt = time.time()
    acc.recent_events.append((now_evt, message))
    if len(acc.recent_events) > 80:
        acc.recent_events = acc.recent_events[-80:]

    if parts and parts[0] == "SYMBOL_UNAVAILABLE" and len(parts) >= 2:
        drop_account_symbol(acc, parts[1], "the broker does not offer that symbol")
        return PlainTextResponse("ok")

    copy_on_master_event(acc, parts)
    copy_on_slave_event(acc, parts)

    if (parts and parts[0] == "ORDER_REJECTED" and len(parts) >= 3
            and "symbol_unavailable" in parts[2:]):
        drop_account_symbol(acc, parts[1], "the broker rejected it as unavailable")
    if parts and parts[0] == "TRADE_CLOSED" and len(parts) >= 6:
        _, symbol, ticket, reason, volume, profit = parts[:6]
        profit_val = float(profit)
        now_ts = time.time()

        # The EA appends the real MT5 close time (UTC Unix seconds) as an
        # optional 7th token. Older EAs don't send it, so fall back to receipt
        # time. Using the deal time keeps history/replay timestamps accurate.
        try:
            close_ts = float(parts[6]) if len(parts) >= 7 else now_ts
        except (TypeError, ValueError):
            close_ts = now_ts
        if close_ts <= 0 or close_ts > now_ts + 300:  # garbage/future clock skew
            close_ts = now_ts

        # Backend-side dedup, defense-in-depth against the EA ever sending the
        # same close twice (e.g. mid-close restart). A replay from the EA's
        # startup reconciliation is expected and must be swallowed here.
        last_seen = acc.recent_closed_tickets.get(ticket)
        acc.recent_closed_tickets = {t: t_ts for t, t_ts in acc.recent_closed_tickets.items() if now_ts - t_ts < 300}
        if last_seen is not None and now_ts - last_seen < 30:
            return PlainTextResponse("duplicate ignored")
        if db.trade_exists(login, ticket):
            acc.recent_closed_tickets[ticket] = now_ts
            return PlainTextResponse("duplicate ignored")
        acc.recent_closed_tickets[ticket] = now_ts

        if not db.insert_trade(login, close_ts, symbol, ticket, reason, volume, profit_val):
            return PlainTextResponse("duplicate ignored")
        acc.trade_log.append({
            "time": close_ts, "symbol": symbol, "ticket": ticket,
            "reason": reason, "volume": volume, "profit": profit_val,
        })

        # Alert only for fresh closes. A reconciliation replay of an old close
        # backfills history silently instead of pinging Discord days later.
        label = REASON_LABELS.get(reason, reason)
        if now_ts - close_ts <= 86400:
            await send_alert(
                f"**[{login}]** Trade closed — {symbol}\n"
                f"{label} | P/L: {profit_val:.2f}\n"
                f"Ticket number: `#{ticket}`"
            )

        # Every losing trade counts, no matter who closed it (SL, TP-negative,
        # manual, or bot-forced) — only the alert is deduped so hitting the
        # limit doesn't spam a new "blocked" message on every loss after it.
        # A replayed close only counts if it actually happened in the current
        # trading day; otherwise backfilling old history would instantly block
        # the account.
        close_day = trading_day_str(close_ts)
        if profit_val < 0 and close_day == today_str():
            acc.last_loss_time = close_ts
            acc.daily_loss_count += 1
            if acc.daily_loss_count >= MAX_LOSSES_PER_DAY and not acc.loss_limit_alerted:
                acc.loss_limit_alerted = True
                # Block new entries, close only the positions that are still
                # losing, and move every profitable position's stop to entry.
                acc.queue.append("CLOSE_LOSERS_BE")
                await send_alert(
                    f"**[{login}]** Hit {MAX_LOSSES_PER_DAY} losses for the day — "
                    f"trading blocked until the next market close (5 PM New York).\n"
                    f"Losing trades closed; profitable trades moved to break-even."
                )
        persist_account(acc)
        return PlainTextResponse("ok")

    if parts and parts[0] == "PENDING_PLACED":
        fields = {}
        for token in parts[1:]:
            if "=" in token:
                key, value = token.split("=", 1)
                fields[key] = value
        order_type = fields.get("type", "PENDING")
        sym = fields.get("symbol", "")
        entry = fields.get("entry", "—")
        sl = fields.get("sl", "—")
        tp = fields.get("tp", "—")
        lots = fields.get("lots", "—")
        risk = fields.get("risk", "")
        ticket = fields.get("ticket", "")
        label = order_type.replace("_", " ").title()
        lines = [
            f"**[{login}]** New {label} — {sym}",
            f"Entry: {entry} | SL: {sl} | TP: {tp}",
            f"Lot: {lots}" + (f" | Risk: {risk}%" if risk else ""),
        ]
        if ticket and ticket != "0":
            lines.append(f"Ticket: `#{ticket}`")
        await send_alert("\n".join(lines))
        return PlainTextResponse("ok")

    # Every other event type (POSITION_OPENED, PENDING_TRIGGERED,
    # ORDER_REJECTED, etc.) is just forwarded as-is.
    await send_alert(f"**[{login}]** {message}")
    return PlainTextResponse("ok")


# ---------------- cTrader OAuth + connector API ----------------

_CTRADER_REFRESH_LOCKS: dict[int, asyncio.Lock] = {}
_CTRADER_ACCOUNT_TYPE = {0: "HEDGED", 1: "NETTED", 2: "SPREAD_BETTING"}


class GrantAuthError(RuntimeError):
    pass


class GrantTransientError(RuntimeError):
    pass


def _grant_lock(grant_id: int) -> asyncio.Lock:
    lock = _CTRADER_REFRESH_LOCKS.get(grant_id)
    if lock is None:
        lock = asyncio.Lock()
        _CTRADER_REFRESH_LOCKS[grant_id] = lock
    return lock


async def _grant_access_token(grant: dict) -> str:
    """Return a usable access token, refreshing and persisting rotation in place."""
    if grant.get("status") == "revoked":
        raise GrantAuthError("This cTrader connection has been revoked.")
    try:
        access = provisioning.decrypt_text(grant.get("access_token_enc") or "")
        refresh_token = provisioning.decrypt_text(grant.get("refresh_token_enc") or "")
    except Exception:
        raise GrantAuthError("Stored cTrader credentials could not be decrypted.") from None

    expires_at = float(grant.get("access_expires_at") or 0)
    if access and expires_at > time.time() + 3600:
        return access

    async with _grant_lock(int(grant["id"])):
        # Another request may have refreshed while we waited for the lock.
        fresh = db.get_ctrader_grant(int(grant["id"]))
        if not fresh:
            raise GrantAuthError("This cTrader connection no longer exists.")
        if fresh.get("status") == "revoked":
            raise GrantAuthError("This cTrader connection has been revoked.")
        if (fresh.get("access_token_enc") != grant.get("access_token_enc")
                and float(fresh.get("access_expires_at") or 0) > time.time() + 3600):
            return provisioning.decrypt_text(fresh["access_token_enc"])

        try:
            refresh_token = provisioning.decrypt_text(fresh.get("refresh_token_enc") or "")
            tokens = await asyncio.to_thread(ctrader_oauth.refresh, refresh_token)
        except ctrader_oauth.OAuthTransientError as exc:
            # A network blip must not force the owner through OAuth again.
            raise GrantTransientError(str(exc)[:500]) from None
        except Exception as exc:
            message = str(exc)[:500]
            db.update_ctrader_grant_status(int(grant["id"]), "reauth", message)
            db.enqueue_notification(
                f"**cTrader connection needs reauthorization.** Run `/addctrader` again.\n"
                f"Reason: {message}"
            )
            raise GrantAuthError(message) from None

        db.update_ctrader_grant_tokens(
            int(grant["id"]),
            provisioning.encrypt_text(tokens["access_token"]),
            provisioning.encrypt_text(tokens["refresh_token"]),
            time.time() + tokens["expires_in"],
        )
        return tokens["access_token"]


def _ctrader_page(html_text: str, status_code: int = 200) -> HTMLResponse:
    """Render a callback page and always clear the connect marker cookie."""
    response = _setup_page(html_text, status_code)
    response.delete_cookie(CTRADER_COOKIE, path="/ctrader")
    return response


# ---------------- MT5 one-time setup links ----------------
#
# /addaccount creates a short-lived link. The password is submitted on this
# HTTPS page, encrypted into a provisioning job, used once by the root watcher,
# then removed from start.ini. It is never stored in SQLite in plaintext and
# never appears in Discord or the access log (the token is a ?token= query
# parameter, which the uvicorn filter redacts).


def _mt5_setup_row(token: str, *, allow_used: bool = False,
                   allow_expired: bool = False):
    if not token:
        return None
    row = db.get_mt5_setup_token(provisioning.sha256_hex(token))
    if not row:
        return None
    if not allow_used and row.get("used"):
        return None
    if not allow_expired and float(row.get("expires_ts") or 0) < time.time():
        return None
    return row


def _mt5_setup_expired_page(message: str) -> HTMLResponse:
    return _setup_page(provisioning.mt5_setup_status_html(
        "Link expired", message, ok=False,
    ), 410)


def _mt5_setup_form_page(login: str, server: str, error: str = "",
                         broker_url: str = "") -> HTMLResponse:
    return _setup_page(provisioning.mt5_setup_form_html(
        login, server, error=error, broker_url=broker_url,
    ))


def _mt5_account_live(acc: AccountState) -> bool:
    return (
        acc.instance_status == "running"
        and time.time() - float(acc.last_report_ts or 0) < 300
    )


@app.get("/mt5/setup")
async def mt5_setup_page(token: str = ""):
    row = _mt5_setup_row(token)
    if row is None:
        return _mt5_setup_expired_page(
            "This setup link has already been used or has expired. Run "
            "<code>/addaccount</code> again in Discord to get a new one."
        )
    acc = accounts.get(str(row["login"]))
    if acc is None or acc.phase is None or acc.platform != "mt5":
        return _mt5_setup_expired_page(
            "This account is no longer registered. Run <code>/addaccount</code> "
            "again in Discord to get a new link."
        )
    if _mt5_account_live(acc):
        return _setup_page(provisioning.mt5_setup_status_html(
            "Account already connected",
            f"MT5 <strong>{html.escape(acc.login)}</strong> is already running "
            "and reporting. This setup link is no longer needed.",
        ))
    return _mt5_setup_form_page(acc.login, acc.server or "")


@app.post("/mt5/setup")
async def mt5_setup_submit(request: Request):
    data = parse_form(await request.body())
    token = request.query_params.get("token", "")
    row = _mt5_setup_row(token)
    if row is None:
        return _mt5_setup_expired_page(
            "This setup link has already been used or has expired. Run "
            "<code>/addaccount</code> again in Discord to get a new one."
        )
    login = str(row["login"])
    acc = accounts.get(login)
    if acc is None or acc.phase is None or acc.platform != "mt5":
        return _mt5_setup_expired_page(
            "This account is no longer registered. Run <code>/addaccount</code> "
            "again in Discord to get a new link."
        )
    if _mt5_account_live(acc):
        return _setup_page(provisioning.mt5_setup_status_html(
            "Account already connected",
            f"MT5 <strong>{html.escape(login)}</strong> is already running and "
            "reporting. This setup link was not used.",
        ))

    server = str(data.get("server") or "").strip()
    password = str(data.get("password") or "")
    broker_url = str(data.get("broker_url") or "").strip()
    try:
        server = mt5_provisioning.validate_server(server)
        password = mt5_provisioning.validate_password(password)
        broker_url = mt5_provisioning.validate_broker_url(broker_url)
    except ValueError as exc:
        return _mt5_setup_form_page(
            login, server or acc.server or "", str(exc), broker_url,
        )

    bridge_token = provisioning.new_secret()
    try:
        payload_enc = provisioning.encrypt_json({
            "password": password,
            "server": server,
            "broker_url": broker_url,
            "bridge_token": bridge_token,
            "suffix": acc.suffix or "0",
        })
    except provisioning.ProvisioningError:
        return _setup_page(provisioning.mt5_setup_status_html(
            "Setup unavailable",
            "The backend cannot encrypt provisioning jobs. Check "
            "<code>CREDENTIAL_KEY</code> on the VPS and try again.",
            ok=False,
        ), 503)

    job_id = db.create_provision_job(login, "mt5_login", payload_enc)
    # One-time use: only the first POST that consumes the token may create a
    # job. If another tab won the race, discard the job we just queued.
    if db.consume_mt5_setup_token(provisioning.sha256_hex(token)) is None:
        db.complete_provision_job(job_id, "error", error="setup link already used")
        return _mt5_setup_expired_page(
            "This setup link was already used. Run <code>/addaccount</code> "
            "again in Discord to get a new one."
        )
    db.attach_mt5_setup_job(provisioning.sha256_hex(token), job_id)
    db.enqueue_notification(
        f"**MT5 `{login}` provisioning started:** the VPS is creating an "
        "isolated terminal and logging in now. I'll post again when it reports "
        "or fails."
    )
    token_hash = provisioning.hash_bridge_token(bridge_token)
    display_name = mt5_provisioning.mt5_display_name(login, server)
    db.update_account_provision(
        login,
        server=server,
        bridge_token_hash=token_hash,
        instance_status="queued",
        instance_dir=f"/opt/guardrails/mt5/{login}",
        provision_error="",
        display_name=display_name,
    )
    acc.server = server
    acc.display_name = display_name
    acc.bridge_token_hash = token_hash
    acc.instance_status = "queued"
    acc.instance_dir = f"/opt/guardrails/mt5/{login}"
    acc.provision_error = ""
    return RedirectResponse(
        "/mt5/setup/status?" + urlencode({"token": token}), status_code=303
    )


@app.get("/mt5/setup/status")
async def mt5_setup_status(token: str = ""):
    row = _mt5_setup_row(token, allow_used=True, allow_expired=True)
    if row is None:
        return _mt5_setup_expired_page(
            "This setup link is unknown. Run <code>/addaccount</code> again in "
            "Discord to get a new one."
        )
    job_id = int(row.get("job_id") or 0)
    job = db.get_provision_job(job_id) if job_id else None
    if job is None:
        job = db.get_latest_provision_job(str(row["login"]))
    login = html.escape(str(row["login"]))
    if job is None:
        return _setup_page(provisioning.mt5_setup_status_html(
            "Waiting for credentials",
            f"Open the setup link and enter the MT5 password for <strong>{login}</strong>.",
            refresh_seconds=5,
        ))
    status = str(job.get("status") or "")
    if status == "done":
        return _setup_page(provisioning.mt5_setup_status_html(
            "Account connected",
            f"MT5 <strong>{login}</strong> is running and reporting to GuardRails.",
        ))
    if status == "error":
        error = html.escape(str(job.get("error") or "provisioning failed"))
        return _setup_page(provisioning.mt5_setup_status_html(
            "Setup failed",
            f"MT5 <strong>{login}</strong> could not be started: {error}. "
            "Run <code>/addaccount</code> again to retry.",
            ok=False,
        ), 502)
    return _setup_page(provisioning.mt5_setup_status_html(
        "Provisioning",
        f"Starting MT5 <strong>{login}</strong> and waiting for its first "
        "report. This can take a few minutes.",
        refresh_seconds=5,
    ))


@app.get("/ctrader/connect/{token}")
async def ctrader_connect(token: str):
    token_hash = provisioning.sha256_hex(token)
    row = db.get_ctrader_connect_token(token_hash)
    if not row or row["used"] or float(row["expires_ts"]) < time.time():
        return _setup_page(provisioning.message_html(
            "Link expired",
            "This cTrader link has already been used or has expired. Run "
            "<code>/addctrader</code> again in Discord to get a new one.",
            ok=False,
        ), 410)
    try:
        target = ctrader_oauth.authorization_url(token)
    except ctrader_oauth.OAuthError as exc:
        return _setup_page(provisioning.message_html(
            "cTrader is not configured",
            html.escape(str(exc)),
            ok=False,
        ), 503)
    response = RedirectResponse(target, status_code=302)
    # cTrader does not document an OAuth ``state`` parameter, so the callback
    # cannot rely on getting the one-time link back. Carry the (already
    # hashed) token in a short-lived HttpOnly cookie on our own origin; the
    # callback prefers an echoed ``state`` when cTrader provides one.
    response.set_cookie(
        CTRADER_COOKIE,
        token_hash,
        max_age=int(max(0.0, float(row["expires_ts"]) - time.time())),
        path="/ctrader",
        httponly=True,
        samesite="lax",
        secure=provisioning.PUBLIC_BASE_URL.startswith("https://"),
    )
    return response


def _usable_connect_row(row) -> bool:
    if not row or row.get("used"):
        return False
    return float(row.get("expires_ts") or 0) >= time.time()


@app.get("/ctrader/callback")
async def ctrader_callback(request: Request):
    error = request.query_params.get("error")
    state = request.query_params.get("state", "")
    candidates = []
    if state:
        candidates.append(db.get_ctrader_connect_token(provisioning.sha256_hex(state)))
    # cTrader omits ``state`` in its documented authorize URL. The marker
    # cookie set by /ctrader/connect identifies the link in that case.
    cookie_hash = request.cookies.get(CTRADER_COOKIE) or ""
    if cookie_hash:
        candidates.append(db.get_ctrader_connect_token(cookie_hash))
    row = next((item for item in candidates if _usable_connect_row(item)), None)
    if row is None:
        # Last resort: accept the only pending link. This is unambiguous and
        # lets a browser without the cookie complete the flow; two outstanding
        # links are refused instead of risking the wrong phase/risk settings.
        row = db.get_single_ctrader_connect_token()
    if row is None:
        return _ctrader_page(provisioning.message_html(
            "Link expired",
            "This cTrader link has already been used or has expired. Run "
            "<code>/addctrader</code> again in Discord to get a new one.",
            ok=False,
        ), 410)
    if error:
        db.consume_ctrader_connect_token(row["token_hash"])
        return _ctrader_page(provisioning.message_html(
            "cTrader authorization cancelled",
            f"cTrader returned <code>{html.escape(str(error))}</code>. Run "
            "<code>/addctrader</code> again when you are ready.",
            ok=False,
        ), 400)

    code = request.query_params.get("code", "")
    if not code:
        return _ctrader_page(provisioning.message_html(
            "No authorization code",
            "cTrader did not return an authorization code. Run "
            "<code>/addctrader</code> again.",
            ok=False,
        ), 400)

    try:
        tokens = await asyncio.to_thread(ctrader_oauth.exchange_code, code)
    except ctrader_oauth.OAuthError as exc:
        print(f"cTrader token exchange failed: {exc}")
        return _ctrader_page(provisioning.message_html(
            "cTrader connection failed",
            "The authorization code could not be exchanged for tokens. This is "
            "usually a redirect URI or client credential mismatch. Check the "
            "backend log and run <code>/addctrader</code> again.",
            ok=False,
        ), 502)

    # Consume only after a successful exchange so a bogus callback cannot burn
    # the owner's pending link.
    row = db.consume_ctrader_connect_token(row["token_hash"])
    if row is None:
        return _ctrader_page(provisioning.message_html(
            "Link expired",
            "This cTrader link was already used. Run <code>/addctrader</code> "
            "again in Discord to get a new one.",
            ok=False,
        ), 410)

    grant_id = db.create_ctrader_grant(
        discord_user=str(row.get("discord_user") or ""),
        phase=str(row.get("phase") or ""),
        risk_pct=float(row.get("risk_pct") or 0),
        environment="demo",
        access_token_enc=provisioning.encrypt_text(tokens["access_token"]),
        refresh_token_enc=provisioning.encrypt_text(tokens["refresh_token"]),
        access_expires_at=time.time() + tokens["expires_in"],
    )
    db.enqueue_notification(
        "**cTrader connected.** The connector is discovering your demo and live "
        "account(s). You'll get another message when they are ready."
    )
    return _ctrader_page(provisioning.message_html(
        "cTrader connected",
        "GuardRails now has an encrypted Open API grant. The VPS connector will "
        "discover your demo and live trading account(s) and enable them "
        "automatically. Live accounts use real money. You can close this tab.",
        ok=True,
    ))


@app.get("/ctrader/grants")
async def ctrader_grants(request: Request):
    if not _connector_auth(request):
        return PlainTextResponse("unauthorized", status_code=401)
    grants = db.list_ctrader_grants(
        statuses=("pending", "active", "reauth", "error", "no_accounts", "no_demo_accounts")
    )
    return JSONResponse({
        "grants": [
            {
                "id": int(g["id"]),
                "status": g.get("status") or "pending",
                "environment": g.get("environment") or "demo",
                "error": g.get("error") or "",
                "created_ts": float(g.get("created_ts") or 0),
                "updated_ts": float(g.get("updated_ts") or 0),
            }
            for g in grants
        ]
    })


@app.get("/ctrader/grants/{grant_id}/session")
async def ctrader_grant_session(grant_id: int, request: Request):
    if not _connector_auth(request):
        return PlainTextResponse("unauthorized", status_code=401)
    grant = db.get_ctrader_grant(grant_id)
    if not grant:
        return JSONResponse({"error": "grant_not_found"}, status_code=404)
    try:
        access_token = await _grant_access_token(grant)
    except GrantAuthError as exc:
        return JSONResponse({"error": "reauth_required", "detail": str(exc)}, status_code=409)
    except GrantTransientError as exc:
        return JSONResponse(
            {"error": "temporarily_unavailable", "detail": str(exc)}, status_code=503
        )
    return JSONResponse({
        "grant_id": grant_id,
        "environment": grant.get("environment") or "demo",
        "access_token": access_token,
        "expires_at": float(db.get_ctrader_grant(grant_id).get("access_expires_at") or 0),
    })


@app.post("/ctrader/grants/{grant_id}/accounts")
async def ctrader_grant_accounts(grant_id: int, request: Request):
    if not _connector_auth(request):
        return PlainTextResponse("unauthorized", status_code=401)
    grant = db.get_ctrader_grant(grant_id)
    if not grant:
        return JSONResponse({"error": "grant_not_found"}, status_code=404)
    if grant.get("status") == "revoked":
        return JSONResponse({"error": "grant_revoked"}, status_code=410)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    items = body.get("accounts") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return JSONResponse({"error": "accounts_list_required"}, status_code=400)

    registered: list[str] = []
    skipped: list[dict] = []
    added: list[str] = []
    previous_grants: set[int] = set()
    for item in items[:50]:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("ctid_trader_account_id") or "").strip()
        if not raw_id.isdigit() or int(raw_id) <= 0:
            skipped.append({"ctid_trader_account_id": raw_id, "reason": "invalid_id"})
            continue
        is_live = bool(item.get("is_live"))
        environment = "live" if is_live else "demo"

        external_id = raw_id
        login = f"ctrader:{external_id}"
        account_type = _CTRADER_ACCOUNT_TYPE.get(item.get("account_type"), "")
        display_name = str(item.get("display_name") or "").strip()
        if not display_name:
            broker = str(item.get("broker_name") or "").strip() or "cTrader"
            trader_login = str(item.get("trader_login") or "").strip()
            display_name = f"{broker} · {trader_login}" if trader_login else broker

        acc = accounts.get(login)
        is_new = acc is None
        reassigned = False
        if not is_new and acc.grant_id and int(acc.grant_id) != grant_id:
            if int(acc.grant_id) > grant_id:
                # A newer OAuth grant already owns this account. Do not let an
                # older grant that is still in discovery steal it back.
                skipped.append({
                    "ctid_trader_account_id": external_id,
                    "reason": "owned_by_newer_grant",
                })
                continue
            previous_grants.add(int(acc.grant_id))
            reassigned = True
        if is_new:
            acc = AccountState(login=login)
            acc.platform = "ctrader"
            acc.external_id = external_id
            acc.phase = grant.get("phase") or "challenge"
            acc.risk_pct = risk_pct_for_phase(acc.phase) or CHALLENGE_RISK_PCT
            acc.suffix = "0"
            acc.instance_status = "external"
            acc.symbols = list(DEFAULT_SYMBOLS)
            accounts[login] = acc
        acc.platform = "ctrader"
        acc.external_id = external_id
        acc.display_name = display_name
        acc.account_environment = environment
        acc.account_type = account_type
        acc.grant_id = grant_id
        acc.server = str(item.get("broker_name") or "").strip()
        if is_new or reassigned:
            # A new OAuth grant is the reconnect path, so let /addctrader's
            # phase apply to accounts that moved to it. Risk is always fixed
            # by the phase, never by a stored grant value.
            acc.phase = grant.get("phase") or acc.phase or "challenge"
            acc.risk_pct = risk_pct_for_phase(acc.phase) or acc.risk_pct or CHALLENGE_RISK_PCT
        if is_new:
            db.add_symbols(login, acc.symbols)
        persist_account(acc)
        registered.append(login)
        if is_new:
            added.append(login)
            live_warning = (
                "\n⚠️ **This is a REAL-MONEY account.** GuardRails will manage it "
                "with the fixed phase risk."
                if is_live else ""
            )
            db.enqueue_notification(
                f"**cTrader {environment} account connected:** `{login}` — {display_name}"
                f"{' (' + account_type + ')' if account_type else ''}\n"
                f"Phase: {acc.phase} · Risk: {acc.risk_pct}% · Symbols: {', '.join(acc.symbols)}"
                + live_warning
                + ("\n⚠️ This is a NETTED account; manual-trade parity will be disabled."
                   if account_type == "NETTED" else "")
            )

    for old_id in previous_grants:
        # Reconnecting through /addctrader creates a new grant. Once its
        # accounts have moved, forget the superseded grant so its discovery
        # cannot compete for the same cTID.
        if db.revoke_ctrader_grant_if_empty(old_id):
            print(f"cTrader: revoked superseded grant {old_id}")

    current = db.get_ctrader_grant(grant_id)
    if current and current.get("status") == "revoked":
        # A racing request must not resurrect a grant the owner just removed.
        return JSONResponse({"registered": registered, "added": added, "skipped": skipped})
    if (not registered
            and any(s.get("reason") == "owned_by_newer_grant" for s in skipped)
            and not db.get_ctrader_accounts_for_grant(grant_id)):
        # This grant was superseded by a newer /addctrader connection and no
        # longer owns any account; stop its discovery loop for good.
        if db.revoke_ctrader_grant_if_empty(grant_id):
            print(f"cTrader: revoked superseded grant {grant_id}")
            return JSONResponse({"registered": registered, "added": added, "skipped": skipped})
    if registered:
        # Idempotent activation: a crash after registering accounts but before
        # flipping the grant left it ``pending`` and discovery retried every
        # tick forever. Any usable account means the connection is active.
        if not current or current.get("status") != "active":
            db.update_ctrader_grant_status(grant_id, "active", "")
    elif current and current.get("status") == "pending":
        db.update_ctrader_grant_status(grant_id, "no_accounts", "")
        db.enqueue_notification(
            "**cTrader connection returned no usable accounts.** Check that "
            "the cTID has a demo or live trading account and run `/addctrader` again."
        )
    return JSONResponse({"registered": registered, "added": added, "skipped": skipped})


@app.post("/ctrader/grants/{grant_id}/status")
async def ctrader_grant_status(grant_id: int, request: Request):
    if not _connector_auth(request):
        return PlainTextResponse("unauthorized", status_code=401)
    grant = db.get_ctrader_grant(grant_id)
    if not grant:
        return JSONResponse({"error": "grant_not_found"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    status = str((body or {}).get("status") or "").strip()
    if status not in ("active", "error", "reauth", "no_accounts", "no_demo_accounts"):
        return JSONResponse({"error": "invalid_status"}, status_code=400)
    error = str((body or {}).get("error") or "")[:500]
    previous = grant.get("status")
    db.update_ctrader_grant_status(grant_id, status, error)
    if status in ("error", "reauth") and previous != status:
        db.enqueue_notification(
            f"**cTrader connector problem** (grant {grant_id}): {error or status}"
        )
    return JSONResponse({"ok": True})


@app.get("/ctrader/accounts")
async def ctrader_accounts(request: Request):
    if not _connector_auth(request):
        return PlainTextResponse("unauthorized", status_code=401)
    rows = db.list_ctrader_accounts()
    return JSONResponse({
        "accounts": [
            {
                "login": row["login"],
                "external_id": row.get("external_id") or "",
                "grant_id": int(row.get("grant_id") or 0),
                "environment": row.get("account_environment") or "demo",
                "account_type": row.get("account_type") or "",
                "display_name": row.get("display_name") or "",
                "phase": row.get("phase"),
                "risk_pct": row.get("risk_pct"),
                "symbols": db.load_symbols(row["login"]),
                "last_report_ts": float(row.get("last_report_ts") or 0),
            }
            for row in rows
        ]
    })


@app.post("/ctrader/history")
async def ctrader_history(request: Request):
    """Import broker-side closed deals for display only.

    These rows never enter the ``trades`` table, so they cannot affect daily
    loss counts, block state, or any GuardRails risk rule.
    """
    if not _connector_auth(request):
        return PlainTextResponse("unauthorized", status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    account = str(body.get("account") or "").strip()
    acc = accounts.get(account)
    if acc is None or acc.platform != "ctrader":
        return JSONResponse({"error": "unknown_account"}, status_code=404)
    items = body.get("trades")
    if not isinstance(items, list):
        return JSONResponse({"error": "trades_list_required"}, status_code=400)

    now = time.time()
    rows = []
    for item in items[:500]:
        if not isinstance(item, dict):
            continue
        deal_id = str(item.get("deal_id") or "").strip()
        if not deal_id or len(deal_id) > 64:
            continue
        try:
            close_ts = float(item.get("time") or 0)
        except (TypeError, ValueError):
            close_ts = 0
        if close_ts <= 0 or close_ts > now + 300:
            continue
        try:
            profit = float(item.get("profit") or 0)
        except (TypeError, ValueError):
            profit = 0.0
        rows.append({
            "deal_id": deal_id,
            "position_id": str(item.get("position_id") or "")[:64],
            "time": close_ts,
            "symbol": str(item.get("symbol") or "")[:32],
            "side": str(item.get("side") or "")[:16],
            "volume": str(item.get("volume") or "")[:32],
            "profit": profit,
            "source": "broker_bot" if str(item.get("origin") or "") == "bot" else "broker",
        })
    inserted = db.upsert_broker_trades(account, rows)
    if inserted:
        logging.getLogger("guardrails").info(
            "cTrader history %s: %d broker deal(s) added or corrected", account, inserted
        )
    return JSONResponse({"ok": True, "inserted": inserted})


@app.post("/mt5/history")
async def mt5_history_import(request: Request):
    """Import MT5 closed deals for display only.

    The EA posts a compact snapshot of every closing deal (manual and bot) from
    ``HistorySelect``. Rows go to ``broker_trades`` and never enter the
    risk-managed ``trades`` table, so they cannot affect loss limits or
    blocking.
    """
    data = parse_form(await request.body())
    login = data.get("account", "")
    if not bridge_token_ok(data.get("token"), login):
        return PlainTextResponse("unauthorized", status_code=401)
    acc = bridge_account(login)
    if acc is None:
        return PlainTextResponse("unknown account", status_code=410)
    if acc.platform != "mt5":
        return PlainTextResponse("not an MT5 account", status_code=400)
    rows = mt5_history.parse_deals(data.get("deals", ""))
    inserted = db.upsert_broker_trades(login, rows)
    if inserted:
        logging.getLogger("guardrails").info(
            "MT5 history %s: %d broker deal(s) added or corrected", login, inserted
        )
    return JSONResponse({
        "ok": True,
        "received": len(rows),
        "inserted": inserted,
    })


# ---------------- Mobile PWA API ----------------

def _mobile_auth(request: Request) -> bool:
    """Validate the mobile API token. Returns True if authorized, False otherwise."""
    auth = request.headers.get("Authorization", "")
    token = ""
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
    elif "X-Mobile-Token" in request.headers:
        token = request.headers["X-Mobile-Token"].strip()
    if not MOBILE_API_TOKEN:
        return False
    return secrets.compare_digest(token, MOBILE_API_TOKEN)


@app.get("/api/mobile/ping")
async def mobile_ping(request: Request):
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    return {
        "status": "ok",
        "accounts": len([a for a in accounts.values() if a.phase is not None]),
        "default_account": default_account,
        "server_time": int(time.time()),
    }


@app.get("/api/mobile/accounts")
async def mobile_accounts(request: Request):
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    acc_list: list[dict] = []
    for login, acc in accounts.items():
        if acc.phase is None:
            continue
        r = acc.last_report or {}
        acc_list.append({
            "login": login,
            "platform": acc.platform,
            "phase": acc.phase,
            "display_name": acc.display_name or login,
            "server": acc.server,
            "instance_status": acc.instance_status,
            "balance": float(r.get("balance", 0)),
            "equity": float(r.get("equity", 0)),
            "margin": float(r.get("margin", 0)),
            "free_margin": float(r.get("freemargin", 0)),
            "blocked": is_blocked(acc),
            "daily_loss_count": acc.daily_loss_count,
            "max_losses_per_day": MAX_LOSSES_PER_DAY,
            "market_closed": bool(r.get("blocked") == "1"),
            "read_only": login in _MOBILE_READ_ONLY,
            "risk_pct": acc.risk_pct or 0,
            "max_positions": MAX_OPEN_POSITIONS,
            "symbols": acc.symbols,
            "last_report_ts": acc.last_report_ts,
        })
    return {
        "accounts": acc_list,
        "read_only_accounts": list(_MOBILE_READ_ONLY),
        "trade_accounts": list(_MOBILE_TRADE_ACCOUNTS),
        "copy": {
            "enabled": COPY_ENABLED,
            "master": COPY_MASTER,
            "slaves": sorted(COPY_SLAVES),
        },
    }


@app.get("/api/mobile/copy")
async def mobile_copy(request: Request):
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    return copy_status_payload()


@app.post("/api/mobile/copy")
async def mobile_copy_update(request: Request):
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    data = await request.json()
    master = str(data.get("master") or "").strip()
    slaves = data.get("slaves") or []
    if isinstance(slaves, str):
        slaves = [item.strip() for item in slaves.split(",") if item.strip()]
    if not isinstance(slaves, list):
        raise HTTPException(400, "slaves must be a list of account logins")
    raw_enabled = data.get("enabled", False)
    if isinstance(raw_enabled, str):
        enabled = raw_enabled.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(raw_enabled)
    ok, error = copy_configure(master, [str(item) for item in slaves], enabled)
    if not ok:
        raise HTTPException(400, error)
    return copy_status_payload()


@app.get("/api/mobile/positions")
async def mobile_positions(request: Request):
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    account = request.query_params.get("account", "")
    if account not in accounts:
        raise HTTPException(404, "Account not found")
    acc = accounts[account]
    r = acc.last_report or {}

    positions = []
    for p in parse_positions(r.get("positions", "")):
        positions.append({
            "ticket": p["ticket"],
            "symbol": p["symbol"],
            "type": p["type"],
            "volume": float(p["volume"]),
            "open_price": float(p.get("entry") or 0),
            "current": float(p.get("price") or 0),
            "profit": float(p["profit"]),
            "sl": float(p["sl"]) if p.get("sl") else None,
            "tp": float(p["tp"]) if p.get("tp") else None,
        })

    pending = []
    for p in parse_pending(r.get("pending", "")):
        pending.append({
            "ticket": p["ticket"],
            "symbol": p["symbol"],
            "type": p["type"],
            "price": float(p["price"]),
            "sl": float(p["sl"]) if p.get("sl") else None,
            "tp": float(p["tp"]) if p.get("tp") else None,
        })

    return {
        "account": account,
        "positions": positions,
        "pending": pending,
        "blocked": is_blocked(acc),
        "read_only": account in _MOBILE_READ_ONLY,
    }


def _broker_net_by_position(rows: list[dict]) -> dict[str, float]:
    """Sum display-only broker deals into one net P/L per position.

    Broker history stores one row per closing deal, while a bot trade is one
    row per position. The broker rows are net of swap and commission, so their
    total is the figure the app should show for a closed position.
    """
    net: dict[str, float] = {}
    for row in rows:
        if str(row.get("source") or "") != "broker_bot":
            continue
        position_id = str(row.get("position_id") or "")
        if not position_id:
            continue
        net[position_id] = net.get(position_id, 0.0) + float(row.get("profit") or 0.0)
    return net


def _apply_broker_net(bot_trades: list[dict], broker_rows: list[dict]) -> None:
    """Replace bot-reported gross P/L with the broker's net P/L when known."""
    net = _broker_net_by_position(broker_rows)
    for trade in bot_trades:
        value = net.get(str(trade.get("ticket") or ""))
        if value is not None:
            trade["profit"] = round(value, 2)


@app.get("/api/mobile/history")
async def mobile_history(request: Request):
    """Closed trades recorded by the EA, newest first."""
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    account = request.query_params.get("account", "")
    if account not in accounts:
        raise HTTPException(404, "Account not found")
    acc = accounts[account]
    try:
        limit = max(1, min(500, int(request.query_params.get("limit", "100"))))
    except (TypeError, ValueError):
        limit = 100

    rows = sorted(acc.trade_log, key=lambda t: t.get("time") or 0, reverse=True)[:limit]
    bot_trades = [
        {
            "time": float(t.get("time") or 0),
            "symbol": t.get("symbol") or "",
            "ticket": str(t.get("ticket") or ""),
            "reason": t.get("reason") or "",
            "volume": str(t.get("volume") or ""),
            "profit": float(t.get("profit") or 0),
            "source": "bot",
        }
        for t in rows
    ]

    # Broker-side deals are display-only. Prefer their net P/L for bot trades:
    # the EA's live close event has no swap/commission, while the broker rows
    # do. Sum per position because a partially closed position produces one
    # broker row per deal but only one bot trade.
    broker_rows = db.load_broker_trades(account, limit=max(limit, 500))
    _apply_broker_net(bot_trades, broker_rows)

    # Skip a broker row when the bot already recorded a close for the same
    # position id, so a bot trade never appears twice. Matching on position id
    # also covers closes flushed later than the broker's execution timestamp.
    bot_closed_positions = {trade["ticket"] for trade in bot_trades}
    broker_trades = []
    for row in broker_rows:
        position_id = str(row.get("position_id") or "")
        if position_id and position_id in bot_closed_positions:
            continue
        close_ts = float(row.get("time") or 0)
        recovered = str(row.get("source") or "") == "broker_bot"
        broker_trades.append({
            "time": close_ts,
            "symbol": row.get("symbol") or "",
            "ticket": str(row.get("deal_id") or ""),
            "reason": "BOT" if recovered else "MANUAL",
            "volume": str(row.get("volume") or ""),
            "profit": float(row.get("profit") or 0),
            "source": "broker",
        })

    trades = sorted(bot_trades + broker_trades, key=lambda t: t["time"], reverse=True)[:limit]
    wins = sum(1 for t in trades if t["profit"] > 0)
    return {
        "account": account,
        "trades": trades,
        "summary": {
            "trades": len(trades),
            "wins": wins,
            "losses": len(trades) - wins,
            "net_profit": round(sum(t["profit"] for t in trades), 2),
            "broker_trades": sum(1 for t in trades if t["source"] == "broker"),
        },
    }


# Mobile API: Candle data endpoint
@app.get("/api/mobile/candles")
async def mobile_candles(
    request: Request,
    symbol: str = "",
    timeframe: str = "M15",
):
    """Return cached bars, asking the terminal for a fresh batch when stale.

    The EA/connector answers by POSTing to /candles; the next poll of this
    endpoint picks the batch up from CANDLE_CACHE. That keeps this request fast
    and works for both MT5 and cTrader accounts (both drain the same queue).
    """
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    account = request.query_params.get("account", "")
    if account not in accounts:
        raise HTTPException(404, "Account not found")
    acc = accounts[account]

    sym = (symbol or "").strip().upper()
    tf = (timeframe or "M15").strip().upper()
    if not sym:
        raise HTTPException(400, "Symbol required")
    try:
        count = max(1, min(500, int(request.query_params.get("count", "300"))))
    except (TypeError, ValueError):
        count = 300

    key = (account, sym, tf)
    now = time.time()
    cached = CANDLE_CACHE.get(key)
    fresh = cached is not None and now - cached[0] <= CANDLE_MAX_AGE

    requested = False
    if not fresh and now - CANDLE_LAST_REQUEST.get(key, 0.0) >= CANDLE_REQUEST_COOLDOWN:
        CANDLE_LAST_REQUEST[key] = now
        requested = True
        stored = find_symbol(acc.symbols, sym) or sym
        acc.queue.append(f"CANDLES {command_symbol(stored)} {tf} {count}")

    bars = cached[1][-count:] if cached else []

    # Live bid/ask come from the EA's last /report (same quote_key mapping).
    quote = acc.last_report or {}
    qkey = quote_key(sym)

    def _quote(name: str):
        try:
            return float(quote[name])
        except (KeyError, TypeError, ValueError):
            return None

    bid, ask = _quote(f"{qkey}_bid"), _quote(f"{qkey}_ask")
    spread = round(ask - bid, 8) if bid is not None and ask is not None else None

    return {
        "account": account,
        "symbol": sym,
        "timeframe": tf,
        "candles": bars,
        "bid": bid,
        "ask": ask,
        "spread": spread,
        "stale": not fresh,
        "requested": requested,
    }


@app.get("/api/mobile/quotes")
async def mobile_quotes(request: Request):
    """Live bid/ask for one symbol, taken from the EA's latest /report.

    Kept separate from /candles so the PWA can refresh the quote strip every
    second or two without re-sending the whole bar series to the chart.
    """
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    account = request.query_params.get("account", "")
    if account not in accounts:
        raise HTTPException(404, "Account not found")
    acc = accounts[account]

    sym = (request.query_params.get("symbol") or "").strip().upper()
    quote = acc.last_report or {}
    bid = ask = None
    if sym:
        key = quote_key(sym)
        try:
            bid = float(quote[f"{key}_bid"])
        except (KeyError, TypeError, ValueError):
            bid = None
        try:
            ask = float(quote[f"{key}_ask"])
        except (KeyError, TypeError, ValueError):
            ask = None

    return {
        "account": account,
        "symbol": sym,
        "bid": bid,
        "ask": ask,
        "spread": round(ask - bid, 8) if bid is not None and ask is not None else None,
        "stale": str(quote.get(f"{quote_key(sym)}_stale") or "") == "1",
        "report_age": round(time.time() - float(acc.last_report_ts or 0), 1)
        if acc.last_report_ts
        else None,
    }


# Mobile API: Place or close trades
def _as_float(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# An order is queued for the EA/connector, so the HTTP reply must not claim it
# was accepted until the executor has produced a ticket or reported a
# rejection. Otherwise a symbol the broker does not offer looks identical to a
# filled order.
ORDER_CONFIRM_TIMEOUT = 6.0
ORDER_CONFIRM_POLL = 0.25
_MOBILE_ORDER_LOCKS: dict[str, asyncio.Lock] = {}


def _mobile_order_lock(login: str) -> asyncio.Lock:
    lock = _MOBILE_ORDER_LOCKS.get(login)
    if lock is None:
        lock = asyncio.Lock()
        _MOBILE_ORDER_LOCKS[login] = lock
    return lock


def _order_ticket_set(report: dict) -> set[str]:
    rows = parse_positions(report.get("positions", "")) + parse_pending(
        report.get("pending", "")
    )
    return {str(row["ticket"]) for row in rows if row.get("ticket")}


def _order_side(row: dict) -> str:
    label = str(row.get("type") or "").upper()
    if label in ("BUY", "SELL"):
        return label
    return copy_trading.pending_side(label)


def _confirmed_order_ticket(report: dict, kind: str, side: str, symbol: str,
                            before: set[str]) -> str:
    rows = parse_positions(report.get("positions", ""))
    if kind == "limit":
        # A limit already through the market may be accepted as a position
        # rather than a pending order.
        rows += parse_pending(report.get("pending", ""))
    key = symbol_key(symbol)
    for row in rows:
        ticket = str(row.get("ticket") or "")
        if not ticket or ticket in before:
            continue
        if symbol_key(row.get("symbol") or "") != key:
            continue
        if _order_side(row) == side:
            return ticket
    return ""


def _order_rejection_reason(acc: AccountState, symbol: str, since: float) -> str:
    key = symbol_key(symbol)
    for ts, message in reversed(acc.recent_events):
        if ts < since:
            break
        parts = _event_parts(message)
        if len(parts) < 2:
            continue
        if parts[0] == "SYMBOL_UNAVAILABLE" and symbol_key(parts[1]) == key:
            return "symbol_unavailable"
        if parts[0] == "ORDER_REJECTED" and symbol_key(parts[1]) == key:
            return " ".join(parts[2:]) or "rejected"
    return ""


async def _queue_and_confirm(acc: AccountState, command: str, kind: str,
                             side: str, symbol: str):
    """Queue an order and wait for the executor's ticket or rejection.

    Returns ``(True, ticket, "")`` when the broker accepted it,
    ``(False, None, reason)`` when the executor rejected it, and
    ``(None, None, "")`` when the executor did not answer in time.
    """
    report = acc.last_report or {}
    before = _order_ticket_set(report)
    started = time.time()
    acc.queue.append(command)
    while time.time() - started < ORDER_CONFIRM_TIMEOUT:
        await asyncio.sleep(ORDER_CONFIRM_POLL)
        reason = _order_rejection_reason(acc, symbol, started)
        if reason:
            return False, None, reason
        ticket = _confirmed_order_ticket(
            acc.last_report or {}, kind, side, symbol, before
        )
        if ticket:
            return True, ticket, ""
    return None, None, ""


def _order_result(kind: str, side: str, symbol: str,
                  confirmed, ticket: str, reason: str):
    label = "Limit" if kind == "limit" else "Market"
    if confirmed:
        return {
            "ok": True,
            "confirmed": True,
            "ticket": ticket,
            "message": f"{label} {side} {symbol} accepted — ticket #{ticket}.",
        }
    if confirmed is False:
        raise HTTPException(
            502,
            f"Broker rejected {label.lower()} {side} {symbol}: {reason}. "
            f"Nothing was opened.",
        )
    return JSONResponse(
        status_code=202,
        content={
            "ok": True,
            "confirmed": False,
            "queued": True,
            "message": (
                f"Sent {label.lower()} {side} {symbol} to the broker, but it has "
                f"not confirmed yet. Check Positions and Alerts before assuming "
                f"it is open."
            ),
        },
    )


async def _mobile_open(acc: AccountState, data: dict):
    if is_blocked(acc):
        raise HTTPException(403, "Trading is blocked on this account")
    if is_at_position_limit(acc):
        raise HTTPException(
            403, f"This account already has {MAX_OPEN_POSITIONS} open position(s)"
        )

    side = str(data.get("side", "")).upper()
    if side not in ("BUY", "SELL"):
        raise HTTPException(400, "side must be BUY or SELL")

    symbol = data.get("symbol")
    if not symbol:
        raise HTTPException(400, "Symbol required")
    symbol_resolved, err = resolve_trade_symbol(acc, symbol)
    if err:
        raise HTTPException(400, err)

    # The executor reports zero/absent quotes for a root it cannot resolve.
    # Rejecting here avoids queueing an order that is guaranteed to fail.
    if is_market_closed_for(acc, symbol_resolved):
        raise HTTPException(
            400,
            f"No live quote for `{symbol_resolved}` on `{acc.login}`. "
            f"The market may be closed, or the broker may not offer that exact "
            f"symbol name.",
        )

    # Risk is fixed by the account phase. Any risk_pct/lot sent by a client is
    # ignored so the app can never widen or shrink the configured risk.
    risk_pct = risk_pct_for_phase(acc.phase) or acc.risk_pct
    if risk_pct is None or risk_pct <= 0:
        raise HTTPException(403, "This account has no fixed risk configured")

    sl = _as_float(data.get("sl"))
    kind = str(data.get("kind", "market")).lower()

    if kind == "market":
        if sl is None or sl <= 0:
            raise HTTPException(400, "Stop loss is required for a market order")
        command = (
            f"OPEN_MARKET {side} {command_symbol(symbol_resolved)} {format_price(sl)} "
            f"{risk_pct} {RISK_REWARD_RATIO}"
        )
        confirmed, ticket, reason = await _queue_and_confirm(
            acc, command, kind, side, symbol_resolved
        )
        return _order_result(kind, side, symbol_resolved, confirmed, ticket, reason)

    if kind != "limit":
        raise HTTPException(400, "kind must be market or limit")

    entry = _as_float(data.get("price"))
    if entry is None or entry <= 0:
        raise HTTPException(400, "Entry price is required for a limit order")
    if sl is None or sl <= 0:
        raise HTTPException(400, "Stop loss is required for a limit order")
    if side == "BUY" and sl >= entry:
        raise HTTPException(400, "A BUY limit needs its stop loss below the entry price")
    if side == "SELL" and sl <= entry:
        raise HTTPException(400, "A SELL limit needs its stop loss above the entry price")

    # TP follows the fixed risk/reward rule, never a client-supplied value.
    tp_calc = compute_tp(side, entry, sl)
    command = (
        f"OPEN {side} {command_symbol(symbol_resolved)} {format_price(entry)} "
        f"{format_price(sl)} {format_price(tp_calc)} {risk_pct}"
    )
    confirmed, ticket, reason = await _queue_and_confirm(
        acc, command, kind, side, symbol_resolved
    )
    result = _order_result(kind, side, symbol_resolved, confirmed, ticket, reason)
    if isinstance(result, dict):
        result.update({"entry": entry, "sl": sl, "tp": tp_calc})
    return result


@app.post("/api/mobile/trade")
async def mobile_trade(request: Request):
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    data = await request.json()
    account = str(data.get("account", ""))
    if account not in accounts:
        raise HTTPException(404, "Account not found")
    if account in _MOBILE_READ_ONLY:
        raise HTTPException(403, "This account is read-only (FTMO terminal)")

    acc = accounts[account]
    action = data.get("action", "open")

    # Closing/cancelling is always allowed — even when the daily loss limit has
    # blocked new entries, the operator must be able to get out of a position.
    if action == "close":
        ticket = data.get("ticket")
        if not ticket:
            raise HTTPException(400, "Ticket required")
        acc.queue.append(f"CLOSE {ticket}")
        return {"ok": True, "message": f"Close queued for ticket {ticket}"}

    if action == "cancel":
        ticket = data.get("ticket")
        if not ticket:
            raise HTTPException(400, "Ticket required")
        acc.queue.append(f"DELETE_PENDING {ticket}")
        return {"ok": True, "message": f"Cancel queued for ticket {ticket}"}

    if action != "open":
        raise HTTPException(400, "Unknown action")

    # Serialise submissions per account so two concurrent orders cannot claim
    # each other's ticket during confirmation.
    async with _mobile_order_lock(account):
        return await _mobile_open(acc, data)


@app.post("/api/mobile/trade/close")
async def mobile_trade_close(request: Request):
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    data = await request.json()
    account = str(data.get("account", ""))
    if account not in accounts:
        raise HTTPException(404, "Account not found")
    if account in _MOBILE_READ_ONLY:
        raise HTTPException(403, "This account is read-only (FTMO terminal)")
    ticket = data.get("ticket")
    if not ticket:
        raise HTTPException(400, "Ticket required")
    accounts[account].queue.append(f"CLOSE {ticket}")
    return {"ok": True, "message": f"Close queued for ticket {ticket}"}


@app.post("/api/mobile/trade/cancel")
async def mobile_trade_cancel(request: Request):
    if not _mobile_auth(request):
        raise HTTPException(401, "Unauthorized")
    data = await request.json()
    account = str(data.get("account", ""))
    if account not in accounts:
        raise HTTPException(404, "Account not found")
    if account in _MOBILE_READ_ONLY:
        raise HTTPException(403, "This account is read-only (FTMO terminal)")
    ticket = data.get("ticket")
    if not ticket:
        raise HTTPException(400, "Ticket required")
    accounts[account].queue.append(f"DELETE_PENDING {ticket}")
    return {"ok": True, "message": f"Cancel queued for ticket {ticket}"}


async def send_alert(text: str) -> bool:
    if not ALERT_CHANNEL_ID:
        print(f"(no ALERT_CHANNEL_ID set) {text}")
        return False
    channel = client.get_channel(ALERT_CHANNEL_ID)
    if channel is None:
        try:
            channel = await client.fetch_channel(ALERT_CHANNEL_ID)
        except Exception as exc:  # channel missing/deleted or bot lacks access
            print(f"(alert channel unavailable: {exc}) {text}")
            return False
    try:
        await channel.send(text)
        return True
    except Exception as exc:  # Discord outage must not fail the request
        print(f"(alert send failed: {exc}) {text}")
    return False


async def provisioning_sync_loop():
    """Reflect root-watcher status changes in the running backend.

    The provisioner writes instance_status/provision_error directly to SQLite.
    Without this, the mobile app and Discord commands would keep showing
    "queued" until the backend restarted.
    """
    while True:
        try:
            for row in db.load_accounts():
                acc = accounts.get(row["login"])
                if acc is None:
                    continue
                status = row.get("instance_status") or acc.instance_status
                acc.instance_status = status
                acc.instance_dir = row.get("instance_dir") or acc.instance_dir
                acc.provision_error = row.get("provision_error") or ""
                acc.server = row.get("server") or acc.server
                if not acc.display_name and acc.server:
                    acc.display_name = mt5_provisioning.mt5_display_name(
                        acc.login, acc.server
                    )
                    db.update_account_provision(
                        acc.login, display_name=acc.display_name
                    )
                if row.get("bridge_token_hash"):
                    acc.bridge_token_hash = row["bridge_token_hash"]
        except Exception as exc:
            print(f"(provisioning sync error: {exc})")
        await asyncio.sleep(5)


async def notification_loop():
    """Deliver provisioning/job notifications created by HTTP endpoints.

    Runs independently of the Discord gateway task: pending rows are retried
    every few seconds until the alert channel (or the owner DM) accepts them,
    so a restart during provisioning cannot silently drop a message.
    """
    # client.wait_until_ready() raises if called before Client.login() has run
    # (self._ready is MISSING then), which silently killed this loop when it was
    # scheduled in parallel with the Discord gateway task. Poll instead.
    while not client.is_ready():
        await asyncio.sleep(1)
    print("Notification loop started.")
    while True:
        try:
            pending = db.get_pending_notifications()
            for row in pending:
                delivered = await send_alert(row["text"])
                if not delivered and OWNER_ID:
                    try:
                        user = client.get_user(OWNER_ID) or await client.fetch_user(OWNER_ID)
                        await user.send(row["text"])
                        delivered = True
                    except Exception as exc:
                        print(f"(notification DM failed: {exc})")
                if delivered:
                    db.mark_notification_sent(row["id"])
                    print(f"Notification {row['id']} delivered.")
        except Exception as exc:
            print(f"(notification loop error: {exc})")
        await asyncio.sleep(5)


# ---------------- Discord bot ----------------

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


def is_owner(interaction: discord.Interaction) -> bool:
    return interaction.user.id == OWNER_ID


async def deny(interaction: discord.Interaction):
    await interaction.response.send_message("Not authorized.", ephemeral=True)


def _new_mt5_setup_link(account: str, discord_user: str) -> str:
    raw = provisioning.new_secret()
    db.create_mt5_setup_token(
        provisioning.sha256_hex(raw),
        account,
        discord_user,
        time.time() + provisioning.PROVISION_TOKEN_TTL,
    )
    return f"{provisioning.PUBLIC_BASE_URL.rstrip('/')}/mt5/setup?" + urlencode(
        {"token": raw}
    )


@tree.command(name="addaccount", description="Register an MT5 account and send a one-time setup link.")
@app_commands.describe(
    account="MT5 login number (this is the backend account key)",
    phase="Challenge or funded — sets the fixed risk %",
    server="Exact MT5 server name, e.g. FundingPips-Trial",
    suffix="Optional suffix appended to every symbol (0 for none; leave 0 when the suffix is already part of the MT5 symbol name)",
)
async def addaccount(interaction: discord.Interaction, account: str, phase: Literal["challenge", "funded"],
                     server: str, suffix: str = "0"):
    if not is_owner(interaction):
        return await deny(interaction)
    try:
        account = mt5_provisioning.validate_login(account)
        server = mt5_provisioning.validate_server(server)
    except ValueError as exc:
        return await interaction.response.send_message(str(exc), ephemeral=True)
    suffix = (suffix or "0").strip() or "0"
    if len(suffix) > 24:
        return await interaction.response.send_message("Suffix is too long (max 24 characters).", ephemeral=True)
    if not provisioning.PUBLIC_BASE_URL:
        return await interaction.response.send_message(
            "PUBLIC_BASE_URL isn't configured, so I can't build the setup link.",
            ephemeral=True,
        )

    acc = accounts.get(account)
    retry = False
    if acc and acc.phase is not None:
        if acc.platform != "mt5":
            return await interaction.response.send_message(
                f"`{account}` is a {acc.platform} account, not an MT5 terminal.",
                ephemeral=True,
            )
        live = (
            acc.instance_status in ("running", "provisioning", "queued")
            or (acc.last_report_ts and time.time() - acc.last_report_ts < 300)
        )
        if live:
            return await interaction.response.send_message(
                f"Account `{account}` is already running. Use `/removeaccount` "
                "first if you want to change its phase or server.",
                ephemeral=True,
            )
        retry = True

    acc = acc or get_or_create(account)
    acc.phase = phase
    acc.risk_pct = risk_pct_for_phase(phase) or CHALLENGE_RISK_PCT
    acc.server = server
    acc.suffix = suffix
    acc.instance_status = "unprovisioned"
    acc.instance_dir = ""
    acc.provision_error = ""
    acc.bridge_token_hash = ""
    persist_account(acc)
    db.add_symbols(account, acc.symbols)

    global default_account
    note = ""
    if default_account is None:
        default_account = account
        db.set_setting("default_account", account)
        note = " It is now your default account."

    link = _new_mt5_setup_link(account, str(interaction.user.id))
    message = (
        f"**MT5 setup link** — `{account}` · phase **{phase}** · risk fixed at "
        f"**{acc.risk_pct}%**.\n"
        f"Server: `{acc.server}` · suffix: `{acc.suffix}`{note}\n"
        f"Open this single-use link within {provisioning.PROVISION_TOKEN_TTL // 60} minutes:\n"
        f"{link}\n\n"
        "Enter the MT5 **trading password** on that HTTPS page. Never paste it "
        "into Discord. The VPS creates an isolated terminal, logs in once, removes "
        "the password from disk, and confirms when the account is reporting."
    )
    if retry:
        message = "Retrying this account with a fresh setup link.\n\n" + message
    try:
        await interaction.user.send(message)
        await interaction.response.send_message(
            "MT5 setup link sent to your DMs.", ephemeral=True
        )
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message(message, ephemeral=True)


@tree.command(name="addctrader", description="Connect a cTrader demo or live account through the official Open API.")
@app_commands.describe(phase="Challenge or funded — sets the fixed risk %")
async def addctrader(interaction: discord.Interaction, phase: Literal["challenge", "funded"]):
    if not is_owner(interaction):
        return await deny(interaction)
    if not ctrader_oauth.configured():
        return await interaction.response.send_message(
            "cTrader OAuth isn't configured on the backend yet. Set "
            "`CTRADER_CLIENT_ID`, `CTRADER_CLIENT_SECRET` and "
            "`CTRADER_REDIRECT_URI` in the VPS `.env`, then restart the backend.",
            ephemeral=True,
        )
    if not provisioning.PUBLIC_BASE_URL:
        return await interaction.response.send_message(
            "PUBLIC_BASE_URL isn't configured, so I can't build the cTrader link.",
            ephemeral=True,
        )

    risk_pct = CHALLENGE_RISK_PCT if phase == "challenge" else FUNDED_RISK_PCT
    raw = provisioning.new_secret()
    db.create_ctrader_connect_token(
        provisioning.sha256_hex(raw),
        str(interaction.user.id),
        phase,
        risk_pct,
        time.time() + provisioning.PROVISION_TOKEN_TTL,
    )
    link = f"{provisioning.PUBLIC_BASE_URL.rstrip('/')}/ctrader/connect/{raw}"
    message = (
        f"**cTrader connection** — phase **{phase}**, risk fixed at **{risk_pct}%**.\n"
        f"Open this single-use link within {provisioning.PROVISION_TOKEN_TTL // 60} minutes:\n"
        f"{link}\n\n"
        "Log in with your cTID and approve **trading** access. The connector will "
        "discover your demo and live account(s) automatically. Live accounts use "
        "real money and are managed with the same fixed phase risk."
    )
    try:
        await interaction.user.send(message)
        await interaction.response.send_message("cTrader connect link sent to your DMs.", ephemeral=True)
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message(message, ephemeral=True)


@tree.command(name="removeaccount", description="Remove a registered account (locked during a losing period)")
async def removeaccount(interaction: discord.Interaction, account: str):
    global default_account
    if not is_owner(interaction):
        return await deny(interaction)
    acc = accounts.get(account)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"Account `{account}` isn't registered.", ephemeral=True)
    if is_in_losing_period(acc):
        unlock_time = removal_unlocks_at(acc)
        return await interaction.response.send_message(
            f"Can't remove `{account}` right now — it had a loss earlier this trading day. "
            f"This lock is intentional — it clears at the next daily reset, not affected by a "
            f"win in between.\nUnlocks at: **{unlock_time}**."
        )

    copy_forget_account(account)

    if acc.platform == "ctrader":
        grant_id = acc.grant_id
        open_positions = len(parse_positions(acc.last_report.get("positions", "")))
        pending_orders = len(parse_pending(acc.last_report.get("pending", "")))
        db.delete_account(account)
        accounts.pop(account, None)
        if default_account == account:
            default_account = None
            db.set_setting("default_account", "")
        revoked = db.revoke_ctrader_grant_if_empty(grant_id) if grant_id else False
        note = " The stored cTrader grant was revoked." if revoked else ""
        exposure = ""
        if open_positions or pending_orders:
            exposure = (
                f"\n\n⚠️ `{account}` still had **{open_positions} open position(s)** and "
                f"**{pending_orders} pending order(s)** on cTrader. They remain on the "
                f"broker and GuardRails will no longer manage them — close them in cTrader."
            )
        return await interaction.response.send_message(f"Removed `{account}`.{note}{exposure}")

    has_instance = bool(acc.instance_dir) or acc.instance_status in ("running", "stopped", "error", "provisioning", "queued")
    open_positions = (
        len(parse_positions(acc.last_report.get("positions", "")))
        if acc.last_report else 0
    )
    if has_instance:
        db.cancel_provision_jobs(account, "mt5_login")
        # The root watcher stops/disables the per-account units. The terminal
        # tree is kept on disk so a mistaken removal can be recovered.
        db.create_provision_job(account, "mt5_remove", "")
    db.delete_account(account)
    accounts.pop(account, None)
    if default_account == account:
        default_account = None
        db.set_setting("default_account", "")
    note = ""
    if has_instance:
        note = (
            "\n\nThe MT5 terminal stop was queued. The watcher will stop and "
            "disable its units; the account tree is kept on the VPS for recovery."
        )
    if open_positions:
        note += (
            f"\n\n⚠️ `{account}` still had **{open_positions} open position(s)** on "
            "MT5. They remain on the broker and GuardRails will no longer manage them."
        )
    return await interaction.response.send_message(f"Removed `{account}`.{note}")


# ---------------- copy trading commands ----------------

copy_group = app_commands.Group(
    name="copy", description="Copy a master account's trades to slave accounts."
)


def _copy_slave_list(raw: str) -> list[str]:
    return [item for item in re.split(r"[\s,]+", (raw or "").strip()) if item]


def _copy_summary_text() -> str:
    payload = copy_status_payload(limit=5)
    state = "**ON**" if payload["enabled"] else "off"
    lines = [
        f"**Copy trading:** {state}",
        f"**Master:** `{payload['master'] or 'not set'}`",
        "**Slaves:** " + (", ".join(f"`{s}`" for s in payload["slaves"]) or "none"),
    ]
    if payload["enabled"] and not payload["baselined"]:
        lines.append("_Waiting for the master's next report to baseline existing trades._")
    if payload["links"]:
        lines.append("\n**Recent links**")
        for link in payload["links"]:
            legs = ", ".join(
                f"`{leg['slave_login']}`:{leg['status']}"
                for leg in link["legs"]
            ) or "no legs"
            lines.append(
                f"`#{link['master_ticket']}` {link['kind']} {link['symbol']} "
                f"{link['side']} — {link['status']} · {legs}"
            )
    return "\n".join(lines)


@copy_group.command(name="status", description="Show the copy-trading configuration and recent links.")
async def copy_cmd_status(interaction: discord.Interaction):
    if not is_owner(interaction):
        return await deny(interaction)
    await interaction.response.send_message(_copy_summary_text(), ephemeral=True)


@copy_group.command(name="start", description="Enable copying from one master to one or more slaves.")
@app_commands.describe(
    master="Master account login",
    slaves="Slave account logins, comma-separated",
)
async def copy_cmd_start(interaction: discord.Interaction, master: str, slaves: str):
    if not is_owner(interaction):
        return await deny(interaction)
    ok, error = copy_configure(master, _copy_slave_list(slaves), True)
    if not ok:
        return await interaction.response.send_message(error, ephemeral=True)
    await interaction.response.send_message(
        "Copy trading enabled. Existing master trades were not copied; only new "
        "entries, pendings and closes are mirrored.\n\n" + _copy_summary_text(),
        ephemeral=True,
    )


@copy_group.command(name="stop", description="Stop copying new trades but keep the configuration.")
async def copy_cmd_stop(interaction: discord.Interaction):
    if not is_owner(interaction):
        return await deny(interaction)
    if not COPY_MASTER:
        return await interaction.response.send_message(
            "Copy trading isn't configured.", ephemeral=True
        )
    ok, error = copy_configure(COPY_MASTER, sorted(COPY_SLAVES), False)
    if not ok:
        return await interaction.response.send_message(error, ephemeral=True)
    await interaction.response.send_message(
        "Copy trading stopped. Existing slave positions are left untouched; "
        "their links still mirror a later master close.",
        ephemeral=True,
    )


@copy_group.command(name="addslave", description="Add a slave account to the current copy configuration.")
async def copy_cmd_addslave(interaction: discord.Interaction, slave: str):
    if not is_owner(interaction):
        return await deny(interaction)
    if not COPY_MASTER:
        return await interaction.response.send_message(
            "Set a master with `/copy start` first.", ephemeral=True
        )
    ok, error = copy_configure(
        COPY_MASTER, sorted(COPY_SLAVES | {slave.strip()}), COPY_ENABLED
    )
    if not ok:
        return await interaction.response.send_message(error, ephemeral=True)
    await interaction.response.send_message(_copy_summary_text(), ephemeral=True)


@copy_group.command(name="removeslave", description="Remove a slave from the copy configuration.")
async def copy_cmd_removeslave(interaction: discord.Interaction, slave: str):
    if not is_owner(interaction):
        return await deny(interaction)
    if not COPY_MASTER:
        return await interaction.response.send_message(
            "Copy trading isn't configured.", ephemeral=True
        )
    ok, error = copy_configure(
        COPY_MASTER, sorted(COPY_SLAVES - {slave.strip()}), COPY_ENABLED
    )
    if not ok:
        return await interaction.response.send_message(error, ephemeral=True)
    await interaction.response.send_message(
        f"Removed `{slave}` from copy. New master trades are no longer copied "
        "to it; positions already copied keep their own SL/TP and still close "
        "when the master closes them.\n\n" + _copy_summary_text(),
        ephemeral=True,
    )


@copy_group.command(name="reset", description="Forget the master/slave configuration. Broker positions stay open.")
async def copy_cmd_reset(interaction: discord.Interaction):
    if not is_owner(interaction):
        return await deny(interaction)
    copy_reset()
    await interaction.response.send_message(
        "Copy configuration cleared. No broker position was opened or closed.",
        ephemeral=True,
    )


tree.add_command(copy_group)


def human_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def instance_label(acc: AccountState) -> str:
    if acc.platform == "ctrader":
        return "cTrader connector"
    return acc.instance_status or "unprovisioned"


def instance_detail(acc: AccountState) -> str:
    if acc.platform == "ctrader":
        bits = [
            "Connector: **cTrader Open API**",
            f"Broker: {acc.server or '—'}",
            f"Environment: {acc.account_environment or 'demo'}",
            f"Account type: {acc.account_type or '—'}",
        ]
        last = float(acc.last_report.get("_received_at", 0)) if acc.last_report else 0
        bits.append(
            f"last report: {human_age(time.time() - last)} ago" if last
            else "no connector report yet"
        )
        if acc.provision_error:
            bits.append(f"error: {acc.provision_error}")
        return " · ".join(bits)
    bits = [
        "Engine: **Linux VPS (Wine)**",
        f"Instance: **{instance_label(acc)}**",
    ]
    if acc.instance_dir:
        bits.append(f"dir: `{acc.instance_dir}`")
    if acc.provision_error:
        bits.append(f"error: {acc.provision_error}")
    last = float(acc.last_report.get("_received_at", 0)) if acc.last_report else 0
    if last:
        bits.append(f"last report: {human_age(time.time() - last)} ago")
    else:
        bits.append("no EA report yet")
    return " · ".join(bits)


@tree.command(name="accountstatus", description="Detailed status for one account, including its MT5 instance.")
async def accountstatus(interaction: discord.Interaction, account: str):
    if not is_owner(interaction):
        return await deny(interaction)
    acc = accounts.get(account)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"Account `{account}` isn't registered.", ephemeral=True)
    lines = [
        f"**Account `{acc.login}`** — {acc.phase} ({acc.platform})",
        f"Risk per trade: {acc.risk_pct}%",
    ]
    if acc.platform == "ctrader":
        lines.append(f"Broker: `{acc.server or 'not set'}` · {acc.account_type or '—'} · {acc.account_environment or 'demo'}")
    else:
        lines.append(f"Server: `{acc.server or 'not set'}` · suffix `{acc.suffix}`")
    lines.append(instance_detail(acc))
    if acc.last_report:
        lines.append(f"Balance: {acc.last_report.get('balance', '—')} · Equity: {acc.last_report.get('equity', '—')}")
        lines.append(f"Open positions: {len(parse_positions(acc.last_report.get('positions', '')))}/{MAX_OPEN_POSITIONS}")
    await interaction.response.send_message("\n".join(lines))


@tree.command(name="setdefault", description="Set the account used by default when no account is specified")
async def setdefault(interaction: discord.Interaction, account: str):
    if not is_owner(interaction):
        return await deny(interaction)
    acc = accounts.get(account)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{account}` isn't registered — use /addaccount first.")
    global default_account
    default_account = account
    db.set_setting("default_account", account)
    await interaction.response.send_message(f"Default account set to `{account}` ({acc.phase}).")


@tree.command(name="accounts", description="List all tracked accounts")
async def list_accounts(interaction: discord.Interaction):
    if not is_owner(interaction):
        return await deny(interaction)
    if not accounts:
        return await interaction.response.send_message("No accounts tracked yet.")
    lines = []
    for login, acc in accounts.items():
        phase = acc.phase or "unregistered"
        risk = f"{acc.risk_pct}%" if acc.risk_pct else "—"
        r = acc.last_report
        bal = r.get("balance", "—") if r else "—"
        eq = r.get("equity", "—") if r else "—"
        blocked = r.get("blocked", "—") if r else "—"
        locked = "Yes" if is_in_losing_period(acc) else "No"
        is_default = "Yes" if login == default_account else "No"
        open_count = len(parse_positions(r.get("positions", ""))) if r else 0
        lines.append(f"**Account** `{login}` ({acc.platform})")
        lines.append(f"Phase: {phase}")
        lines.append(f"Instance: {instance_label(acc)}")
        lines.append(f"Symbols: {', '.join(acc.symbols)}")
        lines.append(f"Risk per trade: {risk}")
        lines.append(f"Balance: {bal}")
        lines.append(f"Equity: {eq}")
        lines.append(f"Blocked: {blocked}")
        lines.append(f"Losses today: {acc.daily_loss_count}/{MAX_LOSSES_PER_DAY}")
        lines.append(f"Open positions: {open_count}/{MAX_OPEN_POSITIONS}")
        if acc.provision_error:
            lines.append(f"Provisioning error: {acc.provision_error}")
        if r:
            for symbol in acc.symbols:
                key = quote_key(symbol)
                stale = " (stale)" if str(r.get(f"{key}_stale") or "") == "1" else ""
                lines.append(
                    f"{symbol} (ask/bid): {r.get(f'{key}_ask', '—')} / {r.get(f'{key}_bid', '—')}{stale}"
                )
        unlock_time = removal_unlocks_at(acc)
        lines.append(f"Removal locked: {locked}" + (f" (until {unlock_time})" if unlock_time else ""))
        lines.append(f"Default: {is_default}")
        lines.append("")
    await interaction.response.send_message("\n".join(lines).strip())


@tree.command(name="addsymbol", description="Enable exact broker symbols on an account (case matters)")
@app_commands.describe(
    symbols='Broker symbols, e.g. EURUSD,US100.cash or "US 100"',
    account="Account login (defaults to your default account)",
)
async def addsymbol(interaction: discord.Interaction, symbols: str, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")

    incoming, input_errors = parse_symbol_input(
        symbols, allow_spaces=acc.platform == "ctrader"
    )
    merged, added, already, merge_errors = merge_symbols(acc.symbols, incoming)
    if added:
        acc.symbols = merged
        db.add_symbols(acct, added)

    lines = []
    if added:
        lines.append("Added: " + ", ".join(f"`{s}`" for s in added))
        shadowed = [s for s in added if symbol_key(s) in acc.symbol_aliases]
        if shadowed:
            lines.append(
                "Note: " + ", ".join(f"`{s}`" for s in shadowed)
                + " is also a copy-trading alias. Exact symbol matches win, so "
                "the alias is ignored while that symbol stays enabled."
            )
    if already:
        lines.append("Already enabled: " + ", ".join(f"`{s}`" for s in already))
    problems = input_errors + merge_errors
    if problems:
        lines.append("Skipped: " + " ".join(problems))
    if not lines:
        lines.append("No symbols supplied.")
    lines.append("")
    lines.append(
        f"Enabled on `{acct}` ({len(acc.symbols)}/{MAX_SYMBOLS_PER_ACCOUNT}): "
        + ", ".join(acc.symbols)
    )
    lines.append("The EA picks the updated list up on its next poll.")
    await interaction.response.send_message("\n".join(lines))


@tree.command(name="removesymbol", description="Disable a symbol (case-insensitive; the last symbol cannot be removed)")
async def removesymbol(interaction: discord.Interaction, symbol: str, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")

    value, error = validate_symbol(symbol, allow_spaces=acc.platform == "ctrader")
    if error:
        return await interaction.response.send_message(error)
    stored = find_symbol(acc.symbols, value)
    if stored is None:
        return await interaction.response.send_message(
            f"`{value}` isn't enabled on `{acct}`. Enabled: {', '.join(acc.symbols)}."
        )
    if len(acc.symbols) <= 1:
        return await interaction.response.send_message(
            f"`{acct}` must keep at least one enabled symbol. Add another first, then remove this one."
        )
    if symbol_has_exposure(acc, stored):
        return await interaction.response.send_message(
            f"`{acct}` still has an open position or pending order on `{stored}`. "
            f"Close it first, then remove the symbol."
        )

    acc.symbols.remove(stored)
    db.remove_symbol(acct, stored)
    prune_symbol_aliases(acc)
    await interaction.response.send_message(
        f"Removed `{stored}` from `{acct}`. Enabled now: {', '.join(acc.symbols)}."
    )


@tree.command(name="setsymbols", description="Replace the symbols enabled on an account")
@app_commands.describe(
    symbols='Comma-separated broker symbols, e.g. EURUSD,XAUUSD or "US 100"',
    account="Account login (defaults to your default account)",
)
async def setsymbols(interaction: discord.Interaction, symbols: str, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")

    incoming, input_errors = parse_symbol_input(
        symbols, allow_spaces=acc.platform == "ctrader"
    )
    if input_errors:
        return await interaction.response.send_message(
            "No changes made:\n" + "\n".join(input_errors)
        )
    merged, _, _, merge_errors = merge_symbols([], incoming)
    if merge_errors:
        return await interaction.response.send_message(
            "No changes made:\n" + "\n".join(merge_errors)
        )

    removed = [s for s in acc.symbols if find_symbol(merged, s) is None]
    blocked = [s for s in removed if symbol_has_exposure(acc, s)]
    if blocked:
        return await interaction.response.send_message(
            "No changes made — close the open position or pending order first:\n"
            + ", ".join(f"`{s}`" for s in blocked)
        )

    if merged == acc.symbols:
        return await interaction.response.send_message(
            f"`{acct}` already reports exactly: " + ", ".join(acc.symbols)
        )

    acc.symbols = merged
    db.replace_symbols(acct, merged)
    prune_symbol_aliases(acc)
    lines = [
        f"**Symbols replaced on `{acct}`** ({len(acc.symbols)}/{MAX_SYMBOLS_PER_ACCOUNT})",
        ", ".join(f"`{s}`" for s in acc.symbols),
    ]
    if removed:
        lines.append("Removed: " + ", ".join(f"`{s}`" for s in removed))
    lines.append("The EA picks the updated list up on its next poll.")
    await interaction.response.send_message("\n".join(lines))


@tree.command(name="symbols", description="List the symbols enabled on an account")
async def list_symbols(interaction: discord.Interaction, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")

    r = acc.last_report
    lines = [
        f"**Symbols on `{acct}`** ({len(acc.symbols)}/{MAX_SYMBOLS_PER_ACCOUNT})",
        "",
    ]
    for symbol in acc.symbols:
        key = quote_key(symbol)
        ask = r.get(key + "_ask") if r else None
        bid = r.get(key + "_bid") if r else None
        quote = f"{ask} / {bid}" if ask is not None and bid is not None else "no quote yet"
        lines.append(f"`{symbol}` — {quote}")
    aliases = db.load_symbol_aliases(acct)
    if aliases:
        lines.append("")
        lines.append("**Copy-trading aliases**")
        for row in aliases:
            lines.append(f"`{row['alias']}` → `{row['symbol']}`")
    lines.append("")
    lines.append(
        "Add with `/addsymbol symbols:EURUSD,XAUUSD`; remove with `/removesymbol symbol:...`."
    )
    lines.append(
        "If another account spells a symbol differently, map it with `/symbolalias`."
    )
    lines.append('Broker names with spaces need quotes: `/addsymbol symbols:"US 100"`.')
    await interaction.response.send_message("\n".join(lines))


@tree.command(name="symbolalias", description="Map another account's symbol name to this account's differently named symbol")
@app_commands.describe(
    symbol="Broker symbol enabled on this account (the name that will be traded)",
    alias="The same instrument's name on the other account (e.g. the master's)",
    account="Account with the different broker name (defaults to your default account)",
)
async def symbolalias(interaction: discord.Interaction, symbol: str, alias: str, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")

    stored, error = resolve_trade_symbol(acc, symbol)
    if error:
        return await interaction.response.send_message(
            f"{error}\nAdd this account's broker name first, then map the other account's name to it."
        )
    alias_symbol, alias_error = validate_symbol(alias, allow_spaces=True)
    if alias_error:
        return await interaction.response.send_message(alias_error)
    alias_key = symbol_key(alias_symbol)
    if alias_key == symbol_key(stored):
        return await interaction.response.send_message(
            f"`{alias_symbol}` and `{stored}` are already the same name on `{acct}` — no alias is needed."
        )
    clash = find_symbol(acc.symbols, alias_symbol)
    if clash is not None:
        return await interaction.response.send_message(
            f"`{clash}` is itself enabled on `{acct}`, so copy trading already matches that name exactly. "
            f"Remove it with `/removesymbol` first if `{alias_symbol}` should mean `{stored}`."
        )

    previous = acc.symbol_aliases.get(alias_key)
    db.set_symbol_alias(acct, alias_symbol, stored)
    acc.symbol_aliases[alias_key] = stored
    changed = previous is not None and symbol_key(previous) != symbol_key(stored)
    lines = [
        f"**Symbol alias {'updated' if changed else 'added'} on `{acct}`**",
        f"`{alias_symbol}` → `{stored}`",
        "",
        f"Copy trading will treat the other account's `{alias_symbol}` as "
        f"`{stored}` and send orders for `{stored}`. The local symbol stays "
        "enabled and keeps its own quotes.",
    ]
    if changed:
        lines.append(f"Previous mapping: `{alias_symbol}` → `{previous}`.")
    if acct == COPY_MASTER:
        lines.append(
            "\n⚠️ This is the copy master. The mapping usually belongs on each "
            "slave account whose broker spells the instrument differently."
        )
    await interaction.response.send_message("\n".join(lines))


@tree.command(name="removesymbolalias", description="Remove a copy-trading symbol name mapping from an account")
@app_commands.describe(
    alias="The mapped name — the other account's spelling, e.g. XAUUSD",
    account="Account holding the mapping (defaults to your default account)",
)
async def removesymbolalias(interaction: discord.Interaction, alias: str, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")

    alias_symbol, error = validate_symbol(alias, allow_spaces=True)
    if error:
        return await interaction.response.send_message(error)
    removed = db.remove_symbol_alias(acct, alias_symbol)
    acc.symbol_aliases.pop(symbol_key(alias_symbol), None)
    if not removed:
        existing = db.load_symbol_aliases(acct)
        current = ", ".join(f"`{row['alias']}`→`{row['symbol']}`" for row in existing)
        return await interaction.response.send_message(
            f"No alias `{alias_symbol}` on `{acct}`."
            + (f" Current aliases: {current}." if current else "")
        )
    await interaction.response.send_message(
        f"Removed the `{alias_symbol}` alias from `{acct}`. Copy trading will "
        "only match symbols by their enabled broker names again."
    )


class CloseButton(discord.ui.Button):
    def __init__(self, account: str, ticket: str):
        super().__init__(label=f"Close #{ticket}", style=discord.ButtonStyle.danger)
        self.account = account
        self.ticket = ticket

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != OWNER_ID:
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        get_or_create(self.account).queue.append(f"CLOSE {self.ticket}")
        await interaction.response.send_message(f"Close queued for ticket #{self.ticket}.", ephemeral=True)


class CancelPendingButton(discord.ui.Button):
    def __init__(self, account: str, ticket: str):
        super().__init__(label=f"Cancel #{ticket}", style=discord.ButtonStyle.secondary)
        self.account = account
        self.ticket = ticket

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != OWNER_ID:
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        get_or_create(self.account).queue.append(f"DELETE_PENDING {self.ticket}")
        await interaction.response.send_message(f"Cancel queued for pending order #{self.ticket}.", ephemeral=True)


class StatusView(discord.ui.View):
    def __init__(self, account: str, positions: list, pending: list):
        super().__init__(timeout=None)
        for p in positions[:20]:
            self.add_item(CloseButton(account, p["ticket"]))
        for p in pending[:5]:
            self.add_item(CancelPendingButton(account, p["ticket"]))


@tree.command(name="status", description="Show account status and open positions (defaults to your default account)")
async def status(interaction: discord.Interaction, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or not acc.last_report:
        return await interaction.response.send_message(f"No report received yet for `{acct}`.")
    r = acc.last_report

    positions = parse_positions(r.get("positions", ""))

    lines = [
        f"**Account** `{acct}` ({acc.phase or 'unregistered'} · {acc.platform})",
        "",
        f"Balance: {r.get('balance')}",
        f"Equity: {r.get('equity')}",
        f"Margin: {r.get('margin')}",
        f"Free margin: {r.get('freemargin')}",
        f"Blocked: {r.get('blocked')}",
        f"Losses today: {acc.daily_loss_count}/{MAX_LOSSES_PER_DAY}",
        f"Open positions: {len(positions)}/{MAX_OPEN_POSITIONS}",
    ]
    for symbol in acc.symbols:
        key = quote_key(symbol)
        stale = " (stale)" if str(r.get(f"{key}_stale") or "") == "1" else ""
        lines.append(
            f"{symbol} (ask/bid): {r.get(f'{key}_ask', '—')} / {r.get(f'{key}_bid', '—')}{stale}"
        )

    lines.append("")
    lines.append(f"**Open positions ({len(positions)})**")
    if positions:
        for p in positions:
            lines.append("")
            lines.append(f"Ticket: `#{p['ticket']}`")
            lines.append(f"Type: {p['type']}")
            lines.append(f"Symbol: {p['symbol']}")
            lines.append(f"Volume: {p['volume']}")
            lines.append(f"P/L: {p['profit']}")
            if "sl" in p:
                lines.append(f"SL: {p['sl']}")
                lines.append(f"TP: {p['tp']}")
    else:
        lines.append("None")

    pending = parse_pending(r.get("pending", ""))
    lines.append("")
    lines.append(f"**Pending orders ({len(pending)})**")
    if pending:
        for p in pending:
            lines.append("")
            lines.append(f"Ticket: `#{p['ticket']}`")
            lines.append(f"Type: {p['type']}")
            lines.append(f"Symbol: {p['symbol']}")
            lines.append(f"Entry: {p['price']}")
            lines.append(f"SL: {p['sl']}")
            lines.append(f"TP: {p['tp']}")
    else:
        lines.append("None")

    view = StatusView(acct, positions, pending) if (positions or pending) else None
    await interaction.response.send_message("\n".join(lines), view=view)


@tree.command(name="pending", description="List pending limit/stop orders (defaults to your default account)")
async def pending(interaction: discord.Interaction, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or not acc.last_report:
        return await interaction.response.send_message(f"No report received yet for `{acct}`.")
    orders = parse_pending(acc.last_report.get("pending", ""))
    if not orders:
        return await interaction.response.send_message(f"No pending orders on `{acct}`.")

    lines = [f"**Pending orders — `{acct}`**"]
    for p in orders:
        lines.append("")
        lines.append(f"Ticket: `#{p['ticket']}`")
        lines.append(f"Type: {p['type']}")
        lines.append(f"Symbol: {p['symbol']}")
        lines.append(f"Entry: {p['price']}")
        lines.append(f"SL: {p['sl']}")
        lines.append(f"TP: {p['tp']}")
    view = StatusView(acct, [], orders)
    await interaction.response.send_message("\n".join(lines), view=view)


@tree.command(name="cancelpending", description="Cancel a pending limit/stop order by ticket")
async def cancelpending(interaction: discord.Interaction, ticket: int, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    get_or_create(acct).queue.append(f"DELETE_PENDING {ticket}")
    await interaction.response.send_message(f"Cancel queued for pending order #{ticket} on `{acct}`.")


@tree.command(name="closeall", description="Close every bot-opened position (defaults to your default account)")
async def closeall(interaction: discord.Interaction, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    get_or_create(acct).queue.append("CLOSE_ALL")
    await interaction.response.send_message(f"Close-all queued for `{acct}`.")


@tree.command(name="close", description="Close one position by ticket number (defaults to your default account)")
async def close(interaction: discord.Interaction, ticket: int, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    get_or_create(acct).queue.append(f"CLOSE {ticket}")
    await interaction.response.send_message(f"Close queued for ticket {ticket} on `{acct}`.")


@tree.command(name="buy", description=f"Buy: symbol, entry and SL. TP auto-calculated at {RISK_REWARD_RATIO} RRR.")
async def buy(interaction: discord.Interaction, symbol: str, entry: float, sl: float, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")
    symbol, symbol_error = resolve_trade_symbol(acc, symbol)
    if symbol_error:
        return await interaction.response.send_message(symbol_error)
    if is_blocked(acc):
        return await interaction.response.send_message(
            f"Trading is blocked on `{acct}`. No manual override — it stays blocked "
            f"until the daily reset at the 5 PM New York market close."
        )
    if is_at_position_limit(acc):
        return await interaction.response.send_message(
            f"Already at the max of {MAX_OPEN_POSITIONS} open positions on `{acct}` — "
            f"close one first (`/close` or `/closeall`)."
        )
    if is_market_closed_for(acc, symbol):
        return await interaction.response.send_message(
            f"Market for {symbol} appears closed on `{acct}` (no live quotes) — not queued. "
            f"Try again when it's open."
        )
    tp = compute_tp("BUY", entry, sl)
    cmd = f"OPEN BUY {command_symbol(symbol)} {entry} {sl} {tp} {acc.risk_pct}"
    acc.queue.append(cmd)
    await interaction.response.send_message(
        "**BUY queued**\n\n"
        f"Account: {acct} ({acc.phase})\n"
        f"Symbol: {symbol}\n"
        f"Entry: {entry}\n"
        f"SL: {sl}\n"
        f"TP: {tp:.5f} (auto, {RISK_REWARD_RATIO} RRR)\n"
        f"Risk: {acc.risk_pct}%"
    )


@tree.command(name="sell", description=f"Sell: symbol, entry and SL. TP auto-calculated at {RISK_REWARD_RATIO} RRR.")
async def sell(interaction: discord.Interaction, symbol: str, entry: float, sl: float, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")
    symbol, symbol_error = resolve_trade_symbol(acc, symbol)
    if symbol_error:
        return await interaction.response.send_message(symbol_error)
    if is_blocked(acc):
        return await interaction.response.send_message(
            f"Trading is blocked on `{acct}`. No manual override — it stays blocked "
            f"until the daily reset at the 5 PM New York market close."
        )
    if is_at_position_limit(acc):
        return await interaction.response.send_message(
            f"Already at the max of {MAX_OPEN_POSITIONS} open positions on `{acct}` — "
            f"close one first (`/close` or `/closeall`)."
        )
    if is_market_closed_for(acc, symbol):
        return await interaction.response.send_message(
            f"Market for {symbol} appears closed on `{acct}` (no live quotes) — not queued. "
            f"Try again when it's open."
        )
    tp = compute_tp("SELL", entry, sl)
    cmd = f"OPEN SELL {command_symbol(symbol)} {entry} {sl} {tp} {acc.risk_pct}"
    acc.queue.append(cmd)
    await interaction.response.send_message(
        "**SELL queued**\n\n"
        f"Account: {acct} ({acc.phase})\n"
        f"Symbol: {symbol}\n"
        f"Entry: {entry}\n"
        f"SL: {sl}\n"
        f"TP: {tp:.5f} (auto, {RISK_REWARD_RATIO} RRR)\n"
        f"Risk: {acc.risk_pct}%"
    )


@tree.command(name="marketbuy", description=f"Market buy: symbol and SL. Entry fetched live by the EA. TP at {RISK_REWARD_RATIO} RRR.")
async def marketbuy(interaction: discord.Interaction, symbol: str, sl: float, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")
    symbol, symbol_error = resolve_trade_symbol(acc, symbol)
    if symbol_error:
        return await interaction.response.send_message(symbol_error)
    if is_blocked(acc):
        return await interaction.response.send_message(
            f"Trading is blocked on `{acct}`. No manual override — it stays blocked "
            f"until the daily reset at the 5 PM New York market close."
        )
    if is_at_position_limit(acc):
        return await interaction.response.send_message(
            f"Already at the max of {MAX_OPEN_POSITIONS} open positions on `{acct}` — "
            f"close one first (`/close` or `/closeall`)."
        )
    if is_market_closed_for(acc, symbol):
        return await interaction.response.send_message(
            f"Market for {symbol} appears closed on `{acct}` (no live quotes) — not queued. "
            f"Try again when it's open."
        )
    cmd = f"OPEN_MARKET BUY {command_symbol(symbol)} {sl} {acc.risk_pct} {RISK_REWARD_RATIO}"
    acc.queue.append(cmd)
    r = acc.last_report
    last_known = r.get(quote_key(symbol) + "_ask") if r else None
    await interaction.response.send_message(
        "**MARKET BUY queued**\n\n"
        f"Account: {acct} ({acc.phase})\n"
        f"Symbol: {symbol}\n"
        f"Entry: fetched live by the EA at execution"
        + (f" (last known ask: {last_known})" if last_known else "") + "\n"
        f"SL: {sl}\n"
        f"TP: calculated at execution ({RISK_REWARD_RATIO} RRR)\n"
        f"Risk: {acc.risk_pct}%"
    )


@tree.command(name="marketsell", description=f"Market sell: symbol and SL. Entry fetched live by the EA. TP at {RISK_REWARD_RATIO} RRR.")
async def marketsell(interaction: discord.Interaction, symbol: str, sl: float, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc or acc.phase is None:
        return await interaction.response.send_message(f"`{acct}` isn't registered — use /addaccount first.")
    symbol, symbol_error = resolve_trade_symbol(acc, symbol)
    if symbol_error:
        return await interaction.response.send_message(symbol_error)
    if is_blocked(acc):
        return await interaction.response.send_message(
            f"Trading is blocked on `{acct}`. No manual override — it stays blocked "
            f"until the daily reset at the 5 PM New York market close."
        )
    if is_at_position_limit(acc):
        return await interaction.response.send_message(
            f"Already at the max of {MAX_OPEN_POSITIONS} open positions on `{acct}` — "
            f"close one first (`/close` or `/closeall`)."
        )
    if is_market_closed_for(acc, symbol):
        return await interaction.response.send_message(
            f"Market for {symbol} appears closed on `{acct}` (no live quotes) — not queued. "
            f"Try again when it's open."
        )
    cmd = f"OPEN_MARKET SELL {command_symbol(symbol)} {sl} {acc.risk_pct} {RISK_REWARD_RATIO}"
    acc.queue.append(cmd)
    r = acc.last_report
    last_known = r.get(quote_key(symbol) + "_bid") if r else None
    await interaction.response.send_message(
        "**MARKET SELL queued**\n\n"
        f"Account: {acct} ({acc.phase})\n"
        f"Symbol: {symbol}\n"
        f"Entry: fetched live by the EA at execution"
        + (f" (last known bid: {last_known})" if last_known else "") + "\n"
        f"SL: {sl}\n"
        f"TP: calculated at execution ({RISK_REWARD_RATIO} RRR)\n"
        f"Risk: {acc.risk_pct}%"
    )


@tree.command(name="weekly", description="Quick 7-day trade summary (defaults to your default account)")
async def weekly(interaction: discord.Interaction, account: Optional[str] = None):
    if not is_owner(interaction):
        return await deny(interaction)
    acct = resolve_account(account)
    if not acct:
        return await interaction.response.send_message("No account specified and no default set — use /setdefault.")
    acc = accounts.get(acct)
    if not acc:
        return await interaction.response.send_message(f"`{acct}` isn't tracked.")

    cutoff = time.time() - 7 * 24 * 3600
    trades = [dict(t) for t in acc.trade_log if t["time"] >= cutoff]
    _apply_broker_net(trades, db.load_broker_trades(acct, limit=500))
    if not trades:
        return await interaction.response.send_message(f"No closed trades in the last 7 days for `{acct}`.")

    wins = [t for t in trades if t["profit"] > 0]
    total_profit = sum(t["profit"] for t in trades)
    win_rate = len(wins) / len(trades) * 100
    sl_hits = sum(1 for t in trades if t["reason"] == "SL")
    tp_hits = sum(1 for t in trades if t["reason"] == "TP")
    manual = len(trades) - sl_hits - tp_hits
    best = max(trades, key=lambda t: t["profit"])
    worst = min(trades, key=lambda t: t["profit"])

    msg = (
        f"**7-day summary — `{acct}`** ({acc.phase or 'unregistered'})\n\n"
        f"Trades: {len(trades)}\n"
        f"Win rate: {win_rate:.0f}%\n"
        f"Net P/L: {total_profit:.2f}\n\n"
        f"Closed by TP: {tp_hits}\n"
        f"Closed by SL: {sl_hits}\n"
        f"Closed Manually/Other: {manual}\n\n"
        f"Best trade: {best['symbol']}({best['profit']:.2f})\n"
        f"Ticket number: `#{best['ticket']}`\n\n"
        f"Worst trade: {worst['symbol']}({worst['profit']:.2f})\n"
        f"Ticked number: `#{worst['ticket']}`"
    )
    await interaction.response.send_message(msg)


@client.event
async def on_ready():
    symbols_now = sorted({symbol for acc in accounts.values() for symbol in acc.symbols})
    label = ",".join(symbols_now) if symbols_now else "none"
    if GUILD_ID:
        guild = discord.Object(id=int(GUILD_ID))
        tree.copy_global_to(guild=guild)
        tree.clear_commands(guild=None)
        await tree.sync()
        await tree.sync(guild=guild)
        print(f"Discord bot logged in as {client.user} — symbols {label} (synced to guild {GUILD_ID}, global cleared)")
    else:
        await tree.sync()
        print(f"Discord bot logged in as {client.user} — symbols {label} (global sync — may take up to an hour to appear)")
    await send_alert(f"Bot online. Tracking {len(accounts)} account(s). Default: {default_account or 'none set'}.")


async def main():
    install_access_log_redaction()
    config = uvicorn.Config(app, host="0.0.0.0", port=8000, log_level="info")
    server = uvicorn.Server(config)

    # The HTTP API (EA reports, /commands polling, mobile app) must never depend
    # on Discord being reachable. Previously a bad/rotated token raised inside
    # asyncio.gather and killed uvicorn too, which silently stopped loss
    # counting and every EA command. Keep the bot in its own supervised task.
    tasks = [
        server.serve(),
        watchdog_loop(),
        daily_reset_loop(),
        notification_loop(),
        provisioning_sync_loop(),
    ]
    if DISCORD_TOKEN:
        async def _run_discord():
            try:
                await client.start(DISCORD_TOKEN)
            except Exception as exc:  # LoginFailure, network errors, etc.
                print(f"Discord bot unavailable (API continues without it): {exc}")
        tasks.append(_run_discord())
    else:
        print("DISCORD_TOKEN is not set — running the HTTP API only.")

    await asyncio.gather(*tasks, return_exceptions=True)


# Static PWA at the site root. Registered last on purpose: every API route
# above is matched first, so this only serves paths no endpoint claimed (and
# "/" itself). The /mobile mount above remains as an alias.
if os.path.isdir(_MOBILE_DIST):
    app.mount("/", StaticFiles(directory=_MOBILE_DIST, html=True), name="mobile-root")


if __name__ == "__main__":
    db.init_db()
    load_state()
    asyncio.run(main())