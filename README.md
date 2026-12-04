# BCI Industry Intelligence Dashboard

An interactive market-intelligence tool for the brain-computer interface (BCI) space, built on public clinical trial data. It answers the kind of questions a BCI strategy/market-intelligence team needs on an ongoing basis: is trial activity growing, which patient populations are being targeted, who are the competitive sponsors, how mature is each company's pipeline, and where is trial volume outpacing sponsor coverage (a signal for underserved patient need).

**Live pipeline, not a static scrape.** The dataset is pulled fresh from the [ClinicalTrials.gov API v2](https://clinicaltrials.gov/data-api/api) every time the pipeline runs, and a scheduled [GitHub Actions workflow](.github/workflows/refresh-data.yml) refreshes it automatically every week, so the dashboard always reflects current trial activity rather than a snapshot.

## What it shows

- **Trial volume over time** — overall, and broken out by the patient populations BCIs primarily target (ALS, spinal cord injury, stroke, epilepsy, locked-in syndrome)
- **Sponsor / competitive landscape** — trial counts by lead sponsor, colored by sponsor type (industry vs. academic/NIH), covering the named BCI competitive set (Blackrock Neurotech, Neuralink, Synchron, Precision Neuroscience, Paradromics, Onward Medical, and others)
- **Trial phase funnel** — a rough proxy for how far each part of the field has progressed toward approval
- **Regulatory cross-reference** — active trial sponsors matched against known FDA Breakthrough Device Designation status (hand-compiled and cited, since the FDA does not expose a queryable API for this program — see [`data/reference/fda_breakthrough_devices.csv`](data/reference/fda_breakthrough_devices.csv))
- **"White space" signal** — conditions with real recent trial activity but very few distinct sponsors, as a simple heuristic for validated patient need with thin competitive coverage

## Why these queries, not a single keyword search

A naive full-text search for "brain-computer interface" is too noisy — it also matches unrelated trials that happen to contain the word "interface" (referral-process studies, mental-health care coordination) or "brain" (unrelated CNS oncology trials). The pipeline instead runs targeted queries against specific API fields — device intervention names, named sponsors, and condition-plus-device-type combinations — and merges the results, de-duplicated by NCT ID. See the module docstring in [`src/fetch_trials.py`](src/fetch_trials.py) for the full query strategy.

## React web app

A React + TypeScript front end lives in [`web/`](web/) and is deployed to GitHub Pages: **https://ariha4.github.io/bci-industry-intelligence/**

- Searchable, sortable table of every trial, with filters for status, sponsor type, active trials, and sponsors holding an FDA Breakthrough Device Designation
- Summary cards and charts (trials started per year, top sponsors) that update with the filters
- A detail panel for each trial: conditions, interventions, collaborators, countries, FDA designation with source, and a link to ClinicalTrials.gov

The weekly refresh runs `src/export_json.py`, which writes `web/public/data/trials.json`. When the refresh finishes, the [deploy workflow](.github/workflows/deploy-web.yml) tests, builds, and redeploys the site, so it always shows the latest data.

```bash
cd web
npm install
npm run dev      # local dev server
npm test         # Vitest + React Testing Library
npm run build    # type-check and production build
```

## REST API (FastAPI)

An async FastAPI service in [`api/`](api/) serves the same dataset over HTTP, with interactive docs at `/docs`.

| Endpoint | What it returns |
|---|---|
| `GET /trials` | Trials with search and filters (`status`, `sponsor_type`, `active_only`, `breakthrough_only`) and `limit`/`offset` paging |
| `GET /trials/{nct_id}` | One trial, or 404 |
| `GET /sponsors` | Sponsors ranked by trial count, with FDA Breakthrough flag |
| `GET /stats` | Totals, active trials, and counts by status |
| `GET /live-status` | Current status from ClinicalTrials.gov for up to 25 trials, flagging any that changed since the weekly snapshot |

`/live-status` checks trials **concurrently**: one shared `httpx.AsyncClient`, `asyncio.gather` across trials, a semaphore capping requests in flight at 5, and a per-request timeout. A slow or missing trial comes back as an error on that row instead of failing the whole batch.

```bash
pip install -r requirements.txt
uvicorn api.main:app --reload        # http://127.0.0.1:8000/docs
docker build -t bci-api . && docker run -p 8000:8000 bci-api
```

Tests in `tests/test_api.py` mock ClinicalTrials.gov with `httpx.MockTransport`, including a test that the concurrent fetch never exceeds the cap and finishes faster than sequential requests.

### Refresh safeguards

The weekly job commits whatever it fetches, so `src/fetch_trials.py` guards against publishing bad data:

- **Retries:** rate limits (429), gateway errors (5xx) and dropped connections are retried with exponential backoff, honoring `Retry-After`. Client errors (4xx) fail immediately, since retrying a bad query won't fix it.
- **Truncation warning:** if a query still has more pages after the page limit, the run prints a warning instead of silently dropping trials.
- **Shrink check:** before writing, the new trial count is compared with the committed `data/raw/trials_processed.csv`. An empty fetch, or one with more than 20% fewer trials, exits non-zero so nothing is committed or deployed. If the drop is real, re-run with `python src/fetch_trials.py --allow-shrink` (or tick `allow_shrink` when running the workflow manually).

These paths are covered by `tests/test_fetch.py`, which fakes the API so it runs offline.

## Project structure

```
src/
  fetch_trials.py   # ETL: pulls raw trial records from ClinicalTrials.gov API v2
  process.py        # Flattens nested API JSON into a tidy DataFrame
  analyze.py         # Trend, sponsor-landscape, phase-funnel, regulatory, white-space logic
  export_json.py    # Writes the dataset as JSON for the React app
app.py               # Streamlit dashboard
web/                 # React + TypeScript site (Vite), deployed to GitHub Pages
api/                 # Async FastAPI service over the same dataset
data/reference/      # Hand-compiled, cited reference data (FDA designations)
data/raw/            # Generated by the pipeline — not committed except the tidy CSV
tests/               # pytest suite, run against fixture data (no network needed)
.github/workflows/   # Scheduled data refresh via GitHub Actions
```

## Running it locally

```bash
pip install -r requirements.txt

python src/fetch_trials.py    # pulls live data from ClinicalTrials.gov (~2-3 min)
python src/process.py         # flattens into data/raw/trials_processed.csv

streamlit run app.py
```

## Running the tests

```bash
python -m pytest tests/ -v
```

Tests run entirely against local fixture data (`tests/fixtures/sample_studies.json`) — no network access required, so they run the same way in CI as they do locally.

## Data sources & limitations

- Trial data: [ClinicalTrials.gov API v2](https://clinicaltrials.gov/data-api/api), public and free, no authentication required.
- FDA Breakthrough Device Designation status: hand-compiled from public reporting (the FDA does not publish a queryable database for this program). Sourced and cited in `data/reference/fda_breakthrough_devices.csv` — treat as directionally accurate rather than a legal record, and a couple of designation years reflect the best publicly available reporting at time of writing rather than an official FDA-confirmed date.
- Sponsor names on ClinicalTrials.gov aren't always fully standardized (a company may appear under slightly different name variants across trials), so sponsor-level counts are a reasonable approximation rather than an exact figure.
- The "white space" signal is a simple heuristic (recent trial count vs. distinct sponsor count), not a market-sizing model — it's meant to flag candidates for deeper qualitative research, not to be read as a conclusion on its own.

## License

MIT — see [LICENSE](LICENSE).
