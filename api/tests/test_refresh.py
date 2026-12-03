"""Daily refresh scheduling and the evidence that decides which changes are explained."""
from datetime import datetime, time, timezone

import pytest

from screener import refresh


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
    for name in ("companyfacts_0000001800.json", "dimensioned_0000320193.json", "companyfacts_E01772.json", "screener.db"):
        (tmp_path / name).write_text("x")
    before = refresh.evidence_fingerprints(tmp_path)
    (tmp_path / "companyfacts_0000001800.json").write_text("amended")
    (tmp_path / "filing_shares_0000004457.json").write_text("new")
    (tmp_path / "sec-inline" / "current").mkdir(parents=True)
    (tmp_path / "sec-inline" / "current" / "0001561861.json").write_text("{}")
    changed = refresh.changed_issuers(before, refresh.evidence_fingerprints(tmp_path))
    assert changed == {"0000001800", "0000004457", "0001561861"}
    assert refresh.accept_rules(set()) == []
