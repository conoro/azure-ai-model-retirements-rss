# Azure OpenAI Retirement Scraper

## What it does

- Scrapes Microsoft's Learn page for the Azure OpenAI model retirement schedule:
  https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule
- Extracts the **Azure OpenAI** section table (under "Foundry Models sold directly by Azure").
- Produces a CSV with a **Type** column (always `Azure OpenAI`).
- Persists a local JSON snapshot for change detection between runs.
- Publishes one plain-text RSS headline per model version added, removed, or given a different retirement date.

THIS IS THE RSS FEED URL you want if you just want the info: `https://conoro.github.io/azure-ai-model-retirements-rss/rss.xml`

## Using in Slack
- make sure the built-in RSS app is installed in your workspace
- add the RSS feed URL to a channel using `/feed add https://conoro.github.io/azure-ai-model-retirements-rss/rss.xml`


# These steps only needed if running it yourself
## Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Run

```bash
python scrape_ms_retirements.py
```

## Outputs

- **CSV:**    `output/current_models.csv`
- **RSS:**    `output/rss.xml`
- **State:**  `data/snapshot.json`

## Notes

- The first run records a baseline silently. Each later run compares the schedule with that snapshot.
- Example headline: `Retirement date · whisper (001) · 2026-12-15 → 2027-02-26`. Additions and removals read `Added · whisper (001)` and `Removed · whisper (001)`.
- RSS items have no links or repeated descriptions. The CSV and snapshot still include lifecycle status and replacement recommendations.

## GitHub Actions

Add this file to your repo: `.github/workflows/retirements.yml` (included here). It runs the scraper twice per day
(06:00 and 18:00 UTC), then commits any changes to:

- `output/current_models.csv`
- `output/rss.xml`
- `data/snapshot.json`

Make sure your repository settings allow workflows to create commits:

- No extra secrets are needed; it uses the default `GITHUB_TOKEN` with `contents: write` permission.
