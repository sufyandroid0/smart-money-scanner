"""Combined buys: one trader buys the same coin in several smaller buys (25 Dec 2026).

A buy of MIN_PURCHASE_USD or more has its own alert, so only smaller buys are added
up here. When one trader's smaller buys of one coin (same chain + contract) reach
MIN_PURCHASE_USD within COMBINED_BUY_HOURS, one alert is sent and those buys are
marked as used: they are never counted again, so the same buys can't alert twice.

A trader = a source wallet together with its linked wallets, as in group buys.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from app.group_buys import _t

SCHEMA = """
create table if not exists combined_buy_events (
  chain text, token text, tx text, buyer text, trader text, bought_at text,
  usd real, symbol text, status text default 'new',
  primary key (chain, token, tx, buyer));
create index if not exists ix_cbe_time on combined_buy_events(status, bought_at);
"""
DUST_USD = 1.0


class CombinedBuys:
    def __init__(self, db_path: str, min_usd: float, hours: float = 24):
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        self.min_usd, self.hours = float(min_usd), hours

    def record(self, buys: list[dict]) -> None:
        for b in buys:
            try:
                usd = float(b.get("usd") or 0)
            except (TypeError, ValueError):
                continue
            if not DUST_USD <= usd < self.min_usd or not b.get("token_address"):
                continue
            self.db.execute(
                "insert or ignore into combined_buy_events values (?,?,?,?,?,?,?,?,'new')",
                (b["chain"], b["token_address"], b["transaction_hash"], b["buyer_address"],
                 b["trader"], _t(b["timestamp"]).astimezone(timezone.utc).isoformat(), usd,
                 b.get("token_symbol")))
        self.db.commit()

    def _candidates(self, not_before: datetime | None) -> list[dict]:
        since = datetime.now(timezone.utc) - timedelta(hours=self.hours + 24)
        if not_before and not_before > since:
            since = not_before
        groups: dict = {}
        for chain, token, tx, buyer, trader, at, usd, sym, status in self.db.execute(
                "select chain, token, tx, buyer, trader, bought_at, usd, symbol, status "
                "from combined_buy_events where status in ('new','ok') and bought_at >= ? "
                "order by bought_at", (since.isoformat(),)):
            groups.setdefault((chain, token, trader), []).append(
                {"tx": tx, "buyer": buyer, "time": at, "usd": usd, "symbol": sym, "status": status})
        out = []
        for (chain, token, trader), buys in groups.items():
            for end in reversed(buys):          # newest window that reaches the limit
                start = _t(end["time"]) - timedelta(hours=self.hours)
                part = [b for b in buys if start <= _t(b["time"]) <= _t(end["time"])]
                if sum(b["usd"] for b in part) >= self.min_usd:
                    out.append({"chain": chain, "token": token, "trader": trader, "buys": part,
                                "symbol": next((b["symbol"] for b in part if b["symbol"]), None)})
                    break
        return out

    def _set(self, group: dict, buy: dict, status: str) -> None:
        self.db.execute("update combined_buy_events set status=? where chain=? and token=? and tx=? and buyer=?",
                        (status, group["chain"], group["token"], buy["tx"], buy["buyer"]))
        self.db.commit()

    def find(self, not_before: datetime | None = None, confirm=None) -> list[dict]:
        """Groups to alert now. confirm(group, buy) -> bool checks one Solana buy, only for
        groups that already reach the limit; a refused buy is dropped and the total redone."""
        ready = []
        for group in self._candidates(not_before):
            if confirm and group["chain"] == "solana":
                try:
                    for b in group["buys"]:
                        if b["status"] == "new":
                            b["status"] = "ok" if confirm(group, b) else "rejected"
                            self._set(group, b, b["status"])
                except Exception:       # data service trouble: this group waits for the next scan
                    continue
                group["buys"] = [b for b in group["buys"] if b["status"] == "ok"]
            group["usd"] = sum(b["usd"] for b in group["buys"])
            if group["usd"] >= self.min_usd:
                ready.append(group)
        return ready

    def mark_sent(self, group: dict) -> None:
        for b in group["buys"]:
            self._set(group, b, "sent")
