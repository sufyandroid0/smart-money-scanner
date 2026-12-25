"""Alert when a LINKED wallet sends a token back to its trader (Solana).

Added 23 Dec 2026 at the owner's request.

A wallet counts as linked only if the bot already follows it as STRONG or
MEDIUM for that trader (it received $1,000+ that started at the trader,
directly or through hops). So a funder or airdropper - a wallet that only
sends to the trader and never received money from them - is never linked and
never alerts (owner's choice: no alert for those).

Rules
- Only tokens: SOL, stablecoins and the other base coins are skipped
  (same list as buy alerts).
- Value must be at least min_usd ($1,495). Meme-token transfers carry no USD
  value in the saved data, so the value is amount x the token's price now on
  DexScreener. Tokens with no price are skipped (logged, no alert).
- Each transfer is checked once (table sent_back_seen).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from app.transaction_purchase_detector import BASE_MINTS, BASE_SYMBOLS

LINK_MIN_USD = 1000.0       # STRONG/MEDIUM, as everywhere else in the bot


def _owner(side: dict | None) -> str | None:
    return (side or {}).get("address")


def find_sent_back(db_path: str, since: datetime, min_usd: float, offline: bool = False,
                   followed=None) -> dict:
    """followed: the linked wallets this scan really follows. Exchanges, bridges, busy
    services and excluded wallets also received the trader's money but are not followed,
    so they never count as linked here (25 Dec 2026)."""
    from app.token_info import token_details
    db = sqlite3.connect(db_path)
    db.execute("""create table if not exists sent_back_seen (
        tx text, sender text, token text, trader text, usd real, checked_at text,
        primary key (tx, sender, token, trader))""")
    out = {"alerts": [], "skipped": []}
    sources = [r[0] for r in db.execute(
        "select address from source_wallets where chain='solana' and active=1")]
    since_s = since.strftime("%Y-%m-%dT%H:%M:%S")
    for src in sources:
        links = {a: (usd, hop) for a, usd, hop in db.execute(
            "select to_address, coalesce(sum(amount_usd),0), min(hop_depth) from wallet_relationships "
            "where source_wallet=? and chain='solana' group by to_address "
            "having coalesce(sum(amount_usd),0) >= ?", (src, LINK_MIN_USD))}
        links.pop(src, None)
        if followed is not None:
            links = {a: v for a, v in links.items() if a in followed}
        if not links:
            continue
        rows = db.execute(
            "select tx_hash, block_time, raw from cached_transfers "
            "where wallet=? and flow='in' and block_time>=?", (src, since_s)).fetchall()
        for tx, bt, raw in rows:
            p = json.loads(raw)
            sender = _owner(p.get("fromAddressOwner")) or _owner(p.get("fromAddress"))
            if sender not in links:
                continue
            if _owner(p.get("toAddressOwner")) not in (None, src) and _owner(p.get("toAddress")) != src:
                continue
            mint = _owner(p.get("tokenAddress"))
            sym = (p.get("tokenSymbol") or "").upper()
            if not mint or mint in BASE_MINTS or sym in BASE_SYMBOLS:
                continue
            if db.execute("select 1 from sent_back_seen where tx=? and sender=? and token=? and trader=?",
                          (tx, sender, mint, src)).fetchone():
                continue
            amount = float(p.get("unitValue") or 0)
            usd = p.get("historicalUSD")
            info = {} if offline else token_details("solana", mint)
            if usd in (None, "") and info.get("price_usd"):
                usd = amount * float(info["price_usd"])
            usd = float(usd) if usd not in (None, "") else None
            if not offline:
                db.execute("insert or replace into sent_back_seen values (?,?,?,?,?,?)",
                           (tx, sender, mint, src, usd, datetime.now(timezone.utc).isoformat()))
            if usd is None:
                out["skipped"].append({"tx": tx, "token": mint, "reason": "no price"})
                continue
            if usd < min_usd:
                continue
            link_usd, hop = links[sender]
            out["alerts"].append({
                "alert_type": "sent_back", "chain": "solana", "timestamp": bt,
                "source_wallet": src, "sender": sender, "token_address": mint,
                "token_symbol": info.get("symbol") or sym or None, "token_amount": amount,
                "usd": round(usd, 2), "transaction_hash": tx,
                "link": {"strength": "STRONG" if link_usd >= 10000 else "MEDIUM",
                         "hop": hop, "usd_from_trader": round(link_usd, 2)},
            })
    db.commit()
    return out
