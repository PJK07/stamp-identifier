# CLAUDE.md

Stamp identifier Telegram bot. Send a photo → identifies the stamp via OpenAI vision → looks up price on two stamp marketplaces (Delcampe + eBay sold listings) via direct HTTP → replies with details + price + source URL.

## Files

- `bot.py` — the entire bot (single file, sync entry via `python bot.py`)
- `.env` — `TELEGRAM_BOT_TOKEN`, `OPENAI_API_KEY` (gitignored)
- `requirements.txt` — `python-telegram-bot`, `openai`, `python-dotenv`, `httpx`, `markdownify`

## Pipeline

1. **Identify** (`identify_stamp`) — vision call to `gpt-5` (or `gpt-5-mini`) via `chat.completions.create` with `reasoning_effort="minimal"` (see Gotchas). Parses out `Name`, `Country`, `Year`, `Denomination`, `Catalog`, `Search` (3-5 keywords), `Notes`.
2. **Search** (`search_for_price`) — sanitizes the `Search` keywords (`_sanitize_search`: ASCII-only, alphanumeric, max 4 words), builds direct search URLs for each allowed site, and fetches them in **parallel** via `httpx` with realistic browser headers. HTML is converted to markdown via `markdownify`. No Apify.
3. **Extract** — second model call passes the scraped markdown back and asks for `Price` + `Source` URL. URL must be on `ALLOWED_DOMAINS`; otherwise rewritten to "Not found on allowed sites."

## Allowed domains and search URL templates

```python
ALLOWED_DOMAINS = ["delcampe.net", "ebay.com"]

SEARCH_URL_TEMPLATES = {
    "delcampe.net": "https://www.delcampe.net/en_GB/collectibles/search?term={q}",
    "ebay.com":     "https://www.ebay.com/sch/i.html?_nkw={q}&_sacat=260&LH_Sold=1&LH_Complete=1",
}
```

- **Delcampe** — dominant European stamp marketplace. Asking prices in EUR. Verified to index niche commemoratives.
- **eBay sold listings** — `LH_Sold=1&LH_Complete=1` filters to actual completed transactions; `_sacat=260` is the eBay stamps category. Better signal than asking prices.

Sites we previously tried and dropped:

| Site | Why dropped |
|---|---|
| stampworld.com | 403s every scrape; the `/en/stamps/search?query=` endpoint returns "Page does not exist" |
| colnect.com | Anubis bot challenge blocks plain HTTP; would require a real browser (Apify Playwright) |
| hipstamp.com | 403s plain HTTP; would require a real browser |
| stanleygibbons.com | Site keeps migrating; rarely returned matches |
| sgbaldwins.com | Auction house, not a catalog — was on original list by mistake |

## Running

```bash
pip install -r requirements.txt
python bot.py
```

Long-polls Telegram. Stop with Ctrl-C, or `Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like '*bot.py*' } | Stop-Process -Force` on PowerShell.

## Gotchas (these wasted real time — don't repeat)

- **GPT-5 with default reasoning eats `max_completion_tokens` and returns empty text.** Set `reasoning_effort="minimal"` for the identify step (no search needed) and `"medium"` for the extract step (needs to comb scraped markdown for matching listings). With `reasoning_effort` unset, expect empty `content` and a useless reply. Reasoning is only set when `OPENAI_MODEL` starts with `gpt-5` or `o` — non-reasoning models (e.g. `gpt-4o`) skip the param.
- **Don't trust the model's `Source:` line.** Earlier versions had GPT fabricate plausible URLs that 404'd. Source URLs must come from real scraped pages and must pass `_is_allowed_url()`.
- **OpenAI `web_search` tool fails silently on philatelic catalog sites.** Colnect blocks bots with Anubis, Stampworld returns 403, and Stanley Gibbons 302s to a corporate page. The model's web_search runs and reports zero citations even when domains are allowed. This is why we dropped them — they need a real browser, and the marketplace sources (Delcampe, eBay) cover the same ground with plain HTTP.
- **Don't query Google with `site:a.com OR site:b.com` (parenthesized).** Google honored the filter but returned random catalog browse pages from those domains, not pages matching our query. Direct site-native search URLs are more deterministic.
- **Search keyword bloat hurts.** Models love to dump everything they identified — country, year, subject, denomination, foreign-language captions — into one query. Result: 0 hits. `_sanitize_search` enforces ASCII + alphanumeric only, max 4 words, lowercase. The model's `Search:` field is treated as a hint, not the final query.
- **Unicode in queries gets mangled in Windows console logs.** En-dashes show as `�`. The actual bytes sent over the wire may be fine, but normalize to ASCII (`_normalize_text`) for sanity. The cp1252 console is a logging issue, not a wire issue.
- **eBay sold listings need both `LH_Sold=1` and `LH_Complete=1`.** Setting only one returns active listings. Together they show closed/sold transactions.

## Behavior limits

- **Niche stamps may still not be findable** even on Delcampe + eBay. If a stamp has never been listed for sale on these marketplaces, no amount of searching will find a price. The bot returns "Not found in scraped pages" with debug info (search keywords used, per-domain response sizes, scraped URLs) rather than fabricating.
- **Cost per query**: ~$0.03–0.08 OpenAI only (no Apify). With `gpt-5-mini` at medium reasoning over up to 2 × 30 KB scraped pages, this is roughly the floor.
- **Wall time**: ~10–25 s typical (HTTP fetches in parallel + two model calls). Vastly faster than the prior Apify-based architecture (3–5 min).
- **Telegram photo path downscales aggressively.** For stamp identification accuracy, instruct users to send via paperclip → File (uncompressed). The bot handles both `filters.PHOTO` and `filters.Document.IMAGE`.

## Key environment variables

| Var | Purpose |
|---|---|
| `TELEGRAM_BOT_TOKEN` | from `@BotFather` |
| `OPENAI_API_KEY` | for vision + extraction |
| `OPENAI_MODEL` | optional, defaults to `gpt-5`. Set to `gpt-5-mini` for speed/cost — extraction quality is preserved, identification is slightly weaker on hard cases |
