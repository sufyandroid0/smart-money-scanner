"""
Helius data adapter (Solana).

Gives the scanner the same kind of data the Arkham adapter did, so the FIFO
and alert logic do not change.

How transfers are built
-----------------------
Helius getTransactionsForAddress returns full transactions (10 credits per
100). For each transaction we read every account's balance BEFORE and AFTER:
  * token balances (preTokenBalances / postTokenBalances, grouped by owner)
  * native SOL balances (preBalances / postBalances)
That gives each owner's exact net change per asset - the same information
as Arkham's "net balance changes". Owners who lost an asset are paired with
owners who gained it (proportionally) to make transfer rows in Arkham's row
format. Rows are stored for the WHOLE transaction (all owners), so a
transaction is always complete, and their ids start with "hel:".

SOL and wrapped SOL are treated as one asset. The SOL held by a wrapped-SOL
token account is counted only through its token balance (never twice).
Lamport changes of other token accounts (rent) are counted for the account's
owner, so creating/closing token accounts nets to zero.

Labels
------
Helius has no entity labels. app/known_labels.json holds every label already
collected from Arkham (exchanges, bridges, DEX pools...). New unknown pools
are still handled: a wallet's own swap is recognised from its balance changes.

USD values
----------
USDC/USDT = $1. SOL uses the CURRENT SOL price (Helius getAsset), so values
for old transactions are approximate. Other tokens have no USD value (a
purchase paid with another token is deferred, never valued at zero).
"""
import json
import os
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal

import httpx

from app.arkham_adapter import ArkhamAdapter
from app.config import settings

RPC_URL = "https://mainnet.helius-rpc.com/"
SOL_KEY = "SOL_NATIVE"
WSOL_MINT = "So11111111111111111111111111111111111111112"
STABLE_MINTS = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
}
KNOWN_SYMBOLS = {
    SOL_KEY: "SOL", WSOL_MINT: "SOL", **STABLE_MINTS,
    "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij": "cbBTC",
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh": "WBTC",
    "A7bdiYdS5GjqGFtxf17ppRHtDKPkkRqbKtR27dxvQXaS": "ZEC",
    "98sMhvDwXj1RQi5c5Mndm3vPe9cBqPrbLaufMXFNMh5g": "HYPE",
}
# DEX / aggregator programs. Seen in saved Arkham data plus well-known ones.
DEX_PROGRAMS = {
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4": "Jupiter",
    "JUP4Fb2cqiRUcaTHdrPC8h2gNsA2ETXiPDD33WcGuJB": "Jupiter v4",
    "BiSoNHVpsVZW2F7rx2eQ59yQwKxzU5NvBcmKshCSUypi": "BisonFi",
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo": "Meteora DLMM",
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB": "Meteora pools",
    "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG": "Meteora DAMM v2",
    "REALQqNEomY6cQGZJUGwywTBD2UmDT32rZcNnfxQ5N2": "Byreal",
    "9H6tua7jkLhdm3w8BvgpTn5LZNU7g4ZynDmCiNN3q6Rp": "HumidiFi",
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc": "Orca",
    "ZERor4xhbUycZ6gb9ntrhqscUcZmAbQDjEAtCf4hbZY": "ZeroFi",
    "SCoRcH8c2dpjvcJD6FiPbCSQyQgu3PcUAWj2Xxx3mqn": "Scorch",
    "goonuddtQRrWqqn5nFyczVKaie28f3kDkHWkHtURSLE": "GoonFi",
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8": "Raydium AMM",
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK": "Raydium CLMM",
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C": "Raydium CPMM",
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P": "Pump.fun",
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA": "PumpSwap",
    "PhoeNiXZ8ByJGLkxNfZRnkUfjvmuYqLR89jjFHGqdXY": "Phoenix",
}
TINY = Decimal("1e-12")
_LABELS = None


def known_labels():
    global _LABELS
    if _LABELS is None:
        # Kept in the bot's (locked) saved history next to smart_money.db since
        # 24 Dec 2026; the old copy inside app/ is only a fallback.
        here = os.path.dirname(__file__)
        _LABELS = {}
        for path in (os.path.join(os.getcwd(), "known_labels.json"),
                     os.path.join(here, "..", "known_labels.json"),
                     os.path.join(here, "known_labels.json")):
            try:
                with open(path) as fh:
                    _LABELS = json.load(fh)
                break
            except FileNotFoundError:
                continue
    return _LABELS


def _address_obj(address):
    obj = {"address": address}
    obj.update(known_labels().get(address, {}))
    return obj


def _iso(block_time):
    return datetime.fromtimestamp(int(block_time), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pubkeys(tx):
    keys = tx["transaction"]["message"]["accountKeys"]
    return [k["pubkey"] if isinstance(k, dict) else k for k in keys]


def owner_deltas(tx):
    """{(owner, asset): Decimal change} for one jsonParsed transaction."""
    meta = tx["meta"]
    keys = _pubkeys(tx)
    deltas = defaultdict(Decimal)
    token_owner, wsol_accounts = {}, set()
    balances = defaultdict(lambda: [0, 0, 0, None, None])   # idx -> pre, post, decimals, mint, owner
    for side, field in ((0, "preTokenBalances"), (1, "postTokenBalances")):
        for b in meta.get(field) or []:
            entry = balances[b["accountIndex"]]
            entry[side] = int(b["uiTokenAmount"]["amount"])
            entry[2] = int(b["uiTokenAmount"]["decimals"])
            entry[3] = b["mint"]
            entry[4] = b.get("owner") or entry[4]
    for idx, (pre, post, decimals, mint, owner) in balances.items():
        owner = owner or keys[idx]
        token_owner[idx] = owner
        asset = SOL_KEY if mint == WSOL_MINT else mint
        if mint == WSOL_MINT:
            wsol_accounts.add(idx)
        if post != pre:
            deltas[(owner, asset)] += Decimal(post - pre) / (Decimal(10) ** decimals)
    for idx, (pre, post) in enumerate(zip(meta["preBalances"], meta["postBalances"])):
        if pre == post or idx in wsol_accounts:
            continue
        owner = token_owner.get(idx, keys[idx])
        deltas[(owner, SOL_KEY)] += Decimal(post - pre) / Decimal(10 ** 9)
    return {k: v for k, v in deltas.items() if abs(v) > TINY}


def programs_used(tx):
    progs = set()
    for ins in tx["transaction"]["message"].get("instructions") or []:
        progs.add(ins.get("programId"))
    for inner in tx["meta"].get("innerInstructions") or []:
        for ins in inner.get("instructions") or []:
            progs.add(ins.get("programId"))
    return progs


class HeliusAdapter:
    normalize_transfer = ArkhamAdapter.normalize_transfer
    get_address = staticmethod(ArkhamAdapter.get_address)
    _owner_details = staticmethod(ArkhamAdapter._owner_details)

    def __init__(self, api_key=None):
        self.api_key = api_key or getattr(settings, "helius_api_key", "")
        if not self.api_key:
            raise RuntimeError("HELIUS_API_KEY is not configured.")
        self.credits = 0          # estimated Helius credits used
        self.requests = 0
        self._sol_price = (None, 0.0)
        self._token_info = {}
        self._count_lock = threading.Lock()   # wallets are fetched in parallel
        # Shared speed limit for all parallel downloads (25 Dec 2026): requests
        # are spaced at least _min_gap seconds apart, and a "too many requests"
        # answer pauses every thread, not just the one that got it.
        self._gate = threading.Lock()
        self._next_ok = 0.0
        self.refused = 0          # "too many requests" answers this scan
        # 0.125 s = 8 requests a second (Helius free plan allows 10).
        self._min_gap = float(os.getenv("HELIUS_MIN_GAP", "0.125"))

    # ------------------------------------------------------------ RPC
    def _wait_turn(self):
        with self._gate:
            now = time.monotonic()
            start = max(now, self._next_ok)
            self._next_ok = start + self._min_gap
        if start > now:
            time.sleep(start - now)

    def _pause_all(self, seconds):
        with self._gate:
            self._next_ok = max(self._next_ok, time.monotonic() + seconds)

    def _rpc(self, method, params, credits):
        for attempt in range(8):
            self._wait_turn()
            try:
                response = httpx.post(
                    RPC_URL, params={"api-key": self.api_key},
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    timeout=180,
                )
            except (httpx.TimeoutException, httpx.TransportError):
                if attempt == 7:
                    raise
                time.sleep(min(5 * (attempt + 1), 30))   # slow or dropped: wait and retry
                continue
            if response.status_code == 429:          # rate limited: everyone waits, then retry
                if "max usage" in response.text.lower():
                    # Monthly credits used up: retrying can't help, stop at once.
                    raise RuntimeError("Helius credits used up (max usage reached) - "
                                       "Solana scanning paused until the plan resets or is upgraded")
                try:
                    wait = float(response.headers.get("retry-after") or 0)
                except ValueError:
                    wait = 0
                with self._count_lock:
                    self.refused += 1
                self._pause_all(max(wait, min(2 ** attempt, 30)))
                continue
            response.raise_for_status()
            body = response.json()
            if "error" in body:
                raise RuntimeError(f"Helius {method} error: {body['error'].get('message')}")
            with self._count_lock:
                self.credits += credits
                self.requests += 1
            return body["result"]
        raise RuntimeError(f"Helius {method}: rate limited")

    # ------------------------------------------------------------ prices
    def sol_price(self):
        price, fetched = self._sol_price
        if price is not None and time.time() - fetched < 600:
            return price
        info = self.get_token_info(WSOL_MINT, force=True)
        self._sol_price = (info.get("price"), time.time())
        return info.get("price")

    def get_token_info(self, mint, force=False):
        """Symbol, name and current USD price of a token (DAS getAsset, 10 credits)."""
        if mint == SOL_KEY:
            mint = WSOL_MINT
        if mint in self._token_info and not force:
            return self._token_info[mint]
        try:
            asset = self._rpc("getAsset", {"id": mint}, credits=10)
        except Exception:
            return {}
        token = asset.get("token_info") or {}
        content = (asset.get("content") or {}).get("metadata") or {}
        price = (token.get("price_info") or {}).get("price_per_token")
        info = {
            "symbol": token.get("symbol") or content.get("symbol"),
            "name": content.get("name"),
            "price": Decimal(str(price)) if price is not None else None,
        }
        self._token_info[mint] = info
        return info

    def _usd(self, asset, amount):
        if asset in STABLE_MINTS:
            return float(amount)
        if asset == SOL_KEY:
            price = self.sol_price()
            return float(amount * price) if price else None
        return None

    # ------------------------------------------------------------ rows
    def tx_to_rows(self, tx):
        """Arkham-format transfer rows for every owner in one transaction."""
        if tx["meta"].get("err") is not None:
            return []
        sig = tx["transaction"]["signatures"][0]
        stamp = _iso(tx["blockTime"])
        by_asset = defaultdict(lambda: ([], []))
        for (owner, asset), delta in sorted(owner_deltas(tx).items()):
            (by_asset[asset][0] if delta < 0 else by_asset[asset][1]).append((owner, abs(delta)))
        rows, n = [], 0

        def row(sender, receiver, asset, amount):
            nonlocal n
            n += 1
            symbol = KNOWN_SYMBOLS.get(asset)
            return {
                "id": f"hel:{sig}:{n}",
                "transactionHash": sig,
                "blockTimestamp": stamp,
                "chain": "solana",
                "fromAddress": _address_obj(sender),
                "fromAddressOwner": _address_obj(sender),
                "toAddress": _address_obj(receiver),
                "toAddressOwner": _address_obj(receiver),
                "tokenAddress": None if asset == SOL_KEY else {"address": asset},
                "tokenSymbol": symbol or ("SOL" if asset == SOL_KEY else None),
                "tokenId": None,
                "unitValue": str(amount),
                "historicalUSD": self._usd(asset, amount),
                "source": "helius",
            }

        for asset, (senders, receivers) in sorted(by_asset.items()):
            sent = sum((a for _, a in senders), Decimal("0"))
            got = sum((a for _, a in receivers), Decimal("0"))
            matched = min(sent, got)
            if matched > 0:
                for r_owner, r_amt in receivers:
                    r_share = r_amt / got * matched
                    for s_owner, s_amt in senders:
                        part = r_share * s_amt / sent
                        if part > TINY:
                            rows.append(row(s_owner, r_owner, asset, part))
            if sent > matched:     # fees / burns: value left with no receiver
                for s_owner, s_amt in senders:
                    part = (sent - matched) * s_amt / sent
                    if part > TINY:
                        rows.append(row(s_owner, "network_fee_or_burn", asset, part))
            if got > matched:      # newly minted tokens: no sender
                for r_owner, r_amt in receivers:
                    part = (got - matched) * r_amt / got
                    if part > TINY:
                        rows.append(row("mint_or_unknown", r_owner, asset, part))
        return rows

    def newest_signature(self, wallet):
        """(signature, block time) of the wallet's newest transaction. 1 credit.
        Sees only transactions that mention the wallet itself, so a token sent
        TO the wallet by someone else can be invisible here."""
        found = self._rpc("getSignaturesForAddress", [wallet, {"limit": 1}], credits=1)
        return (found[0]["signature"], found[0].get("blockTime")) if found else ("", None)

    # ------------------------------------------------------------ history
    def fetch_wallet_rows(self, wallet, gte_time, max_txs=10000):
        """Transactions of a wallet since gte_time (Unix seconds), NEWEST
        first, converted to rows. If there are more than max_txs, the newest
        max_txs are kept (recent activity matters most) and truncated=True.
        Returns (rows, transactions, truncated)."""
        rows, count, token = [], 0, None
        while count < max_txs:
            options = {
                "transactionDetails": "full", "sortOrder": "desc", "limit": 100,
                "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1,
                "filters": {"blockTime": {"gte": int(gte_time)},
                            "status": "succeeded", "tokenAccounts": "balanceChanged"},
            }
            if token:
                options["paginationToken"] = token
            result = self._rpc("getTransactionsForAddress", [wallet, options], credits=10)
            data = result.get("data") or []
            for tx in data:
                rows.extend(self.tx_to_rows(tx))
            count += len(data)
            token = result.get("paginationToken")
            if not token or not data:
                return rows, count, False
        return rows, count, True

    def transactions_last_day(self, wallet, cap=1000):
        """How many transactions the wallet made in the last 24 hours (up to
        cap). One request, 10 credits. Used to recognise bots."""
        options = {"transactionDetails": "signatures", "limit": cap,
                   "filters": {"blockTime": {"gte": int(time.time() - 86400)},
                               "tokenAccounts": "balanceChanged"}}
        result = self._rpc("getTransactionsForAddress", [wallet, options], credits=10)
        return len(result.get("data") or [])

    def get_transfer_count(self, wallet, time_last="365d", flow="all", cap=10000):
        """Number of transactions (up to cap) in the window. flow 'out'/'in'
        counts transactions where tokens left/arrived (signatures only)."""
        from app.transfer_cache import window_to_timedelta
        span = window_to_timedelta(time_last)
        gte = int(time.time() - span.total_seconds()) if span else 0
        filters = {"blockTime": {"gte": gte}, "status": "succeeded",
                   "tokenAccounts": "balanceChanged"}
        if flow in ("in", "out"):
            filters["tokenTransfer"] = {"direction": flow}
        total, token = 0, None
        while total < cap:
            options = {"transactionDetails": "signatures", "limit": 1000, "filters": filters}
            if token:
                options["paginationToken"] = token
            result = self._rpc("getTransactionsForAddress", [wallet, options], credits=10)
            data = result.get("data") or []
            total += len(data)
            token = result.get("paginationToken")
            if not token or not data:
                break
        return total

    # ------------------------------------------------------------ one tx
    def get_transaction(self, signature):
        """One transaction in the shape the purchase confirmation expects."""
        tx = self._rpc("getTransaction", [signature, {
            "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}], credits=1)
        if not tx:
            return {"solana": {"status": "not_found"}}
        deltas = owner_deltas(tx)
        dex = sorted(DEX_PROGRAMS[p] for p in programs_used(tx) if p in DEX_PROGRAMS)
        if not dex:
            # No known DEX program: accept a pool-like counterparty, i.e. some
            # other owner both received what the buyer paid and gave a token.
            gained = {o for (o, a), d in deltas.items() if d > 0}
            lost = {o for (o, a), d in deltas.items() if d < 0}
            if gained & lost:
                dex = ["counterparty_swap"]
        return {"solana": {
            "hash": signature,
            "status": "success" if tx["meta"].get("err") is None else "failed",
            "blockTimestamp": _iso(tx["blockTime"]) if tx.get("blockTime") else None,
            "dexFills": [{"venue": name} for name in dex],
            "netBalanceChanges": [
                {"owner": {"address": owner},
                 "tokenAddress": None if asset == SOL_KEY else asset,
                 "amount": str(delta)}
                for (owner, asset), delta in deltas.items()],
            "source": "helius",
        }}
