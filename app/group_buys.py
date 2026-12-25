"""Group-buy alerts: several of your traders buy the same token within a time window.

Every scan stores ALL detected buys (any size >= GROUP_BUY_MIN_USD, Solana and EVM)
in the table group_buy_events. A trader = a source wallet together with its linked
wallets, so one person using several wallets counts once.

An alert is sent when at least GROUP_BUY_MIN_TRADERS different traders bought the
same token (same chain + contract) within GROUP_BUY_HOURS. It is sent again only if
GROUP_BUY_UPDATE_STEP more traders join later.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

SCHEMA = """
create table if not exists group_buy_events (
  chain text, token text, tx text, buyer text, trader text, bought_at text,
  usd real, symbol text, primary key (chain, token, tx, buyer));
create index if not exists ix_gbe_token on group_buy_events(chain, token, bought_at);
create table if not exists group_buy_sent (
  chain text, token text, sent_at text, traders int, primary key (chain, token, sent_at));
"""


def _t(s) -> datetime:
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


class GroupBuys:
    def __init__(self, db_path: str, min_traders: int = 3, hours: float = 24,
                 min_usd: float = 100, update_step: int = 2):
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        self.min_traders, self.hours, self.min_usd, self.step = min_traders, hours, min_usd, update_step

    def record(self, buys: list[dict]) -> int:
        """buys: dicts with chain, token_address, transaction_hash, buyer_address,
        trader (source key), timestamp, usd, token_symbol."""
        n = 0
        for b in buys:
            try:
                usd = float(b.get("usd") or 0)
            except (TypeError, ValueError):
                usd = 0.0
            if usd < self.min_usd or not b.get("token_address"):
                continue
            cur = self.db.execute(
                "insert or ignore into group_buy_events values (?,?,?,?,?,?,?,?)",
                (b["chain"], b["token_address"], b["transaction_hash"], b["buyer_address"],
                 b["trader"], _t(b["timestamp"]).isoformat(), usd, b.get("token_symbol")))
            n += cur.rowcount
        self.db.commit()
        return n

    def find(self, not_before: datetime | None = None) -> list[dict]:
        """Groups that should be alerted now."""
        now = datetime.now(timezone.utc)
        since = now - timedelta(hours=self.hours)
        if not_before and not_before > since:
            since = not_before
        rows = self.db.execute(
            "select chain, token, buyer, trader, bought_at, usd, symbol, tx from group_buy_events "
            "where bought_at >= ? order by bought_at", (since.isoformat(),)).fetchall()
        by_token: dict = {}
        for chain, token, buyer, trader, at, usd, sym, tx in rows:
            by_token.setdefault((chain, token), []).append(
                {"buyer": buyer, "trader": trader, "time": at, "usd": usd, "symbol": sym, "tx": tx})
        out = []
        for (chain, token), buys in by_token.items():
            traders = {}
            for b in buys:
                traders.setdefault(b["trader"], []).append(b)
            if len(traders) < self.min_traders:
                continue
            last = self.db.execute(
                "select traders from group_buy_sent where chain=? and token=? and sent_at>=? "
                "order by sent_at desc limit 1",
                (chain, token, (now - timedelta(hours=self.hours)).isoformat())).fetchone()
            if last and len(traders) < last[0] + self.step:
                continue
            out.append({"chain": chain, "token": token, "traders": traders,
                        "symbol": next((b["symbol"] for b in buys if b["symbol"]), None),
                        "update": bool(last)})
        return out

    def mark_sent(self, group: dict) -> None:
        self.db.execute("insert or ignore into group_buy_sent values (?,?,?,?)",
                        (group["chain"], group["token"], datetime.now(timezone.utc).isoformat(),
                         len(group["traders"])))
        self.db.commit()
