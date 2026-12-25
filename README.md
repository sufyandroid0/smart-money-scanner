# Smart Money Scanner

Watches a private list of crypto wallets on Solana, Ethereum, Base, BNB Chain and
Robinhood Chain, follows money to linked wallets, and sends Telegram buy alerts.

It runs on GitHub Actions (`.github/workflows/scan.yml`). The wallet lists, scan
history and full logs are encrypted before they are saved. Run logs show counts only.

Repository secrets needed: `BOT_ENV` (settings, one `NAME=value` per line),
`STATE_KEY` (locks the saved history) and, optionally, `HELIUS_API_KEY`.
