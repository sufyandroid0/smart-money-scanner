from datetime import datetime
from sqlalchemy import String, DateTime, Float, Integer, Boolean, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.db import Base

class SourceWallet(Base):
    __tablename__ = "source_wallets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    address: Mapped[str] = mapped_column(String(160), index=True)
    label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("chain", "address"),)

class ObservedTransaction(Base):
    __tablename__ = "observed_transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    tx_hash: Mapped[str] = mapped_column(String(180), index=True)
    payload: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("chain", "tx_hash"),)

class WalletRelationship(Base):
    __tablename__ = "wallet_relationships"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    source_wallet: Mapped[str] = mapped_column(String(160), index=True)
    from_address: Mapped[str] = mapped_column(String(160), index=True)
    to_address: Mapped[str] = mapped_column(String(160), index=True)
    tx_hash: Mapped[str] = mapped_column(String(180), index=True)
    hop_depth: Mapped[int] = mapped_column(Integer)
    asset: Mapped[str | None] = mapped_column(String(160), nullable=True)
    amount_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

class PurchaseAlert(Base):
    __tablename__ = "purchase_alerts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    tx_hash: Mapped[str] = mapped_column(String(180), index=True)
    buyer_address: Mapped[str] = mapped_column(String(160), index=True)
    token_address: Mapped[str] = mapped_column(String(160), index=True)
    purchase_usd: Mapped[float] = mapped_column(Float)
    source_wallet: Mapped[str] = mapped_column(String(160), index=True)
    hop_depth: Mapped[int] = mapped_column(Integer)
    attribution_confidence: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# Arkham download cache (saves API credits). Added in version 0.4.0.
# ---------------------------------------------------------------------------
class CachedTransfer(Base):
    """One raw Arkham transfer row, stored once per wallet and direction."""
    __tablename__ = "cached_transfers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    wallet: Mapped[str] = mapped_column(String(160), index=True)
    flow: Mapped[str] = mapped_column(String(8), index=True)
    transfer_id: Mapped[str] = mapped_column(String(220))
    tx_hash: Mapped[str] = mapped_column(String(180), index=True)
    block_time: Mapped[str] = mapped_column(String(40), index=True)
    raw: Mapped[str] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("chain", "wallet", "flow", "transfer_id"),)


class WalletSyncState(Base):
    """Remembers that a wallet's full history was downloaded, and when."""
    __tablename__ = "wallet_sync_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    wallet: Mapped[str] = mapped_column(String(160), index=True)
    flow: Mapped[str] = mapped_column(String(8))
    history_window: Mapped[str] = mapped_column(String(16))
    full_sync_at: Mapped[datetime] = mapped_column(DateTime)
    last_sync_at: Mapped[datetime] = mapped_column(DateTime)
    __table_args__ = (UniqueConstraint("chain", "wallet", "flow"),)


class WalletLastSignature(Base):
    """Credit saver (25 Dec 2026): the wallet's newest transaction at its last
    full download. Same signature next time = nothing new = no 10-credit call."""
    __tablename__ = "wallet_last_signature"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    wallet: Mapped[str] = mapped_column(String(160), index=True)
    signature: Mapped[str] = mapped_column(String(128))
    full_at: Mapped[datetime] = mapped_column(DateTime)
    __table_args__ = (UniqueConstraint("chain", "wallet"),)


class CachedTransferCount(Base):
    """Cached 'how busy is this address' result."""
    __tablename__ = "cached_transfer_counts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chain: Mapped[str] = mapped_column(String(32), index=True)
    wallet: Mapped[str] = mapped_column(String(160), index=True)
    flow: Mapped[str] = mapped_column(String(8))
    count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime)
    __table_args__ = (UniqueConstraint("chain", "wallet", "flow"),)


class WalletName(Base):
    """Friendly names for wallets (set by the user, e.g. a trader's name)."""
    __tablename__ = "wallet_names"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    address: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    origin: Mapped[str] = mapped_column(String(40), default="user")
