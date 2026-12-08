"""Daily refresh scheduling and the evidence that decides which changes are explained."""
from datetime import datetime, time, timezone

import pytest

from screener.scheduler import refresh


def test_today_run_is_due_from_its_local_time_and_keeps_one_identity():
    at = time(6, 30)
    local = datetime(2026, 12, 2, 6, 29).astimezone()
    assert refresh.occurrences(at, local) == []
    due, = refresh.occurrences(at, local.replace(minute=45))
    again, = refresh.occurrences(at, local.replace(hour=23))
    assert due == again and due.kind == refresh.KIND and due.max_attempts == 1
    assert due.schedule_key == "daily-refresh:v1:2026-12-02" and due.due_at.tzinfo == timezone.utc


def test_first_start_time_becomes_the_daily_time_unless_configured(monkeypatch):
    state = {}
    conn = type("Conn", (), {"commit": lambda self: None})()
    monkeypatch.setattr(refresh.store, "get_state", lambda conn, key: state.get(key))
    monkeypatch.setattr(refresh.store, "set_state", lambda conn, key, value: state.__setitem__(key, value))
    first = datetime(2026, 12, 2, 7, 15).astimezone()
    assert refresh.daily_time(refresh.RefreshSettings(None, None), conn, first) == time(7, 15)
    assert refresh.daily_time(refresh.RefreshSettings(None, None), conn, first.replace(hour=20)) == time(7, 15)
    assert refresh.daily_time(refresh.RefreshSettings(time(5, 0), None), conn, first) == time(5, 0)


@pytest.mark.parametrize("name, value", [("SCREENER_REFRESH_TIME", "25:00"), ("SCREENER_REFRESH_WORKERS", "0")])
def test_invalid_settings_are_rejected(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        refresh.RefreshSettings.from_env()


def test_changed_and_new_retained_files_name_their_issuers(tmp_path):
    from helpers import (source_files, store_company_facts, store_dera_sidecar,
                         store_edinet_archive, store_filing_shares_instance)
    from screener.sources import inline_xbrl
    files = source_files()
    store_company_facts(files, "0000001800", b"x")
    store_dera_sidecar(files, "0000320193", b"x")
    store_edinet_archive(files, {"docID": "S100AAAA", "edinetCode": "E01772",
                                 "submitDateTime": "2026-06-19 09:00"}, b"x")
    # a stored file derive does not read changes nothing
    files.put(b"x", url="https://data.sec.gov/submissions/CIK0000000007.json",
              kind="sec_submissions", company="0000000007")
    before = refresh.evidence_fingerprints(files)
    store_company_facts(files, "0000001800", b"amended")
    files.put(b"y", url="https://data.sec.gov/submissions/CIK0000000007.json",
              kind="sec_submissions", company="0000000007")
    store_filing_shares_instance(files, "0000004457", {"accession": "0000004457-26-000001",
                                 "form": "10-Q", "filed": "2026-10-22"}, "x_htm.xml", b"new")
    inline_xbrl.store_current_manifest(files, "0001561861", {})
    changed = refresh.changed_issuers(before, refresh.evidence_fingerprints(files))
    assert changed == {"0000001800", "0000004457", "0001561861"}
    assert refresh.accept_rules(set()) == []


@pytest.mark.parametrize("fails", [False, True])
def test_ingest_refreshes_the_rates_of_the_stored_currencies_and_a_failure_only_warns(tmp_path, monkeypatch, fails):
    import json
    from datetime import date
    from screener.engine import store
    conn = store.connect(tmp_path / "s.db")
    for cik, data in (("1", {"reporting_currency": "ILS", "quote_currency": "USD"}), ("2", {"currency": "JPY"}),
                      ("3", None)):
        conn.execute("INSERT INTO snapshot VALUES (?, 1, 'now', 'ok', ?)", (cik, data and json.dumps(data)))
    conn.commit()
    conn.close()
    calls = []

    def download(files, currencies, log):
        calls.append(currencies)
        if fails:
            raise OSError("stored rates unreadable")
        log("Federal Reserve H.10 exchange rates stored")
        return ["Yahoo ILS exchange rates were not refreshed: yahoo down"]

    monkeypatch.setattr(refresh.fx_rates, "download", download)
    monkeypatch.delenv("EDINET_API_KEY", raising=False)
    steps = refresh.Steps(sqlite_path=tmp_path / "s.db", cache_dir=tmp_path, workers=None)
    monkeypatch.setattr(steps, "_run", lambda *a: None)
    monkeypatch.setattr(steps, "_foreign_without_inline", lambda: [])
    warnings = steps.ingest(date(2026, 12, 6), date(2026, 12, 7), tmp_path)
    assert calls == [{"ILS", "USD", "JPY"}]
    log = (tmp_path / "ingest.log").read_text()
    if fails:
        assert warnings[-1] == "Exchange rates were not refreshed: stored rates unreadable"
        assert "stored rates unreadable" in log
    else:
        assert warnings[-1] == "Yahoo ILS exchange rates were not refreshed: yahoo down"
        assert "H.10 exchange rates stored" in log
