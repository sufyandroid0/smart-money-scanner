"""
FIFO fund-provenance ledger.

Every watched wallet keeps, for every asset, a first-in-first-out queue of
"lots". A lot remembers where its funds came from:

  * source_wallet = a tracked source address  -> attributable funds
  * source_wallet = None                      -> unrelated (untracked) funds

Recording unrelated funds as lots is what makes the attribution true FIFO:
when a wallet spends, it consumes its OLDEST funds first, whether those are
tracked or not. Without untracked lots, tracked funds would always be spent
first and attribution would be overstated.

Asset conversions (swaps) do not add a wallet hop. The tracked share of what
was spent (by USD value) is carried into what was received.
"""
from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

UNTRACKED = None


@dataclass
class FundLot:
    source_wallet: str | None
    asset: str
    remaining_amount: Decimal
    hop_depth: int
    originating_tx: str | None


class WalletTracer:
    def __init__(self, source_wallets, max_hops=7):
        self.source_wallets = {str(w) for w in source_wallets if w}
        self.max_hops = max(0, int(max_hops))
        self.balances = defaultdict(deque)
        self.relationships = []
        # Spends larger than the wallet's known balance. A shortfall usually
        # means the history window started after the wallet already held funds.
        self.shortfalls = []

    @staticmethod
    def to_decimal(value):
        try:
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except (InvalidOperation, ValueError, TypeError):
            return None

    # ------------------------------------------------------------------ lots
    def receive(self, wallet, asset, amount, source_wallet=UNTRACKED,
                hop_depth=0, originating_tx=None):
        amount = self.to_decimal(amount)
        if not wallet or not asset or amount is None or amount <= 0:
            return
        if source_wallet is not UNTRACKED and hop_depth > self.max_hops:
            source_wallet, hop_depth = UNTRACKED, 0
        self.balances[(wallet, asset)].append(
            FundLot(source_wallet, asset, amount, hop_depth, originating_tx)
        )

    def receive_pieces(self, wallet, asset, pieces, extra_hops=0):
        """Credit a wallet with pieces produced by spend(), keeping provenance."""
        for piece in pieces:
            self.receive(
                wallet, asset, piece["amount"],
                source_wallet=piece["source_wallet"],
                hop_depth=piece["hop_depth"] + (extra_hops if piece["source_wallet"] else 0),
                originating_tx=piece["originating_tx"],
            )

    def spend(self, wallet, asset, amount, tx_hash=None):
        """
        Consume the wallet's oldest lots first. Returns a list of pieces:
        {"source_wallet", "amount", "hop_depth", "originating_tx"}.
        Any amount beyond the known balance is returned as untracked and
        logged in self.shortfalls.
        """
        remaining = self.to_decimal(amount)
        if not wallet or not asset or remaining is None or remaining <= 0:
            return []
        lots = self.balances[(wallet, asset)]
        pieces = []
        while remaining > 0 and lots:
            lot = lots[0]
            take = min(remaining, lot.remaining_amount)
            if take > 0:
                pieces.append({
                    "source_wallet": lot.source_wallet,
                    "amount": take,
                    "hop_depth": lot.hop_depth,
                    "originating_tx": lot.originating_tx,
                })
            lot.remaining_amount -= take
            remaining -= take
            if lot.remaining_amount <= 0:
                lots.popleft()
        if remaining > Decimal("1e-9"):   # ignore decimal rounding noise
            self.shortfalls.append({
                "wallet": wallet, "asset": asset,
                "missing_amount": str(remaining), "transaction_hash": tx_hash,
            })
            pieces.append({
                "source_wallet": UNTRACKED, "amount": remaining,
                "hop_depth": 0, "originating_tx": None,
            })
        return pieces

    @staticmethod
    def tracked_share(pieces):
        """{source_wallet: fraction of the spent amount}, tracked sources only."""
        total = sum((p["amount"] for p in pieces), Decimal("0"))
        if total <= 0:
            return {}
        shares = defaultdict(Decimal)
        for p in pieces:
            if p["source_wallet"] is not UNTRACKED:
                shares[p["source_wallet"]] += p["amount"] / total
        return dict(shares)

    @staticmethod
    def max_hop(pieces, source_wallet):
        hops = [p["hop_depth"] for p in pieces if p["source_wallet"] == source_wallet]
        return max(hops) if hops else 0

    @staticmethod
    def first_origin(pieces, source_wallet):
        for p in pieces:
            if p["source_wallet"] == source_wallet and p["originating_tx"]:
                return p["originating_tx"]
        return None

    # -------------------------------------------------------- conversions
    def record_conversion(self, wallet, outputs, source_usd_shares,
                          hop_by_source, origin_by_source, tx_hash):
        """
        Credit swap outputs. `source_usd_shares` = {source: fraction of the
        swap's total spend value that was tracked to that source}. Each output
        is split in the same proportions; the rest is untracked.
        """
        tracked_total = sum(source_usd_shares.values(), Decimal("0"))
        tracked_total = min(tracked_total, Decimal("1"))
        for asset, amount in outputs:
            amount = self.to_decimal(amount)
            if amount is None or amount <= 0:
                continue
            for source, share in source_usd_shares.items():
                if share > 0:
                    self.receive(wallet, asset, amount * share, source,
                                 hop_by_source.get(source, 0),
                                 origin_by_source.get(source) or tx_hash)
            untracked = amount * (Decimal("1") - tracked_total)
            if untracked > 0:
                self.receive(wallet, asset, untracked, UNTRACKED, 0, tx_hash)

    # ------------------------------------------------------- reporting
    def add_relationship(self, source_wallet, from_wallet, to_wallet, asset,
                         amount, hop_depth, originating_tx, outgoing_tx,
                         amount_usd=None, status="followed", symbol=None):
        self.relationships.append({
            "source_wallet": source_wallet,
            "from_wallet": from_wallet,
            "to_wallet": to_wallet,
            "asset": asset,
            "symbol": symbol,
            "amount": str(amount),
            "amount_usd": str(amount_usd) if amount_usd is not None else None,
            "hop_depth": hop_depth,
            "originating_tx": originating_tx,
            "outgoing_tx": outgoing_tx,
            "status": status,
            "owner_association": "arkham_association_or_account_fallback",
        })

    def tracked_balance(self, wallet, asset):
        return sum((lot.remaining_amount for lot in self.balances[(wallet, asset)]
                    if lot.source_wallet is not UNTRACKED), Decimal("0"))

    def get_tracked_balances(self):
        results = []
        for (wallet, asset), lots in self.balances.items():
            by_source = defaultdict(Decimal)
            total = Decimal("0")
            for lot in lots:
                total += lot.remaining_amount
                if lot.source_wallet is not UNTRACKED:
                    by_source[lot.source_wallet] += lot.remaining_amount
            for source, amount in by_source.items():
                if amount > 0:
                    results.append({
                        "wallet": wallet, "asset": asset, "source_wallet": source,
                        "tracked_balance": str(amount),
                        "wallet_balance_known": str(total),
                    })
        return results
