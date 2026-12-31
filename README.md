# Grok Bot Trader — Paper Trading Desk Dashboard

A static, read-only monitoring dashboard for the 24/7 `grok-bot-trader` multi-asset
**paper-trading** desk ($100,000 paper capital). The market list is read from the desk's
`desk.yaml`, so it follows the desk: currently 15 markets across equity index futures,
Treasuries, metals, energy, grains, FX and crypto, with long and short positions enabled.

Pure HTML/CSS/JS — no build step. `app.js` fetches `./data/status.json` with a
relative path, so it works at a project Pages URL such as
`https://scott-figurski.github.io/<repo>/`. The page re-fetches the snapshot every 60 s
and shows all times in America/Denver (MT).

## Files

| File | Purpose |
| --- | --- |
| `index.html` | Dashboard layout: header, KPI strip, regimes, portfolio/risk, research pipeline, agent health, fills, events |
| `styles.css` | Dark, high-contrast responsive styling |
| `app.js` | Loads and renders `data/status.json` |
| `data/status.json` | Sanitized snapshot produced by the exporter |
| `scripts/export_status.py` | Builds `data/status.json` from the desk's paper-trading state |
| `.nojekyll` | Tells GitHub Pages to serve files as-is |

## Refreshing the snapshot

```bash
python3 scripts/export_status.py                       # defaults below
python3 scripts/export_status.py --output /path/to/status.json
python3 scripts/export_status.py --desk /workspace/grok-bot-trader/.desk --no-cli
```

Defaults: reads `/workspace/grok-bot-trader/.desk` (override with `--desk` or `GBT_DESK`)
and writes `data/status.json` next to this README. Standard library only.

Inputs (paper-trading state only):

- `state/account.json`, `scout.json`, `research.json`, `validated.json`, `portfolio.json`,
  `risk.json`, `execution.json`, `heartbeats.json`, `supervisor.json`, `chief.json`
- `journal.csv` (fills) and `logs/events.jsonl` (events)
- `gbt status --json` (desk running flag; ignored if it describes a different desk)
- `desk.yaml` — only the model name, universe (plus optional per-symbol names or asset
  classes), the `allow_short` flag and risk/portfolio limits are read

Missing, empty or invalid files are handled gracefully: the snapshot is still written
and the gap is listed under `sources.missing_or_empty`.

## Snapshot contents (schema 2)

Besides the original sections, `data/status.json` includes:

- `desk.market_count`, `desk.allow_short`, and `desk.groups` (asset-class groups in the
  order Indexes, Rates, Metals, Energy, Grains, FX, Crypto, Other).
- `markets`: one row per configured market with `name`, `group`, the scout fields
  (price, regime/trend, RSI, 1M return, volatility, ...), `position_side` +
  `position_weight` and `target_side` + `target_weight`. Sides are `long`, `short` or
  `flat`, derived from the sign; weights are signed fractions of equity.
- `account.gross_exposure`, `account.net_exposure`, `account.long_positions`,
  `account.short_positions`.
- `direction` on research candidates, validated/rejected strategies and portfolio
  strategies: `long-only`, `short-only` or `both`, from which of `entry_long`/`exit_long`
  and `entry_short`/`exit_short` exist in the strategy spec.
- `action` on fills: `buy`, `sell`, `short` or `cover`. The journal's own `side` is kept;
  when it only says buy/sell, the action is inferred from the running position per symbol.

Friendly names and groups come from `desk.yaml` when it defines them, otherwise from a
built-in map in the exporter. Unknown symbols show their raw ticker under "Other".

## Safety

- The exporter never opens `.env` files, credentials, keys, the engine database or caches.
- Output is built from an explicit allow-list of fields; unknown fields are dropped.
- Free text (summaries, event messages, theses) is scrubbed of local file paths,
  process ids and token-like strings, and a final audit refuses to write the file if
  anything secret-like or path-like remains.

## Keeping GitHub Pages up to date (idea, not set up yet)

A scheduled routine on the machine running the desk (the exporter command is unchanged):

```bash
cd <dashboard repo clone>
python3 scripts/export_status.py
git add data/status.json && git commit -m "Update desk snapshot" && git push
```

Skip the commit when `data/status.json` only changed in `generated_at`, to avoid noise.
Publishing requires Scott's confirmation of the repo name and public visibility.

## Local preview

```bash
python3 -m http.server 8000   # then open http://localhost:8000/
```
