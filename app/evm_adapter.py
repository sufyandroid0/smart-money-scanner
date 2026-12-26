"""Alchemy EVM adapter: Ethereum, Base, BNB Chain, Robinhood Chain.

Fetches a wallet's incoming and outgoing transfers with alchemy_getAssetTransfers
and caches them in the same SQLite file (table evm_transfers), so later scans
only download what is new.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone

import threading

import httpx

from app.speed import SpeedGate

CHAINS = {
    "ethereum": "eth-mainnet",
    "base": "base-mainnet",
    "bnb": "bnb-mainnet",
    "robinhood": "robinhood-mainnet",
}
# 'internal' (native coin moved inside contracts) is only supported on some networks.
CATEGORIES = {
    "ethereum": ["external", "internal", "erc20"],
    "base": ["external", "internal", "erc20"],
    "bnb": ["external", "erc20"],
    "robinhood": ["external", "erc20"],
}
NATIVE = {"ethereum": "ETH", "base": "ETH", "bnb": "BNB", "robinhood": "ETH"}

SCHEMA = """
create table if not exists evm_transfers (
  chain text not null, wallet text not null, direction text not null,
  uid text not null, tx_hash text not null, block_time text not null,
  raw text not null, primary key (chain, wallet, direction, uid));
create index if not exists ix_evm_wallet_time on evm_transfers(wallet, block_time);
create table if not exists evm_sync (
  chain text not null, wallet text not null, direction text not null,
  newest_time text, synced_from text, primary key (chain, wallet, direction));
create table if not exists evm_out_check (
  chain text not null, wallet text not null, nonce text, checked_at text,
  primary key (chain, wallet));
"""
# Data saver (26 Dec 2026): a wallet's outgoing transfers are downloaded only when something
# new arrived on that chain, when the wallet sent a transaction itself (its counter moved),
# or at least once every OUT_REFRESH_HOURS. The counter costs a fraction of a download.
OUT_REFRESH_HOURS = 2


def _parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class EvmAdapter:
    def __init__(self, api_key: str, db_path: str, offline: bool = False):
        self.key = api_key
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        self.offline = offline
        self.requests = 0
        self.client = httpx.Client(timeout=90, limits=httpx.Limits(max_connections=20))
        self._lock = threading.Lock()
        # About 7 requests a second to start with; slows down by itself when refused.
        self.speed = SpeedGate(0.15)

    # ---------------------------------------------------------------- network
    def _call(self, chain: str, params: dict) -> dict:
        url = f"https://{CHAINS[chain]}.g.alchemy.com/v2/{self.key}"
        body = {"jsonrpc": "2.0", "id": 1, "method": "alchemy_getAssetTransfers", "params": [params]}
        for attempt in range(9):
            try:
                self.speed.wait()
                with self._lock:
                    self.requests += 1
                r = self.client.post(url, json=body)
                if r.status_code == 429:
                    self.speed.too_fast(min(1.0 + attempt, 8))
                    continue
                data = r.json()
                if "error" in data:
                    msg = str(data["error"].get("message", ""))
                    if "category" in msg.lower() and "internal" in params.get("category", []):
                        params = dict(params, category=[c for c in params["category"] if c != "internal"])
                        continue
                    raise RuntimeError(f"Alchemy {chain}: {msg[:200]}")
                return data["result"]
            except (httpx.TimeoutException, httpx.TransportError):
                if attempt >= 4:      # connection trouble (not a speed limit): give up sooner
                    break
                time.sleep(2 + attempt * 3)
        raise RuntimeError(f"Alchemy {chain}: request kept failing")

    def _call_raw(self, chain: str, method: str, params: list):
        """Any JSON-RPC call; returns 'result' or None."""
        url = f"https://{CHAINS[chain]}.g.alchemy.com/v2/{self.key}"
        for attempt in range(9):
            try:
                self.speed.wait()
                with self._lock:
                    self.requests += 1
                r = self.client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                if r.status_code == 429:
                    self.speed.too_fast(min(1.0 + attempt, 8))
                    continue
                data = r.json()
                if "error" in data:
                    return None
                return data.get("result")
            except (httpx.TimeoutException, httpx.TransportError, ValueError):
                if attempt >= 4:      # connection trouble (not a speed limit): give up sooner
                    break
                time.sleep(2 + attempt * 3)
        return None

    # ------------------------------------------------------------------ sync
    def _fetch_part(self, chain, direction, field, wallet, stop_at, newest):
        """Network only: transfers of one chain + direction newer than stop_at."""
        params = {"fromBlock": "0x0", "toBlock": "latest", field: wallet,
                  "category": CATEGORIES[chain], "withMetadata": True,
                  "excludeZeroValue": True, "maxCount": "0x3e8", "order": "desc"}
        top, keep = newest, []
        while True:
            res = self._call(chain, params)
            done = False
            for t in res.get("transfers", []):
                ts = t["metadata"]["blockTimestamp"]
                if _parse_time(ts) < stop_at:
                    done = True
                    break
                top = max(top or ts, ts)
                keep.append(t)
            key = res.get("pageKey")
            if done or not key:
                break
            params = dict(params, pageKey=key)
        return keep, top

    def sync(self, wallet: str, since: datetime, chains=None) -> None:
        """Download transfers newer than what is cached (and back to `since`).
        Since 24 Dec 2026 all chains and both directions are downloaded at the
        same time; saving stays one-by-one. If a chain fails, the others are
        still saved and the first error is raised afterwards."""
        if self.offline:
            return
        from concurrent.futures import ThreadPoolExecutor
        wallet = wallet.lower()
        parts = []
        for chain in chains or CHAINS:
            for direction, field in (("out", "fromAddress"), ("in", "toAddress")):
                row = self.db.execute(
                    "select newest_time, synced_from from evm_sync where chain=? and wallet=? and direction=?",
                    (chain, wallet, direction)).fetchone()
                newest, synced_from = (row or (None, None))
                need_back = synced_from is None or _parse_time(synced_from) > since
                stop_at = since if need_back else _parse_time(newest or synced_from)
                start = since.isoformat().replace("+00:00", "Z") if need_back else synced_from
                parts.append((chain, direction, field, stop_at, newest, start))

        def one(p):
            chain, direction, field, stop_at, newest, start = p
            try:
                return p, self._fetch_part(chain, direction, field, wallet, stop_at, newest)
            except Exception as exc:
                return p, exc

        checks = {c: (n, _parse_time(at)) for c, n, at in self.db.execute(
            "select chain, nonce, checked_at from evm_out_check where wallet=?", (wallet,)) if n and at}
        now = datetime.now(timezone.utc)

        def due(p):          # history missing or last full look too old: no shortcut
            return p[0] not in checks or \
                (now - checks[p[0]][1]).total_seconds() > OUT_REFRESH_HOURS * 3600 or \
                (p[4] is not None and p[3] != _parse_time(p[4]))

        def nonce(chain):
            try:
                return chain, self._call_raw(chain, "eth_getTransactionCount", [wallet, "latest"])
            except Exception:
                return chain, None

        with ThreadPoolExecutor(max_workers=min(10, len(parts))) as pool:
            counters = pool.map(nonce, sorted({p[0] for p in parts}))   # read before the downloads
            first = list(pool.map(one, [p for p in parts if p[1] == "in"]))
            counters = dict(counters)
            arrived = {p[0] for p, r in first
                       if isinstance(r, Exception) or (r[1] and (not p[4] or r[1] > p[4]))}
            outs = [p for p in parts if p[1] == "out" and (
                due(p) or p[0] in arrived or counters.get(p[0]) is None
                or counters[p[0]] != checks[p[0]][0])]
            results = first + list(pool.map(one, outs))
        first_error = None
        for (chain, direction, field, stop_at, newest, start), result in results:
            if isinstance(result, Exception):
                first_error = first_error or result
                continue
            keep, top = result
            for t in keep:
                self.db.execute(
                    "insert or ignore into evm_transfers values (?,?,?,?,?,?,?)",
                    (chain, wallet, direction, t["uniqueId"], t["hash"],
                     t["metadata"]["blockTimestamp"], json.dumps(t)))
            self.db.execute("insert or replace into evm_sync values (?,?,?,?,?)",
                            (chain, wallet, direction, top, start))
            if direction == "out" and counters.get(chain) is not None:
                self.db.execute("insert or replace into evm_out_check values (?,?,?,?)",
                                (chain, wallet, counters[chain], now.isoformat()))
        self.db.commit()
        if first_error is not None:
            raise first_error

    # ----------------------------------------------------------------- reads
    def transfers(self, wallet: str, since: datetime | None = None) -> list[dict]:
        wallet = wallet.lower()
        q = "select chain, direction, raw from evm_transfers where wallet=?"
        args = [wallet]
        if since:
            q += " and block_time >= ?"
            args.append(since.isoformat().replace("+00:00", "Z"))
        out = []
        for chain, direction, raw in self.db.execute(q + " order by block_time", args):
            t = json.loads(raw)
            t["chain"], t["direction"] = chain, direction
            t["time"] = _parse_time(t["metadata"]["blockTimestamp"])
            out.append(t)
        return out
