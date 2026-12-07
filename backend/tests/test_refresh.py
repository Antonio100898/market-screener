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
