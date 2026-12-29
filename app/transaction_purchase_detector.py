"""
Base-asset registry and a simple purchase-candidate helper.

Base assets stay fully traceable as FUNDING, but buying one never triggers
a purchase alert.

Matching rules:
  * Mint address and Arkham token ID are reliable identifiers.
  * Symbols are NOT reliable on their own (anyone can create a token called
    "WBTC"). Symbols are only used for the original native/stablecoin list;
    a fake token with one of those symbols would be wrongly treated as base,
    which can only cause a missed alert, never a false alert.
  * Wrapped BTC is matched by mint / token ID only.

To treat another wrapped coin as base, add its mint address to BASE_MINTS
(or its Arkham tokenId to BASE_TOKEN_IDS) below.
"""
from decimal import Decimal, InvalidOperation

# Native coins and stablecoins (original project list).
BASE_SYMBOLS = {
    "SOL", "WSOL",
    "ETH", "WETH",
    "BNB", "WBNB",
    "USDC", "USDT",
}

BASE_MINTS = {
    # Native SOL / wrapped SOL
    "SOL_NATIVE",
    "So11111111111111111111111111111111111111112",
    # Stablecoins
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    # Wrapped BTC (added 14 Dec 2026: user rule "wrapped major coins are base")
    "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",   # cbBTC (Coinbase Wrapped BTC)
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh",  # WBTC (Wormhole)
    # Bridged major coins (added 14 Dec 2026, user decision)
    "A7bdiYdS5GjqGFtxf17ppRHtDKPkkRqbKtR27dxvQXaS",  # ZEC (Omnibridge bridged Zcash)
    "98sMhvDwXj1RQi5c5Mndm3vPe9cBqPrbLaufMXFNMh5g",  # HYPE (Wormhole bridged HYPE)
}

BASE_TOKEN_IDS = {
    "solana", "wrapped-solana", "usd-coin", "tether",
    # Wrapped BTC
    "coinbase-wrapped-btc", "wrapped-btc-wormhole", "wrapped-bitcoin",
    # Bridged major coins
    "omnibridge-bridged-zcash-solana", "wormhole-bridged-hype",
}



# Buys made after this moment follow the two rules added on 29 Dec 2026 (crumbs are
# ignored; normal swaps in a trader's own EVM wallet count). Older buys keep the old
# rules, so the change does not send a pile of late alerts.
NEW_RULES_FROM = "2026-12-29T09:15:00Z"
CRUMB = Decimal("0.001")


def drop_crumbs(received: dict) -> dict:
    """{asset: amount received in one swap} without leftover crumbs.

    Some swaps also hand over a tiny bit (e.g. 0.000003) of a second coin. That made a
    normal buy look like "several coins received", which is never alerted. A crumb is
    less than 0.001 of a coin while at least 1 of another coin arrived."""
    if len(received) < 2 or max(received.values()) < 1:
        return received
    return {asset: amount for asset, amount in received.items() if amount >= CRUMB}


class TransactionPurchaseDetector:
    def __init__(self):
        self.excluded_symbols = set(BASE_SYMBOLS)
        self.excluded_mints = set(BASE_MINTS)
        self.excluded_token_ids = set(BASE_TOKEN_IDS)

    def is_excluded(self, token):
        """True if the token is a base asset (never a purchase alert)."""
        symbol = str(token.get("symbol") or "").strip().upper()
        mint = str(token.get("mint") or "").strip()
        token_id = str(token.get("token_id") or "").strip().lower()
        return (
            mint in self.excluded_mints
            or token_id in self.excluded_token_ids
            or symbol in self.excluded_symbols
        )

    def detect_purchase(self, transaction):
        """Kept for compatibility: one non-base token received, something spent."""
        received, spent = [], []
        for token in transaction.get("token_movements", []):
            try:
                amount = Decimal(str(token.get("net_amount")))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if amount > 0:
                received.append(token)
            elif amount < 0:
                spent.append(token)
        if len(received) != 1 or not spent:
            return None
        purchased_token = received[0]
        if self.is_excluded(purchased_token):
            return None
        return {
            "transaction_hash": transaction.get("transaction_hash"),
            "wallet": transaction.get("sender"),
            "timestamp": transaction.get("timestamp"),
            "chain": transaction.get("chain"),
            "purchased_token": purchased_token,
            "spent_tokens": spent,
            "swap_ids": transaction.get("swap_ids"),
            "status": "purchase_candidate",
        }
