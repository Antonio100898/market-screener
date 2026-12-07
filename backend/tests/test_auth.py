"""Write protection, used when the instance is reachable off-machine."""
import os

import pytest
from types import SimpleNamespace
from fastapi.testclient import TestClient

from screener.api import app as api
from screener.api.routes import routes
from screener.engine import evidence
from screener.api.research_api import workspace_repository


@pytest.fixture(autouse=True)
def fresh_quarterly_cache(monkeypatch):
    monkeypatch.setattr(routes, "_quarterly_cache", {})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SCREENER_TOKEN", "s3cret")
    return TestClient(api.app)


def test_reads_stay_open(client):
    assert client.get("/config").json() == {"write_protected": True}
    assert client.get("/health").status_code == 200


def test_write_without_token_is_refused(client):
    r = client.post("/sync", json={"command": "export"})
    assert r.status_code == 401
    assert "token" in r.json()["detail"]


def test_write_with_wrong_token_is_refused(client):
    r = client.post("/sync", json={"command": "export"}, headers={"X-Screener-Token": "guess"})
    assert r.status_code == 401


def test_write_with_token_is_allowed_through(client):
    # reaches the handler; 409 means the job layer answered, not the gate
    r = client.post("/sync", json={"command": "nope"}, headers={"X-Screener-Token": "s3cret"})
    assert r.status_code == 409


def test_unset_token_leaves_localhost_open(monkeypatch):
    monkeypatch.delenv("SCREENER_TOKEN", raising=False)
    c = TestClient(api.app)
    assert c.get("/config").json() == {"write_protected": False}
    assert c.post("/sync", json={"command": "nope"}).status_code == 409   # not 401


@pytest.mark.parametrize("shared_token,supplied", [(None, None), ("s3cret", None),
                                                   ("s3cret", "guess"), ("s3cret", "s3cret")])
def test_mounted_research_routes_require_identity_before_private_storage(monkeypatch, shared_token, supplied):
    if shared_token is None:
        monkeypatch.delenv("SCREENER_TOKEN", raising=False)
    else:
        monkeypatch.setenv("SCREENER_TOKEN", shared_token)

    def forbidden_factory():
        raise AssertionError("anonymous request opened private storage")

    monkeypatch.setitem(api.app.dependency_overrides, workspace_repository, forbidden_factory)
    client = TestClient(api.app)
    headers = {"X-Owner-Id": "1", "Authorization": "Bearer unverified"}
    if supplied:
        headers["X-Screener-Token"] = supplied
    for method, path in [("get", "/research/workspaces/default"),
                         ("get", "/research/workspaces/1"),
                         ("get", "/research/workspaces/1/revisions"),
                         ("put", "/research/workspaces/1"),
                         ("post", "/research/workspaces/1/runs"),
                         ("get", "/research/workspaces/1/runs/1"),
                         ("post", "/research/workspaces/1/runs/1/cancel"),
                         ("get", "/research/workspaces/1/runs/1/events"),
                         ("get", "/research/workspaces/1/runs/1/stream")]:
        kwargs = {"headers": headers}
        if method == "put":
            kwargs["json"] = {"expected_revision": 1, "request_key": "edit", "configuration": {}}
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 401
        assert response.headers["cache-control"] == "private, no-store"


def test_research_routing_errors_are_private_on_main_app(monkeypatch):
    monkeypatch.delenv("SCREENER_TOKEN", raising=False)
    client = TestClient(api.app)
    for response in [client.get("/research/missing"), client.post("/research/workspaces/default")]:
        assert response.status_code in (404, 405)
        assert response.headers["cache-control"] == "private, no-store"


def test_assumption_detail_failure_returns_strict_row_not_http_500(monkeypatch):
    base = {"ticker": "TEST", "cik": "0000000001", "annual_ratios": {}}

    class Connection:
        def close(self):
            pass

    class BrokenLoader:
        def load(self, cik, ticker):
            raise RuntimeError("cached filing bundle is unavailable")

    monkeypatch.setattr(routes, "_dashboard_payload", lambda: {"rows": [base]})
    monkeypatch.setattr(routes.store, "connect", Connection)
    monkeypatch.setattr(evidence, "EvidenceLoader", lambda conn, edgar: BrokenLoader())

    response = TestClient(api.app).get("/company/TEST/dashboard")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ticker"] == "TEST"
    assert "assumption_mode" not in payload


def test_ratio_gap_overlay_uses_zero_or_not_measurable_without_dashes():
    row = {"annual_ratios": {2025: {"net_margin": 12.5, "price": 10.0},
                             2024: {"pe": 9.0, "current_ratio": 2.0, "price": 9.0},
                             2016: {}}}

    routes._fill_assumed_ratio_gaps(row)
    cell = row["annual_ratios"][2025]

    assert cell["net_margin"] == 12.5
    assert cell["revenue"] == 0
    # no share count that year: a zero award percentage would invent a denominator
    assert "share count" in cell["award_pct_undefined"]
    assert "pe_undefined" in cell
    # a year with no stored price is unpriced, not "not meaningful"
    assert "pe_undefined" not in row["annual_ratios"][2016]
    assert "current_ratio_undefined" in cell
    # a ratio that no year carries stays blank rather than N/M
    assert "pe3_undefined" not in cell
    assert not any(value is None for value in cell.values())


def test_latest_quarterly_filing_uses_newest_10q_or_6k(monkeypatch):
    class Edgar:
        def submissions(self, cik):
            return {"filings": {"recent": {
                "form": ["10-Q", "8-K", "10-Q/A"],
                "filingDate": ["2026-05-01", "2026-06-01", "2026-08-01"],
                "reportDate": ["2026-03-31", "2026-05-31", "2026-06-30"],
                "accessionNumber": ["0000000001-26-000001", "0000000001-26-000002", "0000000001-26-000003"],
                "primaryDocument": ["q1.htm", "current.htm", "q2.htm"],
            }}}

    monkeypatch.setattr(routes, "_edgar", Edgar())
    filing = routes._latest_quarterly_filing("0000000001")

    assert filing["form"] == "10-Q/A"
    assert filing["filed"] == "2026-08-01"
    assert filing["period"] == "2026-06-30"
    assert filing["url"].endswith("000000000126000003/0000000001-26-000003-index.htm")


def test_company_detail_includes_latest_quarterly_filing(monkeypatch):
    base = {"ticker": "TEST", "cik": "0000000001", "annual_ratios": {}}
    monkeypatch.setattr(routes, "_dashboard_payload", lambda: {"rows": [base]})
    monkeypatch.setattr(routes, "_latest_quarterly_filing", lambda cik: {
        "form": "10-Q", "filed": "2026-08-01", "period": "2026-06-30",
        "accession": "0000000001-26-000003", "document": "testq.htm",
        "url": "https://www.sec.gov/Archives/edgar/data/1/testq-index.htm",
    })

    monkeypatch.setattr(evidence, "EvidenceLoader", lambda conn, edgar: SimpleNamespace(
        load=lambda cik, ticker: (_ for _ in ()).throw(RuntimeError("no cache"))))

    response = TestClient(api.app).get("/company/TEST/dashboard")

    assert response.status_code == 200
    assert response.json()["latest_quarterly_filing"]["form"] == "10-Q"
