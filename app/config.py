from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "sqlite:///./smart_money.db"
    arkham_api_key: str = ""
    helius_api_key: str = ""
    # Which service supplies blockchain data: "helius" or "arkham"
    data_provider: str = "helius"
    # Alchemy key for EVM chains (Ethereum, Base, BNB Chain, Robinhood Chain)
    alchemy_api_key: str = ""
    # EVM scanning on/off (needs ALCHEMY_API_KEY and evm_sources.json)
    evm_enabled: bool = True
    # EVM buys are only sent to Telegram when this is true (off until checked)
    evm_alerts_enabled: bool = False
    # Group-buy alerts: N different traders (source + its linked wallets = one trader)
    # buy the same token within H hours. Buys under GROUP_BUY_MIN_USD are ignored.
    group_buy_enabled: bool = True
    group_buy_min_traders: int = 3
    group_buy_hours: float = 24.0
    group_buy_min_usd: float = 100.0
    # Combined buys: one trader's smaller buys of the same coin are added up; an alert is
    # sent when they reach MIN_PURCHASE_USD within COMBINED_BUY_HOURS.
    combined_buy_enabled: bool = True
    combined_buy_hours: float = 24.0
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Safety switch. Telegram alerts are only sent when this is true.
    # Keep it false until historical validation is complete.
    telegram_alerts_enabled: bool = False
    # Only purchases at or after this UTC time are confirmed and alerted.
    # Older purchases are still used for FIFO, but cost no credits.
    # Example: 2026-12-14T18:40:00Z   (empty = no start date)
    alerts_start_from: str = ""
    # Scan limits (used by scan_now.py / the server schedule)
    scan_max_wallets: int = 0          # 0 = no limit on followed linked wallets
    # Telegram message when a new linked wallet starts being followed
    notify_new_wallets: bool = False
    # Only linked wallets that received at least this much source money
    # (default $745; labels: STRONG >= $10,000, MEDIUM >= $1,000).
    min_link_usd: float = 745.0
    # Wallets never followed (comma-separated), e.g. suspected pump-and-dump
    # or bundler wallets.
    excluded_wallets: str = ""
    # Time zone used for the local time shown in alerts
    alert_timezone: str = "Asia/Karachi"
    scan_max_transactions: int = 25
    # Wallets downloaded at the same time (24 Dec 2026). 1 = old one-by-one way.
    scan_workers: int = 10
    scan_time_window: str = "365d"
    min_purchase_usd: float = 745.0
    max_trace_hops: int = 5
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
