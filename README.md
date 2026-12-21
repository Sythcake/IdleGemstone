# Idle Clans Gemstone Upgrade Profit Analyzer

A standalone, lightweight Python application that fetches live Idle Clans marketplace prices and identifies profitable adjacent-tier tool upgrades using gemstones. Designed to run automatically every 10 minutes on GitHub Actions with Discord webhook alerts and persisted alert cooldowns.

## Verified API Behavior & Game Rules

All endpoints, response schemas, and upgrade rules were verified directly against the official Idle Clans API:

| Purpose | Endpoint | Notes |
| --- | --- | --- |
| Market settings | `GET /api/Configuration/market-settings` | Returns `{"sellTaxPercentage": 1.0, ...}` (unit: percentage, applied to the selling side). |
| Bulk market prices | `GET /api/PlayerMarket/items/prices/latest` | Array of `{itemId, lowestSellPrice, lowestPriceVolume, highestBuyPrice, highestPriceVolume}`. Primary source fetched once per scan. |
| Individual fallback | `GET /api/PlayerMarket/items/prices/latest/{itemId}` | Called **only** for required IDs absent from the bulk response. Items with no active offers return `0` for prices/volumes. |
| Comprehensive order book | `GET /api/PlayerMarket/items/prices/latest/comprehensive/{itemId}` | Returns `lowestSellPricesWithVolume` and `highestBuyPricesWithVolume` arrays of `{key: price, value: volume}`. Called only for bulk-screened profitable candidates and cached per scan. |
| Item metadata | `GET /api/Items/metadata` | Called **only** during initial setup or explicit `--refresh-ids`. |

**Verified game rules** (confirmed via `/api/Configuration/game-data?format=json` — `Tasks.Crafting[CustomId='crafting_weapon']` and item `ItemCounterpartId` links):

- All **13 tool families × 7 adjacent transitions = 91 upgrade opportunities** are analyzed:
  - Families: Cooking Pan, Crafting Needle, Fishing Rod, Hammer, Hatchet, Jumping Rope, Lockpicks, Philosopher's Stone, Pickaxe, Rake, Saw, Secateurs, Brush
  - Tiers: Normal → Refined → Great → Elite → Superior → Outstanding → Godlike → Otherworldly
- **Gemstone quantities required per upgrade**:
  - `Normal → Refined`: `1 × Refined Gemstone`
  - `Refined → Great`: `1 × Great Gemstone`
  - `Great → Elite`: `1 × Elite Gemstone`
  - `Elite → Superior`: `1 × Superior Gemstone`
  - `Superior → Outstanding`: `1 × Outstanding Gemstone`
  - `Outstanding → Godlike`: `1 × Godlike Gemstone`
  - **`Godlike → Otherworldly`: `3 × Otherworldly Gemstone`**
- **Seller tax**: Retrieved live from `/api/Configuration/market-settings` (`sellTaxPercentage`), applied to the output tool's selling price: `tax = output_sell_price * (sellTaxPercentage / 100)`. Exact rounding rule isn't exposed by the API, so tax is calculated precisely and rounded to 2 decimals for reporting.
- **Data freshness**: The price endpoints do not expose `Cache-Control`, `Last-Modified`, or a price-update timestamp field. The HTTP `Date` header reflects response time only—not when prices changed. Both `Date` and local UTC download time are recorded in `results/results.json`.
- **Rate limits**: API responses include `X-Rate-Limit-Limit: 1m`, `X-Rate-Limit-Remaining`, and `X-Rate-Limit-Reset` (50 requests/minute). The client backs off automatically on HTTP 429 and pauses proactively if remaining quota drops to ≤ 2.

## Project Structure

```text
.
├── analyzer.py                    # CLI entry point
├── ic_analyzer/
│   ├── api_client.py              # HTTP client, retries, rate-limit handling, per-scan book cache
│   ├── config.py                  # Env configuration & verified game constants
│   ├── id_manager.py              # ids.json loader & explicit --refresh-ids matcher
│   ├── notifier.py                # Discord webhook alerts & alert_state.json cooldowns
│   ├── profit.py                  # Bulk calculations, seller tax & order-book walker
│   └── reporting.py               # Console table, results/results.csv, results/results.json
├── ids.json                       # Static item ID mapping (104 tools + 7 gemstones)
├── item_catalogue.json            # Full metadata catalogue snapshot from --refresh-ids
├── alert_state.json               # Persisted alert cooldown state
├── results/                       # Generated results.csv & results.json
├── tests/test_analyzer.py         # Unit tests
├── .github/workflows/analyze.yml  # 10-minute GitHub Actions workflow
└── requirements.txt
```

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Run a normal scan (uses the committed `ids.json`—never calls `/api/Items/metadata`):

```bash
python analyzer.py
```

Dry-run mode (prints eligible Discord alerts without posting or modifying `alert_state.json`):

```bash
python analyzer.py --dry-run
```

Skip comprehensive order-book verification for a single run:

```bash
python analyzer.py --no-comprehensive
```

### Refreshing Item IDs (Manual Only)

`ids.json` is static configuration. Normal scans and scheduled GitHub Actions runs **never** query `/api/Items/metadata`. Only run `--refresh-ids` after a game update adds or changes items:

```bash
python analyzer.py --refresh-ids
```

This downloads the full catalogue to `item_catalogue.json`, matches all 104 tools and 7 gemstones strictly by exact `nameLocKey` (falling back to exact normalized display name, never substring matching), flags any missing or ambiguous matches, and updates `ids.json`.

## Configuration (Environment Variables)

| Variable | Default | Description |
| --- | --- | --- |
| `DISCORD_WEBHOOK` | *(empty)* | Discord webhook URL (store as GitHub Secret; never commit). |
| `MIN_PROFIT` | `100000` | Minimum net profit per upgrade (after seller tax) to trigger an alert. |
| `ALERT_COOLDOWN_HOURS` | `6` | Minimum hours between repeated Discord alerts for the same opportunity. |
| `ALLOW_UNVERIFIED_ALERTS` | `false` | If `true`, allow alerts for bulk-only opportunities without order-book verification. |
| `API_MAX_RETRIES` | `3` | Retry count for network failures, HTTP 5xx, and HTTP 429. |
| `API_TIMEOUT_SECONDS` | `15` | HTTP request timeout in seconds. |
| `ENABLE_COMPREHENSIVE_VERIFICATION` | `true` | Verify bulk-profitable opportunities against full order books. |
| `MAX_VERIFY_OPPORTUNITIES` | `20` | Cap on how many bulk-screened candidates are verified per scan. |
| `IDS_FILE` | `ids.json` | Path to static item ID mapping. |
| `CATALOGUE_FILE` | `item_catalogue.json` | Output path for full metadata catalogue during `--refresh-ids`. |
| `ALERT_STATE_FILE` | `alert_state.json` | Path to persisted Discord cooldown state. |
| `RESULTS_DIR` | `results` | Directory where `results.csv` and `results.json` are saved. |

## Discord Webhook Setup

1. In your Discord server, open **Server Settings → Integrations → Webhooks**.
2. Create a webhook (or select an existing one), choose the target channel, and copy the Webhook URL.
3. For local testing: `export DISCORD_WEBHOOK="https://discord.com/api/webhooks/..."`
4. For GitHub Actions: add it as a repository secret named `DISCORD_WEBHOOK` (never commit it to git).

## GitHub Actions Setup

1. Push this repository (including `ids.json`, `item_catalogue.json`, `alert_state.json`, and `.github/workflows/analyze.yml`) to GitHub.
2. Go to **Settings → Secrets and variables → Actions → Secrets** and add:
   - Name: `DISCORD_WEBHOOK`
   - Value: your Discord webhook URL
3. *(Optional)* Under the **Variables** tab, customize `MIN_PROFIT`, `ALERT_COOLDOWN_HOURS`, `ALLOW_UNVERIFIED_ALERTS`, `API_MAX_RETRIES`, `API_TIMEOUT_SECONDS`, `ENABLE_COMPREHENSIVE_VERIFICATION`, or `MAX_VERIFY_OPPORTUNITIES`.
4. Ensure **Settings → Actions → General → Workflow permissions** allows **Read and write permissions** (the workflow also declares `permissions: contents: write` to commit `alert_state.json` when an alert is sent).
5. The workflow runs automatically every 10 minutes (`*/10 * * * *`) and can also be triggered manually via **Actions → Idle Clans Gemstone Upgrade Analyzer → Run workflow** (with an optional `refresh_ids` checkbox that defaults to `false`).
6. CSV and JSON reports are uploaded as workflow artifacts on every run and retained for 14 days. `alert_state.json` is committed back **only** when it changes.

## Running Tests

```bash
python -m unittest discover -s tests -v
```
