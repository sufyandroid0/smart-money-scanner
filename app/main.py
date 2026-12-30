import json
from fastapi import FastAPI, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session
from sqlalchemy import select
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.db import Base, engine, SessionLocal
from app.models import (
    SourceWallet, ObservedTransaction, WalletRelationship, PurchaseAlert, WalletName,
)
from app.config import settings
from app.monitor_service import ArkhamMonitorService
from app.transfer_cache import CachedArkhamAdapter
from app.telegram import send_message, send_card

Base.metadata.create_all(bind=engine)
app = FastAPI(title="Smart Money Monitor", version="0.4.0")
SUPPORTED_CHAINS = {"solana", "ethereum", "base", "bnb", "robinhood"}


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.get("/health")
def health():
    return {
        "status": "ok",
        "provider": "arkham",
        "min_purchase_usd": settings.min_purchase_usd,
        "max_trace_hops": settings.max_trace_hops,
        "telegram_alerts_enabled": settings.telegram_alerts_enabled,
        "alerts_start_from": settings.alerts_start_from or None,
        "planned_chains": sorted(SUPPORTED_CHAINS),
    }


@app.post("/source-wallets")
def add_source_wallet(payload: dict, db: Session = Depends(get_db)):
    chain = str(payload.get("chain", "")).lower()
    address = str(payload.get("address", "")).strip()
    if chain not in SUPPORTED_CHAINS or len(address) < 8:
        raise HTTPException(400, "Provide a supported chain and valid-looking address.")
    existing = db.scalar(select(SourceWallet).where(
        SourceWallet.chain == chain, SourceWallet.address == address
    ))
    if existing:
        return {"id": existing.id, "status": "already_exists"}
    wallet = SourceWallet(chain=chain, address=address, label=payload.get("label"))
    db.add(wallet)
    db.commit()
    db.refresh(wallet)
    return {"id": wallet.id, "status": "added"}


@app.get("/source-wallets")
def list_source_wallets(db: Session = Depends(get_db)):
    rows = db.scalars(select(SourceWallet).order_by(SourceWallet.id)).all()
    return [{
        "id": w.id, "chain": w.chain, "address": w.address,
        "label": w.label, "active": w.active,
    } for w in rows]


def _parse_datetime(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    except (ValueError, TypeError):
        return None


def _short(address):
    return f"{address[:6]}...{address[-4:]}" if address and len(address) > 12 else str(address)


def _link_text(link):
    """Lines telling how strongly the buyer is linked to the source."""
    if not link:
        return "Link strength: UNKNOWN\n"
    if link.get("strength") == "SOURCE WALLET":
        return "Buyer is one of your source wallets\n"
    def money(v):
        return f"${float(v):,.2f}" if v not in (None, "") else "value unknown"
    first_amount = float(link["first_amount"]) if link.get("first_amount") else 0
    day = str(link.get("first_time") or "")[:10]
    lines = [f"Link strength: {link['strength']}"]
    origin = "from source" if link["hop"] == 1 else f"via {_short(link['via'])} (hop {link['hop']})"
    lines.append(f"Linked by: {first_amount:,.6g} {link.get('first_asset') or ''} "
                 f"({money(link.get('first_usd'))}) {origin} on {day}")
    extra = ""
    if link.get("transfers_without_usd"):
        extra = f" + {link['transfers_without_usd']} transfer(s) with no USD value"
    lines.append(f"Source money received in total: {money(link['usd_total'])} "
                 f"in {link['transfers']} transfer(s){extra}")
    return "\n".join(lines) + "\n"


def _named(address, name):
    return f"{name} ({address})" if name else str(address)


def _buy_time_text(timestamp):
    """'2026-12-14 19:26:05 UTC | 15 Dec 2026 00:26 Asia/Karachi'"""
    try:
        when = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
    except ValueError:
        return f"Bought at: {timestamp}\n"
    utc = when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    zone = settings.alert_timezone or "UTC"
    try:
        local = when.astimezone(ZoneInfo(zone)).strftime("%d %b %Y %H:%M")
        return f"Bought at: {utc} | {local} {zone}\n"
    except Exception:
        return f"Bought at: {utc}\n"


def wallet_names(db):
    """{address: name} from source wallet labels and user-set names."""
    names = {w.address: w.label for w in db.scalars(select(SourceWallet)).all() if w.label}
    names.update({n.address: n.name for n in db.scalars(select(WalletName)).all()})
    return names


def _arkham_name(address):
    try:
        from app.helius_adapter import known_labels
        info = known_labels().get(address) or {}
    except Exception:
        return None
    label = (info.get("arkhamLabel") or {}).get("name")
    entity = (info.get("arkhamEntity") or {}).get("name")
    name = label or entity
    return f"{name} (Arkham label)" if name else None


def add_names(alert, names):
    alert["source_name"] = names.get(alert["source_wallet"]) or _arkham_name(alert["source_wallet"])
    alert["buyer_name"] = names.get(alert["buyer_address"]) or _arkham_name(alert["buyer_address"])
    return alert


def _cross_chain_text(alert):
    return (
        f"SOURCE WALLET PURCHASE ({alert['chain_name']})\n\n"
        f"{_buy_time_text(alert.get('timestamp'))}"
        f"Trader: {alert.get('source_name') or alert.get('trader')}\n"
        f"Paid on Solana from: {alert['source_wallet']}\n"
        f"Token received by EVM wallet: {alert['buyer_address']}\n"
        f"(EVM wallet from a Fomo wallet-finder site, not proven)\n"
        f"Token: {alert.get('token_symbol') or 'Unknown'} on {alert['chain_name']}\n"
        f"Token contract: {alert['token_address']}\n"
        f"Amount received: {float(alert.get('token_amount') or 0):,.2f}\n"
        f"Paid: ${float(alert['purchase_usd']):,.2f} {alert.get('paid_with') or ''} via bridge\n"
        f"Token arrived {alert.get('seconds_after_payment')}s after the payment\n"
        f"{'Several tokens arrived; fomoapi.io (unofficial) named this one\n' if alert.get('resolved_by') else ''}"
        f"Solana payment tx: {alert['solana_tx']}\n"
        f"EVM tx: {alert['explorer']}"
    )


def _evm_source_text(alert):
    return (
        f"SOURCE WALLET PURCHASE ({alert['chain_name']})\n\n"
        f"{_buy_time_text(alert.get('timestamp'))}"
        f"Trader: {alert.get('source_name') or alert.get('trader')}\n"
        f"EVM wallet: {alert['buyer_address']}\n"
        f"Token: {alert.get('token_symbol') or 'Unknown'} on {alert['chain_name']}\n"
        f"Token contract: {alert['token_address']}\n"
        f"Amount received: {float(alert.get('token_amount') or 0):,.2f}\n"
        f"Paid: ${float(alert['purchase_usd']):,.2f} ({alert.get('paid_with')})\n"
        f"EVM tx: {alert['explorer']}"
    )


def _evm_linked_text(alert):
    link = alert.get("link") or {}
    return (
        f"LINKED WALLET PURCHASE ({alert['chain_name']})\n\n"
        f"{_buy_time_text(alert.get('timestamp'))}"
        f"Linked to: {alert.get('trader')}\n"
        f"Buyer wallet: {alert['buyer_address']}\n"
        f"Link strength: {link.get('strength', 'UNKNOWN')} "
        f"(received ${float(link.get('usd_total') or 0):,.0f} of {alert.get('trader')}'s money "
        f"in {link.get('transfers', '?')} bridge transfer(s); inferred, not proof of ownership)\n"
        f"Token: {alert.get('token_symbol') or 'Unknown'} on {alert['chain_name']}\n"
        f"Token contract: {alert['token_address']}\n"
        f"Amount received: {float(alert.get('token_amount') or 0):,.2f}\n"
        f"Paid: ${float(alert['purchase_usd']):,.2f} ({alert.get('paid_with')})\n"
        f"EVM tx: {alert['explorer']}"
    )


def _merge_second_wallets(report, path=None):
    """Second wallets of a trader who is already followed (added 30 Dec 2026).

    Such a pair (Solana + EVM) is watched like a trader of its own, because its buys are
    paid on Solana and arrive on an EVM chain. In evm_sources.json it carries
    "same_as" (the trader's main Solana wallet) and "alerts_from" (when it was added):
    - buys made before it was added are never alerted;
    - for group and combined buys it counts as the same trader, not as a second person."""
    import json
    from app.evm_monitor import SOURCES_FILE
    try:
        with open(path or SOURCES_FILE, encoding="utf-8") as fh:
            traders = json.load(fh).get("traders", [])
    except (OSError, ValueError):
        return
    second = {t["solana"]: t for t in traders if t.get("same_as") and t.get("solana")}
    if not second:
        return

    def too_old(key, when):
        start = (second.get(key) or {}).get("alerts_from")
        when, start = _parse_datetime(when), _parse_datetime(start)
        return bool(when and start) and when < start

    keep = []
    for alert in report.get("alerts", []):
        old = too_old(alert.get("source_wallet"), alert.get("timestamp"))
        (report.setdefault("historical_purchases", []) if old else keep).append(alert)
    report["alerts"] = keep
    evm = report.get("evm") or {}
    for box, name, key in ((report, "recent_purchases", "source_wallet"), (evm, "recent_buys", "trader")):
        rows = []
        for buy in box.get(name, []):
            if too_old(buy.get(key), buy.get("timestamp")):
                continue
            if buy.get(key) in second:
                buy = dict(buy, **{key: second[buy[key]]["same_as"]})
            rows.append(buy)
        if name in box:
            box[name] = rows


# Alerts that Telegram did not accept wait here and are sent again in the next scan
# (added 29 Dec 2026; before, such an alert was marked as done and lost).
UNSENT_FILE = "cache/unsent_alerts.json"
UNSENT_MAX = 100


def _load_unsent() -> list:
    import json
    try:
        with open(UNSENT_FILE, encoding="utf-8") as fh:
            return [(kind, alert) for kind, alert in json.load(fh)]
    except (OSError, ValueError, TypeError):
        return []


def _save_unsent(items: list) -> None:
    import json
    import os
    try:
        os.makedirs(os.path.dirname(UNSENT_FILE), exist_ok=True)
        with open(UNSENT_FILE, "w", encoding="utf-8") as fh:
            json.dump(items[-UNSENT_MAX:], fh, default=str)
    except OSError:
        pass


def _sent_back_text(a, names):
    link = a.get("link") or {}
    chain = a.get("chain", "solana")
    chain_name = a.get("chain_name") or "Solana"
    src = a["source_wallet"]
    trader = names.get(a.get("trader_solana") or src) or a.get("trader")
    hop = link.get("hop") or 1
    how = "direct from the trader" if hop == 1 else f"{hop} hops from the trader"
    wallet_kind = "EVM wallet" if chain != "solana" else "wallet"
    tx = a.get("explorer") or f"https://solscan.io/tx/{a['transaction_hash']}"
    text = (
        f"TOKEN SENT BACK TO TRADER ({chain_name})\n\n"
        f"{_buy_time_text(a.get('timestamp')).replace('Bought at', 'Sent at')}"
        f"Trader: {trader or ''}\n"
        f"Trader's {wallet_kind}: {src}\n"
        f"From LINKED wallet: {_named(a['sender'], names.get(a['sender']))}\n"
        f"Link strength: {link.get('strength')} (received ${float(link.get('usd_from_trader') or 0):,.0f} "
        f"of the trader's money, {how}; a money trail, not proof of ownership)\n"
        f"Not a funder/airdrop: this wallet got money FROM the trader before sending this back.\n"
        f"Token: {a.get('token_symbol') or 'Unknown'}\n"
        f"Token contract: {a['token_address']}\n"
        f"Amount: {float(a.get('token_amount') or 0):,.2f}\n"
        f"Value: about ${float(a['usd']):,.2f} (amount x current DexScreener price)\n"
        f"Tx: {tx}\n"
    )
    try:
        from app.token_info import details_text
        text += details_text(chain, a["token_address"])
    except Exception:
        pass
    return text


def _group_text(g, names):
    """Telegram text for a group buy."""
    chain_name = {"solana": "Solana", "ethereum": "Ethereum", "base": "Base",
                  "bnb": "BNB Chain", "robinhood": "Robinhood Chain"}.get(g["chain"], g["chain"])
    head = "GROUP BUY UPDATE" if g.get("update") else "GROUP BUY"
    lines = [f"{head}: {len(g['traders'])} of your traders bought "
             f"{g.get('symbol') or 'a token'} on {chain_name} within {settings.group_buy_hours:g}h\n"]
    total = 0.0
    for trader, buys in sorted(g["traders"].items(), key=lambda kv: min(b["time"] for b in kv[1])):
        usd = sum(b["usd"] for b in buys); total += usd
        first = min(buys, key=lambda b: b["time"])
        wallets = {b["buyer"] for b in buys}
        who = names.get(trader) or trader[:8]
        via = "" if wallets == {trader} else f" (via {', '.join(_short(w) for w in wallets)})"
        lines.append(f"- {who}{via}: ${usd:,.0f} in {len(buys)} buy(s), first "
                     f"{_buy_time_text(first['time']).replace('Bought at: ', '').strip()}")
    lines.append(f"\nTotal bought: ${total:,.0f}")
    lines.append(f"Token: {g['token']}")
    try:
        from app.token_info import details_text
        lines.append(details_text(g["chain"], g["token"]))
    except Exception:
        pass
    return "\n".join(lines)


def _combined_text(g, names):
    """Plain-text fallback for a combined-buy alert."""
    who = names.get(g["trader"]) or _short(g["trader"])
    buys = "\n".join(f"- ${b['usd']:,.0f} ({b['tx']})" for b in g["buys"])
    return (f"🧮 {who} bought {g.get('symbol') or 'a token'} in {len(g['buys'])} buys, "
            f"${g['usd']:,.0f} in total\n{buys}\n{g['chain']}: {g['token']}")


def _details(alert):
    try:
        from app.token_info import details_text
        return "\n" + details_text(alert.get("chain", "solana"), alert["token_address"])
    except Exception:
        return ""


def _telegram_alert_text(alert):
    return _telegram_alert_core(alert) + _details(alert)


def _telegram_alert_core(alert):
    if alert.get("alert_type") == "cross_chain":
        return _cross_chain_text(alert)
    if alert.get("alert_type") == "evm_linked":
        return _evm_linked_text(alert)
    if alert.get("alert_type") == "evm_source":
        return _evm_source_text(alert)
    header = {"source_funded": "SOURCE-FUNDED PURCHASE",
              "source_wallet": "SOURCE WALLET PURCHASE"}.get(
                  alert.get("alert_type"), "LINKED WALLET PURCHASE")
    return (
        f"{header}\n\n"
        f"{_buy_time_text(alert.get('timestamp'))}"
        f"Source wallet: {_named(alert['source_wallet'], alert.get('source_name'))}\n"
        f"Buyer wallet: {_named(alert['buyer_address'], alert.get('buyer_name'))}\n"
        f"Hop depth: {alert['hop_depth']}\n"
        f"{_link_text(alert.get('link'))}"
        f"Token: {alert.get('token_symbol') or 'Unknown'}\n"
        f"Token mint: {alert['token_address']}\n"
        f"Purchase value attributed to source: ${float(alert['purchase_usd']):,.2f}\n"
        f"Total purchase value: ${float(alert['total_spend_usd']):,.2f}\n"
        f"Transaction: {alert['transaction_hash']}"
    )


async def _notify_solana_paused(reason: str) -> None:
    """At most one Telegram notice every 12 hours while Solana scanning is paused."""
    import os, time as _t
    flag = os.path.join("cache", ".solana_paused_notified")
    try:
        if os.path.exists(flag) and _t.time() - os.path.getmtime(flag) < 12 * 3600:
            return
        if settings.telegram_alerts_enabled:
            await send_message("⚠️ Smart Money Monitor: " + reason +
                               ". EVM alerts keep running.")
        os.makedirs("cache", exist_ok=True)
        open(flag, "w").close()
    except Exception:
        pass



@app.post("/monitor/scan")
async def monitor_scan(payload: dict | None = None, db: Session = Depends(get_db)):
    """
    Manually trigger a bounded Arkham scan.
    Downloads full transfer history of each watched wallet (FIFO needs it),
    then confirms qualifying purchases with Arkham's transaction endpoint.
    Telegram is only used when TELEGRAM_ALERTS_ENABLED=true in .env.
    """
    payload = payload or {}
    active_sources = db.scalars(select(SourceWallet).where(
        SourceWallet.chain == "solana", SourceWallet.active.is_(True)
    )).all()
    if not active_sources:
        return {
            "status": "no_active_source_wallets",
            "message": "Add at least one active Solana source wallet first.",
        }

    offline = bool(payload.get("offline", False))
    provider = (settings.data_provider or "helius").lower()
    api = None
    if not offline:
        if provider == "helius":
            if not settings.helius_api_key:
                raise HTTPException(503, "HELIUS_API_KEY is not configured.")
            from app.helius_adapter import HeliusAdapter
            api = HeliusAdapter()
        elif not settings.arkham_api_key:
            raise HTTPException(503, "ARKHAM_API_KEY is not configured.")
    adapter = CachedArkhamAdapter(SessionLocal, api=api, offline=offline, provider=provider)

    source_addresses = [wallet.address for wallet in active_sources]
    import time as _time
    t0 = _time.monotonic()
    try:
        service = ArkhamMonitorService(
            source_addresses, max_hops=settings.max_trace_hops, adapter=adapter
        )
        report = await run_in_threadpool(
            service.scan,
            time_last=str(payload.get("time_last", "365d")),
            max_wallets=int(payload.get("max_wallets", 20)),
            transfers_per_wallet=int(payload.get(
                "transfers_per_wallet", 50000 if provider == "helius" else 10000)),
            max_transactions=int(payload.get("max_transactions", 25)),
            alerts_start_from=payload.get("alerts_start_from"),
            already_alerted={h for (h,) in db.execute(
                select(PurchaseAlert.tx_hash).where(PurchaseAlert.chain == "solana"))},
        )
    except Exception as exc:
        if "credits used up" not in str(exc):
            raise HTTPException(502, f"Scan failed: {exc}") from exc
        # Helius monthly credits used up (25 Dec 2026): skip Solana, keep EVM alerts going.
        report = {"alerts": [], "watched_wallets": [], "pending_confirmation": [],
                  "relationships": [], "recent_purchases": [], "scan_mode": "solana skipped",
                  "solana_error": str(exc)}
        await _notify_solana_paused(str(exc))

    t_sol = _time.monotonic() - t0
    sent_back = []   # linked wallet -> trader token sends (Solana + EVM)
    # ---- EVM chains (Ethereum, Base, BNB Chain, Robinhood Chain) ----------
    if settings.evm_enabled and (settings.alchemy_api_key or offline):
        from app.evm_monitor import scan_evm
        start = _parse_datetime(payload.get("alerts_start_from") or settings.alerts_start_from)
        try:
            evm = await run_in_threadpool(
                scan_evm, settings.database_url.replace("sqlite:///", ""),
                settings.alchemy_api_key, start, settings.min_purchase_usd, offline,
                2, settings.min_link_usd)
        except Exception as exc:  # EVM trouble must not stop Solana alerts
            evm = {"alerts": [], "errors": [f"EVM scan failed: {exc}"]}
        report["evm"] = evm
        report["phase_seconds_evm"] = round(_time.monotonic() - t0 - t_sol)
        sent_back.extend(evm.get("sent_back", []))
        if settings.evm_alerts_enabled:
            report.setdefault("alerts", []).extend(evm.get("alerts", []))

    # ---- linked wallet sends a token back to its trader (added 23 Dec 2026) --
    try:
        from app.sent_back import find_sent_back
        start = _parse_datetime(payload.get("alerts_start_from") or settings.alerts_start_from)
        if start is not None and start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        since = datetime.now(timezone.utc) - timedelta(days=2)
        if start is not None:
            since = max(since, start)
        res = await run_in_threadpool(find_sent_back, settings.database_url.replace("sqlite:///", ""),
                                      since, settings.min_purchase_usd, offline,
                                      set(report.get("watched_wallets", [])))
        sent_back.extend(res["alerts"])
        report["sent_back"] = {"alerts": len(sent_back), "no_price": len(res["skipped"])
                               + int(report.get("evm", {}).get("sent_back_no_price") or 0)}
    except Exception as exc:  # must not stop the other alerts
        report.setdefault("cache_warnings", []).append(f"sent-back check failed: {exc}")

    _merge_second_wallets(report)
    names = wallet_names(db)
    for alert in report.get("evm", {}).get("alerts", []) + report.get("evm", {}).get("historical_purchases", []):
        alert.setdefault("source_name", names.get(alert["source_wallet"]) or alert.get("trader"))
        alert.setdefault("buyer_name", f"{alert.get('trader')} EVM wallet")
    for key in ("alerts", "pending_confirmation", "historical_purchases"):
        for alert in report.get(key, []):
            if alert.get("alert_type") not in ("cross_chain", "evm_linked", "evm_source"):
                add_names(alert, names)

    saved_relationships = 0
    for relation in report.get("relationships", []):
        tx_hash = relation.get("outgoing_tx")
        if not tx_hash:
            continue
        existing = db.scalar(select(WalletRelationship).where(
            WalletRelationship.chain == "solana",
            WalletRelationship.tx_hash == tx_hash,
            WalletRelationship.source_wallet == relation["source_wallet"],
            WalletRelationship.from_address == relation["from_wallet"],
            WalletRelationship.to_address == relation["to_wallet"],
            WalletRelationship.hop_depth == relation["hop_depth"],
        ))
        if existing:
            continue
        try:
            amount_usd = float(relation.get("amount_usd")) if relation.get("amount_usd") else None
        except (TypeError, ValueError):
            amount_usd = None
        db.add(WalletRelationship(
            chain="solana",
            source_wallet=relation["source_wallet"],
            from_address=relation["from_wallet"],
            to_address=relation["to_wallet"],
            tx_hash=tx_hash,
            hop_depth=relation["hop_depth"],
            asset=relation.get("asset"),
            amount_usd=amount_usd,
            observed_at=None,
        ))
        saved_relationships += 1

    saved_alerts = []
    for alert in report.get("alerts", []):
        existing = db.scalar(select(PurchaseAlert).where(
            PurchaseAlert.chain == alert.get("chain", "solana"),
            PurchaseAlert.tx_hash == alert["transaction_hash"],
            PurchaseAlert.buyer_address == alert["buyer_address"],
            PurchaseAlert.token_address == alert["token_address"],
            PurchaseAlert.source_wallet == alert["source_wallet"],
        ))
        if existing:
            continue
        row = PurchaseAlert(
            chain=alert.get("chain", "solana"),
            tx_hash=alert["transaction_hash"],
            buyer_address=alert["buyer_address"],
            token_address=alert["token_address"],
            purchase_usd=float(alert["purchase_usd"]),
            source_wallet=alert["source_wallet"],
            hop_depth=int(alert["hop_depth"]),
            attribution_confidence=alert.get("attribution_confidence", "medium"),
        )
        db.add(row)
        saved_alerts.append(alert)

    db.commit()

    # ---- group buys: several traders buy the same token ---------------------
    group_messages = []
    all_buys = [{"chain": "solana", "token_address": c["token_address"],
                 "transaction_hash": c["transaction_hash"], "buyer_address": c["buyer_address"],
                 "trader": c["source_wallet"], "timestamp": c["timestamp"],
                 "usd": c.get("total_spend_usd"), "token_symbol": c.get("token_symbol")}
                for c in report.get("recent_purchases", [])]
    if settings.group_buy_enabled:
        try:
            from app.group_buys import GroupBuys
            gb = GroupBuys(settings.database_url.replace("sqlite:///", ""),
                           settings.group_buy_min_traders, settings.group_buy_hours,
                           settings.group_buy_min_usd)
            gb.record(all_buys + report.get("evm", {}).get("recent_buys", []))
            for g in gb.find():
                group_messages.append((g, _group_text(g, names)))
        except Exception as exc:
            report.setdefault("cache_warnings", []).append(f"group-buy check failed: {exc}")
    report["group_buys"] = [{"chain": g["chain"], "token": g["token"], "traders": len(g["traders"])}
                            for g, _ in group_messages]

    # ---- combined buys: one trader's smaller buys of a coin reach the limit ----
    combined = []
    if settings.combined_buy_enabled:
        try:
            from app.combined_buys import CombinedBuys
            cb = CombinedBuys(settings.database_url.replace("sqlite:///", ""),
                              settings.min_purchase_usd, settings.combined_buy_hours)
            cb.record(all_buys + (report.get("evm", {}).get("recent_buys", [])
                                  if settings.evm_alerts_enabled else []))
            begin = _parse_datetime(payload.get("alerts_start_from") or settings.alerts_start_from)
            if begin is not None and begin.tzinfo is None:
                begin = begin.replace(tzinfo=timezone.utc)

            def confirm(group, buy):     # same check as single buys, 1 credit each
                return service._confirm({"transaction_hash": buy["tx"], "buyer_address": buy["buyer"],
                                         "token_address": group["token"]})[0]
            combined = await run_in_threadpool(lambda: CombinedBuys(
                settings.database_url.replace("sqlite:///", ""), settings.min_purchase_usd,
                settings.combined_buy_hours).find(begin, confirm))
        except Exception as exc:
            report.setdefault("cache_warnings", []).append(f"combined-buy check failed: {exc}")
    report["combined_buys"] = len(combined)

    telegram_sent = 0
    telegram_errors = []
    for g in (combined if settings.telegram_alerts_enabled else []):
        try:
            try:
                from app.alert_card import combined_card
                await send_card(*combined_card(g, names))
            except Exception:
                await send_message(_combined_text(g, names))
            cb.mark_sent(g)
            telegram_sent += 1
        except Exception as exc:
            telegram_errors.append({"combined_buy": g["token"], "error": str(exc)})
    for g, text in (group_messages if settings.telegram_alerts_enabled else []):
        try:
            try:   # same picture design as buy alerts; plain text if it can't be built
                from app.alert_card import group_card
                await send_card(*group_card(g, names))
            except Exception:
                await send_message(text)
            gb.mark_sent(g)
            telegram_sent += 1
        except Exception as exc:
            telegram_errors.append({"group_buy": g["token"], "error": str(exc)})
    # Alerts Telegram refused in an earlier scan are sent first, then the new ones.
    unsent, still_unsent = _load_unsent() if settings.telegram_alerts_enabled else [], []
    for alert in ([a for kind, a in unsent if kind == "buy"] + saved_alerts
                  if settings.telegram_alerts_enabled else []):
        try:
            try:   # picture card like copyfomo (24 Dec 2026); old text if it can't be built
                from app.alert_card import card
                png, caption, buttons = card(alert, names)
                await send_card(png, caption, buttons)
            except Exception:
                await send_message(_telegram_alert_text(alert))
            telegram_sent += 1
        except Exception as exc:
            still_unsent.append(("buy", alert))
            telegram_errors.append({
                "transaction_hash": alert["transaction_hash"],
                "error": str(exc),
            })

    for a in ([x for kind, x in unsent if kind == "sent_back"] + sent_back
              if settings.telegram_alerts_enabled else []):
        try:
            try:   # same picture design as buy alerts; plain text if it can't be built
                from app.alert_card import sent_back_card
                await send_card(*sent_back_card(a, names))
            except Exception:
                await send_message(_sent_back_text(a, names))
            telegram_sent += 1
        except Exception as exc:
            still_unsent.append(("sent_back", a))
            telegram_errors.append({"transaction_hash": a["transaction_hash"], "error": str(exc)})
    if settings.telegram_alerts_enabled:
        _save_unsent(still_unsent)
    report["sent_back_alerts"] = sent_back

    report["offline_mode"] = offline
    report["api_usage"] = adapter.usage()
    report["arkham_api_calls"] = dict(adapter.calls)
    report["arkham_api_calls_total"] = sum(adapter.calls.values())
    report["cache_warnings"] = adapter.warnings
    report["relationships_saved"] = saved_relationships
    report["alerts_saved"] = len(saved_alerts)
    report["telegram_enabled"] = settings.telegram_alerts_enabled
    report["telegram_sent"] = telegram_sent
    report["telegram_errors"] = telegram_errors
    report["phase_seconds"] = {"solana": round(t_sol), "evm": report.pop("phase_seconds_evm", 0),
                               "total": round(_time.monotonic() - t0)}
    report["status"] = "scan_completed"
    return report


@app.post("/webhooks/helius")
async def helius_webhook_disabled():
    raise HTTPException(
        410,
        "Helius webhook is not used. Arkham is the configured primary provider.",
    )
