"""
fetch_trials.py
----------------
Pulls clinical trial records relevant to brain-computer interfaces (BCIs)
from the public ClinicalTrials.gov API v2 (https://clinicaltrials.gov/data-api/api).

No authentication required. The API is free and rate-limit-friendly, but we
still query narrowly and cache results locally so repeated runs don't hammer
the endpoint.

Strategy
--------
A single free-text search for "brain-computer interface" is too noisy -- it
matches unrelated trials that happen to contain the word "interface" or
"brain" (e.g. mental-health referral interfaces, unrelated CNS oncology
trials). Instead we run a set of *targeted* queries and merge + de-duplicate
the results by NCT ID:

  1. Intervention-name searches for known BCI/neural-interface device terms.
  2. Sponsor searches for named BCI companies (the competitive set relevant
     to this project).
  3. Condition searches for the patient populations BCIs primarily target,
     intersected with device-type interventions.

Run:
    python src/fetch_trials.py                 # normal run
    python src/fetch_trials.py --allow-shrink  # accept a much smaller result

Output:
    data/raw/trials_raw.json   -- deduplicated raw API records

Safety check
------------
The weekly GitHub Actions job commits whatever this script fetches and the
website redeploys from it. If the API changes shape or a query silently
starts matching nothing, that would publish a gutted dataset. So before
writing anything, the new trial count is compared with the committed
data/raw/trials_processed.csv: an empty result, or one that lost more than
20% of the previous trials, aborts with a non-zero exit code. Pass
--allow-shrink after confirming a real drop (e.g. trials were withdrawn).
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path
from typing import Any

import requests

API_BASE = "https://clinicaltrials.gov/api/v2/studies"

# NOTE: we deliberately do NOT pass a `fields=` restriction to the API.
# ClinicalTrials.gov's `fields` parameter only accepts a specific set of
# whitelisted names, several of which (e.g. a sponsor-class field, an
# intervention-type field) don't exist under the names you'd guess from the
# JSON schema and cause a 400 Bad Request. Fetching full records is more
# bandwidth but far more robust -- src/process.py's flatten_study() already
# parses the full nested protocolSection regardless.

# Device/technology terms used in trial intervention names.
INTERVENTION_TERMS = [
    "brain-computer interface",
    "brain computer interface",
    "neural interface",
    "intracortical microelectrode",
    "cortical implant",
    "brain implant",
]

# Named companies in the BCI competitive set. Sponsor-name search catches
# trials these companies are running or co-running, even when the trial
# title/intervention text doesn't use one of the generic terms above.
SPONSOR_TERMS = [
    "Blackrock Neurotech",
    "Neuralink",
    "Synchron",
    "Precision Neuroscience",
    "Paradromics",
    "Onward Medical",
    "Ripple Neuro",
    "Motif Neurotech",
    "NeuroPace",
]

# Patient populations BCIs primarily target. Paired with a device-type
# intervention filter so we don't pull in unrelated drug trials for the
# same condition.
CONDITION_TERMS = [
    "Amyotrophic Lateral Sclerosis",
    "Spinal Cord Injury",
    "Tetraplegia",
    "Locked-In Syndrome",
    "Epilepsy",
]

RAW_OUTPUT_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "trials_raw.json"
BASELINE_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "trials_processed.csv"
MIN_RETAINED_FRACTION = 0.8
REQUEST_DELAY_SECONDS = 0.34  # be polite to the public API

# Transient failures (rate limiting, gateway hiccups, dropped connections)
# are retried with exponential backoff. Anything else -- a 400 from a bad
# query, a 404 -- is a real bug and fails immediately.
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4
BACKOFF_BASE_SECONDS = 2.0
MAX_RETRY_AFTER_SECONDS = 60.0


def _retry_delay(attempt: int, response: requests.Response | None = None) -> float:
    """Seconds to wait before retry number `attempt` (1-based).

    Honors a numeric Retry-After header when the server sends one (capped so
    a misbehaving header can't stall the weekly job), otherwise backs off
    exponentially: 2s, 4s, 8s.
    """
    if response is not None:
        retry_after = response.headers.get("Retry-After", "")
        if retry_after.strip().isdigit():
            return min(float(retry_after), MAX_RETRY_AFTER_SECONDS)
    return BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))


def _get(params: dict[str, Any]) -> dict[str, Any]:
    params = {**params, "format": "json"}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        is_last_attempt = attempt == MAX_ATTEMPTS
        try:
            resp = requests.get(API_BASE, params=params, timeout=30)
        except (requests.ConnectionError, requests.Timeout) as error:
            if is_last_attempt:
                raise
            delay = _retry_delay(attempt)
            print(f"  {error.__class__.__name__}; retrying in {delay:.0f}s", file=sys.stderr)
            time.sleep(delay)
            continue
        if resp.status_code in RETRYABLE_STATUS_CODES and not is_last_attempt:
            delay = _retry_delay(attempt, resp)
            print(f"  HTTP {resp.status_code}; retrying in {delay:.0f}s", file=sys.stderr)
            time.sleep(delay)
            continue
        resp.raise_for_status()
        return resp.json()
    raise AssertionError("unreachable: the last attempt either returns or raises")


def _paginate(params: dict[str, Any], page_size: int = 100, max_pages: int = 20) -> list[dict]:
    """Follow nextPageToken until exhausted or max_pages is hit.

    Hitting max_pages with a token still pending means results were cut off;
    that is reported as a warning rather than silently dropping trials.
    """
    studies: list[dict] = []
    page_token = None
    for _ in range(max_pages):
        query = {**params, "pageSize": page_size}
        if page_token:
            query["pageToken"] = page_token
        data = _get(query)
        studies.extend(data.get("studies", []))
        page_token = data.get("nextPageToken")
        time.sleep(REQUEST_DELAY_SECONDS)
        if not page_token:
            break
    if page_token:
        print(
            f"WARNING: stopped after {max_pages} pages ({len(studies)} studies) for {params}; "
            "more results exist. Narrow the query or raise max_pages.",
            file=sys.stderr,
        )
    return studies


def fetch_by_intervention() -> list[dict]:
    """Search for BCI-specific device terms in the intervention name field.

    NOTE: we use `filter.advanced` with an exact-phrase AREA[...] filter
    here, NOT the loose `query.intr` parameter. `query.intr` does relevance-
    ranked "bag of words" matching across a broader field group -- searching
    "brain-computer interface" with it returned 2000+ records, most of them
    unrelated trials that just happened to contain "brain" or "interface"
    somewhere. The AREA[InterventionName]"exact phrase" form matches the
    literal phrase, scoped strictly to the intervention name field.
    """
    results = []
    for term in INTERVENTION_TERMS:
        results.extend(_paginate({"filter.advanced": f'AREA[InterventionName]"{term}"'}))
    return results


def fetch_by_sponsor() -> list[dict]:
    results = []
    for name in SPONSOR_TERMS:
        results.extend(_paginate({"query.spons": name}))
    return results


def fetch_by_condition_and_device() -> list[dict]:
    """Condition trials, restricted to device-type interventions AND an
    intervention name that actually mentions a BCI/neural-interface term.

    Earlier version of this function only required `filter.advanced:
    AREA[InterventionType]DEVICE`, which is far too broad -- e.g. an
    epilepsy trial testing a vagus nerve stimulator or a routine EEG
    monitor is a "device trial for epilepsy" but has nothing to do with
    brain-computer interfaces. That inflated the dataset with thousands
    of unrelated device trials. We now also require the intervention name
    to contain one of the BCI-specific terms.
    """
    results = []
    intr_keyword_filter = " OR ".join(f'AREA[InterventionName]"{t}"' for t in INTERVENTION_TERMS)
    for condition in CONDITION_TERMS:
        advanced = f"AREA[InterventionType]DEVICE AND ({intr_keyword_filter})"
        results.extend(_paginate({"query.cond": condition, "filter.advanced": advanced}))
    return results


def dedupe(studies: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for s in studies:
        nct_id = s.get("protocolSection", {}).get("identificationModule", {}).get("nctId")
        if nct_id and nct_id not in seen:
            seen[nct_id] = s
    return list(seen.values())


class DatasetShrankError(Exception):
    """The fetch returned too few trials to trust compared with the last run."""


def previous_trial_count(baseline_path: Path = BASELINE_PATH) -> int | None:
    """Rows in the last committed processed dataset, or None on a first run."""
    if not baseline_path.exists():
        return None
    with baseline_path.open(newline="", encoding="utf-8") as baseline_file:
        return sum(1 for _ in csv.DictReader(baseline_file))


def check_dataset_size(
    new_count: int,
    previous_count: int | None,
    allow_shrink: bool = False,
    min_retained_fraction: float = MIN_RETAINED_FRACTION,
) -> None:
    """Raise DatasetShrankError if the new fetch looks broken.

    An empty fetch is never accepted. A drop below min_retained_fraction of
    the previous count is rejected unless allow_shrink is set.
    """
    if new_count == 0:
        raise DatasetShrankError("Fetched 0 trials; refusing to overwrite the dataset.")
    if allow_shrink or not previous_count:
        return
    if new_count < previous_count * min_retained_fraction:
        raise DatasetShrankError(
            f"Fetched {new_count} trials, down from {previous_count} last run "
            f"(more than {1 - min_retained_fraction:.0%} fewer). This usually means a query "
            "or the API broke. Re-run with --allow-shrink if the drop is real."
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch BCI trials from ClinicalTrials.gov.")
    parser.add_argument(
        "--allow-shrink",
        action="store_true",
        help="write the result even if it has far fewer trials than the last committed dataset",
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    raw_output_path: Path = RAW_OUTPUT_PATH,
    baseline_path: Path = BASELINE_PATH,
) -> int:
    args = parse_args(argv)

    print("Fetching by intervention name...")
    by_intr = fetch_by_intervention()
    print(f"  {len(by_intr)} records")

    print("Fetching by sponsor...")
    by_spons = fetch_by_sponsor()
    print(f"  {len(by_spons)} records")

    print("Fetching by condition + device intervention...")
    by_cond = fetch_by_condition_and_device()
    print(f"  {len(by_cond)} records")

    merged = dedupe(by_intr + by_spons + by_cond)
    print(f"Total unique trials after dedup: {len(merged)}")

    try:
        check_dataset_size(len(merged), previous_trial_count(baseline_path), args.allow_shrink)
    except DatasetShrankError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1

    raw_output_path.parent.mkdir(parents=True, exist_ok=True)
    raw_output_path.write_text(json.dumps(merged, indent=2))
    print(f"Wrote {raw_output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
