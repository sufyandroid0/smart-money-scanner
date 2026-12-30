"""Run one scan and print a short summary.

  python scan_now.py                  live scan (uses Arkham credits)
  python scan_now.py --offline        saved data only (0 credits)
  python scan_now.py --test-telegram  send a test message to your Telegram
  python scan_now.py --name ADDRESS "NAME"   give a wallet a name shown in alerts
  python scan_now.py --names          list wallet names

On the server this runs automatically on a schedule (see deploy/).
Limits come from .env: SCAN_MAX_WALLETS, SCAN_MAX_TRANSACTIONS, SCAN_TIME_WINDOW.
"""
import asyncio
import warnings
warnings.filterwarnings("ignore")
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

os.makedirs("cache", exist_ok=True)
FAIL_FLAG = "cache/.last_scan_failed"


def notify(text):
    """Send a Telegram message if Telegram is configured (errors ignored)."""
    from app.config import settings
    from app.telegram import send_message
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        return False
    try:
        asyncio.run(send_message(text))
        return True
    except Exception as exc:
        print("Telegram error:", exc)
        return False


def set_or_list_names():
    """smm --name ADDRESS NAME   set a friendly name (shown in alerts)
       smm --names               list names"""
    from sqlalchemy import select
    import app.main  # creates tables
    from app.db import SessionLocal
    from app.models import WalletName, SourceWallet
    with SessionLocal() as db:
        if "--name" in sys.argv:
            i = sys.argv.index("--name")
            if len(sys.argv) < i + 3:
                print('Usage: smm --name ADDRESS "NAME"')
                return 1
            address, name = sys.argv[i + 1].strip(), " ".join(sys.argv[i + 2:]).strip()
            row = db.scalar(select(WalletName).where(WalletName.address == address))
            if row:
                row.name = name
            else:
                db.add(WalletName(address=address, name=name, origin="user"))
            source = db.scalar(select(SourceWallet).where(SourceWallet.address == address))
            if source:
                source.label = name
            db.commit()
            print(f"Saved: {address} = {name}")
        for w in db.scalars(select(SourceWallet).order_by(SourceWallet.id)).all():
            print(f"source  {w.address}  {w.label or '(no name)'}")
        for n in db.scalars(select(WalletName).order_by(WalletName.name)).all():
            print(f"name    {n.address}  {n.name}  [{n.origin}]")
    return 0


FOLLOWED_FILE = "cache/followed_wallets.json"


def report_new_wallets(report):
    """Telegram message when a new linked wallet starts being followed, and a
    one-time warning when the wallet limit is reached."""
    from app.config import settings
    followed = set(report.get("watched_wallets") or [])
    try:
        previous = set(json.load(open(FOLLOWED_FILE)))
    except (FileNotFoundError, ValueError):
        previous = None                      # first run: just remember the list
    if previous is not None and settings.telegram_alerts_enabled and settings.notify_new_wallets:
        links = report.get("linked_wallets") or {}
        from app.db import SessionLocal
        from app.main import wallet_names
        with SessionLocal() as db:
            names = wallet_names(db)
        for wallet in sorted(followed - previous):
            link = links.get(wallet) or {}
            source = link.get("source", "")
            via = "" if link.get("hop", 1) == 1 else f" via {link.get('via', '')[:6]}... (hop {link.get('hop')})"
            notify(
                "NEW LINKED WALLET FOLLOWED\n\n"
                f"Wallet: {wallet}\n"
                f"Linked to source: {names.get(source) or source}{via}\n"
                f"Link strength: {link.get('strength', 'unknown')}\n"
                f"Source money received: ${float(link.get('usd_total') or 0):,.2f} "
                f"in {link.get('transfers', '?')} transfer(s)\n"
                f"First link: {str(link.get('first_time', ''))[:19].replace('T', ' ')} UTC\n"
                "Its purchases will now be alerted.")
    flag = "cache/.wallet_limit_warned"
    if (report.get("wallet_limit_reached") and settings.notify_new_wallets
            and not os.path.exists(flag)):
        notify(f"Smart Money Monitor: the limit of {settings.scan_max_wallets} followed wallets "
               "is reached, so new linked wallets are not being added. Ask Claude to raise "
               "SCAN_MAX_WALLETS (each wallet adds about 10 Helius credits per scan).")
        open(flag, "w").write("1")
    elif not report.get("wallet_limit_reached") and os.path.exists(flag):
        os.remove(flag)
    with open(FOLLOWED_FILE, "w") as fh:
        json.dump(sorted(followed), fh)


SOURCES_FILE = "sources_to_add.json"
REMOVED_FILE = "ci/removed_sources.txt"
ADDED_FILE = "ci/added_sources.enc"


def _wallet_code(address):
    """Private code for a wallet, so the public list of removed traders names no wallet."""
    import hashlib
    import hmac
    return hmac.new(os.environ.get("STATE_KEY", "").strip().encode(), address.strip().encode(),
                    hashlib.sha256).hexdigest()


def remove_listed_sources():
    """Stop following the traders whose code is in ci/removed_sources.txt.

    The trader is switched off (not deleted), his EVM wallet and EVM linked wallets leave
    evm_sources.json, his recent buys stop counting for group and combined buys, and his
    wallet is never followed as someone else's linked wallet. To follow him again: delete
    his line and set active=1 in source_wallets.
    """
    if not os.path.exists(REMOVED_FILE) or not os.environ.get("STATE_KEY"):
        return
    with open(REMOVED_FILE) as fh:
        codes = {line.split("#")[0].strip() for line in fh} - {""}
    if not codes:
        return
    from sqlalchemy import select, text
    import app.main  # creates tables
    from app.config import settings
    from app.db import SessionLocal
    from app.models import SourceWallet
    with SessionLocal() as db:
        gone = [w for w in db.scalars(select(SourceWallet)) if _wallet_code(w.address) in codes]
        names = {w.address: w.label or w.address[:6] for w in gone}
        for w in gone:
            if w.active:
                w.active = False
                print(f"Removed source wallet: {names[w.address]} {w.address}")
        cfg = {}
        if os.path.exists("evm_sources.json"):
            with open("evm_sources.json") as fh:
                cfg = json.load(fh)
        out = [t for t in cfg.get("traders", []) if t.get("solana") in names]
        keys = set(names) | {t["name"] for t in out}
        for table in ("group_buy_events", "combined_buy_events"):
            for key in keys:
                try:
                    with db.begin_nested():
                        db.execute(text(f"delete from {table} where trader = :t"), {"t": key})
                except Exception:
                    pass   # table not created yet
        db.commit()
    if out:
        gone_names = {t["name"] for t in out}
        cfg["traders"] = [t for t in cfg["traders"] if t not in out]
        cfg["linked"] = [w for w in cfg.get("linked", []) if w.get("linked_to") not in gone_names]
        cfg["removed_evm"] = sorted(set(cfg.get("removed_evm", [])) | {     # never linked to anyone else
            t["evm"].lower() for t in out if t.get("evm") and not t.get("no_evm")})
        with open("evm_sources.json", "w") as fh:
            json.dump(cfg, fh, indent=1)
        print(f"Removed EVM wallets of: {', '.join(sorted(gone_names))}")
    settings.excluded_wallets = ",".join(x for x in [settings.excluded_wallets, *names] if x)


def unlock_added_sources():
    """Copy new traders from the locked file ci/added_sources.enc into sources_to_add.json.

    The file is encrypted with STATE_KEY, so the public repo shows no names or wallets.
    Inside: {"wallets": [...same entries as sources_to_add.json...], "labels": {address: label},
    "unfollow": [linked wallets the owner no longer wants followed]}.
    Entries that are already there are skipped, so the file can stay in the repo.
    """
    if not os.path.exists(ADDED_FILE) or not os.environ.get("STATE_KEY"):
        return
    import subprocess
    done = subprocess.run(["openssl", "enc", "-d", "-a", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
                           "-md", "sha256", "-pass", "env:STATE_KEY", "-in", ADDED_FILE],
                          capture_output=True)
    try:
        new = json.loads(done.stdout) if done.returncode == 0 else None
    except ValueError:
        new = None
    if new is None:
        print("  warning: ci/added_sources.enc could not be unlocked; no traders added from it")
        return
    if new.get("unfollow"):
        from app.config import settings
        settings.excluded_wallets = ",".join(
            x for x in [settings.excluded_wallets, *new["unfollow"]] if x)

    def load(path, empty):
        if not os.path.exists(path):
            return empty
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    listed = load(SOURCES_FILE, {"wallets": []})
    have = {w["address"] for w in listed["wallets"]}
    extra = [w for w in new.get("wallets", []) if w["address"] not in have]
    if extra:
        listed["wallets"] += extra
        with open(SOURCES_FILE, "w", encoding="utf-8") as fh:
            json.dump(listed, fh, indent=1)
    labels = load("known_labels.json", {})
    missing = {a: v for a, v in new.get("labels", {}).items() if a not in labels}
    if missing and labels:
        labels.update(missing)
        with open("known_labels.json", "w", encoding="utf-8") as fh:
            json.dump(labels, fh)


def add_listed_sources():
    """Add any wallets listed in sources_to_add.json that the bot doesn't follow yet.

    The bot's wallet list lives inside the saved database, so this file is the
    simple way to add traders: list them here and the next scan picks them up.
    Wallets already in the list are left alone (an inactive one stays inactive).
    """
    if not os.path.exists(SOURCES_FILE):
        return
    from sqlalchemy import select
    import app.main  # creates tables
    from app.db import SessionLocal
    from app.models import SourceWallet, WalletName
    with open(SOURCES_FILE) as fh:
        wanted = json.load(fh).get("wallets", [])
    with SessionLocal() as db:
        for w in wanted:
            chain, address = w.get("chain", "solana").lower(), w["address"].strip()
            label = w.get("label")
            if db.scalar(select(SourceWallet).where(SourceWallet.chain == chain,
                                                    SourceWallet.address == address)):
                continue
            db.add(SourceWallet(chain=chain, address=address, label=label))
            if label and not db.scalar(select(WalletName).where(WalletName.address == address)):
                db.add(WalletName(address=address, name=label, origin="user"))
            print(f"Added source wallet: {label or ''} {address}")
        db.commit()
    # EVM wallets of the same traders go into evm_sources.json (kept with the history).
    evm = [w for w in wanted if w.get("evm")]
    if evm and os.path.exists("evm_sources.json"):
        with open("evm_sources.json") as fh:
            cfg = json.load(fh)
        known = {(t.get("evm") or "").lower() for t in cfg.get("traders", [])}
        added = False
        for w in evm:
            if w["evm"].lower() not in known:
                cfg.setdefault("traders", []).append({
                    "name": w.get("label"), "solana": w["address"], "evm": w["evm"].lower(),
                    "found_on": w.get("evm_found_on", "sources_to_add.json"),
                    # a second wallet pair of a trader who is already followed (see app/main.py)
                    **{k: w[k] for k in ("same_as", "alerts_from") if w.get(k)}})
                print(f"Added EVM wallet: {w.get('label')} {w['evm']}")
                added = True
        if added:
            with open("evm_sources.json", "w") as fh:
                json.dump(cfg, fh, indent=1)
    _add_no_evm_traders()


def _add_no_evm_traders():
    """Every active Solana trader gets an evm_sources.json entry, so its bridge
    payments are traced even when no EVM wallet of its own is known
    (marked no_evm; added 22 Dec 2026 at the owner's request)."""
    if not os.path.exists("evm_sources.json"):
        return
    from sqlalchemy import select
    from app.db import SessionLocal
    from app.models import SourceWallet
    with open("evm_sources.json") as fh:
        cfg = json.load(fh)
    known = {t.get("solana") for t in cfg.get("traders", [])}
    added = False
    with SessionLocal() as db:
        for w in db.scalars(select(SourceWallet).where(SourceWallet.chain == "solana",
                                                      SourceWallet.active.is_(True))):
            if w.address in known:
                continue
            cfg.setdefault("traders", []).append({
                "name": w.label or w.address[:4], "solana": w.address,
                "evm": "0x0000000000000000000000000000000000000000",
                "found_on": "no EVM wallet known", "no_evm": True})
            print(f"Added bridge tracing (no EVM wallet known): {w.label} {w.address}")
            added = True
    if added:
        with open("evm_sources.json", "w") as fh:
            json.dump(cfg, fh, indent=1)


def main():
    from app.config import settings

    if "--test-telegram" in sys.argv:
        ok = notify("Smart Money Monitor: test message. Telegram is working.")
        print("Test message sent." if ok else
              "Not sent: check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env, "
              "and that you pressed Start in your bot.")
        return 0 if ok else 1

    if "--name" in sys.argv or "--names" in sys.argv:
        return set_or_list_names()

    offline = "--offline" in sys.argv
    unlock_added_sources()
    remove_listed_sources()
    add_listed_sources()
    from fastapi.testclient import TestClient
    import app.main as m

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    try:
        report = TestClient(m.app).post("/monitor/scan", json={
            "time_last": settings.scan_time_window,
            "max_wallets": settings.scan_max_wallets if settings.scan_max_wallets > 0 else 1000000,
            "max_transactions": settings.scan_max_transactions,
            "offline": offline,
        }).json()
        if "detail" in report:
            raise RuntimeError(report["detail"])
    except Exception as exc:
        print(f"[{stamp}] SCAN FAILED: {exc}")
        # Tell the user once, not on every failed run.
        if not offline and not os.path.exists(FAIL_FLAG):
            notify(f"Smart Money Monitor: scan failed at {stamp}\n{exc}\n"
                   "You will get one message when scans work again.")
            open(FAIL_FLAG, "w").write(stamp)
        return 1

    if os.path.exists(FAIL_FLAG) and not offline:
        os.remove(FAIL_FLAG)
        notify(f"Smart Money Monitor: scans are working again ({stamp}).")

    if not offline:
        report_new_wallets(report)

    with open("cache/last_scan.json", "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    if report["alerts"]:
        safe = stamp.replace(" ", "_").replace(":", "")
        with open(f"cache/scan_with_alerts_{safe}.json", "w") as fh:
            json.dump(report, fh, indent=1, default=str)

    print(f"[{stamp}] {'offline' if offline else 'live'} scan | "
          f"data used: {report.get('api_usage')} | "
          f"wallets followed: {len(report['watched_wallets'])} | "
          f"new alerts: {report['alerts_saved']} | telegram sent: {report['telegram_sent']} | "
          f"seconds: {report.get('phase_seconds')} | "
          f"EVM problems: {len((report.get('evm') or {}).get('errors') or [])}, "
          f"refused: {(report.get('evm') or {}).get('refused')}")
    if report.get("solana_error"):
        print("  Solana skipped: Helius credits used up (EVM still scanned)")
    print(f"  replay: {report.get('scan_mode', 'full')}"
          + (f" ({report['checkpoint_note']})" if report.get("checkpoint_note") else ""))
    if report.get("telegram_errors"):      # count only: the error text can hold the bot token
        print(f"  warning: Telegram refused {len(report['telegram_errors'])} message(s); "
              "they are sent again next scan")
    for warning in report["cache_warnings"]:
        print("  warning:", warning)
    if "sent_back" in report:
        print(f"  tokens sent back to traders by linked wallets: {report['sent_back']['alerts']} alert(s), "
              f"{report['sent_back']['no_price']} skipped (no price)")
        for a in report.get("sent_back_alerts", []):
            print(f"    {a['sender']} -> {a['source_wallet']}: {a.get('token_symbol')} ~${a['usd']:,.0f} "
                  f"tx {a['transaction_hash']}")
    for a in report["alerts"]:
        print(f"  {a['alert_type']}: {a['buyer_address']} bought {a['token_symbol']} "
              f"for ${Decimal(a['total_spend_usd']):,.2f} "
              f"(from source ${Decimal(a['purchase_usd']):,.2f}) tx {a['transaction_hash']}")
    if report["pending_confirmation"]:
        print(f"  {len(report['pending_confirmation'])} purchase(s) wait for confirmation next scan")
    evm = report.get("evm")
    if evm:
        state = "sent to Telegram" if os.getenv("EVM_ALERTS_ENABLED", "").lower() == "true" \
            or "EVM_ALERTS_ENABLED=true" in open(".env").read() else "NOT sent (EVM alerts off)"
        print(f"  EVM: {len(evm.get('alerts', []))} new buy(s) [{state}], "
              f"{len(evm.get('on_hold', []))} on hold, Alchemy requests {evm.get('alchemy_requests', 0)}")
        for a in evm.get("alerts", []):
            print(f"    {a['trader']} bought {a['token_symbol']} on {a['chain_name']} "
                  f"for ${a['purchase_usd']:,.2f} at {a['timestamp']}")
        if evm.get("new_linked_wallets"):
            print(f"    new EVM linked wallets: " + ", ".join(
                f"{w['address']} ({w['linked_to']}, {w['link']['strength']})" for w in evm["new_linked_wallets"]))
        print(f"    EVM linked wallets watched: {evm.get('linked_wallets', 0)}")
        if "linked_bridge_payments" in evm:
            print(f"    Bridge payments by Solana linked wallets to trace: {evm['linked_bridge_payments']}")
        for e in evm.get("errors", []):
            print("    EVM warning:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
