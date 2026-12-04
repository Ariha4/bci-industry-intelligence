"""
Tests for src/fetch_trials.py. ClinicalTrials.gov is never called: requests.get
is replaced with a scripted fake, and time.sleep is recorded instead of
actually waiting, so retry/backoff behavior is checked instantly and offline.
"""

import json
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import src.fetch_trials as fetch_trials  # noqa: E402


def make_response(status_code=200, payload=None, headers=None):
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    response._content = json.dumps(payload if payload is not None else {}).encode()
    response.url = fetch_trials.API_BASE
    return response


def make_study(nct_id):
    return {"protocolSection": {"identificationModule": {"nctId": nct_id}}}


class ScriptedGet:
    """Stands in for requests.get: returns (or raises) each scripted item in
    order and records the params of every call."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, url, params=None, timeout=None):
        self.calls.append(dict(params or {}))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def sleeps(monkeypatch):
    """Record every sleep instead of waiting."""
    recorded = []
    monkeypatch.setattr(fetch_trials.time, "sleep", recorded.append)
    return recorded


def use_fake_get(monkeypatch, *outcomes):
    fake_get = ScriptedGet(*outcomes)
    monkeypatch.setattr(fetch_trials.requests, "get", fake_get)
    return fake_get


# ---------- _get: retries ----------

def test_get_retries_transient_errors_then_succeeds(monkeypatch, sleeps):
    fake_get = use_fake_get(
        monkeypatch,
        make_response(503),
        requests.ConnectionError("connection reset"),
        make_response(200, {"studies": []}),
    )
    assert fetch_trials._get({"query.spons": "Neuralink"}) == {"studies": []}
    assert len(fake_get.calls) == 3
    assert sleeps == [2.0, 4.0]  # exponential backoff
    assert fake_get.calls[0]["format"] == "json"


def test_get_honors_retry_after_header_with_a_cap(monkeypatch, sleeps):
    use_fake_get(
        monkeypatch,
        make_response(429, headers={"Retry-After": "7"}),
        make_response(429, headers={"Retry-After": "3600"}),
        make_response(200, {"studies": []}),
    )
    fetch_trials._get({})
    assert sleeps == [7.0, fetch_trials.MAX_RETRY_AFTER_SECONDS]


def test_get_falls_back_to_backoff_for_non_numeric_retry_after(monkeypatch, sleeps):
    use_fake_get(
        monkeypatch,
        make_response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
        make_response(200, {"studies": []}),
    )
    fetch_trials._get({})
    assert sleeps == [2.0]


def test_get_gives_up_after_max_attempts(monkeypatch, sleeps):
    fake_get = use_fake_get(monkeypatch, *[make_response(502)] * fetch_trials.MAX_ATTEMPTS)
    with pytest.raises(requests.HTTPError):
        fetch_trials._get({})
    assert len(fake_get.calls) == fetch_trials.MAX_ATTEMPTS
    assert len(sleeps) == fetch_trials.MAX_ATTEMPTS - 1


def test_get_reraises_network_error_on_last_attempt(monkeypatch, sleeps):
    use_fake_get(monkeypatch, *[requests.Timeout("slow")] * fetch_trials.MAX_ATTEMPTS)
    with pytest.raises(requests.Timeout):
        fetch_trials._get({})


def test_get_does_not_retry_client_errors(monkeypatch, sleeps):
    """A 400 means our query is wrong; retrying would just repeat the mistake."""
    fake_get = use_fake_get(monkeypatch, make_response(400))
    with pytest.raises(requests.HTTPError):
        fetch_trials._get({"filter.advanced": "AREA[Bogus]x"})
    assert len(fake_get.calls) == 1
    assert sleeps == []


# ---------- _paginate ----------

def test_paginate_follows_next_page_token(monkeypatch, sleeps):
    fake_get = use_fake_get(
        monkeypatch,
        make_response(200, {"studies": [make_study("NCT00000001")], "nextPageToken": "abc"}),
        make_response(200, {"studies": [make_study("NCT00000002")]}),
    )
    studies = fetch_trials._paginate({"query.spons": "Synchron"}, page_size=1)
    assert [s["protocolSection"]["identificationModule"]["nctId"] for s in studies] == [
        "NCT00000001",
        "NCT00000002",
    ]
    assert "pageToken" not in fake_get.calls[0]
    assert fake_get.calls[1]["pageToken"] == "abc"
    assert fake_get.calls[1]["pageSize"] == 1


def test_paginate_warns_when_results_are_truncated(monkeypatch, sleeps, capsys):
    use_fake_get(
        monkeypatch,
        make_response(200, {"studies": [make_study("NCT00000001")], "nextPageToken": "p2"}),
        make_response(200, {"studies": [make_study("NCT00000002")], "nextPageToken": "p3"}),
    )
    studies = fetch_trials._paginate({"query.spons": "Neuralink"}, max_pages=2)
    assert len(studies) == 2
    assert "WARNING: stopped after 2 pages" in capsys.readouterr().err


def test_paginate_does_not_warn_when_exhausted(monkeypatch, sleeps, capsys):
    use_fake_get(monkeypatch, make_response(200, {"studies": [make_study("NCT00000001")]}))
    fetch_trials._paginate({}, max_pages=1)
    assert "WARNING" not in capsys.readouterr().err


# ---------- dedupe ----------

def test_dedupe_keeps_first_record_and_drops_records_without_id():
    first = make_study("NCT00000001")
    first["marker"] = "first"
    duplicate = make_study("NCT00000001")
    duplicate["marker"] = "second"
    studies = [first, make_study("NCT00000002"), duplicate, {"protocolSection": {}}]
    result = fetch_trials.dedupe(studies)
    assert [s["protocolSection"]["identificationModule"]["nctId"] for s in result] == [
        "NCT00000001",
        "NCT00000002",
    ]
    assert result[0]["marker"] == "first"
