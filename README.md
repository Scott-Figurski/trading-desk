# Grok Bot Trader — Paper Trading Desk Dashboard

A static, read-only monitoring dashboard for the 24/7 `grok-bot-trader` crypto
**paper-trading** desk (BTC-USD, ETH-USD, SOL-USD, $100,000 paper capital, model `grok-4.7`).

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
- `desk.yaml` — only the model name, universe and risk/portfolio limits are read

Missing, empty or invalid files are handled gracefully: the snapshot is still written
and the gap is listed under `sources.missing_or_empty`.

## Safety

- The exporter never opens `.env` files, credentials, keys, the engine database or caches.
- Output is built from an explicit allow-list of fields; unknown fields are dropped.
- Free text (summaries, event messages, theses) is scrubbed of local file paths,
  process ids and token-like strings, and a final audit refuses to write the file if
  anything secret-like or path-like remains.

## Keeping GitHub Pages up to date (idea, not set up yet)

A scheduled routine (e.g. every 15 minutes) on the machine running the desk:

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
