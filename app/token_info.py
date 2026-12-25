"""Token details for alerts: market value, liquidity, volume, age and links.

Main source: DexScreener (api.dexscreener.com, free, no key). If that site is
not reachable, falls back to: Helius price x supply (Solana) or nothing (EVM).
Results are cached for 10 minutes so one scan never asks twice for a token.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

import httpx

DEX_CHAIN = {"solana": "solana", "ethereum": "ethereum", "base": "base", "bnb": "bsc",
             "robinhood": "robinhood"}
GMGN_CHAIN = {"solana": "sol", "ethereum": "eth", "base": "base", "bnb": "bsc"}
_cache: dict = {}


def _fomo_link(chain: str, address: str) -> str | None:
    """FOMO_TOKEN_URL in .env, e.g. https://fomo.family/...{chain}...{address}"""
    tpl = os.getenv("FOMO_TOKEN_URL", "")
    if not tpl:
        try:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            tpl = next((l.split("=", 1)[1].strip() for l in open(os.path.join(root, ".env"))
                        if l.startswith("FOMO_TOKEN_URL=")), "")
        except OSError:
            tpl = ""
    # Fomo chain names confirmed from the owner's example links.
    known = {"solana": "solana", "ethereum": "ethereum", "base": "base", "bnb": "bnb", "robinhood": "robinhood"}
    extra = os.getenv("FOMO_EVM_CHAINS", "")   # e.g. base=base,bnb=bsc once confirmed
    for pair in filter(None, extra.split(",")):
        k, _, v = pair.partition("=")
        known[k.strip()] = v.strip()
    # Confirmed for all 5 chains; used when the setting is missing (e.g. on GitHub).
    tpl = tpl or "https://fomo.family/tokens/{chain}/{address}"
    if chain not in known:
        return None
    return tpl.replace("{chain}", known[chain]).replace("{address}", address)


def _money(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "unknown"
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(v) >= div:
            return f"${v / div:,.2f}{unit}"
    return f"${v:,.0f}"


def _dexscreener(chain: str, address: str) -> dict | None:
    dc = DEX_CHAIN.get(chain)
    if not dc:
        return None
    try:
        r = httpx.get(f"https://api.dexscreener.com/tokens/v1/{dc}/{address}", timeout=20)
        if r.status_code != 200:
            return None
        pairs = r.json() or []
    except Exception:
        return None
    if not pairs:
        return None
    best = max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
    created = best.get("pairCreatedAt")
    age = None
    if created:
        hours = (time.time() - created / 1000) / 3600
        age = f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.0f}d"
    return {
        "symbol": (best.get("baseToken") or {}).get("symbol"),
        "name": (best.get("baseToken") or {}).get("name"),
        "market_cap": best.get("marketCap") or best.get("fdv"),
        "liquidity": (best.get("liquidity") or {}).get("usd"),
        "volume_24h": (best.get("volume") or {}).get("h24"),
        "change_24h": (best.get("priceChange") or {}).get("h24"),
        "price_usd": best.get("priceUsd"),
        "quote": (best.get("quoteToken") or {}).get("symbol"),
        "image": (best.get("info") or {}).get("imageUrl"),
        "age": age,
        "dexscreener": best.get("url"),
        "source": "DexScreener",
    }


def _helius_fallback(address: str) -> dict | None:
    try:
        from app.helius_adapter import HeliusAdapter
        a = HeliusAdapter()._rpc("getAsset", {"id": address}, 10) or {}
    except Exception:
        return None
    ti = a.get("token_info") or {}
    price = (ti.get("price_info") or {}).get("price_per_token")
    supply, dec = ti.get("supply"), ti.get("decimals")
    mc = float(price) * float(supply) / (10 ** int(dec)) if price and supply and dec is not None else None
    md = (a.get("content") or {}).get("metadata") or {}
    return {"symbol": md.get("symbol"), "name": md.get("name"), "market_cap": mc,
            "source": "Helius (price x supply)"} if (mc or md) else None


def token_details(chain: str, address: str) -> dict:
    key = (chain, address)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    info = _dexscreener(chain, address) or (_helius_fallback(address) if chain == "solana" else None) or {}
    links = {}
    if info.get("dexscreener"):
        links["DexScreener"] = info["dexscreener"]
    elif chain in DEX_CHAIN:
        links["DexScreener"] = f"https://dexscreener.com/{DEX_CHAIN[chain]}/{address}"
    if chain in GMGN_CHAIN:
        links["GMGN"] = f"https://gmgn.ai/{GMGN_CHAIN[chain]}/token/{address}"
    fomo = _fomo_link(chain, address)
    if fomo:
        links["Fomo"] = fomo
    info["links"] = links
    _cache[key] = (time.time(), info)
    return info


def details_text(chain: str, address: str) -> str:
    """Lines added to every alert."""
    i = token_details(chain, address)
    parts = []
    if i.get("market_cap") is not None:
        parts.append(f"Market value: {_money(i['market_cap'])}")
    if i.get("liquidity") is not None:
        parts.append(f"Liquidity: {_money(i['liquidity'])}")
    if i.get("volume_24h") is not None:
        parts.append(f"24h volume: {_money(i['volume_24h'])}")
    if i.get("change_24h") is not None:
        parts.append(f"24h change: {float(i['change_24h']):+.0f}%")
    if i.get("age"):
        parts.append(f"Pool age: {i['age']}")
    text = ""
    if parts:
        text += " | ".join(parts) + f" (now, {i.get('source')})\n"
    else:
        text += "Market data: not available\n"
    text += "\n".join(f"{k}: {v}" for k, v in i["links"].items()) + "\n"
    return text
