import asyncio
import base64
import logging
import os
import re
from io import BytesIO
from urllib.parse import quote_plus, urlparse

import httpx
from dotenv import load_dotenv
from markdownify import markdownify
from openai import OpenAI
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("stamp-bot")

openai_client = OpenAI()

MODEL = os.getenv("OPENAI_MODEL", "gpt-5")

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

ALLOWED_DOMAINS = ["delcampe.net", "ebay.com"]

SEARCH_URL_TEMPLATES = {
    "delcampe.net": "https://www.delcampe.net/en_GB/collectibles/search?term={q}",
    "ebay.com": "https://www.ebay.com/sch/i.html?_nkw={q}&_sacat=260&LH_Sold=1&LH_Complete=1",
}


IDENTIFY_PROMPT = (
    "You are a philatelic expert. Identify this postage stamp from the image.\n\n"
    "Examine carefully:\n"
    "- Country (look for any text, including non-Latin scripts)\n"
    "- Denomination / face value\n"
    "- Design subject\n"
    "- Year if visible\n"
    "- Catalog number (Scott / Michel / Stanley Gibbons) if known\n\n"
    "Reply in EXACTLY this format and nothing else:\n"
    "Name: <stamp name or design subject>\n"
    "Country: <country of issue>\n"
    "Year: <year or year range>\n"
    "Denomination: <face value>\n"
    "Catalog: <Scott/Michel/SG number if known, else Unknown>\n"
    "Search: <3-5 simple ASCII keywords ideal for a search engine query, e.g. 'Brazil 1961 coffee convention'>\n"
    "Notes: <1-2 sentences with distinguishing features>\n\n"
    "If a field is unknown, write Unknown. Do not invent details."
)


def _is_allowed_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if host.startswith("www."):
        host = host[4:]
    return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def _parse_labeled(text: str, label: str) -> str:
    m = re.search(rf"^\s*{re.escape(label)}\s*:\s*(.+)$", text, re.MULTILINE)
    return m.group(1).strip() if m else ""


async def identify_stamp(image_bytes: bytes, mime: str) -> dict:
    image_b64 = base64.standard_b64encode(image_bytes).decode("utf-8")
    kwargs = dict(
        model=MODEL,
        max_completion_tokens=1500,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": IDENTIFY_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime};base64,{image_b64}",
                            "detail": "high",
                        },
                    },
                ],
            }
        ],
    )
    if MODEL.startswith("gpt-5") or MODEL.startswith("o"):
        kwargs["reasoning_effort"] = "minimal"

    resp = await asyncio.to_thread(openai_client.chat.completions.create, **kwargs)
    text = (resp.choices[0].message.content or "").strip()
    log.info("identify len=%d", len(text))

    return {
        "raw": text,
        "name": _parse_labeled(text, "Name"),
        "country": _parse_labeled(text, "Country"),
        "year": _parse_labeled(text, "Year"),
        "denomination": _parse_labeled(text, "Denomination"),
        "catalog": _parse_labeled(text, "Catalog"),
        "search": _parse_labeled(text, "Search"),
        "notes": _parse_labeled(text, "Notes"),
    }


async def _fetch_page(url: str) -> str:
    async with httpx.AsyncClient(
        headers=BROWSER_HEADERS, timeout=30, follow_redirects=True
    ) as c:
        r = await c.get(url)
        r.raise_for_status()
        return r.text


def _html_to_markdown(html: str) -> str:
    md = markdownify(
        html,
        heading_style="ATX",
        strip=["script", "style", "img", "svg", "iframe", "noscript", "link", "meta"],
    )
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md


def _sanitize_search(s: str) -> str:
    s = _normalize_text(s).lower()
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    words = [w for w in s.split() if w]
    return " ".join(words[:4])


def _normalize_text(s: str) -> str:
    if not s:
        return ""
    replacements = {
        "–": "-", "—": "-",
        "‘": "'", "’": "'",
        "“": '"', "”": '"',
        "ç": "c", "ã": "a", "õ": "o",
        "á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u",
        "Ç": "C", "Ã": "A", "Õ": "O",
        "Á": "A", "É": "E", "Í": "I", "Ó": "O", "Ú": "U",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    return s.encode("ascii", "ignore").decode("ascii")


async def _query_site(url: str) -> dict:
    try:
        html = await _fetch_page(url)
        md = _html_to_markdown(html)
        return {"url": url, "markdown": md, "ok": True}
    except Exception as e:
        log.warning("fetch failed %s: %s", url, e)
        return {"url": url, "markdown": "", "ok": False, "error": str(e)}


async def search_for_price(stamp: dict) -> tuple[str, str, dict]:
    raw_search = stamp.get("search", "")
    search_terms = _sanitize_search(raw_search).strip()
    if not search_terms or search_terms == "unknown":
        parts = [stamp["country"], stamp["year"]]
        search_terms = _sanitize_search(
            " ".join(p for p in parts if p and p.lower() != "unknown")
        )

    q = quote_plus(search_terms)
    site_urls = [
        (domain, template.format(q=q))
        for domain, template in SEARCH_URL_TEMPLATES.items()
    ]
    log.info("direct search URLs: %s", [u for _, u in site_urls])

    debug = {
        "search": search_terms,
        "search_raw": raw_search,
        "per_domain": {},
        "allowed_urls": [],
    }

    results = await asyncio.gather(
        *[_query_site(url) for _, url in site_urls], return_exceptions=False
    )
    for (domain, _), res in zip(site_urls, results):
        if res["ok"]:
            debug["per_domain"][domain] = f"{len(res['markdown'])} chars"
        else:
            debug["per_domain"][domain] = f"error: {res.get('error', '?')}"
        log.info(
            "fetch %s ok=%s len=%d", domain, res["ok"], len(res["markdown"])
        )

    pages = [r for r in results if r["ok"] and r["markdown"]]
    debug["allowed_urls"] = [r["url"] for r in pages]

    if not pages:
        return "Not found on allowed sites", "-", debug

    allowed_list = ", ".join(ALLOWED_DOMAINS)
    context = "\n\n=====\n\n".join(
        f"URL: {p['url']}\n\n{p['markdown'][:30000]}" for p in pages
    )

    extract_prompt = (
        f"You have scraped search-result pages from stamp marketplaces. "
        f"Find the market price for this specific stamp:\n\n"
        f"Name: {stamp['name']}\n"
        f"Country: {stamp['country']}\n"
        f"Year: {stamp['year']}\n"
        f"Denomination: {stamp['denomination']}\n\n"
        f"Pages:\n\n{context}\n\n"
        f"Instructions:\n"
        f"- Look for a listing that matches the stamp above (country + year + subject).\n"
        f"- On eBay sold listings, the price next to a sold item is the actual transaction price — prefer these.\n"
        f"- On Delcampe, listings show asking prices in EUR; use them if a sold price is unavailable.\n"
        f"- If multiple matches exist, pick the one that best matches denomination/condition; report a representative price.\n"
        f"- If only a link to a detail page is shown (e.g. '[stamp name](https://...)'), "
        f"return that URL as Source; price = 'See listing'.\n"
        f"- The Source URL must be on one of: {allowed_list}.\n\n"
        f"Reply in EXACTLY this format:\n"
        f"Price: <price with currency and condition, OR 'See listing', OR 'Unknown'>\n"
        f"Source: <full URL on an allowed domain>\n\n"
        f"If NO matching stamp listing is found in the pages above, write:\n"
        f"Price: Not found in scraped pages\n"
        f"Source: -"
    )

    kwargs = dict(
        model=MODEL,
        max_completion_tokens=2000,
        messages=[{"role": "user", "content": extract_prompt}],
    )
    if MODEL.startswith("gpt-5") or MODEL.startswith("o"):
        kwargs["reasoning_effort"] = "medium"

    resp = await asyncio.to_thread(openai_client.chat.completions.create, **kwargs)
    text = (resp.choices[0].message.content or "").strip()
    log.info("extract len=%d", len(text))

    price = _parse_labeled(text, "Price") or "Unknown"
    source = _parse_labeled(text, "Source") or "-"

    if source.startswith("http") and not _is_allowed_url(source):
        log.warning("extracted source not in allowed list: %s", source)
        return "Not found on allowed sites", "-", debug

    return price, source, debug


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Send a photo of a stamp and I'll identify it and look up the price.\n\n"
        "Tip: send as a *file* (paperclip → File) for best accuracy.\n\n"
        f"Prices searched on: {', '.join(ALLOWED_DOMAINS)}",
        parse_mode="Markdown",
    )


async def process_image(
    image_bytes: bytes, mime: str, update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    chat_id = update.effective_chat.id

    await context.bot.send_chat_action(chat_id=chat_id, action="typing")

    try:
        stamp = await identify_stamp(image_bytes, mime)
    except Exception as e:
        log.exception("identify failed")
        await update.message.reply_text(f"Error identifying stamp: {e}")
        return

    id_summary = (
        f"Identified:\n{stamp['raw']}\n\n_Searching {len(ALLOWED_DOMAINS)} sites for price..._"
    )
    progress_msg = await update.message.reply_text(id_summary, parse_mode="Markdown")

    await context.bot.send_chat_action(chat_id=chat_id, action="typing")

    debug = {}
    try:
        price, source, debug = await search_for_price(stamp)
    except Exception as e:
        log.exception("price search failed")
        price, source = f"Error: {e}", "-"

    final = (
        f"Name: {stamp['name']}\n"
        f"Country: {stamp['country']}\n"
        f"Year: {stamp['year']}\n"
        f"Denomination: {stamp['denomination']}\n"
        f"Catalog: {stamp['catalog']}\n"
        f"\n"
        f"Price: {price}\n"
        f"Source: {source}\n"
        f"\n"
        f"Notes: {stamp['notes']}"
    )

    if price.startswith("Not found") and debug:
        per_domain = ", ".join(
            f"{d}={n}" for d, n in debug.get("per_domain", {}).items()
        )
        urls = debug.get("allowed_urls", [])
        final += (
            f"\n\n---\nDebug:\n"
            f"Search (used): {debug.get('search', '?')}\n"
            f"Search (raw):  {debug.get('search_raw', '?')}\n"
            f"Items per site: {per_domain}\n"
            f"Allowed URLs ({len(urls)}): "
            + ("; ".join(urls[:5]) if urls else "none")
        )

    try:
        await progress_msg.edit_text(final)
    except Exception:
        await update.message.reply_text(final)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    buf = BytesIO()
    await tg_file.download_to_memory(buf)
    await process_image(buf.getvalue(), "image/jpeg", update, context)


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    doc = update.message.document
    mime = (doc.mime_type or "").lower()
    if not mime.startswith("image/"):
        await update.message.reply_text("Please send an image file.")
        return
    tg_file = await doc.get_file()
    buf = BytesIO()
    await tg_file.download_to_memory(buf)
    await process_image(buf.getvalue(), mime, update, context)


async def handle_non_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Please send a photo or image file of a stamp."
    )


def main() -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.Document.IMAGE, handle_document))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_non_photo)
    )
    log.info(
        "bot starting (model=%s, allowed_domains=%s)", MODEL, ALLOWED_DOMAINS
    )
    app.run_polling()


if __name__ == "__main__":
    main()
