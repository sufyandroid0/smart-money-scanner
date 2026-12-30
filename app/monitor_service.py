"""
Bounded, manually triggered Solana scan with true FIFO attribution.

How it works
------------
1. Read the source wallet's outgoing transfers. Plain transfers to ordinary
   wallets make those wallets "watched" (hop 1).
2. For every watched wallet, download ALL incoming and outgoing transfers in
   the time window (every token, no minimum size).
3. Group transfer rows by transaction and compute each watched wallet's net
   change per asset. Replay every transaction in time order through the FIFO
   ledger (app/wallet_tracer.py):
     * money in from a source wallet       -> tracked lot
     * money in from another watched wallet -> keeps its provenance, hop + 1
     * money in from anyone else           -> untracked lot
     * assets out AND assets in (same tx)  -> conversion (swap); tracked share
                                              carried into what was received
     * assets out only                     -> transfer; tracked funds follow
                                              the recipient (up to max hops)
4. Wallets that received tracked funds are added and the replay is repeated,
   until no new wallets appear or max_wallets is reached.
5. A conversion that receives exactly one NON-base token is a purchase
   candidate. Its attributed value = tracked share of what was spent x USD
   value spent. Candidates at or above the threshold are confirmed with
   Arkham /tx (must have DEX fills and the token must reach the buyer).
   Only confirmed candidates become alerts.

Deliberately NOT followed (funds are recorded as having left tracking):
  * DEX pools / markets / routers (by Arkham label)
  * Exchange deposit addresses (by Arkham label)
  * Very busy addresses (services, vaults) - more than BUSY_ADDRESS_OUT_TRANSFERS
    outgoing transfers in the window
"""
import gzip
import os
import pickle
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from app.config import settings
from app.transaction_purchase_detector import (NEW_RULES_FROM, TransactionPurchaseDetector,
                                               drop_crumbs)
from app.wallet_tracer import WalletTracer, UNTRACKED

SOL_KEY = "SOL_NATIVE"
WSOL_MINT = "So11111111111111111111111111111111111111112"


class ArkhamMonitorService:
    POOL_LABEL_TERMS = ("pool", "market", "liquidity", "amm", "router",
                        "aggregator", "vault", "bonding curve")
    POOL_ENTITY_TYPES = {"dex", "dex-aggregator"}
    EXCHANGE_LABEL_TERMS = ("deposit", "exchange", "hot wallet", "cold wallet")
    EXCHANGE_ENTITY_TYPES = {"cex"}
    # Cross-chain bridges: funds leave Solana, cannot be followed here (yet).
    BRIDGE_LABEL_TERMS = ("relay.link", "relay", "bridge", "debridge", "mayan",
                          "allbridge", "portal", "wormhole", "layerzero", "stargate")
    BRIDGE_ENTITY_TYPES = {"bridge"}
    # Raised 14 Dec 2026 to follow active traders; above this a full history
    # cannot be downloaded from Arkham anyway (10,000-row limit).
    BUSY_ADDRESS_OUT_TRANSFERS = 9500
    # Arkham will not page past 10,000 rows; longer histories cannot be FIFO'd.
    MAX_HISTORY_ROWS = 9500
    # A person rarely makes 1,000+ transactions a day; bots and services do.
    BOT_TRANSACTIONS_PER_DAY = 1000
    SOL_DUST = Decimal("0.01")   # rent refunds / account creation, not trades

    def __init__(self, source_wallets, max_hops=7, adapter=None):
        self.sources = [str(w) for w in source_wallets if w]
        self.source_set = set(self.sources)
        self.max_hops = int(max_hops)
        if adapter is None:
            from app.arkham_adapter import ArkhamAdapter
            adapter = ArkhamAdapter()
        self.adapter = adapter
        self.detector = TransactionPurchaseDetector()
        self.min_purchase_usd = self._decimal(
            getattr(settings, "min_purchase_usd", 1999)) or Decimal("1999")

    # ---------------------------------------------------------- helpers
    @staticmethod
    def _decimal(value):
        try:
            if value is None:
                return None
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except (InvalidOperation, ValueError, TypeError):
            return None

    @staticmethod
    def _time(value):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return datetime.min.replace(tzinfo=timezone.utc)

    @staticmethod
    def _asset_key(item):
        asset = item.get("token_address")
        if asset in (None, "", WSOL_MINT) and str(item.get("token_symbol") or "").upper() in ("SOL", "WSOL"):
            return SOL_KEY
        if asset == WSOL_MINT:
            return SOL_KEY
        return asset

    @staticmethod
    def _labels(raw, side):
        """Lower-case label text and entity types for one side of a raw transfer."""
        texts, types = [], set()
        for key in (f"{side}Address", f"{side}AddressOwner"):
            value = raw.get(key)
            if not isinstance(value, dict):
                continue
            for holder in (value, value.get("ownerAddress") or {}):
                label = holder.get("arkhamLabel") or {}
                entity = holder.get("arkhamEntity") or {}
                texts.extend([str(label.get("name") or ""), str(entity.get("name") or "")])
                if entity.get("type"):
                    types.add(str(entity["type"]).lower())
        return " ".join(texts).lower(), types

    PSEUDO_ADDRESSES = {"network_fee_or_burn", "mint_or_unknown"}

    def _recipient_kind(self, item):
        if item.get("receiver_wallet") in self.PSEUDO_ADDRESSES:
            return "network"
        text, types = self._labels(item.get("raw") or {}, "to")
        if types & self.BRIDGE_ENTITY_TYPES or any(t in text for t in self.BRIDGE_LABEL_TERMS):
            return "bridge"
        if types & self.EXCHANGE_ENTITY_TYPES or any(t in text for t in self.EXCHANGE_LABEL_TERMS):
            return "exchange_deposit"
        if types & self.POOL_ENTITY_TYPES or any(t in text for t in self.POOL_LABEL_TERMS):
            return "dex_pool_or_router"
        return "wallet"

    # ---------------------------------------------------------- fetching
    def _prefetch(self, wallets, time_last, max_records):
        """Download many wallets at once when the data source supports it."""
        prefetch = getattr(self.adapter, "prefetch", None)
        if prefetch is None:
            return
        try:
            prefetch(wallets, time_last, max_records,
                     workers=int(getattr(settings, "scan_workers", 6) or 1),
                     always=self.sources)   # traders are always downloaded in full
        except Exception:
            pass   # never let the speed-up break a scan; normal sync follows

    def _fetch(self, wallet, flow, time_last, max_records, since=None):
        extra = {"since": since} if since else {}
        raw = self.adapter.get_transfers(
            wallet=wallet, flow=flow, time_last=time_last,
            limit=min(1000, max_records), max_records=max_records, sort_dir="asc",
            **extra,
        )
        items = []
        for row in raw:
            item = self.adapter.normalize_transfer(row)
            if item.get("transaction_hash") and item.get("amount") is not None:
                items.append(item)
        return items

    # ---------------------------------------------------------- replay
    def _replay(self, rows, watched, skipped=None, state=None, split_at=None):
        """Run every transaction through a FIFO ledger.

        state:    resume from a saved checkpoint (see _snapshot) instead of a
                  fresh ledger; rows must then be only transactions after it.
        split_at: datetime; the state just before the first transaction later
                  than this is saved in self._split_snapshot (pickled bytes), so
                  the next scan can resume from there.
        """
        skipped = skipped or {}
        self._split_snapshot = None
        # The same movement can be saved twice: from Arkham (older data) and
        # from Helius. Within one transaction, an Arkham row is dropped when
        # Helius has a row for the same sender, receiver and asset.
        helius_keys = {(i["transaction_hash"], i.get("sender_wallet"), i.get("receiver_wallet"),
                        self._asset_key(i))
                       for i in rows if str(i.get("transfer_id") or "").startswith("hel:")}
        if helius_keys:
            rows = [i for i in rows if str(i.get("transfer_id") or "").startswith("hel:")
                    or (i["transaction_hash"], i.get("sender_wallet"), i.get("receiver_wallet"),
                        self._asset_key(i)) not in helius_keys]
        by_tx = defaultdict(list)
        for item in rows:
            by_tx[item["transaction_hash"]].append(item)
        order = sorted(by_tx, key=lambda h: (self._time(by_tx[h][0].get("timestamp")), h))

        if state is None:
            tracer = WalletTracer(self.sources, max_hops=self.max_hops)
            follow, candidates, deferred, log = {}, [], [], []
            follow_value = defaultdict(Decimal)   # tracked USD sent to each candidate
            # How each wallet is linked to a source: wallet -> (source, hop).
            # A wallet is linked once it receives the source's money (directly or
            # through other linked wallets).
            self._links = {}
            self._link_info = {}   # wallet -> how strongly it is linked (see _note_link)
        else:
            tracer, follow, candidates, deferred, log = (
                state["tracer"], state["follow"], state["candidates"],
                state["deferred"], state["log"])
            follow_value = state["follow_value"]
            self._links, self._link_info = state["links"], state["link_info"]

        def snapshot():
            return pickle.dumps({
                "tracer": tracer, "follow": follow, "candidates": candidates,
                "deferred": deferred, "log": log, "follow_value": follow_value,
                "links": self._links, "link_info": self._link_info,
            }, protocol=pickle.HIGHEST_PROTOCOL)

        for tx_hash in order:
            items = by_tx[tx_hash]
            timestamp = items[0].get("timestamp")
            if (split_at is not None and self._split_snapshot is None
                    and self._time(timestamp) > split_at):
                self._split_snapshot = snapshot()

            # Net change per watched (and source) wallet per asset, plus rows.
            ledger = watched | self.source_set
            net = defaultdict(lambda: defaultdict(Decimal))
            out_rows = defaultdict(lambda: defaultdict(list))
            in_rows = defaultdict(lambda: defaultdict(list))
            meta = {}
            for item in items:
                asset = self._asset_key(item)
                amount = self._decimal(item["amount"])
                if not asset or amount is None or amount <= 0:
                    continue
                meta.setdefault(asset, {"symbol": item.get("token_symbol"),
                                        "token_id": item.get("token_id")})
                sender, receiver = item.get("sender_wallet"), item.get("receiver_wallet")
                if sender == receiver:
                    continue
                if sender in ledger:
                    net[sender][asset] -= amount
                    out_rows[sender][asset].append(item)
                if receiver in ledger:
                    net[receiver][asset] += amount
                    in_rows[receiver][asset].append(item)
                if sender in self.source_set and receiver not in watched:
                    kind = self._recipient_kind(item)
                    if kind == "wallet" and receiver not in self.source_set:
                        pass  # decided below, once we know if this tx is a swap

            # A source wallet's OWN swap: any of its rows goes to a labelled DEX.
            # Unlabelled pool accounts in that same tx are not recipients.
            source_swap = any(
                item.get("sender_wallet") in self.source_set
                and self._recipient_kind(item) == "dex_pool_or_router" for item in items)
            if not source_swap:
                # Without labels: the source both gave and received different
                # assets in this transaction (ignoring SOL dust) -> its own swap.
                src_net = defaultdict(Decimal)
                for item in items:
                    amount = self._decimal(item["amount"]) or Decimal("0")
                    asset = self._asset_key(item)
                    if item.get("sender_wallet") in self.source_set:
                        src_net[(item["sender_wallet"], asset)] -= amount
                    if item.get("receiver_wallet") in self.source_set:
                        src_net[(item["receiver_wallet"], asset)] += amount
                for source in self.source_set:
                    moves = [v for (s, a), v in src_net.items() if s == source
                             and not (a == SOL_KEY and abs(v) < self.SOL_DUST) and v != 0]
                    if any(v < 0 for v in moves) and any(v > 0 for v in moves):
                        source_swap = True

            for item in items:
                sender, receiver = item.get("sender_wallet"), item.get("receiver_wallet")
                if (sender in self.source_set and receiver not in self.source_set
                        and not source_swap and self._recipient_kind(item) == "wallet"):
                    self._links.setdefault(receiver, (sender, 1))
                    self._note_link(receiver, sender, 1, sender, timestamp,
                                    self._decimal(item["amount"]), item.get("token_symbol")
                                    or self._asset_key(item),
                                    self._decimal(item.get("historical_usd")))
                if (sender in self.source_set and receiver not in watched
                        and receiver not in self.source_set and not source_swap):
                    kind = self._recipient_kind(item)
                    if kind == "wallet":
                        follow.setdefault(receiver, 1)
                        follow_value[receiver] += self._decimal(item.get("historical_usd")) or Decimal("0")
                    elif kind in ("bridge", "exchange_deposit"):
                        tracer.add_relationship(
                            sender, sender, receiver, self._asset_key(item),
                            self._decimal(item["amount"]), 1, tx_hash, tx_hash,
                            self._decimal(item.get("historical_usd")), status=kind,
                            symbol=item.get("token_symbol"))

            internal = defaultdict(list)   # (receiver, asset) -> pieces in transit
            swappers = set()

            # Pass A: spending wallets.
            for wallet in sorted(net):
                changes = {a: v for a, v in net[wallet].items()
                           if v != 0 and not (a == SOL_KEY and abs(v) < self.SOL_DUST)}
                spent = {a: -v for a, v in changes.items() if v < 0}
                received = {a: v for a, v in changes.items() if v > 0}
                if not spent:
                    continue
                if wallet in self.source_set:
                    # A source wallet's own purchase (no FIFO needed: it is all
                    # source money). Its transfers out are handled as links above.
                    if received:
                        self._source_purchase(wallet, tx_hash, timestamp, spent, received,
                                              out_rows[wallet], meta, candidates, deferred, log)
                    continue
                pieces = {a: tracer.spend(wallet, a, amt, tx_hash) for a, amt in spent.items()}

                if received:
                    swappers.add(wallet)
                    self._handle_conversion(tracer, wallet, tx_hash, timestamp, spent,
                                            received, pieces, out_rows[wallet], meta,
                                            candidates, deferred, log)
                else:
                    self._handle_outflow(tracer, wallet, tx_hash, timestamp, spent,
                                         pieces, out_rows[wallet], watched, meta,
                                         internal, follow, log, skipped, follow_value)

            # Pass B: receiving-only wallets.
            for wallet in sorted(net):
                if wallet in swappers or wallet in self.source_set:
                    continue
                for asset, value in net[wallet].items():
                    if value <= 0 or (asset == SOL_KEY and value < self.SOL_DUST):
                        continue
                    remaining = value
                    for piece in internal.pop((wallet, asset), []):
                        take = min(piece["amount"], remaining)
                        if take > 0:
                            tracer.receive_pieces(wallet, asset, [dict(piece, amount=take)], extra_hops=1)
                            remaining -= take
                    for item in in_rows[wallet][asset]:
                        if remaining <= 0:
                            break
                        sender = item.get("sender_wallet")
                        if sender in self.source_set:
                            take = min(self._decimal(item["amount"]), remaining)
                            tracer.receive(wallet, asset, take, sender, 1, tx_hash)
                            tracer.add_relationship(sender, sender, wallet, asset, take, 1,
                                                    tx_hash, tx_hash,
                                                    self._row_usd(item, take),
                                                    symbol=meta[asset]["symbol"])
                            remaining -= take
                    if remaining > 0:
                        tracer.receive(wallet, asset, remaining, UNTRACKED, 0, tx_hash)

        if split_at is not None and self._split_snapshot is None:
            self._split_snapshot = snapshot()
        self._follow_value = follow_value
        return tracer, follow, candidates, deferred, log

    # ---------------------------------------------------------- checkpoint
    # The worked-out state as of CHECKPOINT_MARGIN ago is saved after every
    # scan, so the next scan only processes newer transfers. The margin covers
    # transfers that the data provider indexes a little late.
    CHECKPOINT_FILE = os.path.join("cache", "replay_checkpoint.pkl.gz")
    CHECKPOINT_VERSION = 1          # bump when the replay logic changes
    CHECKPOINT_MARGIN = timedelta(minutes=30)
    CHECKPOINT_MAX_AGE = timedelta(hours=24)   # full rebuild at least daily

    def _checkpoint_key(self, time_last, min_link):
        return {
            "version": self.CHECKPOINT_VERSION, "sources": sorted(self.sources),
            "max_hops": self.max_hops, "time_last": str(time_last),
            "min_link": str(min_link), "excluded": sorted(self._excluded()),
        }

    def _load_checkpoint(self, key, now):
        self.checkpoint_note = ""
        try:
            with gzip.open(self.CHECKPOINT_FILE, "rb") as fh:
                ckpt = pickle.load(fh)
        except FileNotFoundError:
            self.checkpoint_note = "no checkpoint yet; full replay"
            return None
        except Exception as exc:
            self.checkpoint_note = f"checkpoint unreadable ({exc}); full replay"
            return None
        if ckpt.get("key") != key:
            self.checkpoint_note = "wallet list or settings changed; full replay"
            return None
        if now - ckpt["built_at"] > self.CHECKPOINT_MAX_AGE:
            self.checkpoint_note = "daily full rebuild"
            return None
        if ckpt["until"] >= now:
            self.checkpoint_note = "checkpoint is in the future; full replay"
            return None
        return ckpt

    def _save_checkpoint(self, key, built_at, watched, skipped):
        """Write self._split_snapshot (set by the last _replay) to disk."""
        snap = getattr(self, "_split_snapshot", None)
        if snap is None or self._split_until is None:
            return
        os.makedirs(os.path.dirname(self.CHECKPOINT_FILE), exist_ok=True)
        tmp = self.CHECKPOINT_FILE + ".tmp"
        with gzip.open(tmp, "wb", compresslevel=1) as fh:
            pickle.dump({"key": key, "built_at": built_at, "until": self._split_until,
                         "watched": sorted(watched), "skipped": dict(skipped),
                         "state": snap}, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, self.CHECKPOINT_FILE)

    def _scan_from_checkpoint(self, ckpt, time_last, per_wallet, min_link, split_at):
        """Process only transfers after the checkpoint. Returns None when a
        new wallet would have to be followed (the caller then does a full replay)."""
        since = ckpt["until"].strftime("%Y-%m-%dT%H:%M:%SZ")
        watched, skipped = set(ckpt["watched"]), dict(ckpt["skipped"])
        rows, seen = [], set()
        self._prefetch(list(self.sources) + sorted(watched), time_last, per_wallet)
        for wallet in list(self.sources) + sorted(watched):
            for flow in ("out", "in"):
                for item in self._fetch(wallet, flow, time_last, per_wallet, since=since):
                    key = item.get("transfer_id") or (
                        f'{item["transaction_hash"]}|{item.get("sender_account")}|'
                        f'{item.get("receiver_account")}|{item.get("token_address")}|{item["amount"]}')
                    if key not in seen:
                        seen.add(key)
                        rows.append(item)
        state = pickle.loads(ckpt["state"])
        self._split_until = split_at
        result = self._replay(rows, watched, skipped, state=state, split_at=split_at)
        tracer, follow, candidates, deferred, log = result
        link_usd = {w: i["usd_total"] for w, i in self._link_info.items()}
        weak_links = {}
        for w in follow:
            if w in watched or w in skipped or w in self.source_set:
                continue
            if link_usd.get(w, Decimal("0")) < min_link:
                weak_links[w] = str(link_usd.get(w, Decimal("0")))
                continue
            self.checkpoint_note = f"new wallet to follow ({w}); full replay"
            return None
        self.checkpoint_note = f"processed {len(rows)} new transfers since {since}"
        return tracer, follow, candidates, deferred, log, watched, skipped, weak_links

    # ---------------------------------------------------------- link strength
    LINK_LEVELS = ((Decimal("10000"), "STRONG"), (Decimal("1000"), "MEDIUM"),
                   (Decimal("100"), "WEAK"), (Decimal("0"), "VERY WEAK"))

    def _note_link(self, wallet, source, hop, via, timestamp, amount, symbol, usd):
        """Record source money reaching a linked wallet (directly or via hops)."""
        info = self._link_info.get(wallet)
        if info is None:
            info = self._link_info[wallet] = {
                "source": source, "hop": hop, "via": via,
                "first_time": timestamp, "first_amount": amount, "first_asset": symbol,
                "first_usd": usd, "usd_total": Decimal("0"), "transfers": 0,
                "transfers_without_usd": 0,
            }
        info["transfers"] += 1
        if usd is None:
            info["transfers_without_usd"] += 1
        else:
            info["usd_total"] += usd

    def link_summary(self, wallet):
        """How the wallet is linked, as of now in the replay (strings only)."""
        info = self._link_info.get(wallet)
        if info is None:
            return None
        level = next(name for limit, name in self.LINK_LEVELS if info["usd_total"] >= limit)
        if info["usd_total"] == 0 and info["transfers_without_usd"]:
            level = "UNKNOWN VALUE"
        fmt = lambda v: None if v is None else str(v)
        return {
            "strength": level,
            "source": info["source"], "hop": info["hop"], "via": info["via"],
            "first_time": info["first_time"], "first_amount": fmt(info["first_amount"]),
            "first_asset": info["first_asset"], "first_usd": fmt(info["first_usd"]),
            "usd_total": str(info["usd_total"]), "transfers": info["transfers"],
            "transfers_without_usd": info["transfers_without_usd"],
        }

    def _row_usd(self, item, amount):
        usd = self._decimal(item.get("historical_usd"))
        units = self._decimal(item.get("amount"))
        if usd is None or usd <= 0 or not units:
            return None
        return usd * amount / units

    def _spend_usd(self, rows):
        """USD value of what a wallet sent in one tx for one asset, or None."""
        usd_total, unit_total = Decimal("0"), Decimal("0")
        for item in rows:
            usd = self._decimal(item.get("historical_usd"))
            units = self._decimal(item.get("amount"))
            if usd is None or usd <= 0 or units is None:
                return None   # missing value is NOT treated as zero
            usd_total += usd
            unit_total += units
        return (usd_total / unit_total) if unit_total > 0 else None

    def _without_crumbs(self, received, timestamp):
        """Received coins without tiny leftovers, so the buy is still recognised."""
        if self._time(timestamp) < self._time(NEW_RULES_FROM):
            return received
        return drop_crumbs(received)

    def _handle_conversion(self, tracer, wallet, tx_hash, timestamp, spent, received,
                           pieces, wallet_out_rows, meta, candidates, deferred, log):
        # Value of each spent asset.
        values, complete = {}, True
        for asset, amount in spent.items():
            price = self._spend_usd(wallet_out_rows.get(asset, []))
            if price is None:
                complete = False
                break
            values[asset] = price * amount
        total_usd = sum(values.values(), Decimal("0")) if complete else None

        # Tracked share of the whole spend, per source.
        shares, hops, origins = defaultdict(Decimal), {}, {}
        if complete and total_usd and total_usd > 0:
            weights = {a: values[a] / total_usd for a in spent}
        elif len(spent) == 1:
            weights = {next(iter(spent)): Decimal("1")}   # one input: no USD needed
        else:
            weights = None
        if weights:
            for asset, weight in weights.items():
                for source, share in tracer.tracked_share(pieces[asset]).items():
                    shares[source] += share * weight
                    hops[source] = max(hops.get(source, 0), tracer.max_hop(pieces[asset], source))
                    origins.setdefault(source, tracer.first_origin(pieces[asset], source))
        else:
            deferred.append({"transaction_hash": tx_hash, "wallet": wallet,
                             "reason": "multi_asset_spend_without_usd_value"})

        tracer.record_conversion(wallet, list(received.items()), dict(shares),
                                 hops, origins, tx_hash)
        received = self._without_crumbs(received, timestamp)

        non_base = [a for a in received
                    if not self.detector.is_excluded({"mint": a, **meta.get(a, {})})]
        entry = {
            "transaction_hash": tx_hash, "timestamp": timestamp, "wallet": wallet,
            "type": "conversion",
            "spent": {meta[a]["symbol"] or a: str(v) for a, v in spent.items()},
            "received": {meta[a]["symbol"] or a: str(v) for a, v in received.items()},
            "spend_usd": str(total_usd) if total_usd is not None else None,
            "tracked_share": {s: str(v) for s, v in shares.items()},
        }
        log.append(entry)

        if not non_base:
            return
        if len(received) != 1:
            entry["type"] = "conversion_ambiguous_outputs"
            if shares:
                deferred.append({"transaction_hash": tx_hash, "wallet": wallet,
                                 "reason": "several_assets_received"})
            return
        link = self._links.get(wallet)
        if link is None and not shares:
            return                      # not a linked wallet, not source money
        entry["type"] = "purchase_candidate"
        if total_usd is None:
            deferred.append({"transaction_hash": tx_hash, "wallet": wallet,
                             "reason": "spend_usd_value_missing"})
            return
        bought = non_base[0]
        if link is not None:
            source, link_hop = link
        else:
            source = max(shares, key=lambda k: shares[k])
            link_hop = hops.get(source, 0)
        share = shares.get(source, Decimal("0"))
        attributed = total_usd * share
        candidates.append({
            "chain": "solana",
            "transaction_hash": tx_hash,
            "timestamp": timestamp,
            "buyer_address": wallet,
            "source_wallet": source,
            "hop_depth": link_hop,
            "token_address": bought,
            "token_symbol": meta[bought]["symbol"],
            "token_id": meta[bought]["token_id"],
            "token_amount": str(received[bought]),
            "total_spend_usd": str(total_usd),
            "tracked_share": str(share),
            "purchase_usd": str(attributed),
            # source_funded: the source's own money paid >= threshold
            # linked_wallet: bought by a linked wallet with mostly other money
            "alert_type": ("source_funded" if attributed >= self.min_purchase_usd
                           else "linked_wallet"),
            "spent_assets": sorted(meta[a]["symbol"] or a for a in spent),
            "originating_tx": origins.get(source),
            "link": self.link_summary(wallet),
        })

    def _source_purchase(self, wallet, tx_hash, timestamp, spent, received,
                         wallet_out_rows, meta, candidates, deferred, log):
        received = self._without_crumbs(received, timestamp)
        non_base = [a for a in received
                    if not self.detector.is_excluded({"mint": a, **meta.get(a, {})})]
        log.append({"transaction_hash": tx_hash, "timestamp": timestamp, "wallet": wallet,
                    "type": "source_conversion",
                    "spent": {meta[a]["symbol"] or a: str(v) for a, v in spent.items()},
                    "received": {meta[a]["symbol"] or a: str(v) for a, v in received.items()}})
        if len(non_base) != 1 or len(received) != 1:
            return
        total_usd, prices_ok = Decimal("0"), True
        for asset, amount in spent.items():
            price = self._spend_usd(wallet_out_rows.get(asset, []))
            if price is None:
                prices_ok = False
                break
            total_usd += price * amount
        if not prices_ok:
            deferred.append({"transaction_hash": tx_hash, "wallet": wallet,
                             "reason": "spend_usd_value_missing"})
            return
        bought = non_base[0]
        candidates.append({
            "chain": "solana", "transaction_hash": tx_hash, "timestamp": timestamp,
            "buyer_address": wallet, "source_wallet": wallet, "hop_depth": 0,
            "token_address": bought, "token_symbol": meta[bought]["symbol"],
            "token_id": meta[bought]["token_id"], "token_amount": str(received[bought]),
            "total_spend_usd": str(total_usd), "tracked_share": "1",
            "purchase_usd": str(total_usd), "alert_type": "source_wallet",
            "spent_assets": sorted(meta[a]["symbol"] or a for a in spent),
            "originating_tx": tx_hash,
            "link": {"strength": "SOURCE WALLET", "source": wallet, "hop": 0},
        })

    def _handle_outflow(self, tracer, wallet, tx_hash, timestamp, spent, pieces,
                        wallet_out_rows, watched, meta, internal, follow, log, skipped,
                        follow_value):
        for asset, amount in spent.items():
            rows = wallet_out_rows.get(asset, [])
            total_rows = sum((self._decimal(r["amount"]) for r in rows), Decimal("0"))
            if total_rows <= 0:
                continue
            for item in rows:
                fraction = self._decimal(item["amount"]) / total_rows
                part = [dict(p, amount=p["amount"] * fraction) for p in pieces[asset]]
                receiver = item.get("receiver_wallet")
                kind = "internal" if receiver in watched else self._recipient_kind(item)
                log.append({"transaction_hash": tx_hash, "timestamp": timestamp,
                            "wallet": wallet, "type": f"transfer_out:{kind}",
                            "to": receiver, "asset": meta[asset]["symbol"] or asset,
                            "amount": str(item["amount"])})
                if kind == "internal":
                    internal[(receiver, asset)].extend(part)
                    for source, share in tracer.tracked_share(part).items():
                        hop_in = tracer.max_hop(part, source) + 1
                        self._links.setdefault(receiver, (source, hop_in))
                        tracked_amount = sum((p["amount"] for p in part), Decimal("0")) * share
                        self._note_link(receiver, source, hop_in, wallet, timestamp, tracked_amount,
                                        meta[asset]["symbol"] or asset,
                                        self._row_usd(item, tracked_amount))
                    continue
                for source, share in tracer.tracked_share(part).items():
                    tracked_amount = sum((p["amount"] for p in part), Decimal("0")) * share
                    hop = tracer.max_hop(part, source) + 1
                    status = kind
                    if kind == "wallet":
                        if receiver in self.source_set:
                            status = "returned_to_source"
                        elif hop > self.max_hops:
                            status = "max_hops_reached"
                        elif receiver in skipped:
                            status = "not_followed_" + skipped[receiver].split(" ")[0]
                        else:
                            status = "followed"
                            follow.setdefault(receiver, hop)
                            self._links.setdefault(receiver, (source, hop))
                            self._note_link(receiver, source, hop, wallet, timestamp, tracked_amount,
                                            meta[asset]["symbol"] or asset,
                                            self._row_usd(item, tracked_amount))
                            follow_value[receiver] += self._row_usd(item, tracked_amount) or Decimal("0")
                    tracer.add_relationship(
                        source, wallet, receiver, asset, tracked_amount, hop,
                        tracer.first_origin(part, source), tx_hash,
                        self._row_usd(item, tracked_amount), status=status,
                        symbol=meta[asset]["symbol"])

    @staticmethod
    def _excluded():
        """Wallets the owner does not want followed."""
        return {w.strip() for w in str(getattr(settings, "excluded_wallets", "")).split(",") if w.strip()}

    def _skip_reason(self, wallet, time_last):
        """Cheap checks (cached counts) before paying to download a wallet."""
        if wallet in self._excluded():
            return "excluded_by_user"
        out_count = self.adapter.get_transfer_count(wallet, time_last, flow="out")
        if out_count is not None and out_count > self.BUSY_ADDRESS_OUT_TRANSFERS:
            return f"busy_address ({out_count} outgoing transfers)"
        if out_count == 0:
            return "never_spends (0 outgoing transfers; cannot make purchases)"
        if getattr(self.adapter, "uses_helius", lambda: False)():
            per_day = self.adapter.transactions_last_day(wallet)
            if per_day is not None and per_day >= self.BOT_TRANSACTIONS_PER_DAY:
                return f"bot_like ({per_day}+ transactions in the last 24 hours)"
            return None   # Helius has no 10,000-row limit; full history is downloaded
        in_count = self.adapter.get_transfer_count(wallet, time_last, flow="in")
        if in_count is not None and in_count > self.MAX_HISTORY_ROWS:
            return f"history_too_large ({in_count} incoming transfers)"
        return None

    # ---------------------------------------------------------- confirm
    def _confirm(self, candidate):
        payload = self.adapter.get_transaction(candidate["transaction_hash"])
        tx = payload.get("solana", payload) if isinstance(payload, dict) else {}
        if str(tx.get("status", "")).lower() not in ("success", "succeeded", "confirmed"):
            return False, "transaction_not_successful"
        if not (tx.get("dexFills") or []):
            return False, "no_dex_fills"
        for row in tx.get("netBalanceChanges") or []:
            owner = (row.get("owner") or {}).get("address")
            if owner == candidate["buyer_address"] and row.get("tokenAddress") == candidate["token_address"]:
                amount = self._decimal(row.get("amount"))
                if amount and amount > 0:
                    return True, "dex_fills_and_token_received"
        return False, "token_not_received_by_buyer"

    # ---------------------------------------------------------- scan
    def scan(self, time_last="365d", max_wallets=20, transfers_per_wallet=10000,
             max_transactions=10, alerts_start_from=None, already_alerted=None):
        already_alerted = set(already_alerted or ())
        if not self.sources:
            return {"status": "no_active_source_wallets", "alerts": [], "relationships": []}
        max_wallets = max(1, int(max_wallets))   # 0 or less in settings = unlimited (see main)
        min_link = Decimal(str(getattr(settings, "min_link_usd", 1000)))
        weak_links = {}
        transfers_per_wallet = max(1, min(int(transfers_per_wallet), 50000))
        max_transactions = max(0, min(int(max_transactions), 25))

        rows, seen_ids = [], set()
        now = datetime.now(timezone.utc)
        split_at = now - self.CHECKPOINT_MARGIN
        settings_key = self._checkpoint_key(time_last, min_link)
        self.scan_mode = "full"
        self._split_until = split_at

        def add(items):
            for item in items:
                key = item.get("transfer_id") or (
                    f'{item["transaction_hash"]}|{item.get("sender_account")}|'
                    f'{item.get("receiver_account")}|{item.get("token_address")}|{item["amount"]}')
                if key not in seen_ids:
                    seen_ids.add(key)
                    rows.append(item)

        # ---- Fast path: resume from the last scan's checkpoint and process
        # only transfers newer than it. Falls back to the full replay below
        # when the checkpoint is missing/old/different, or a new wallet must
        # be followed (its older history has to be included).
        incremental = None
        ckpt = self._load_checkpoint(settings_key, now)
        if ckpt is not None:
            try:
                incremental = self._scan_from_checkpoint(
                    ckpt, time_last, transfers_per_wallet, min_link, split_at)
            except Exception as exc:   # never let the shortcut break a scan
                self.checkpoint_note = f"checkpoint not used ({exc}); full replay"
                incremental = None

        if incremental is not None:
            tracer, follow, candidates, deferred, log, watched, skipped, weak_links = incremental
            limit_reached = False
            rows = []   # only the new rows were read; report counts them as 0
            self.scan_mode = "incremental"
            self._save_checkpoint(settings_key, ckpt["built_at"], watched, skipped)
        else:
            self._prefetch(self.sources, time_last, transfers_per_wallet)
            for source in self.sources:
                add(self._fetch(source, "out", time_last, transfers_per_wallet))
                add(self._fetch(source, "in", time_last, transfers_per_wallet))
            watched, skipped = set(), {}
            checks_this_scan, limit_reached = 0, False
        while incremental is None:
            tracer, follow, candidates, deferred, log = self._replay(
                rows, watched, skipped, split_at=split_at)
            link_usd = {w: i["usd_total"] for w, i in self._link_info.items()}
            new = []
            for w in sorted(follow, key=lambda w: (-link_usd.get(w, Decimal("0")), w)):
                if w in watched or w in skipped or w in self.source_set:
                    continue
                if link_usd.get(w, Decimal("0")) < min_link:
                    # WEAK / VERY WEAK link: not followed (costs nothing).
                    weak_links[w] = str(link_usd.get(w, Decimal("0")))
                    continue
                weak_links.pop(w, None)
                new.append(w)
            # max_wallets limits the wallets FOLLOWED. Skip checks are cheap and
            # saved for a week; at most 300 candidates are checked per scan (safety stop).
            if not new or len(watched) >= max_wallets or checks_this_scan >= 300:
                if new and len(watched) >= max_wallets:
                    limit_reached = True
                if not new:
                    # Converged: the state at split_at is the next checkpoint.
                    self._save_checkpoint(settings_key, now, watched, skipped)
                break
            accepted = []
            for wallet in new:
                if len(watched) + len(accepted) >= max_wallets:
                    limit_reached = True
                    break
                if checks_this_scan >= 300:
                    break
                checks_this_scan += 1
                reason = self._skip_reason(wallet, time_last)
                if reason:
                    skipped[wallet] = reason
                    continue
                accepted.append(wallet)
            # Same wallets, same order as before; only the downloads overlap.
            self._prefetch(accepted, time_last, transfers_per_wallet)
            for wallet in accepted:
                add(self._fetch(wallet, "out", time_last, transfers_per_wallet))
                add(self._fetch(wallet, "in", time_last, transfers_per_wallet))
                watched.add(wallet)

        # Purchases before the alert start date are history: listed, never
        # confirmed (no /tx requests) and never alerted.
        start = alerts_start_from
        if start is None:
            start = getattr(settings, "alerts_start_from", "") or ""
        start_time = self._time(start) if str(start).strip() else None
        # Every detected buy of the last 2 days (any size), for group-buy alerts.
        recent_cut = datetime.now(timezone.utc) - timedelta(hours=48)
        recent_purchases = [c for c in candidates if self._time(c["timestamp"]) >= recent_cut]
        historical = []
        if start_time is not None:
            historical = [dict(c, status="historical_not_confirmed") for c in candidates
                          if self._time(c["timestamp"]) < start_time
                          and Decimal(c["total_spend_usd"]) >= self.min_purchase_usd]
            candidates = [c for c in candidates if self._time(c["timestamp"]) >= start_time]

        # Confirm the largest qualifying candidates with /tx. Buys that were
        # already alerted are skipped first (fix 23 Dec 2026): before, they were
        # re-confirmed every scan and used up the confirmation limit, so smaller
        # new buys (e.g. a trader's $2,000 buy) waited forever.
        qualifying = [c for c in candidates
                      if Decimal(c["total_spend_usd"]) >= self.min_purchase_usd
                      and c["transaction_hash"] not in already_alerted]
        qualifying.sort(key=lambda c: Decimal(c["total_spend_usd"]), reverse=True)
        alerts, pending, rejected, failures = [], [], [], []
        confirmed_cache = {}
        for candidate in qualifying:
            key = candidate["transaction_hash"]
            if key not in confirmed_cache:
                if len(confirmed_cache) >= max_transactions:
                    pending.append(dict(candidate, status="pending_confirmation"))
                    continue
                try:
                    confirmed_cache[key] = self._confirm(candidate)
                except Exception as exc:
                    failures.append({"transaction_hash": key, "error": str(exc)})
                    pending.append(dict(candidate, status="confirmation_failed"))
                    continue
            ok, reason = confirmed_cache[key]
            if ok and not candidate.get("token_symbol") and hasattr(self.adapter, "get_token_info"):
                info = self.adapter.get_token_info(candidate["token_address"]) or {}
                candidate = dict(candidate, token_symbol=info.get("symbol"),
                                 token_name=info.get("name"))
            if ok:
                alerts.append(dict(candidate, valuation_complete=True,
                                   attribution_confidence={
                                       "source_funded": "fifo_confirmed",
                                       "source_wallet": "source_wallet"}.get(
                                       candidate["alert_type"], "linked_wallet"),
                                   confirmation=reason))
            else:
                rejected.append(dict(candidate, status="rejected", reason=reason))

        below = [c for c in candidates if Decimal(c["total_spend_usd"]) < self.min_purchase_usd]
        return {
            "status": "scan_completed",
            "scan_mode": self.scan_mode,
            "checkpoint_note": getattr(self, "checkpoint_note", ""),
            "time_window": time_last,
            "wallets_scanned": len(watched),
            "watched_wallets": sorted(watched),
            "skipped_wallets": skipped,
            "weak_links_not_followed": weak_links,
            "wallet_limit_reached": limit_reached,
            "transfers_found": len(rows),
            "transactions_requested": len(confirmed_cache) + len(failures),
            "transactions_inspected": len(confirmed_cache),
            "transaction_fetch_failures": failures,
            "relationships": tracer.relationships,
            "linked_wallets": {w: self.link_summary(w) for w in self._links
                               if w not in self.source_set},
            "alerts_start_from": start_time.strftime("%Y-%m-%dT%H:%M:%SZ") if start_time else None,
            "alerts": alerts,
            "historical_purchases": historical,
            "pending_confirmation": pending,
            "rejected_candidates": rejected,
            "below_threshold_candidates": below,
            "recent_purchases": recent_purchases,
            "deferred": deferred,
            "ledger_shortfalls": tracer.shortfalls,
            "transaction_log": log,
            "min_purchase_usd": str(self.min_purchase_usd),
            "tracked_balances_remaining": tracer.get_tracked_balances(),
        }
