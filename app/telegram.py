import httpx
from app.config import settings


async def send_message(text: str) -> None:
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        raise RuntimeError("Configure TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
    endpoint = (
        f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    )
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(endpoint, json={
            "chat_id": settings.telegram_chat_id,
            "text": text,
            "disable_web_page_preview": True,
        })
        response.raise_for_status()


async def send_card(png: bytes | None, caption_html: str, buttons: list) -> None:
    """Picture card with an HTML caption and link buttons (added 24 Dec 2026).
    Falls back to a plain HTML message with the same buttons if the picture fails."""
    import json
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        raise RuntimeError("Configure TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
    base = f"https://api.telegram.org/bot{settings.telegram_bot_token}"

    def _kb(with_logos):
        # With logos: the logo replaces the emoji at the start of the text.
        rows = []
        for row in buttons:
            out = []
            for b in row:
                b = dict(b)
                icon = b.pop("icon", None)
                if with_logos and icon:
                    b["icon_custom_emoji_id"] = icon
                    b["text"] = b["text"].split(" ", 1)[-1]
                out.append(b)
            rows.append(out)
        return rows

    markup = json.dumps({"inline_keyboard": _kb(True)})
    async with httpx.AsyncClient(timeout=30) as client:
        if png:
            r = await client.post(f"{base}/sendPhoto", data={
                "chat_id": settings.telegram_chat_id, "caption": caption_html,
                "parse_mode": "HTML", "reply_markup": markup},
                files={"photo": ("alert.png", png, "image/png")})
            if r.status_code == 200:
                return
            # Logos refused (e.g. no Premium): retry with normal emoji.
            markup = json.dumps({"inline_keyboard": _kb(False)})
            r = await client.post(f"{base}/sendPhoto", data={
                "chat_id": settings.telegram_chat_id, "caption": caption_html,
                "parse_mode": "HTML", "reply_markup": markup},
                files={"photo": ("alert.png", png, "image/png")})
            if r.status_code == 200:
                return
        markup = json.dumps({"inline_keyboard": _kb(False)})
        r = await client.post(f"{base}/sendMessage", json={
            "chat_id": settings.telegram_chat_id, "text": caption_html, "parse_mode": "HTML",
            "disable_web_page_preview": True, "reply_markup": json.loads(markup)})
        if r.status_code != 200 and "copy_text" in markup:
            # Older Telegram API without copy buttons: drop that row and retry.
            plain = [row for row in _kb(False) if not any("copy_text" in b for b in row)]
            r = await client.post(f"{base}/sendMessage", json={
                "chat_id": settings.telegram_chat_id, "text": caption_html, "parse_mode": "HTML",
                "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": plain}})
        r.raise_for_status()
