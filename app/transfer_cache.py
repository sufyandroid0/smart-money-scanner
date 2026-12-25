"""
Arkham download cache - saves API credits.

CachedArkhamAdapter has the same methods the scanner already uses
(get_transfers, get_transfer_count, get_transaction, normalize_transfer),
so the scanning logic does not change. It sits between the scanner and
Arkham and stores everything it downloads in SQLite.

Transfers
  * First time a wallet is seen: download its full history once (oldest
    first, 1,000 rows per request) and save every row.
  * After that: ask Arkham for the NEWEST transfers first and stop as soon
    as a page reaches rows already saved. Usually one small request.
  * If a longer history window is requested than was saved, the full
    history is downloaded again (existing rows are not duplicated).

Transaction details (/tx) are saved in the existing observed_transactions
table and never requested twice.

"How busy is this address" counts are reused for COUNT_MAX_AGE_DAYS.

offline=True never calls Arkham: it uses saved data only and reports any
wallet that has no saved history.

self.calls counts every real Arkham request made through this object.
"""
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from app.arkham_adapter import ArkhamAdapter
from app.models import (
    CachedTransfer, WalletSyncState, CachedTransferCount, ObservedTransaction,
    WalletLastSignature,
)

# Credit saver: a quiet linked wallet is NOT downloaded again until it does
# something itself; that download then also brings in everything sent to it since.
# This daily full download is only a safety net (24 h: owner's choice, 25 Dec 2026).
FULL_REFRESH_HOURS = 24
# A very recent transaction may not be in the full history yet, so it is not
# remembered as "seen"; the wallet is downloaded in full once more next scan.
SETTLE_SECONDS = 600

FULL_PAGE = 1000          # rows per request for a first, full download
UPDATE_PAGE = 100         # rows per request when checking for new activity
MAX_UPDATE_PAGES = 50     # safety stop for very active wallets
COUNT_MAX_AGE_DAYS = 7


def window_to_timedelta(window):
    """'365d' -> 365 days, '24h' -> 24 hours. Unknown -> None."""
    match = re.fullmatch(r"\s*(\d+)\s*([dhwm])\s*", str(window or "").lower())
    if not match:
        return None
    number, unit = int(match.group(1)), match.group(2)
    return {"d": timedelta(days=number), "h": timedelta(hours=number),
            "w": timedelta(weeks=number), "m": timedelta(days=30 * number)}[unit]


def _transfer_id(raw):
    if raw.get("id"):
        return str(raw["id"])
    parts = (raw.get("transactionHash"), raw.get("tokenSymbol"), raw.get("unitValue"),
             str(raw.get("fromAddress")), str(raw.get("toAddress")))
    return "|".join(str(p) for p in parts)[:220]


class CachedArkhamAdapter:
    normalize_transfer = ArkhamAdapter.normalize_transfer
    get_address = staticmethod(ArkhamAdapter.get_address)
    _owner_details = staticmethod(ArkhamAdapter._owner_details)

    def __init__(self, session_factory, api=None, offline=False, chain="solana",
                 now=None, lazy_inflows=True, provider=None):
        self.session_factory = session_factory
        self.offline = bool(offline)
        self.chain = chain
        self._api = api
        self._now = now
        self.calls = Counter()
        self.warnings = []
        # lazy_inflows: for an already-synced wallet, only check its INCOMING
        # transfers when its OUTGOING transfers changed in this scan. Every
        # purchase spends something, so it always shows up as an outgoing
        # transfer; incoming rows missed meanwhile are caught up later because
        # updates page back until they reach rows already saved.
        # Requires the scanner to ask for "out" before "in" (it does).
        self.lazy_inflows = bool(lazy_inflows)
        self._out_changed = set()
        self._helius_synced = set()
        self.quiet_skipped = 0     # wallets with nothing new (10-credit call saved)
        if provider is None:
            provider = "helius" if (api is not None and hasattr(api, "fetch_wallet_rows")) else "arkham"
        self.provider = provider

    # ------------------------------------------------------------ basics
    @property
    def api(self):
        if self.offline:
            raise RuntimeError("Offline mode: Arkham API calls are disabled.")
        if self._api is None:
            self._api = ArkhamAdapter()
        return self._api

    def now(self):
        return self._now or datetime.now(timezone.utc)

    def _known_ids(self, db, wallet, flow):
        return set(db.scalars(select(CachedTransfer.transfer_id).where(
            CachedTransfer.chain == self.chain, CachedTransfer.wallet == wallet,
            CachedTransfer.flow == flow)).all())

    def _store(self, db, wallet, flow, rows, known):
        added = 0
        for raw in rows:
            tid = _transfer_id(raw)
            if tid in known:
                continue
            known.add(tid)
            db.add(CachedTransfer(
                chain=self.chain, wallet=wallet, flow=flow, transfer_id=tid,
                tx_hash=str(raw.get("transactionHash") or ""),
                block_time=str(raw.get("blockTimestamp") or ""),
                raw=json.dumps(raw, separators=(",", ":")),
            ))
            added += 1
        return added

    # ------------------------------------------------------------ transfers
    def get_transfers(self, wallet, flow="out", time_last="30d", limit=1000,
                      max_records=10000, sort_dir="asc", since=None):
        """Sync the wallet, then return its saved rows in the window.
        since: optional 'YYYY-MM-DDTHH:MM:SSZ'; only rows newer than it are returned
        (the sync itself is unchanged)."""
        if flow not in ("in", "out"):
            raise ValueError("Cached transfers support flow 'in' or 'out'.")
        with self.session_factory() as db:
            state = db.scalar(select(WalletSyncState).where(
                WalletSyncState.chain == self.chain, WalletSyncState.wallet == wallet,
                WalletSyncState.flow == flow))
            if self.offline:
                if state is None:
                    self.warnings.append(f"offline: no saved {flow} history for {wallet}")
            elif self._is_helius():
                self._helius_sync(db, wallet, time_last, max_records)
                db.commit()
            else:
                wanted = window_to_timedelta(time_last)
                saved = window_to_timedelta(state.history_window) if state else None
                needs_full = (state is None or wanted is None or saved is None
                              or wanted > saved)
                if needs_full:
                    self._full_download(db, wallet, flow, time_last, max_records, state)
                elif (flow == "in" and self.lazy_inflows
                      and wallet not in self._out_changed):
                    pass   # nothing went out, so no purchase; skip the request
                else:
                    if self._update(db, wallet, flow, time_last, state) and flow == "out":
                        self._out_changed.add(wallet)
                db.commit()
            return self._saved_rows(db, wallet, flow, time_last, since)

    # ------------------------------------------------------------ Helius
    def _is_helius(self):
        return self._api is not None and hasattr(self._api, "fetch_wallet_rows")

    def uses_helius(self):
        """True when Helius is the data source (also in offline mode)."""
        return self.provider == "helius"

    def usage(self):
        """What this scan used from the data provider."""
        if self._is_helius():
            return {"provider": "helius", "requests": self._api.requests,
                    "credits": self._api.credits, "quiet_wallets_skipped": self.quiet_skipped,
                    "refused": getattr(self._api, "refused", 0)}
        if self.uses_helius():
            return {"provider": "helius", "requests": 0, "credits": 0}
        return {"provider": "arkham", "requests": sum(self.calls.values()),
                "by_endpoint": dict(self.calls)}

    def _helius_plan(self, db, wallet, time_last):
        """Which part of the wallet's history to ask Helius for."""
        states = {s.flow: s for s in db.scalars(select(WalletSyncState).where(
            WalletSyncState.chain == self.chain, WalletSyncState.wallet == wallet)).all()}
        newest = db.scalar(select(CachedTransfer.block_time).where(
            CachedTransfer.chain == self.chain, CachedTransfer.wallet == wallet
        ).order_by(CachedTransfer.block_time.desc()).limit(1))
        if states and newest:
            gte = datetime.fromisoformat(newest.replace("Z", "+00:00")).timestamp()
        else:
            span = window_to_timedelta(time_last) or timedelta(days=365)
            gte = (self.now() - span).timestamp()
        return states, gte

    def _helius_store(self, db, wallet, time_last, max_records, states, rows, truncated):
        known_tx = set(db.scalars(select(CachedTransfer.tx_hash).where(
            CachedTransfer.chain == self.chain, CachedTransfer.wallet == wallet)).all())
        known = {f: self._known_ids(db, wallet, f) for f in ("in", "out")}
        for raw in rows:
            if raw["transactionHash"] in known_tx:
                continue
            frm = (raw.get("fromAddress") or {}).get("address")
            to = (raw.get("toAddress") or {}).get("address")
            if wallet not in (frm, to) or frm == to:
                continue          # keep only this wallet's own movements
            flow = "in" if to == wallet else "out"
            self._store(db, wallet, flow, [raw], known[flow])
        if truncated:
            # The newest transactions were kept; older ones are missing. The
            # wallet is still marked as synced so it is never re-downloaded.
            self.warnings.append(f"Helius: only the newest {max_records} transactions kept "
                                 f"for {wallet}; older history missing (FIFO approximate)")
        stamp = self.now().replace(tzinfo=None)
        for flow in ("in", "out"):
            if flow in states:
                states[flow].last_sync_at = stamp
            else:
                db.add(WalletSyncState(chain=self.chain, wallet=wallet, flow=flow,
                                       history_window=str(time_last),
                                       full_sync_at=stamp, last_sync_at=stamp))

    def _helius_sync(self, db, wallet, time_last, max_records):
        """One Helius history request covers both directions, so each wallet
        is synced once per scan. New wallets: full window. Known wallets:
        only transactions newer than the newest saved one (from Arkham or
        Helius); transactions already saved are skipped."""
        if wallet in self._helius_synced:
            return
        self._helius_synced.add(wallet)
        states, gte = self._helius_plan(db, wallet, time_last)
        rows, count, truncated = self._api.fetch_wallet_rows(wallet, gte, max_txs=max_records)
        self._helius_store(db, wallet, time_last, max_records, states, rows, truncated)

    def prefetch(self, wallets, time_last, max_records, workers=6, always=()):
        """Download several wallets' new Helius history AT THE SAME TIME
        (added 24 Dec 2026 to speed up scans). Only the network part runs in
        parallel; saving to the database stays one-by-one. A wallet whose
        download fails here is simply synced again the normal way later.

        Credit saver (25 Dec 2026): wallets not in `always` (the traders) that
        already have saved history first get a 1-credit "anything new?" check;
        the 10-credit download is skipped when their newest transaction is the
        same as last time and the last full download is < FULL_REFRESH_HOURS old."""
        if self.offline or not self._is_helius() or workers <= 1:
            return 0
        todo = list(dict.fromkeys(w for w in wallets if w not in self._helius_synced))
        if not todo:
            return 0
        from concurrent.futures import ThreadPoolExecutor
        always = set(always)
        now = self.now().replace(tzinfo=None)
        plans, last = {}, {}
        with self.session_factory() as db:
            for w in todo:
                states, plans[w] = self._helius_plan(db, w, time_last)
                if w in always or not states:
                    continue
                row = db.scalar(select(WalletLastSignature).where(
                    WalletLastSignature.chain == self.chain, WalletLastSignature.wallet == w))
                fresh = row is not None and now - row.full_at < timedelta(hours=FULL_REFRESH_HOURS)
                last[w] = row.signature if fresh else None

        def one(wallet):
            """-> (wallet, rows | None = nothing new | exception, signature to remember)"""
            try:
                remember = None
                if wallet in last:
                    sig, when = self._api.newest_signature(wallet)
                    if sig == last[wallet]:
                        return wallet, None, None
                    if when is None or self.now().timestamp() - when > SETTLE_SECONDS:
                        remember = sig
                return wallet, self._api.fetch_wallet_rows(
                    wallet, plans[wallet], max_txs=max_records), remember
            except Exception as exc:     # retried later by the normal sync
                return wallet, exc, None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(one, todo))
        done = 0
        with self.session_factory() as db:
            for wallet, result, remember in results:
                if isinstance(result, Exception):
                    continue
                self._helius_synced.add(wallet)
                if result is None:
                    self.quiet_skipped += 1
                    continue
                rows, count, truncated = result
                states, _ = self._helius_plan(db, wallet, time_last)
                self._helius_store(db, wallet, time_last, max_records, states, rows, truncated)
                if remember is not None:
                    row = db.scalar(select(WalletLastSignature).where(
                        WalletLastSignature.chain == self.chain, WalletLastSignature.wallet == wallet))
                    if row is None:
                        db.add(WalletLastSignature(chain=self.chain, wallet=wallet,
                                                   signature=remember, full_at=now))
                    else:
                        row.signature, row.full_at = remember, now
                done += 1
            db.commit()
        return done

    def transactions_last_day(self, wallet):
        """Cached for COUNT_MAX_AGE_DAYS (stored as flow 'day')."""
        with self.session_factory() as db:
            row = db.scalar(select(CachedTransferCount).where(
                CachedTransferCount.chain == self.chain,
                CachedTransferCount.wallet == wallet, CachedTransferCount.flow == "day"))
            fresh = row is not None and (
                self.now().replace(tzinfo=None) - row.checked_at
                < timedelta(days=COUNT_MAX_AGE_DAYS))
            if fresh or self.offline or not self._is_helius():
                return row.count if row else None
            count = self._api.transactions_last_day(wallet)
            stamp = self.now().replace(tzinfo=None)
            if row is None:
                db.add(CachedTransferCount(chain=self.chain, wallet=wallet, flow="day",
                                           count=count, checked_at=stamp))
            else:
                row.count, row.checked_at = count, stamp
            db.commit()
            return count

    def get_token_info(self, mint):
        if self.offline or not self._is_helius():
            return {}
        return self._api.get_token_info(mint)

    def _full_download(self, db, wallet, flow, time_last, max_records, state):
        known = self._known_ids(db, wallet, flow)
        offset, fetched = 0, 0
        while fetched < max_records:
            try:
                page = self.api.get_transfers_page(
                    wallet, flow, time_last, limit=FULL_PAGE, offset=offset, sort_dir="asc")
            except httpx.HTTPStatusError as exc:
                self.calls["transfers"] += 1
                if offset > 0 and exc.response is not None and exc.response.status_code in (400, 403):
                    self.warnings.append(
                        f"Arkham refused rows beyond {offset} for {wallet} ({flow}); "
                        "history incomplete, wallet not marked as synced")
                    db.commit()
                    return
                raise
            self.calls["transfers"] += 1
            self._store(db, wallet, flow, page, known)
            fetched += len(page)
            offset += len(page)
            if len(page) < FULL_PAGE:
                break
        if fetched >= max_records:
            self.warnings.append(
                f"history truncated at {max_records} rows for {wallet} ({flow}); "
                "FIFO for this wallet may be incomplete")
            return   # not marked as fully synced
        stamp = self.now().replace(tzinfo=None)
        if state is None:
            db.add(WalletSyncState(chain=self.chain, wallet=wallet, flow=flow,
                                   history_window=str(time_last),
                                   full_sync_at=stamp, last_sync_at=stamp))
        else:
            state.history_window = str(time_last)
            state.full_sync_at = stamp
            state.last_sync_at = stamp

    def _update(self, db, wallet, flow, time_last, state):
        known = self._known_ids(db, wallet, flow)
        offset, size, total_added = 0, UPDATE_PAGE, 0
        for _ in range(MAX_UPDATE_PAGES):
            page = self.api.get_transfers_page(
                wallet, flow, time_last, limit=size, offset=offset, sort_dir="desc")
            self.calls["transfers"] += 1
            added = self._store(db, wallet, flow, page, known)
            total_added += added
            if added < len(page) or len(page) < size:
                break          # reached rows we already had
            offset += len(page)
            size = min(size * 5, FULL_PAGE)   # lots of new activity: bigger pages
        else:
            self.warnings.append(f"update stopped after {MAX_UPDATE_PAGES} pages for {wallet}")
        state.last_sync_at = self.now().replace(tzinfo=None)
        return total_added

    def _saved_rows(self, db, wallet, flow, time_last, since=None):
        span = window_to_timedelta(time_last)
        cutoff = (self.now() - span).strftime("%Y-%m-%dT%H:%M:%SZ") if span else ""
        query = select(CachedTransfer.raw).where(
            CachedTransfer.chain == self.chain, CachedTransfer.wallet == wallet,
            CachedTransfer.flow == flow, CachedTransfer.block_time >= cutoff)
        if since:
            query = query.where(CachedTransfer.block_time > since)
        # Only the raw JSON column is read (no full ORM objects): much faster.
        raws = db.execute(query.order_by(CachedTransfer.block_time, CachedTransfer.id)).scalars()
        return [json.loads(raw) for raw in raws]

    # ------------------------------------------------------------ counts
    def get_transfer_count(self, wallet, time_last="30d", flow="all"):
        with self.session_factory() as db:
            row = db.scalar(select(CachedTransferCount).where(
                CachedTransferCount.chain == self.chain,
                CachedTransferCount.wallet == wallet, CachedTransferCount.flow == flow))
            fresh = row is not None and (
                self.now().replace(tzinfo=None) - row.checked_at
                < timedelta(days=COUNT_MAX_AGE_DAYS))
            if fresh or self.offline:
                return row.count if row else None
            count = self.api.get_transfer_count(wallet, time_last, flow=flow)
            if not self._is_helius():
                self.calls["count"] += 1
            stamp = self.now().replace(tzinfo=None)
            if row is None:
                db.add(CachedTransferCount(chain=self.chain, wallet=wallet, flow=flow,
                                           count=count, checked_at=stamp))
            else:
                row.count, row.checked_at = count, stamp
            db.commit()
            return count

    # ------------------------------------------------------------ /tx
    def get_transaction(self, tx_hash):
        with self.session_factory() as db:
            row = db.scalar(select(ObservedTransaction).where(
                ObservedTransaction.chain == self.chain,
                ObservedTransaction.tx_hash == tx_hash))
            if row is not None:
                return json.loads(row.payload)
            payload = self.api.get_transaction(tx_hash)
            if not self._is_helius():
                self.calls["tx"] += 1
            db.add(ObservedTransaction(chain=self.chain, tx_hash=tx_hash,
                                       payload=json.dumps(payload, separators=(",", ":"))))
            db.commit()
            return payload

    # ------------------------------------------------------------ import
    def import_transfers(self, wallet, flow, rows, history_window):
        """Load transfer rows that were already downloaded (no API call) and
        mark the wallet's history as complete for `history_window`."""
        with self.session_factory() as db:
            known = self._known_ids(db, wallet, flow)
            added = self._store(db, wallet, flow, rows, known)
            state = db.scalar(select(WalletSyncState).where(
                WalletSyncState.chain == self.chain, WalletSyncState.wallet == wallet,
                WalletSyncState.flow == flow))
            stamp = self.now().replace(tzinfo=None)
            if state is None:
                db.add(WalletSyncState(chain=self.chain, wallet=wallet, flow=flow,
                                       history_window=history_window,
                                       full_sync_at=stamp, last_sync_at=stamp))
            db.commit()
            return added

    def import_transaction(self, tx_hash, payload):
        with self.session_factory() as db:
            exists = db.scalar(select(ObservedTransaction.id).where(
                ObservedTransaction.chain == self.chain,
                ObservedTransaction.tx_hash == tx_hash))
            if exists is None:
                db.add(ObservedTransaction(chain=self.chain, tx_hash=tx_hash,
                                           payload=json.dumps(payload, separators=(",", ":"))))
                db.commit()
