"""Symbol-list helpers.

Symbols are broker-specific, so they are configured from Discord per
account instead of being hardcoded in the backend. The backend stores the
bare broker root (EURUSD, XAUUSD, US30, US100.cash, ...); the MT5 EA appends
its own ``SymbolSuffix`` at execution time.

Bars, dots and other suffixes can be case-sensitive. For example FTMO lists
``US100.cash`` and rejects ``US100.CASH``, so the user's casing is preserved.
Comparisons in the bot are case-insensitive and resolve to the stored spelling.

cTrader broker names can contain spaces (``US 100``). MT5 roots cannot, so
spaces are accepted only when the caller opts in with ``allow_spaces=True``.
Lists may separate symbols with commas or spaces; quote a spaced name
(``"US 100", EURUSD``) or pass it as its own comma entry (``US 100, EURUSD``).
"""

import re

DEFAULT_SYMBOLS = ("EURUSD", "GBPUSD")
MAX_SYMBOLS_PER_ACCOUNT = 20
MAX_SYMBOL_LENGTH = 24

# MT5 roots can contain dots (EURUSD.m style accounts), underscores, hashes
# (US30#) and hyphens, but never spaces. cTrader broker names do use spaces
# ("US 100"), so those are accepted only when the caller opts in.
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._#-]{1,23}$")
_SYMBOL_SPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._# -]{1,23}$")
_QUOTES = "\"'"


def normalize_symbol(raw: str) -> str:
    """Trim, preserve case, and drop the slash people type in EUR/USD."""
    return (raw or "").strip().replace("/", "")


def symbol_key(raw: str) -> str:
    """Case-insensitive comparison key; display always uses stored casing."""
    return normalize_symbol(raw).upper()


def find_symbol(symbols, raw: str):
    """Return the stored spelling of ``raw`` or ``None``."""
    key = symbol_key(raw)
    if not key:
        return None
    for symbol in symbols:
        if symbol_key(symbol) == key:
            return symbol
    return None


def validate_symbol(raw: str, *, allow_spaces: bool = False):
    """Return ``(symbol, None)`` or ``(None, error_message)``.

    ``allow_spaces`` is set for cTrader accounts, whose broker names include
    spaces (``US 100``). MT5 roots never do, so the default stays strict.
    """
    symbol = normalize_symbol(raw)
    if allow_spaces:
        # Collapse runs of whitespace so an accidental double space still maps
        # to the single-space broker spelling.
        symbol = " ".join(symbol.split())
    if not symbol:
        return None, "Symbol is empty."
    if len(symbol) > MAX_SYMBOL_LENGTH:
        return None, f"`{symbol}` is longer than {MAX_SYMBOL_LENGTH} characters."
    pattern = _SYMBOL_SPACE_RE if allow_spaces else _SYMBOL_RE
    if not pattern.fullmatch(symbol):
        allowed = "`.`, `_`, `#`, `-` or a space" if allow_spaces else "`.`, `_`, `#` or `-`"
        example = "US 100" if allow_spaces else "US30"
        return None, (
            f"`{symbol}` isn't a valid broker root. Use letters, digits, "
            f"{allowed} — for example EURUSD, XAUUSD or {example}."
        )
    return symbol, None


def _split_symbol_input(raw: str, allow_spaces: bool):
    """Split input into ``(chunks, unclosed_quote)``.

    A comma always separates symbols and a quote keeps its contents together
    (``"US 100"``). Without ``allow_spaces`` whitespace also separates; with it,
    whitespace stays inside the chunk for later name-vs-list detection.
    """
    chunks = []
    current = []
    quoted = False
    quote_char = ""
    chunk_quoted = False
    for char in raw or "":
        if quoted:
            if char == quote_char:
                quoted = False
            else:
                current.append(char)
            continue
        if char in _QUOTES:
            quoted = True
            quote_char = char
            chunk_quoted = True
            continue
        if char == "," or (char.isspace() and not allow_spaces):
            if current:
                chunks.append(("".join(current).strip(), chunk_quoted))
            current = []
            chunk_quoted = False
            continue
        current.append(char)
    if current or chunk_quoted:
        chunks.append(("".join(current).strip(), chunk_quoted))
    return chunks, quoted


def _looks_like_symbol_list(chunk: str) -> bool:
    """True for ``EURUSD XAUUSD``, false for a broker name like ``US 100``.

    Spaced broker names pair words with a numeric strike/level ("US 100",
    "Germany 40", "US Tech 100"). Input with no purely numeric token is treated
    as a list of plain roots; quote a spaced name that has no number (such as
    "Spot Gold") to keep it together.
    """
    tokens = chunk.split()
    if len(tokens) < 2:
        return False
    return not any(token.isdigit() for token in tokens)


def parse_symbol_input(raw: str, *, allow_spaces: bool = False):
    """Parse a comma/space separated list into ``(symbols, errors)``.

    Quotes keep a broker name with spaces together. cTrader accounts pass
    ``allow_spaces=True`` so an unquoted ``US 100`` (or a comma entry like
    ``US 100, EURUSD``) is accepted while plain roots can still be separated
    by spaces.
    """
    chunks, unclosed_quote = _split_symbol_input(raw, allow_spaces)
    valid, errors, seen = [], [], set()
    if unclosed_quote:
        errors.append("Unclosed quote in the symbol list.")
    for chunk, was_quoted in chunks:
        if not chunk:
            continue
        parts = [chunk]
        if allow_spaces and not was_quoted and _looks_like_symbol_list(chunk):
            parts = chunk.split()
        for part in parts:
            symbol, error = validate_symbol(part, allow_spaces=allow_spaces)
            if error:
                errors.append(error)
            elif symbol_key(symbol) not in seen:
                seen.add(symbol_key(symbol))
                valid.append(symbol)
    if not valid and not errors:
        errors.append("No symbols supplied.")
    return valid, errors


def quote_key(symbol: str) -> str:
    """Key the EA uses in ``/report`` for a symbol's ask/bid fields."""
    return re.sub(r"[^a-z0-9]", "_", symbol.lower())


def command_symbol(symbol: str) -> str:
    """Quote a broker symbol in a line-based command when it contains spaces.

    ``CANDLES US 100 M15 300`` would otherwise reach the executor as three
    arguments. MT5 roots never contain spaces, so this leaves them untouched.
    """
    symbol = (symbol or "").strip()
    if any(char.isspace() for char in symbol):
        return f'"{symbol}"'
    return symbol


def merge_symbols(existing, incoming):
    """Return ``(merged, added, already, errors)`` without exceeding the cap."""
    merged = list(existing)
    by_key = {symbol_key(symbol): symbol for symbol in merged}
    added, already, errors = [], [], []
    for symbol in incoming:
        key = symbol_key(symbol)
        if key in by_key:
            already.append(by_key[key])
        elif len(merged) >= MAX_SYMBOLS_PER_ACCOUNT:
            errors.append(
                f"`{symbol}` not added — limit is {MAX_SYMBOLS_PER_ACCOUNT} per account."
            )
        else:
            merged.append(symbol)
            by_key[key] = symbol
            added.append(symbol)
    return merged, added, already, errors
