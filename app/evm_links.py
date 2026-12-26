"""Automatic EVM link-finding.

Rule 1 - bridge trace:
  A trader paid the bridge (Relay.link) on Solana and nothing arrived in their
  own EVM wallet. Look on Ethereum, Base, BNB Chain and Robinhood Chain for the
  bridge's delivery in the seconds after the payment. If exactly ONE delivery of
  the same amount (99%-100.1%, within 5 s) went to a personal wallet, that
  wallet becomes linked to the trader.

Rule 2 - direct sends:
  A trader's EVM wallet (or an already linked EVM wallet, up to 7 hops) sends at
  least MIN_LINK_USD of real money to a personal wallet -> that wallet is linked.

Never linked: contracts (routers, token contracts), very busy wallets
(1000+ transfers in or out - exchange-style), the traders' own wallets.
Links are money trails, not proof of ownership.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from app.evm_adapter import CHAINS, CATEGORIES

# Addresses that deliver Relay fills on EVM. Inferred from our data: they send
# the bridged funds to the traders' wallets within seconds of a Solana payment.
SOLVERS = ["0xf70da97812cb96acdf810712aa562db8dfa3dbef",
           "0x0729e2a4716d9f7dd17858d5d504426d228697f7"]
MAX_HOPS = 5   # owner: 5 hops (was 7), 23 Dec 2026
BUSY = 1000

SCHEMA = """
create table if not exists evm_addr_info (chain text, address text, is_contract int, busy int,
  checked_at text, primary key (chain, address));
create table if not exists evm_trace (solana_tx text primary key, result text, traced_at text);
"""


def strength(usd: float) -> str:
    return "STRONG" if usd >= 10000 else "MEDIUM" if usd >= 1000 else "WEAK" if usd >= 100 else "VERY WEAK"


class LinkFinder:
    def __init__(self, ev, db_path: str, sources_file: str, min_link_usd: float, offline: bool):
        self.ev, self.offline, self.min_link = ev, offline, min_link_usd
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        self.file = sources_file
        self.new_links: list[dict] = []
        self.skipped: list[dict] = []

    # ------------------------------------------------------------ helpers
    def _rpc(self, chain, method, params):
        return self.ev._call_raw(chain, method, params)

    def addr_info(self, chain: str, addr: str) -> tuple[bool, bool] | None:
        """(is_contract, busy) for an address, cached. None if unknown (offline)."""
        row = self.db.execute("select is_contract, busy from evm_addr_info where chain=? and address=?",
                              (chain, addr)).fetchone()
        if row:
            return bool(row[0]), bool(row[1])
        if self.offline:
            return None
        code = self._rpc(chain, "eth_getCode", [addr, "latest"]) or "0x"
        is_contract = code not in ("0x", "0x0", "")
        busy = False
        if not is_contract:
            for field in ("fromAddress", "toAddress"):
                res = self._rpc(chain, "alchemy_getAssetTransfers", [{
                    "fromBlock": "0x0", "toBlock": "latest", field: addr,
                    "category": CATEGORIES[chain], "excludeZeroValue": True, "maxCount": hex(BUSY)}]) or {}
                if len(res.get("transfers", [])) >= BUSY:
                    busy = True
                    break
        self.db.execute("insert or replace into evm_addr_info values (?,?,?,?,?)",
                        (chain, addr, int(is_contract), int(busy), datetime.now(timezone.utc).isoformat()))
        self.db.commit()
        return is_contract, busy

    def _block_at(self, chain: str, ts: int) -> int:
        """First block with timestamp >= ts: estimate, bracket, then binary search."""
        cache = self.__dict__.setdefault("_bts", {})
        def bts(n):
            if (chain, n) not in cache:
                cache[(chain, n)] = int(self._rpc(chain, "eth_getBlockByNumber", [hex(n), False])["timestamp"], 16)
            return cache[(chain, n)]
        head = int(self._rpc(chain, "eth_blockNumber", []), 16)
        th = bts(head)
        avg = max(1e-3, (th - bts(head - 20000)) / 20000)
        guess = max(1, min(head, head - int((th - ts) / avg)))
        step = 200
        lo, hi = max(1, guess - step), min(head, guess + step)
        for _ in range(20):                      # widen until ts is inside [lo, hi]
            moved = False
            if bts(lo) > ts and lo > 1:
                lo = max(1, lo - step); moved = True
            if bts(hi) < ts and hi < head:
                hi = min(head, hi + step); moved = True
            if not moved:
                break
            step *= 2
        while lo < hi:                           # binary search
            mid = (lo + hi) // 2
            if bts(mid) < ts:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _save(self, cfg: dict) -> None:
        with open(self.file, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)

    def _add_link(self, cfg, address, trader, hop, via, usd, evidence, how, origin):
        address = address.lower()
        for w in cfg.setdefault("linked", []):
            if w["address"].lower() == address:
                ev = w.setdefault("evidence", [])
                if evidence in ev:
                    return None
                ev.append(evidence)
                link = w.setdefault("link", {})
                link["usd_total"] = round(float(link.get("usd_total") or 0) + usd, 2)
                link["transfers"] = int(link.get("transfers") or 0) + 1
                link["strength"] = strength(link["usd_total"])
                return None
        entry = {"address": address, "linked_to": trader, "hop": hop, "via": via, "origin": origin,
                 "added_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                 "evidence": [evidence],
                 "link": {"strength": strength(usd), "usd_total": round(usd, 2), "transfers": 1, "how": how}}
        cfg["linked"].append(entry)
        self.new_links.append(entry)
        return entry

    def _personal_wallet(self, chain, addr, known) -> str | None:
        """None if fine to link, else the reason it is skipped."""
        if addr in known:
            return "already a trader wallet"
        info = self.addr_info(chain, addr)
        if info is None:
            return "unknown (offline)"
        if info[0]:
            return "contract"
        if info[1]:
            return "very busy (exchange-style)"
        return None

    # ------------------------------------------------------------- rule 1
    def trace_bridge_payments(self, cfg: dict, untraced: list[dict]) -> None:
        known = {t["evm"].lower() for t in cfg.get("traders", [])} | set(cfg.get("removed_evm", []))
        for p in untraced:
            if p["paid_usd"] < self.min_link or self.offline:
                continue
            done = self.db.execute("select result from evm_trace where solana_tx=?", (p["solana_tx"],)).fetchone()
            if done:
                continue
            t = datetime.fromisoformat(p["paid_at"])
            usd = p["paid_usd"]
            hits = []
            for chain in CHAINS:
                b0 = self._block_at(chain, int((t - timedelta(seconds=20)).timestamp()))
                b1 = self._block_at(chain, int((t + timedelta(seconds=60)).timestamp()))
                for s in SOLVERS:
                    res = self._rpc(chain, "alchemy_getAssetTransfers", [{
                        "fromBlock": hex(b0), "toBlock": hex(b1), "fromAddress": s,
                        "category": CATEGORIES[chain], "withMetadata": True,
                        "excludeZeroValue": True, "maxCount": "0x3e8"}]) or {}
                    for x in res.get("transfers", []):
                        unit = (x.get("asset") or "").upper()
                        if unit not in ("USDC", "USDT", "USDG", "DAI", "USD1"):
                            continue
                        from app.evm_monitor import _money_unit
                        x["chain"] = chain
                        if _money_unit(x) != "USD":      # fake look-alike token
                            continue
                        ts = datetime.fromisoformat(x["metadata"]["blockTimestamp"].replace("Z", "+00:00"))
                        v = float(x.get("value") or 0)
                        if abs((ts - t).total_seconds()) <= 5 and 0.99 * usd <= v <= 1.001 * usd:
                            hits.append({"chain": chain, "to": x["to"].lower(), "value": v, "hash": x["hash"]})
            result = {"hits": hits}
            if len(hits) == 1:
                h = hits[0]
                reason = self._personal_wallet(h["chain"], h["to"], known)
                if reason:
                    result["skipped"] = reason
                    self.skipped.append({"address": h["to"], "reason": reason, "trader": p["trader"]})
                else:
                    payer = (f"{p['trader']}'s Solana linked wallet {p['via_wallet']}"
                             if p.get("via_wallet") else p["trader"])
                    how = (f"{payer} paid ${usd:,.2f} to the bridge on Solana ({p['paid_at'][:16]}); "
                           f"{h['value']:,.2f} USD arrived at this wallet on {h['chain']} within 5 s. "
                           f"Inferred from timing and amount, not proof of ownership.")
                    self._add_link(cfg, h["to"], p["trader"], 1, "bridge", h["value"],
                                   f"sol:{p['solana_tx']}", how, "auto: bridge trace")
                    result["linked"] = h["to"]
            elif len(hits) > 1:
                result["skipped"] = "several matching deliveries - ambiguous"
            self.db.execute("insert or replace into evm_trace values (?,?,?)",
                            (p["solana_tx"], json.dumps(result), datetime.now(timezone.utc).isoformat()))
            self.db.commit()

    # ------------------------------------------------------------- rule 2
    def direct_sends(self, cfg: dict, price) -> None:
        from app.evm_monitor import _money_unit
        known = {t["evm"].lower() for t in cfg.get("traders", [])} | set(cfg.get("removed_evm", []))
        queue = [(t["evm"].lower(), t["name"], 0) for t in cfg.get("traders", []) if not t.get("no_evm")]
        queue += [(w["address"].lower(), w["linked_to"], int(w.get("hop", 1))) for w in cfg.get("linked", [])]
        seen = set()
        while queue:
            addr, trader, hop = queue.pop(0)
            if addr in seen or hop >= MAX_HOPS:
                continue
            seen.add(addr)
            totals: dict = {}
            for x in self.ev.transfers(addr):
                unit = _money_unit(x)
                if x["direction"] != "out" or not unit:
                    continue
                pr = price(unit, x["time"])
                if pr is None:
                    continue
                d = totals.setdefault((x["chain"], x["to"].lower()), {"usd": 0.0, "n": 0, "first": x["hash"]})
                d["usd"] += float(x.get("value") or 0) * pr
                d["n"] += 1
            for (chain, to), d in totals.items():
                if d["usd"] < self.min_link or to in seen:
                    continue
                if any(w["address"].lower() == to for w in cfg.get("linked", [])):
                    continue
                reason = self._personal_wallet(chain, to, known)
                if reason:
                    if reason not in ("contract", "already a trader wallet"):
                        self.skipped.append({"address": to, "reason": reason, "trader": trader})
                    continue
                how = (f"Received ${d['usd']:,.2f} in {d['n']} transfer(s) on {chain} directly from "
                       f"{addr} ({'trader' if hop == 0 else 'linked'} wallet of {trader}). "
                       f"A money trail, not proof of ownership.")
                entry = self._add_link(cfg, to, trader, hop + 1, addr, d["usd"], f"evm:{d['first']}",
                                       how, "auto: direct send")
                if entry:
                    entry["link"]["transfers"] = d["n"]
                    queue.append((to, trader, hop + 1))

    def run(self, cfg: dict, untraced: list[dict], price) -> dict:
        before = json.dumps(cfg.get("linked", []), sort_keys=True)
        self.trace_bridge_payments(cfg, untraced)
        self.direct_sends(cfg, price)
        if json.dumps(cfg.get("linked", []), sort_keys=True) != before:
            self._save(cfg)
        return {"new_links": self.new_links, "skipped": self.skipped}
