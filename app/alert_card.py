"""Buy alerts as a picture card + short summary + buttons (owner request 24 Dec 2026,
styled like the copyfomo alerts).

card(alert, names) -> (png_bytes | None, caption_html, buttons)
The caller sends it with telegram.send_card(); if the picture can't be made,
the same caption is sent as a normal text message.
"""
from __future__ import annotations

import html
import io
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from app.config import settings

CHAIN_NAME = {"solana": "solana", "ethereum": "ethereum", "base": "base", "bnb": "bnb chain",
              "robinhood": "robinhood"}
# Own look (not copyfomo's blue): dark charcoal card, accent colour per chain.
CARD_BG = (16, 20, 24)
CHAIN_COLOR = {"solana": (20, 241, 149), "ethereum": (176, 148, 255), "base": (0, 210, 255),
               "bnb": (240, 185, 11), "robinhood": (204, 255, 0)}
GMGN = {"solana": "sol", "ethereum": "eth", "base": "base", "bnb": "bsc", "robinhood": "robinhood"}
# Real platform logos: own custom emoji pack
# (made 24 Dec 2026 from each site's own icon). Shown only if the bot owner has
# Telegram Premium. Turned off 24 Dec 2026 (no Premium): add "icon": LOGO[...] to a button to use.
LOGO = {"fomo": "5866123885438574933", "dex": "5866443843322269688", "gmgn": "5866405991775478426"}
TX_URL = {"solana": "https://solscan.io/tx/", "ethereum": "https://etherscan.io/tx/",
          "base": "https://basescan.org/tx/", "bnb": "https://bscscan.com/tx/",
          "robinhood": "https://robin.etherscan.io/tx/"}


def _short_money(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "?"
    for unit, div in (("b", 1e9), ("m", 1e6), ("k", 1e3)):
        if abs(v) >= div:
            return f"${v / div:.2f}".rstrip("0").rstrip(".") + unit
    return f"${v:,.0f}"


def _price(p) -> str:
    try:
        p = float(p)
    except (TypeError, ValueError):
        return "?"
    if p >= 1:
        return f"${p:,.2f}"
    s = f"{p:.12f}".rstrip("0")
    head, dec = s.split(".")
    zeros = len(dec) - len(dec.lstrip("0"))
    return f"${head}.{dec[:zeros + 3]}"


def _when(ts):
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None, None
    zone = settings.alert_timezone or "UTC"
    try:
        local = t.astimezone(ZoneInfo(zone)).strftime("%d %b %H:%M")
        label = "PKT" if zone == "Asia/Karachi" else zone
    except Exception:
        local, label = t.strftime("%d %b %H:%M"), "UTC"
    return t, f"{local} {label}"


def _ago(t):
    mins = (datetime.now(timezone.utc) - t).total_seconds() / 60
    if mins < 60:
        return None
    return f"{mins / 60:.0f}h ago" if mins < 48 * 60 else f"{mins / 1440:.0f}d ago"


def _fields(alert, names):
    chain = alert.get("chain", "solana")
    kind = alert.get("alert_type")
    src = alert.get("source_wallet")
    trader = (alert.get("source_name") or names.get(src) or alert.get("trader")
              or (src[:4] + "…" + src[-4:] if src else "Trader"))
    trader = str(trader).replace(" (Fomo)", "").replace(" (name unknown)", "").replace(" (Arkham label)", "")
    buyer = alert.get("buyer_address") or src
    if kind == "source_wallet":
        via = "own wallet"
    elif kind == "cross_chain":
        via = "own EVM wallet (Fomo, paid from Solana)"
    elif kind == "evm_source":
        via = "own EVM wallet"
    elif kind == "evm_linked":
        link = alert.get("link") or {}
        via = f"linked EVM wallet ({link.get('strength', '?')}, hop {link.get('hop', 1)})"
    else:
        link = alert.get("link") or {}
        bname = alert.get("buyer_name") or names.get(buyer)
        who = bname or (buyer[:4] + "…" + buyer[-4:])
        via = f"linked wallet {who} (hop {alert.get('hop_depth', '?')}" + \
              (f", {link['strength']}" if isinstance(link, dict) and link.get("strength") else "") + ")"
    if "(linked wallet)" in trader:      # second wallet pair of a followed trader
        via = via.replace("own ", "linked ", 1)
    size = alert.get("total_spend_usd") or alert.get("purchase_usd")
    return chain, trader, buyer, via, size


def _clean(name) -> str:
    return str(name).replace(" (Fomo)", "").replace(" (name unknown)", "").replace(" (Arkham label)", "")


def _copy_name(symbol, info) -> str:
    """Symbol and full name, each in a tap-to-copy box: ZSHIB (Anonymous Shiba)"""
    out, name = f"<code>{html.escape(symbol)}</code>", (info.get("name") or "").strip()
    if name and name != symbol:
        out += f" (<code>{html.escape(name)}</code>)"
    return out


def _token_rows(info, symbol, chain) -> list:
    return [("price", _price(info.get("price_usd")) + " (now)" if info.get("price_usd") else None),
            ("mcap", _short_money(info.get("market_cap")) if info.get("market_cap") else None),
            ("liq", _short_money(info.get("liquidity")) if info.get("liquidity") else None),
            ("age", info.get("age")),
            ("pair", f"{symbol}/{info['quote']}" if info.get("quote") else None),
            ("chain", CHAIN_NAME.get(chain, chain))]


def _tree(rows) -> list:
    rows = [(k, v) for k, v in rows if v]
    return [f"{'└' if i == len(rows) - 1 else '├'} {html.escape(k)}: <b>{html.escape(str(v))}</b>"
            for i, (k, v) in enumerate(rows)]


def _top_buttons(info, chain, ca) -> list:
    links, g, top = info.get("links") or {}, GMGN.get(chain), []
    if links.get("Fomo"):
        top.append({"text": "♾️ fomo", "url": links["Fomo"]})
    if links.get("DexScreener"):
        top.append({"text": "📈 dexscreener", "url": links["DexScreener"]})
    if g:
        top.append({"text": "🐸 gmgn", "url": f"https://gmgn.ai/{g}/token/{ca}"})
    return top


GROUP_MAX_LINES = 8      # Telegram allows 1,024 characters under a picture


def group_card(group, names):
    """Group-buy alert in the same design (25 Dec 2026)."""
    from app.token_info import token_details
    chain, ca = group["chain"], group["token"]
    info = {}
    try:
        info = token_details(chain, ca) or {}
    except Exception:
        pass
    symbol = group.get("symbol") or info.get("symbol") or "Unknown"
    people = []
    for trader, buys in sorted(group["traders"].items(), key=lambda kv: min(b["time"] for b in kv[1])):
        usd = sum(b["usd"] for b in buys)
        when = _when(min(b["time"] for b in buys))[1] or "?"
        linked = {b["buyer"] for b in buys} != {trader}
        text = _short_money(usd) + (f" in {len(buys)} buys" if len(buys) > 1 else "") + f", {when}"
        people.append({"name": _clean(names.get(trader) or (trader if len(trader) < 32 else trader[:4] + "…" + trader[-4:])),
                       "text": text + (" (linked wallet)" if linked else ""),
                       "usd": usd, "tx": max(buys, key=lambda b: b["usd"])["tx"]})
    n = len(people)
    lines = [f"👥 <b>GROUP BUY{' UPDATE' if group.get('update') else ''}</b>",
             f"<b>{n} traders</b> bought {_copy_name(symbol, info)}"]
    rows = [(p["name"], p["text"]) for p in people[:GROUP_MAX_LINES]]
    if n > GROUP_MAX_LINES:
        rows.append(("others", f"{n - GROUP_MAX_LINES} more traders"))
    lines += _tree(rows)
    lines.append("")
    lines += _tree([("total", _short_money(sum(p["usd"] for p in people))),
                    ("within", f"{settings.group_buy_hours:g}h"), *_token_rows(info, symbol, chain)])
    lines += ["", f"<code>{html.escape(ca)}</code>"]
    txs = [{"text": f"🧾 {p['name']} tx", "url": TX_URL[chain] + p["tx"]} for p in people[:3]] \
        if chain in TX_URL else []      # each trader's biggest buy
    buttons = [r for r in (_top_buttons(info, chain, ca), txs,
                           [{"text": "𝕏", "url": f"https://x.com/search?q={ca}"}]) if r]
    png = None
    try:
        who = ", ".join(p["name"] for p in people[:3]) + (f" +{n - 3}" if n > 3 else "")
        png = banner(f"{n} traders", symbol, chain, info.get("image"), who if len(who) <= 40 else who[:39] + "…")
    except Exception:
        png = None
    return png, "\n".join(lines), buttons


def combined_card(group, names):
    """One trader's smaller buys of the same coin reached the limit (25 Dec 2026)."""
    from app.token_info import token_details
    chain, ca, trader_key, buys = group["chain"], group["token"], group["trader"], group["buys"]
    info = {}
    try:
        info = token_details(chain, ca) or {}
    except Exception:
        pass
    symbol = group.get("symbol") or info.get("symbol") or "Unknown"
    trader = _clean(names.get(trader_key) or (trader_key if len(trader_key) < 32 else _short(trader_key)))
    n = len(buys)
    lines = [f"🧮 <b>{n} BUYS ADDED UP</b>",
             f"<b>{html.escape(trader)}</b> bought {_copy_name(symbol, info)}"]
    def via(b):      # a trader's own EVM wallet has no name here, so say only "wallet"
        if b["buyer"] == trader_key:
            return ""
        return f", {'linked wallet' if chain == 'solana' else 'EVM wallet'} {_short(b['buyer'])}"
    rows = [(f"buy {i}", f"{_short_money(b['usd'])}, {_when(b['time'])[1] or '?'}{via(b)}")
            for i, b in enumerate(buys[:GROUP_MAX_LINES], 1)]
    if n > GROUP_MAX_LINES:
        rows.append(("others", f"{n - GROUP_MAX_LINES} more buys"))
    lines += _tree(rows) + [""]
    lines += _tree([("total", _short_money(group["usd"])), ("within", f"{settings.combined_buy_hours:g}h"),
                    *_token_rows(info, symbol, chain)])
    lines += ["", f"<code>{html.escape(ca)}</code>"]
    biggest = sorted(buys, key=lambda b: -b["usd"])[:3]
    txs = [{"text": f"🧾 tx {buys.index(b) + 1}", "url": TX_URL[chain] + b["tx"]}
           for b in sorted(biggest, key=buys.index)] if chain in TX_URL else []
    buttons = [r for r in (_top_buttons(info, chain, ca), txs,
                           [{"text": "𝕏", "url": f"https://x.com/search?q={ca}"}]) if r]
    png = None
    try:
        png = banner(trader, symbol, chain, info.get("image"), f"{n} buys, {_short_money(group['usd'])} in total")
    except Exception:
        png = None
    return png, "\n".join(lines), buttons


def _short(addr) -> str:
    return addr[:4] + "…" + addr[-4:]


def sent_back_card(a, names):
    """'Token sent back to trader' alert in the same design (25 Dec 2026). The linked wallet
    received the trader's money before; that is a money trail, not proof of ownership."""
    from app.token_info import token_details
    chain, ca, src, sender = a.get("chain", "solana"), a["token_address"], a["source_wallet"], a["sender"]
    info = {}
    try:
        info = token_details(chain, ca) or {}
    except Exception:
        pass
    symbol = a.get("token_symbol") or info.get("symbol") or "Unknown"
    trader = _clean(names.get(a.get("trader_solana") or src) or a.get("trader") or _short(src))
    link = a.get("link") or {}
    sender_name = names.get(sender)
    who = _clean(sender_name) if sender_name else _short(sender)
    t, when = _when(a.get("timestamp"))
    ago = _ago(t) if t else None
    amount = float(a.get("token_amount") or 0)
    got = float(link.get("usd_from_trader") or 0)
    lines = ["↩️ <b>SENT BACK TO TRADER</b>",
             f"<b>{html.escape(trader)}</b> got {_copy_name(symbol, info)} back"]
    lines += _tree([("value", _short_money(a.get("usd")) + " (now)"),
                    ("amount", f"{amount:,.0f}" if amount >= 100 else f"{amount:,.4g}"),
                    ("from", f"linked wallet {who} (hop {link.get('hop') or 1}, {link.get('strength') or '?'})"),
                    ("had received", f"{_short_money(got)} of the trader's money" if got else None),
                    *_token_rows(info, symbol, chain),
                    ("time", (when or "?") + (f" ({ago} — late)" if ago else ""))])
    lines += ["", f"<code>{html.escape(ca)}</code>"]
    tx = a.get("explorer") or (TX_URL[chain] + a["transaction_hash"] if chain in TX_URL else None)
    rest = [{"text": "𝕏", "url": f"https://x.com/search?q={ca}"}] + ([{"text": "🧾 tx", "url": tx}] if tx else [])
    buttons = [r for r in (_top_buttons(info, chain, ca), rest) if r]
    png = None
    try:
        png = banner(trader, symbol, chain, info.get("image"), f"sent by linked wallet {who}"[:40],
                     line2=f"got {symbol} back")
    except Exception:
        png = None
    return png, "\n".join(lines), buttons


def card(alert, names):
    from app.token_info import token_details
    chain, trader, buyer, via, size = _fields(alert, names)
    ca = alert["token_address"]
    info = {}
    try:
        info = token_details(chain, ca) or {}
    except Exception:
        pass
    symbol = alert.get("token_symbol") or info.get("symbol") or "Unknown"
    t, when = _when(alert.get("timestamp"))
    ago = _ago(t) if t else None
    e = html.escape
    head = f"<b>{e(trader)}</b> bought {_copy_name(symbol, info)}"
    lines = [head]
    rows = [("size", _short_money(size)),
            *_token_rows(info, symbol, chain),
            ("via", via),
            ("time", (when or "?") + (f" ({ago} — late)" if ago else ""))]
    lines += _tree(rows)
    lines.append("")
    lines.append(f"<code>{e(ca)}</code>")
    caption = "\n".join(lines)

    tx = alert.get("explorer") or (TX_URL.get(chain, "") + alert["transaction_hash"] if chain in TX_URL else None)
    # Row 1: fomo, dexscreener, gmgn. Row 2: everything else (owner's order, 24 Dec 2026).
    top = _top_buttons(info, chain, ca)
    rest = [{"text": "𝕏", "url": f"https://x.com/search?q={ca}"}]
    if tx:
        rest.append({"text": "🧾 tx", "url": tx})
    buttons = [r for r in (top, rest) if r]

    png = None
    try:
        note = None if alert.get("alert_type") == "source_wallet" else "via " + via.split(" (")[0]
        png = banner(trader, symbol, chain, info.get("image"), note)
    except Exception:
        png = None
    return png, caption, buttons


def _font(size, bold=True):
    from PIL import ImageFont
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def banner(trader, symbol, chain, logo_url=None, note=None, line2=None) -> bytes:
    from PIL import Image, ImageDraw
    W, H = 960, 420
    accent = CHAIN_COLOR.get(chain, (20, 241, 149))
    img = Image.new("RGB", (W, H), CARD_BG)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 14, H), fill=accent)
    d.text((48, 36), "smart money monitor", font=_font(26), fill=accent)

    def fit(text, start, max_w):
        size = start
        while size > 28 and d.textlength(text, font=_font(size)) > max_w:
            size -= 4
        return _font(size)

    max_w = W - 48 - 380
    f1 = fit(trader, 76, max_w)
    d.text((48, 120), trader, font=f1, fill=(255, 255, 255))
    line2 = line2 or f"bought {symbol}"
    f2 = fit(line2, 64, max_w)
    d.text((48, 120 + f1.size + 18), line2, font=f2, fill=accent)

    if note:
        d.text((48, H - 70), note, font=_font(26, bold=False), fill=(170, 178, 186))
    cx, cy, r = W - 190, H // 2, 140
    d.ellipse((cx - r - 8, cy - r - 8, cx + r + 8, cy + r + 8), fill=accent)
    logo = None
    if logo_url:
        try:
            resp = httpx.get(logo_url, timeout=10)
            if resp.status_code == 200:
                art = Image.open(io.BytesIO(resp.content)).convert("RGBA").resize((2 * r, 2 * r))
                logo = Image.new("RGB", art.size, (34, 40, 46))   # see-through logos: dark behind
                logo.paste(art, (0, 0), art)
        except Exception:
            logo = None
    if logo is not None:
        mask = Image.new("L", (2 * r, 2 * r), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, 2 * r, 2 * r), fill=255)
        img.paste(logo, (cx - r, cy - r), mask)
    else:
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(34, 40, 46))
        tag = (symbol or "?")[:4].upper()
        f = fit(tag, 90, 2 * r - 40)
        tw = d.textlength(tag, font=f)
        d.text((cx - tw / 2, cy - f.size / 2 - 6), tag, font=f, fill=(255, 255, 255))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()
