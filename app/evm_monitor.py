"""Cross-chain buys: a trader pays on Solana, the token arrives on an EVM chain.

How Fomo buys on Ethereum / Base / BNB Chain / Robinhood Chain look on-chain
(checked on real data, 15 Dec 2026):
  1. The trader's Solana wallet sends USDC (or SOL) to a bridge (Relay.link).
  2. Within seconds the bought token lands in the trader's EVM wallet,
     in a separate transaction on the EVM chain.
So a buy = one bridge payment on Solana + one token receipt on EVM.

Safety rules (no guessing):
  * Only receipts from -20 s to +30 s around the payment count.
  * Exactly ONE token must arrive in that window. Two or more different tokens
    -> 'ambiguous', put on hold, never alerted.
  * Payment with no USD value -> on hold (missing USD is not zero).
  * Base coins (USDC, ETH, WETH, BNB, ...) arriving = a bridge transfer, not a buy.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from app.evm_adapter import EvmAdapter
from app.transaction_purchase_detector import NEW_RULES_FROM, drop_crumbs

def _fomo_handles() -> dict:
    """Trader name -> Fomo username. Kept in fomo_handles.json inside the
    locked saved history, so the public code names no traders."""
    try:
        with open(os.path.join(ROOT, "fomo_handles.json"), encoding="utf-8") as fh:
            return json.load(fh) or {}
    except (OSError, ValueError):
        return {}


def _fomo_contracts(name: str, cache: dict) -> set[str] | None:
    """Token contracts the trader holds/held on Fomo (fomoapi.io, unofficial).
    Only asked when a buy is ambiguous. None = not available."""
    if name in cache:
        return cache[name]
    key = os.getenv("FOMOAPI_KEY") or ""
    if not key:
        try:
            key = next(l.split("=", 1)[1].strip() for l in open(os.path.join(ROOT, ".env"))
                       if l.startswith("FOMOAPI_KEY="))
        except (OSError, StopIteration):
            key = ""
    out = None
    handles = _fomo_handles()
    if key and name in handles:
        import httpx
        try:
            r = httpx.get(f"https://api.fomoapi.io/v2/users/{handles[name]}/positions",
                          headers={"authorization": f"Bearer {key}"}, timeout=60)
            if r.status_code == 200:
                out = {t["token"]["address"].lower() for t in r.json().get("trades", [])}
        except Exception:
            out = None
    cache[name] = out
    return out

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCES_FILE = os.path.join(ROOT, "evm_sources.json")
# Kept inside the locked saved history since 24 Dec 2026; app/ copy is the old place.
LABELS_FILE = next((p for p in (os.path.join(ROOT, "known_labels.json"),
                                os.path.join(ROOT, "app", "known_labels.json")) if os.path.exists(p)),
                   os.path.join(ROOT, "known_labels.json"))

EVM_BASE = {"USDC", "USDT", "USDG", "USD1", "DAI", "USDC.E", "USDBC", "ETH", "WETH",
            "BNB", "WBNB", "BTCB", "CBBTC", "WBTC", "XAUT"}
CHAIN_NAMES = {"ethereum": "Ethereum", "base": "Base", "bnb": "BNB Chain",
               "robinhood": "Robinhood Chain"}
EXPLORERS = {"ethereum": "https://etherscan.io/tx/", "base": "https://basescan.org/tx/",
             "bnb": "https://bscscan.com/tx/", "robinhood": "https://robin.etherscan.io/tx/"}
# Real money tokens per chain (lower-case contract -> price unit). Fake tokens that copy
# the names "USDC"/"USDG" exist (address poisoning), so only these contracts count.
# Native coins (ETH/BNB moved directly) are always real.
REAL_MONEY = {
    "ethereum": {"0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": "USD", "0xdac17f958d2ee523a2206206994597c13d831ec7": "USD",
                 "0x6b175474e89094c44da98b954eedeac495271d0f": "USD", "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": "ETH",
                 "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599": "BTC", "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": "BTC"},
    "base": {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": "USD", "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca": "USD",
             "0x4200000000000000000000000000000000000006": "ETH", "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": "BTC"},
    "bnb": {"0x55d398326f99059ff775485246999027b3197955": "USD", "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d": "USD",
            "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c": "BNB", "0x7130d2a12b9bcbfae4f2634d864a1ee1ce3ead9c": "BTC"},
    # Robinhood Chain: the USDG and WETH contracts that carry almost all traffic in our data
    "robinhood": {"0x5fc5360d0400a0fd4f2af552add042d716f1d168": "USD", "0x0bd7d308f8e1639fab988df18a8011f41eacad73": "ETH"},
}
NATIVE_UNIT = {"ethereum": "ETH", "base": "ETH", "bnb": "BNB", "robinhood": "ETH"}
# ---- ETH / BNB / BTC prices ------------------------------------------------
# Hourly prices are saved in the bot's database (evm_unit_prices) and never asked for
# twice (25 Dec 2026). Before, every scan asked Alchemy for hundreds of old hours again;
# its free limit is 300 price requests an hour, so most were refused.
PRICE_UNITS = ("ETH", "BNB", "BTC")
PRICE_CHUNK = timedelta(days=28)      # one request covers up to this much history
_HOUR = timedelta(hours=1)
_LIVE_TOKEN = {"ETH": ("ethereum", "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"),
               "BNB": ("bsc", "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"),
               "BTC": ("base", "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf")}
_prices: dict = {}                    # unit -> {hour (UTC datetime): usd}
_live: dict = {}                      # unit -> current usd (DexScreener), asked once per scan


def _hour(t: datetime) -> datetime:
    return t.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def load_prices(db_path: str, alchemy_key: str, oldest: datetime, offline: bool = False) -> list[str]:
    """Load saved hourly prices and download only the hours that are missing at either
    end. Returns error texts; a failed download is simply tried again next scan."""
    _prices.clear()
    _live.clear()
    errors = []
    db = sqlite3.connect(db_path)
    try:
        db.execute("create table if not exists evm_unit_prices (unit text, hour text, usd real, "
                   "primary key (unit, hour))")
        for unit, hour, usd in db.execute("select unit, hour, usd from evm_unit_prices"):
            _prices.setdefault(unit, {})[datetime.fromisoformat(hour)] = usd
        if offline or not alchemy_key:
            return errors
        import httpx
        now, first = datetime.now(timezone.utc), _hour(oldest) - _HOUR
        for unit in PRICE_UNITS:
            have = _prices.setdefault(unit, {})
            spans = []                # (start, end), newest part first
            if have:
                if max(have) < _hour(now):
                    spans.append((max(have), now))
                if min(have) > first + _HOUR:
                    spans.append((first, min(have)))
            else:
                spans.append((first, now))
            for start, end in spans:
                while end > start:
                    lo = max(start, end - PRICE_CHUNK)
                    try:
                        r = httpx.post(f"https://api.g.alchemy.com/prices/v1/{alchemy_key}/tokens/historical",
                                       json={"symbol": unit, "startTime": _iso(lo), "endTime": _iso(end),
                                             "interval": "1h"}, timeout=60)
                        if r.status_code != 200:
                            errors.append(f"{unit} prices: HTTP {r.status_code}")
                            break     # keep saved hours in one unbroken block
                        got = {_hour(datetime.fromisoformat(x["timestamp"].replace("Z", "+00:00"))): float(x["value"])
                               for x in r.json().get("data", []) if x.get("value")}
                    except Exception as exc:
                        errors.append(f"{unit} prices: {type(exc).__name__}")
                        break
                    if not got:
                        break
                    have.update(got)
                    db.executemany("insert or replace into evm_unit_prices values (?,?,?)",
                                   [(unit, h.isoformat(), v) for h, v in got.items()])
                    db.commit()
                    end = lo
    finally:
        db.close()
    return errors


def _live_price(unit: str) -> float | None:
    """Current price from DexScreener: only for very recent buys with no hourly price yet."""
    if unit not in _live:
        _live[unit] = None
        import httpx
        try:
            chain, addr = _LIVE_TOKEN[unit]
            pairs = [p for p in httpx.get(f"https://api.dexscreener.com/tokens/v1/{chain}/{addr}", timeout=20).json()
                     if p["baseToken"]["address"].lower() == addr and p.get("priceUsd")]
            best = max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
            _live[unit] = float(best["priceUsd"])
        except Exception:
            pass
    return _live[unit]


def _unit_price(unit: str, when: datetime, offline: bool = False) -> float | None:
    """USD price of ETH/BNB/BTC around a time: average of the saved hourly prices within
    an hour either side, else the nearest one within 3 hours, else (very recent) the live
    price. None = unknown."""
    if unit == "USD":
        return 1.0
    hour, have = _hour(when), _prices.get(unit, {})
    pts = [have[h] for h in (hour - _HOUR, hour, hour + _HOUR) if h in have]
    if pts:
        return sum(pts) / len(pts)
    for gap in (2, 3):
        for h in (hour - gap * _HOUR, hour + gap * _HOUR):
            if h in have:
                return have[h]
    if not offline and datetime.now(timezone.utc) - when < 3 * _HOUR:
        return _live_price(unit)
    return None


def _money_unit(t: dict) -> str | None:
    """'USD'/'ETH'/'BNB'/'BTC' if this transfer moves real money, else None."""
    if t.get("category") in ("external", "internal"):
        return NATIVE_UNIT[t["chain"]]
    addr = ((t.get("rawContract") or {}).get("address") or "").lower()
    return REAL_MONEY.get(t["chain"], {}).get(addr)


def linked_wallet_swaps(ev, wallet: dict, since: datetime, alchemy_key: str, offline: bool):
    """Normal on-chain buys: in ONE transaction the wallet pays real money and receives a token.
    Returns (buys, on_hold)."""
    addr = wallet["address"].lower()
    by_tx: dict = {}
    for t in ev.transfers(addr, since):
        by_tx.setdefault((t["chain"], t["hash"]), []).append(t)
    buys, hold = [], []
    for (chain, tx), items in by_tx.items():
        seen, uniq = set(), []
        for t in items:
            key = (t["direction"], (t.get("rawContract") or {}).get("address"), t.get("value"), t["from"], t["to"])
            if key not in seen:
                seen.add(key)
                uniq.append(t)
        paid = [t for t in uniq if t["direction"] == "out" and _money_unit(t)]
        got = [t for t in uniq if t["direction"] == "in" and not _money_unit(t)
               and (t.get("asset") or "").upper() not in EVM_BASE]
        back = [t for t in uniq if t["direction"] == "in" and _money_unit(t)]
        if not paid or not got:
            continue
        when = min(t["time"] for t in uniq)
        amounts: dict = {}
        for t in got:
            token = (t.get("rawContract") or {}).get("address")
            amounts[token] = amounts.get(token, 0.0) + float(t.get("value") or 0)
        tokens = set(drop_crumbs(amounts) if when >= _t(NEW_RULES_FROM) else amounts)
        got = [t for t in got if (t.get("rawContract") or {}).get("address") in tokens]
        usd, missing = 0.0, False
        for t in paid:
            pr = _unit_price(_money_unit(t), when, offline)
            if pr is None:
                missing = True
            else:
                usd += float(t.get("value") or 0) * pr
        for t in back:  # change/refund returned in the same tx
            pr = _unit_price(_money_unit(t), when, offline)
            if pr is not None:
                usd -= float(t.get("value") or 0) * pr
        info = {"wallet": addr, "chain": chain, "tx": tx, "time": when, "usd": round(usd, 2)}
        if missing:
            hold.append(dict(info, reason="no USD price for what was paid"))
        elif len(tokens) > 1:
            hold.append(dict(info, reason="several tokens received in one transaction",
                             tokens=sorted({t.get("asset") or "?" for t in got})))
        else:
            buys.append(dict(info, token_address=next(iter(tokens)), token_symbol=got[0].get("asset"),
                             token_amount=sum(float(t.get("value") or 0) for t in got),
                             paid_with="/".join(sorted({t.get("asset") or "?" for t in paid}))))
    return buys, hold


BEFORE = timedelta(seconds=20)
AFTER = timedelta(seconds=30)
LINKED_TRACE_CAP = 30   # max new linked-wallet bridge payments traced per scan


def _t(s) -> datetime:
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def load_sources() -> dict:
    if not os.path.exists(SOURCES_FILE):
        return {"traders": [], "extra_bridges": []}
    with open(SOURCES_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def bridge_addresses(cfg: dict) -> set[str]:
    out = set(cfg.get("extra_bridges", []))
    try:
        with open(LABELS_FILE, encoding="utf-8") as fh:
            labels = json.load(fh)
        out |= {a for a, v in labels.items() if "relay.link" in json.dumps(v).lower()}
    except OSError:
        pass
    return out


def _bridge_payments(db: sqlite3.Connection, solana: str, since: datetime, bridges: set[str]):
    """Solana payments from the trader to a bridge, grouped per transaction."""
    pays: dict[str, dict] = {}
    rows = db.execute(
        "select tx_hash, block_time, raw from cached_transfers where wallet=? and block_time>=?",
        (solana, (since - AFTER).strftime("%Y-%m-%dT%H:%M:%S")))
    for tx, bt, raw in rows:
        p = json.loads(raw)
        to = p.get("toAddress") or {}
        if to.get("address") not in bridges and (to.get("ownerAddress") or {}).get("address") not in bridges:
            continue
        frm = p.get("fromAddress") or {}
        if solana not in (frm.get("address"), (frm.get("ownerAddress") or {}).get("address")) \
                and frm.get("address") in bridges:
            continue
        d = pays.setdefault(tx, {"tx": tx, "time": _t(bt), "usd": 0.0, "usd_missing": False, "assets": set()})
        usd = p.get("historicalUSD")
        if usd in (None, ""):
            d["usd_missing"] = True
        else:
            d["usd"] += float(usd)
        d["assets"].add(p.get("tokenSymbol") or "?")
    return sorted(pays.values(), key=lambda x: x["time"])


JUNK_CHECK_FROM = "2026-12-30T06:19:00Z"     # older buys keep the old rule: no late alerts
_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _delivery_is_paid(ev, db, r, usd: float, offline: bool) -> bool:
    """True if real money of about the buy's size moved in the transaction that delivered
    this coin. Asked once per transaction (cheap receipt request), then remembered."""
    db.execute("create table if not exists evm_paid_tx (chain text, tx text, top_usd real, "
               "primary key (chain, tx))")
    row = db.execute("select top_usd from evm_paid_tx where chain=? and tx=?",
                     (r["chain"], r["hash"])).fetchone()
    if row is None:
        if offline:
            return False
        receipt = ev._call_raw(r["chain"], "eth_getTransactionReceipt", [r["hash"]])
        if not receipt:
            return False                         # not known: the buy stays on hold this time
        top = 0.0
        for entry in receipt.get("logs", []):
            token = entry["address"].lower()
            unit = REAL_MONEY.get(r["chain"], {}).get(token)
            if not unit or len(entry["topics"]) != 3 or entry["topics"][0] != _TRANSFER:
                continue
            digits = 18
            if unit == "USD":                    # USD coins have 18 decimals only on BNB Chain (and DAI)
                digits = 18 if r["chain"] == "bnb" or token.startswith("0x6b1754") else 6
            elif unit == "BTC":
                digits = 18 if r["chain"] == "bnb" else 8
            price = 1.0 if unit == "USD" else _unit_price(unit, r["time"], offline)
            if price and entry["data"] not in ("", "0x"):
                top = max(top, int(entry["data"], 16) / 10 ** digits * price)
        db.execute("insert or replace into evm_paid_tx values (?,?,?)", (r["chain"], r["hash"], top))
        db.commit()
        row = (top,)
    return 0.4 * usd <= row[0] <= 1.5 * usd


def scan_evm(db_path: str, alchemy_key: str, alerts_start: datetime | None, min_usd: float,
             offline: bool = False, history_days: int = 2, min_link_usd: float = 1495.0,
             find_links: bool = True) -> dict:
    if alerts_start is not None and alerts_start.tzinfo is None:
        alerts_start = alerts_start.replace(tzinfo=timezone.utc)
    cfg = load_sources()
    bridges = bridge_addresses(cfg)
    ev = EvmAdapter(alchemy_key, db_path, offline=offline)
    db = sqlite3.connect(db_path)
    now = datetime.now(timezone.utc)
    since = min(alerts_start or now, now - timedelta(days=history_days))
    fomo_cache: dict = {}
    report = {"alerts": [], "historical_purchases": [], "on_hold": [], "bridge_only": [],
              "traders": [], "errors": []}
    # Prices for every saved transfer (link-finding looks at the whole history).
    oldest = db.execute("select min(block_time) from evm_transfers").fetchone()[0]
    report["errors"] += load_prices(db_path, alchemy_key, min(_t(oldest), since) if oldest else since, offline)

    for trader in cfg.get("traders", []):
        name, sol, evm = trader["name"], trader.get("solana"), trader["evm"].lower()
        no_evm = bool(trader.get("no_evm"))   # no known EVM wallet: only trace its bridge payments
        if not no_evm:
            try:
                ev.sync(evm, since)
            except Exception as exc:  # one bad chain must not stop the others
                report["errors"].append(f"{name}: {exc}")
        receipts = []
        seen = set()
        for r in ([] if no_evm else ev.transfers(evm, since - AFTER)):
            if r["direction"] != "in" or (r.get("asset") or "").upper() in EVM_BASE:
                continue
            key = (r["chain"], r["hash"], (r.get("rawContract") or {}).get("address"), r.get("value"), r["from"])
            if key in seen:  # Alchemy sometimes lists the same transfer twice
                continue
            seen.add(key)
            receipts.append(r)
        pays = _bridge_payments(db, sol, since, bridges) if sol else []
        synced = db.execute("select count(*) from cached_transfers where wallet=?", (sol,)).fetchone()[0] if sol else 0
        report["traders"].append({"name": name, "evm": evm, "solana_cached": bool(synced),
                                  "bridge_payments": len(pays), "evm_token_receipts": len(receipts)})
        # Money that the bridge delivered to one of this trader's linked EVM wallets
        linked_in = []
        for w in cfg.get("linked", []):
            if w.get("linked_to") == name:
                linked_in += [r for r in ev.transfers(w["address"], since - AFTER)
                              if r["direction"] == "in" and _money_unit(r) == "USD"]
        used = set()
        for p in pays:
            if p["time"] < since:
                continue
            to_linked = [r for r in linked_in if -BEFORE <= r["time"] - p["time"] <= AFTER
                         and p["usd"] and 0.95 * p["usd"] <= float(r.get("value") or 0) <= 1.001 * p["usd"]]
            if to_linked:
                report["bridge_only"].append({"trader": name, "paid_at": p["time"].isoformat(),
                                              "paid_usd": round(p["usd"], 2), "solana_tx": p["tx"],
                                              "note": f"bridged to linked wallet {to_linked[0]['to']}"})
                continue
            window = [r for r in receipts if r["uniqueId"] not in used
                      and -BEFORE <= r["time"] - p["time"] <= AFTER]
            tokens = {(r["chain"], (r.get("rawContract") or {}).get("address")) for r in window}
            big = p["usd_missing"] or p["usd"] >= min_usd
            base = {"trader": name, "paid_at": p["time"].isoformat(), "paid_usd": round(p["usd"], 2),
                    "solana_tx": p["tx"]}
            if not window:
                if big or p["usd"] >= min_link_usd:
                    report["bridge_only"].append(dict(base, note="nothing arrived in the EVM wallet"))
                continue
            resolved_by = None
            if len(tokens) > 1 and big and p["usd"] and p["time"] >= _t(JUNK_CHECK_FROM):
                # Junk airdrops often land in the same seconds. A real delivery has the
                # buy's money inside its own transaction; an airdrop has none.
                paid = [r for r in window if _delivery_is_paid(ev, db, r, p["usd"], offline)]
                real = {(r["chain"], (r.get("rawContract") or {}).get("address")) for r in paid}
                if len(real) == 1:
                    tokens, window, resolved_by = real, paid, "money in the delivery"
            if len(tokens) > 1 and big:
                # Ask fomoapi.io which of the candidate tokens is a real Fomo position.
                held = _fomo_contracts(name, fomo_cache)
                if held:
                    real = {t for t in tokens if (t[1] or "").lower() in held}
                    if len(real) == 1:
                        tokens = real
                        window = [r for r in window
                                  if (r["chain"], (r.get("rawContract") or {}).get("address")) in real]
                        resolved_by = "fomoapi.io"
            if len(tokens) > 1:
                if big:
                    report["on_hold"].append(dict(base, reason="ambiguous: several tokens arrived",
                                                  tokens=sorted({r.get('asset') or '?' for r in window})))
                continue
            for r in window:
                used.add(r["uniqueId"])
            if p["usd_missing"]:
                report["on_hold"].append(dict(base, reason="payment has no USD value"))
                continue
            first = min(window, key=lambda r: r["time"])
            report.setdefault("recent_buys", []).append({   # every buy, for group-buy alerts
                "chain": first["chain"], "token_address": (first.get("rawContract") or {}).get("address"),
                "transaction_hash": first["hash"], "buyer_address": evm, "trader": sol or name,
                "timestamp": first["metadata"]["blockTimestamp"], "usd": p["usd"],
                "token_symbol": first.get("asset")})
            if p["usd"] < min_usd:
                continue
            alert = {
                "alert_type": "cross_chain",
                "chain": first["chain"],
                "chain_name": CHAIN_NAMES[first["chain"]],
                "timestamp": first["metadata"]["blockTimestamp"],
                "source_wallet": sol,
                "buyer_address": evm,
                "trader": name,
                "token_address": (first.get("rawContract") or {}).get("address"),
                "token_symbol": first.get("asset"),
                "token_amount": sum(float(r.get("value") or 0) for r in window),
                "purchase_usd": round(p["usd"], 2),
                "total_spend_usd": round(p["usd"], 2),
                "paid_with": "/".join(sorted(p["assets"])),
                "solana_tx": p["tx"],
                "transaction_hash": first["hash"],
                "explorer": EXPLORERS[first["chain"]] + first["hash"],
                "seconds_after_payment": round((first["time"] - p["time"]).total_seconds()),
                "hop_depth": 0,
                "resolved_by": resolved_by,
                "link": {"strength": "SOURCE WALLET"},
            }
            if alerts_start and first["time"] < alerts_start:
                report["historical_purchases"].append(alert)
            else:
                report["alerts"].append(alert)
        # ---- the trader's own EVM wallet: normal on-chain swaps -------------
        # (added 29 Dec 2026) The part above only sees buys paid through the bridge.
        # A buy paid with money already in the EVM wallet is one normal swap.
        if no_evm:
            continue
        paid_by_bridge = {r["hash"] for r in receipts if r["uniqueId"] in used}
        buys, hold = linked_wallet_swaps(ev, {"address": evm}, max(since, _t(NEW_RULES_FROM)),
                                         alchemy_key, offline)
        for h in hold:
            if h["usd"] >= min_usd or h["reason"].startswith("no USD"):
                report["on_hold"].append(dict(h, trader=name, time=h["time"].isoformat()))
        for b in buys:
            if b["tx"] in paid_by_bridge:
                continue
            report.setdefault("recent_buys", []).append({
                "chain": b["chain"], "token_address": b["token_address"], "transaction_hash": b["tx"],
                "buyer_address": evm, "trader": sol or name, "timestamp": b["time"].isoformat(),
                "usd": b["usd"], "token_symbol": b["token_symbol"]})
            if b["usd"] < min_usd:
                continue
            alert = {
                "alert_type": "evm_source",
                "chain": b["chain"], "chain_name": CHAIN_NAMES[b["chain"]],
                "timestamp": b["time"].isoformat().replace("+00:00", "Z"),
                "source_wallet": sol or evm, "trader": name, "buyer_address": evm,
                "token_address": b["token_address"], "token_symbol": b["token_symbol"],
                "token_amount": b["token_amount"], "purchase_usd": b["usd"], "total_spend_usd": b["usd"],
                "paid_with": b["paid_with"], "transaction_hash": b["tx"],
                "explorer": EXPLORERS[b["chain"]] + b["tx"], "hop_depth": 0,
                "link": {"strength": "SOURCE WALLET"},
            }
            old = alerts_start and b["time"] < alerts_start
            report["historical_purchases" if old else "alerts"].append(alert)
    # ---- bridge payments made by the traders' Solana LINKED wallets ---------
    # (added 22 Dec 2026 at the owner's request). Only STRONG/MEDIUM links
    # (money from the trader totalling $1,000+), only payments of
    # min_link_usd or more, only the recent window above. Each payment is traced
    # once (evm_trace) and at most LINKED_TRACE_CAP new ones per scan, to protect
    # the Alchemy quota. They only feed link-finding: a wallet found this way is
    # then watched like any other EVM linked wallet.
    linked_untraced = []
    from app.config import settings
    excluded = {x.strip() for x in settings.excluded_wallets.split(",") if x.strip()}
    if find_links:
        for trader in cfg.get("traders", []):
            sol = trader.get("solana")
            if not sol:
                continue
            rows = db.execute(
                "select to_address from wallet_relationships where source_wallet=? and chain='solana' "
                "group by to_address having coalesce(sum(amount_usd),0) >= 1000", (sol,)).fetchall()
            for (lw,) in rows:
                if lw == sol or lw in excluded:
                    continue
                for p in _bridge_payments(db, lw, since, bridges):
                    if p["time"] < since or p["usd_missing"] or p["usd"] < min_link_usd:
                        continue
                    if db.execute("select 1 from evm_trace where solana_tx=?", (p["tx"],)).fetchone():
                        continue
                    linked_untraced.append({
                        "trader": trader["name"], "paid_at": p["time"].isoformat(),
                        "paid_usd": round(p["usd"], 2), "solana_tx": p["tx"], "via_wallet": lw,
                        "note": f"nothing traced yet (paid by Solana linked wallet {lw})"})
        linked_untraced.sort(key=lambda b: b["paid_at"], reverse=True)
        report["linked_bridge_payments"] = len(linked_untraced)
        linked_untraced = linked_untraced[:LINKED_TRACE_CAP]
    # ---- automatic EVM link-finding (bridge trace + direct sends) ----------
    if find_links:
        from app.evm_links import LinkFinder
        finder = LinkFinder(ev, db_path, SOURCES_FILE, min_link_usd, offline)
        untraced = [b for b in report["bridge_only"] if b.get("note", "").startswith("nothing")]
        untraced += linked_untraced
        try:
            res = finder.run(cfg, untraced, lambda unit, when: _unit_price(unit, when, offline))
            report["new_linked_wallets"] = res["new_links"]
            report["link_skipped"] = res["skipped"]
        except Exception as exc:
            report["errors"].append(f"link-finding: {exc}")
    report["linked_wallets"] = len(cfg.get("linked", []))

    # ---- linked EVM wallets: normal on-chain swaps -------------------------
    for w in cfg.get("linked", []):
        added = _t(w["added_at"]) if w.get("added_at") else None
        start_w = max(filter(None, [alerts_start, added])) if (alerts_start or added) else None
        try:
            ev.sync(w["address"], since)
        except Exception as exc:
            report["errors"].append(f"linked {w['address'][:10]}: {exc}")
        buys, hold = linked_wallet_swaps(ev, w, since, alchemy_key, offline)
        src = next((t for t in cfg.get("traders", []) if t["name"] == w.get("linked_to")), {})
        for h in hold:
            if h["usd"] >= min_usd or h["reason"].startswith("no USD"):
                report["on_hold"].append(dict(h, trader=w.get("linked_to"), time=h["time"].isoformat()))
        for b in buys:
            report.setdefault("recent_buys", []).append({
                "chain": b["chain"], "token_address": b["token_address"], "transaction_hash": b["tx"],
                "buyer_address": b["wallet"], "trader": src.get("solana") or w.get("linked_to"),
                "timestamp": b["time"].isoformat(), "usd": b["usd"], "token_symbol": b["token_symbol"]})
            if b["usd"] < min_usd:
                continue
            alert = {
                "alert_type": "evm_linked",
                "chain": b["chain"], "chain_name": CHAIN_NAMES[b["chain"]],
                "timestamp": b["time"].isoformat().replace("+00:00", "Z"),
                "source_wallet": src.get("solana") or w.get("linked_to"),
                "trader": w.get("linked_to"),
                "buyer_address": b["wallet"],
                "token_address": b["token_address"], "token_symbol": b["token_symbol"],
                "token_amount": b["token_amount"], "purchase_usd": b["usd"], "total_spend_usd": b["usd"],
                "paid_with": b["paid_with"], "transaction_hash": b["tx"],
                "explorer": EXPLORERS[b["chain"]] + b["tx"], "hop_depth": 1,
                "link": w.get("link", {}),
            }
            if start_w and b["time"] < start_w:
                report["historical_purchases"].append(alert)
            else:
                report["alerts"].append(alert)

    # ---- EVM linked wallet sends a token back to the trader's EVM wallet ----
    # (added 23 Dec 2026 at the owner's request). Linked wallets are only ever
    # wallets that RECEIVED the trader's money (bridge trace or direct send),
    # so funders/airdroppers never alert. Base coins skipped; value =
    # amount x current DexScreener price, must be >= min_usd; no price -> skip.
    report["sent_back"], report["sent_back_no_price"] = [], 0
    db.execute("""create table if not exists sent_back_seen (
        tx text, sender text, token text, trader text, usd real, checked_at text,
        primary key (tx, sender, token, trader))""")
    from app.token_info import token_details
    for trader in cfg.get("traders", []):
        if trader.get("no_evm"):
            continue
        name, evm = trader["name"], trader["evm"].lower()
        links = {w["address"].lower(): w for w in cfg.get("linked", []) if w.get("linked_to") == name}
        if not links:
            continue
        for r in ev.transfers(evm, since):
            sender = (r.get("from") or "").lower()
            if r["direction"] != "in" or sender not in links or (r.get("to") or "").lower() != evm:
                continue
            unit = (r.get("asset") or "").upper()
            token = ((r.get("rawContract") or {}).get("address") or "").lower()
            if not token or unit in EVM_BASE or _money_unit(r) == "USD":
                continue
            if db.execute("select 1 from sent_back_seen where tx=? and sender=? and token=? and trader=?",
                          (r["hash"], sender, token, evm)).fetchone():
                continue
            info = {} if offline else token_details(r["chain"], token)
            amount = float(r.get("value") or 0)
            usd = amount * float(info["price_usd"]) if info.get("price_usd") else None
            if not offline:
                db.execute("insert or replace into sent_back_seen values (?,?,?,?,?,?)",
                           (r["hash"], sender, token, evm, usd, now.isoformat()))
            if usd is None:
                report["sent_back_no_price"] += 1
                continue
            if usd < min_usd:
                continue
            w = links[sender]
            report["sent_back"].append({
                "alert_type": "sent_back", "chain": r["chain"], "chain_name": CHAIN_NAMES[r["chain"]],
                "timestamp": r["metadata"]["blockTimestamp"], "source_wallet": evm,
                "trader": name, "trader_solana": trader.get("solana"), "sender": sender,
                "token_address": token, "token_symbol": info.get("symbol") or r.get("asset"),
                "token_amount": amount, "usd": round(usd, 2), "transaction_hash": r["hash"],
                "explorer": EXPLORERS[r["chain"]] + r["hash"],
                "link": {"strength": (w.get("link") or {}).get("strength", "UNKNOWN"),
                         "hop": int(w.get("hop", 1)),
                         "usd_from_trader": (w.get("link") or {}).get("usd_total") or 0},
            })
    db.commit()

    report["alchemy_requests"] = ev.requests
    report["refused"] = ev.speed.refused
    return report
