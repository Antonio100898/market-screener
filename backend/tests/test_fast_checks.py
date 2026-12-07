"""Quick check, gated full run, and the caches and readers that make them fast."""
import ast
import json
from pathlib import Path

import pytest

from screener.checks import gate, quick
from screener.engine import jobs, payload, store, sync, workers
from screener.sources import parsed_cache
from screener.sources.edinet_mapper import build_edinet_companyfacts
from tests.helpers import source_files, store_edinet_archive
from tests.test_edinet_replay import RECORD, retained_report


def _retained_cache(tmp_path):
    cached, archive = retained_report()
    store_edinet_archive(source_files(), RECORD, archive)
    return cached, archive


def _drop_stored_archive(document):
    files = source_files()
    stored = files.filing("edinet_archive", document)
    (files.objects.root / "raw" / "sha256" / stored.sha256[:2] / f"{stored.sha256}.gz").unlink()


# --- parsed EDINET cache -------------------------------------------------------

def test_parse_cache_returns_the_mapping_and_skips_the_second_parse(tmp_path):
    cached, archive = retained_report()
    record = {"docID": "S100Z3O7", "edinetCode": "E00009", "secCode": "13810",
              "docTypeCode": "120", "xbrlFlag": "1", "submitDateTime": "2026-09-24",
              "periodStart": "2025-07-01", "periodEnd": "2026-06-30"}
    calls = []

    def build(record, archive, *, ticker=None):
        calls.append(record["docID"])
        return build_edinet_companyfacts(record, archive, ticker=ticker)

    first = parsed_cache.load_or_build(tmp_path, record, archive, "1381.T", build)
    second = parsed_cache.load_or_build(tmp_path, record, archive, "1381.T", build)
    assert first == second == build_edinet_companyfacts(record, archive, ticker="1381.T")
    assert calls == ["S100Z3O7"]
    # different bytes under the same document id are a different source
    parsed_cache.load_or_build(tmp_path, record, archive + b"\0", "1381.T",
                               lambda *a, **k: {"other": True})
    assert parsed_cache.load_or_build(tmp_path, record, archive + b"\0", "1381.T", build) == {
        "other": True}
    assert calls == ["S100Z3O7"]


def test_parse_cache_drops_entries_written_by_other_mapping_code(tmp_path, monkeypatch):
    stale = tmp_path / "0000000000000000"
    stale.mkdir()
    (stale / "old.pickle").write_bytes(b"x")
    parsed_cache.load_or_build(tmp_path, {}, b"a", None, lambda *a, **k: {"v": 1})
    assert not stale.exists()
    assert (tmp_path / parsed_cache.fingerprint()).is_dir()


def test_fingerprint_moves_with_the_engine_vocabulary_the_mapper_reads(monkeypatch):
    from screener.engine import normalize
    before = parsed_cache._function_text(normalize.debt_evidence_roles, set())
    monkeypatch.setattr(normalize, "_INTEREST_EVIDENCE_TAGS", frozenset({"Other"}))
    assert parsed_cache._function_text(normalize.debt_evidence_roles, set()) != before


def test_fingerprint_covers_every_screener_module_the_mapping_imports():
    root = Path(parsed_cache.__file__).resolve().parents[1]
    covered = {f"screener.{name[:-3].replace('/', '.')}" for name in parsed_cache.PARSER_FILES}
    functions = {(f"screener.{module}", name) for module, name in parsed_cache.PARSER_FUNCTIONS}
    for name in parsed_cache.PARSER_FILES:
        package = "screener." + ".".join(Path(name).parts[:-1]) if "/" in name else "screener"
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        type_only = {id(inner) for node in ast.walk(tree)
                     if isinstance(node, ast.If) and getattr(node.test, "id", "") == "TYPE_CHECKING"
                     for inner in ast.walk(node)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level or id(node) in type_only:
                continue
            base = package.rsplit(".", node.level - 1)[0] if node.level > 1 else package
            target = f"{base}.{node.module}" if node.module else base
            for alias in node.names:
                module = target if node.module else f"{target}.{alias.name}"
                assert (module in covered or (module, alias.name) in functions
                        or module == "screener.sources.parsed_cache"), (name, module, alias.name)


def test_worker_derives_the_same_row_with_a_cold_and_warm_parse_cache(tmp_path):
    cached, archive = _retained_cache(tmp_path)
    plain = sync._derive_evidence(sync.evidence.EvidenceBundle(
        cik="E00009", ticker="1381.T",
        facts=build_edinet_companyfacts(RECORD, archive, ticker="1381.T"),
        dimensioned=None, receipt=None))
    task = ("E00009", "1381.T", None, str(tmp_path))
    assert sync._derive_cached_worker(task)[1] == plain          # cold: parses and stores
    assert list((tmp_path / "edinet-parsed").rglob("*.pickle"))
    assert sync._derive_cached_worker(task)[1] == plain          # warm: reads the parse


# --- payload rows and worker sizing --------------------------------------------

@pytest.mark.parametrize("separators", [(",", ":"), (", ", ": ")])
def test_payload_rows_decode_exactly_what_json_loads_reads(tmp_path, separators):
    rows = [{"ticker": "A", "cik": "1", "x": [1, {"y": "]"}]}, {"ticker": None, "cik": "2"}]
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"generated": "t", "rows": rows}, separators=separators))
    read = payload.PayloadRows(path)
    assert [read.row(i) for i in range(len(read))] == rows
    assert read.tickers == ["A", None] and read.ciks == ["1", "2"]


def test_worker_count_fits_free_memory_and_leaves_cores(monkeypatch):
    monkeypatch.setattr(workers, "current_mb", lambda: 500)
    monkeypatch.setattr(workers.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(workers, "available_mb", lambda: 100_000)
    assert workers.worker_count() == min(
        14, (workers.MEMORY_BUDGET_MB - 500) // workers.WORKER_PEAK_MB)
    monkeypatch.setattr(workers, "available_mb", lambda: 2000)
    assert workers.worker_count() == (2000 - workers.RESERVE_MB) // workers.WORKER_PEAK_MB
    monkeypatch.setattr(workers, "available_mb", lambda: 1000)
    assert workers.worker_count() == 1
    assert workers.worker_count(requested=3) == 3


# --- quick check ---------------------------------------------------------------

def _store_snapshot(conn, cik, ticker, data, industry=None, engine=None):
    conn.execute("INSERT INTO company (cik, ticker, industry) VALUES (?, ?, ?)", (cik, ticker, industry))
    conn.execute("INSERT INTO snapshot (cik, engine_version, computed_at, status, data) "
                 "VALUES (?, ?, 'now', 'ok', ?)",
                 (cik, engine or store.ENGINE_VERSION, json.dumps(data)))


def test_selection_rule_picks_categories_and_flagged_companies(tmp_path):
    conn = store.connect(tmp_path / "s.db")
    _store_snapshot(conn, "0000000001", "BANK", {}, industry="State Commercial Banks")
    _store_snapshot(conn, "0000000002", "INS", {}, industry="Life Insurance")
    _store_snapshot(conn, "0000000003", "BRKR", {}, industry="Insurance Agents, Brokers & Service")
    _store_snapshot(conn, "0000000004", None, {})
    _store_snapshot(conn, "E00009", "1381.T", {"source_reports": [{"scope": "standalone"}]})
    _store_snapshot(conn, "0000000005", "ADR", {
        "receipt": {"ratio": "20"}, "sources": {"total_assets": {"form": "20-F"}},
        "dividend_sources": {"per_share": {"2024": {"split_divisor": 2}}},
        "balance_sheet_date": "2020-12-31"})
    _store_snapshot(conn, "0000000006", "AMD", {})
    log = tmp_path / "regress.log"
    log.write_text("  ttm_eps  —  1 companies\n      AMD      1.0 -> 2.0\n")

    chosen = {c["ticker"] or c["cik"]: c["reasons"]
              for c in quick.select(conn, [log], today=quick.date(2026, 11, 26))}

    assert chosen["BANK"] == ["bank"] and chosen["INS"] == ["insurer"]
    assert "BRKR" not in chosen
    assert chosen["0000000004"] == ["tickerless-deferred"]
    assert chosen["1381.T"] == ["edinet-standalone"]
    assert chosen["ADR"] == ["depositary-receipt", "foreign-annual", "split-dividends",
                             "stale-facts"]
    assert chosen["AMD"] == ["regress-flagged:regress.log"]


def test_quick_check_reports_moved_fields_and_audits_without_writing(tmp_path, capsys):
    _retained_cache(tmp_path)
    conn = store.connect(tmp_path / "s.db")
    _, (status, data) = sync._derive_cached_worker(("E00009", "1381.T", None, str(tmp_path)))
    assert status == "ok"
    data = json.loads(json.dumps(data))
    _store_snapshot(conn, "E00009", "1381.T", {**data, "total_assets": 1.0})
    conn.commit()
    lines = []

    code = quick.run([{"cik": "E00009"}], workers=1, conn=conn, cache_dir=tmp_path,
                     out=lines.append)

    text = "\n".join(lines)
    assert code == 0, text
    assert "1 companies moved" in text and "total_assets  1: E00009 1.0 -> " in text
    assert "1 dashboard rows audited" in text and "0 wrong" in text
    stored = conn.execute("SELECT data FROM snapshot WHERE cik = 'E00009'").fetchone()[0]
    assert json.loads(stored)["total_assets"] == 1.0                      # nothing written


def test_quick_check_fails_when_a_company_cannot_be_recomputed(tmp_path):
    _retained_cache(tmp_path)
    _drop_stored_archive("S100Z3O7")
    conn = store.connect(tmp_path / "s.db")
    lines = []
    assert quick.run([{"cik": "E00009"}], workers=1, conn=conn, cache_dir=tmp_path,
                     out=lines.append) == 1
    assert any("recompute error E00009" in line for line in lines)


# --- gated full run ------------------------------------------------------------

def test_only_accepted_changes_pass_the_regress_gate():
    changes = {"ttm_eps": [["AMD", 1, 2], ["IBM", 3, 4]], "sources.debt.tag": [["X", "a", "b"]]}
    accepted = [{"field": "ttm_eps", "tickers": ["AMD"], "reason": "fix"},
                {"field": "sources.debt", "tickers": "*", "reason": "fix"}]
    assert gate.unexplained(changes, accepted) == {"ttm_eps": [["IBM", 3, 4]]}
    assert gate.unexplained(changes, []) == changes


def _payload(path, tickers):
    path.write_text(json.dumps({"rows": [{"ticker": t, "cik": t} for t in tickers]}))


@pytest.mark.parametrize("audit_exit, replaced", [(0, True), (1, False)])
def test_shipped_payload_changes_only_after_every_gate_passes(
        tmp_path, monkeypatch, audit_exit, replaced):
    shipped, candidate = tmp_path / "dashboard.json", tmp_path / "dashboard.candidate.json"
    _payload(shipped, ["A"])
    monkeypatch.setattr(gate, "DASHBOARD_JSON", shipped)
    monkeypatch.setattr(gate, "CANDIDATE_JSON", candidate)
    real_connect = store.connect
    monkeypatch.setattr(gate.store, "connect", lambda: real_connect(tmp_path / "s.db"))
    running = []
    stages = []

    def stage(name, args, log, timings):
        stages.append(name)
        running.append(jobs.gate_running(real_connect(tmp_path / "s.db")))
        if name == "regress":
            Path(args[args.index("--json") + 1]).write_text(json.dumps({"changes": {}}))
        if name == "export":
            candidate.write_text(json.dumps({"generated": "new", "rows": [{"ticker": "A", "cik": "A"}]}))
        return audit_exit if name == "audit" else 0

    monkeypatch.setattr(gate, "_stage", stage)
    code = gate.run(prices=True, accept=None, report_dir=tmp_path / "r")

    assert stages == ["derive", "regress", "export", "audit"]
    assert code == (0 if replaced else 1)
    assert (json.loads(shipped.read_text()).get("generated") == "new") is replaced
    assert candidate.exists() is not replaced
    # the hourly quote export waits for the gate, and resumes after it
    assert running == [True] * 4
    assert not jobs.gate_running(real_connect(tmp_path / "s.db"))


def test_unexplained_regress_change_or_lost_row_blocks_before_audit(tmp_path, monkeypatch):
    shipped, candidate = tmp_path / "dashboard.json", tmp_path / "dashboard.candidate.json"
    _payload(shipped, ["A", "B"])
    monkeypatch.setattr(gate, "DASHBOARD_JSON", shipped)
    monkeypatch.setattr(gate, "CANDIDATE_JSON", candidate)
    real_connect = store.connect
    monkeypatch.setattr(gate.store, "connect", lambda: real_connect(tmp_path / "s.db"))
    stages = []

    def stage(name, args, log, timings):
        stages.append(name)
        if name == "regress":
            Path(args[args.index("--json") + 1]).write_text(json.dumps({"changes": {}}))
        if name == "export":
            _payload(candidate, ["A"])
        return 0

    monkeypatch.setattr(gate, "_stage", stage)
    assert gate.run(prices=False, accept=None, report_dir=tmp_path / "r") == 1
    assert stages == ["derive", "regress", "export"]
    assert json.loads((tmp_path / "r" / "unexplained.json").read_text()) == {
        "row_removed": [["B", "shipped", None]]}
    assert [r["ticker"] for r in json.loads(shipped.read_text())["rows"]] == ["A", "B"]


def test_hourly_quote_export_waits_while_a_gated_run_is_active(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    database = tmp_path / "schedule.db"
    original_connect = store.connect
    dashboard = tmp_path / "dashboard.json"
    dashboard.write_text('{"rows":[]}', encoding="utf-8")
    monkeypatch.setattr(jobs.sync, "DASHBOARD_JSON", dashboard)
    monkeypatch.setattr(jobs.store, "connect", lambda: original_connect(database))
    monkeypatch.setenv("SCREENER_AUTO_QUOTES", "1")
    started = []
    monkeypatch.setattr(jobs, "start", lambda command: (started.append(command) or True, command))
    now = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)
    conn = original_connect(database)
    store.set_state(conn, jobs.FULL_RUN_STATE, (now - timedelta(hours=1)).isoformat())
    conn.commit()

    assert jobs.run_scheduled_quote_check(now) is False
    assert jobs.run_scheduled_quote_check(now + timedelta(hours=12)) is True   # crashed run
    assert started == ["quotes"]


def test_candidate_export_leaves_the_shipped_payload_and_export_time_alone(
        tmp_path, monkeypatch):
    shipped = tmp_path / "dashboard.json"
    shipped.write_text(json.dumps({"rows": [{"cik": "1", "price_history_warning": {"k": 1}}]}))
    before = shipped.read_bytes()
    states = {}

    class Connection:
        def commit(self):
            pass

    monkeypatch.setattr(sync, "DASHBOARD_JSON", shipped)
    monkeypatch.setattr(sync.store, "needs_recompute", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(sync.store, "dashboard_rows",
                        lambda _conn: [{"cik": "1", "ticker": "ONE", "listed": "y"}])
    monkeypatch.setattr(sync.store, "price_history", lambda *_args: [])
    monkeypatch.setattr(sync.store, "price_basis", lambda *_args: None)
    monkeypatch.setattr(sync.store, "set_state",
                        lambda _conn, key, value: states.__setitem__(key, value))
    candidate = tmp_path / "dashboard.candidate.json"

    sync.export(Connection(), with_prices=False, progress=lambda *_: None, out=candidate)
    assert shipped.read_bytes() == before and "last_export" not in states
    assert [r["ticker"] for r in json.loads(candidate.read_text())["rows"]] == ["ONE"]

    sync.export(Connection(), with_prices=False, progress=lambda *_: None)
    assert "last_export" in states
    assert json.loads(shipped.read_text())["rows"][0]["ticker"] == "ONE"


def test_derive_writes_every_recomputed_snapshot_with_bounded_queue(tmp_path, monkeypatch):
    _retained_cache(tmp_path)

    class LocalEdgar:
        cache_dir = tmp_path

        def __init__(self):
            self.files = source_files()

        def ticker_list(self):
            return {}

    monkeypatch.setattr(sync, "EdgarClient", LocalEdgar)
    conn = store.connect(tmp_path / "s.db")
    _store_snapshot(conn, "E00009", "1381.T", {}, engine=1)
    _store_snapshot(conn, "0000000001", "NOFACTS", {}, engine=1)   # no cached facts
    conn.commit()

    sync.derive(conn, progress=lambda *_: None, workers=1)

    rows = dict(conn.execute("SELECT cik, engine_version FROM snapshot"))
    assert rows["E00009"] == store.ENGINE_VERSION
    data = json.loads(conn.execute("SELECT data FROM snapshot WHERE cik='E00009'").fetchone()[0])
    assert data["total_assets"] == 28461000000
    assert store.needs_recompute(conn, eligible_only=True) == ["0000000001"]
    assert store.needs_recompute(conn, eligible_only=True, every=True) == ["0000000001", "E00009"]


def test_unpriced_run_checks_but_never_ships(tmp_path, monkeypatch):
    shipped, candidate = tmp_path / "dashboard.json", tmp_path / "dashboard.candidate.json"
    _payload(shipped, ["A"])
    before = shipped.read_bytes()
    monkeypatch.setattr(gate, "DASHBOARD_JSON", shipped)
    monkeypatch.setattr(gate, "CANDIDATE_JSON", candidate)
    real_connect = store.connect
    monkeypatch.setattr(gate.store, "connect", lambda: real_connect(tmp_path / "s.db"))

    def stage(name, args, log, timings):
        if name == "regress":
            Path(args[args.index("--json") + 1]).write_text(json.dumps({"changes": {}}))
        if name == "export":
            assert "--no-prices" in args
            _payload(candidate, ["A"])
        return 0

    monkeypatch.setattr(gate, "_stage", stage)
    assert gate.run(prices=False, accept=None, report_dir=tmp_path / "r") == 0
    assert shipped.read_bytes() == before and candidate.exists()


@pytest.mark.parametrize("stale, stages_run", [
    (["A"], ["derive", "regress", "export", "audit"]),
    ([], ["export"]),
])
def test_daily_gate_checks_only_stale_or_dirty_companies(tmp_path, monkeypatch, stale, stages_run):
    shipped, candidate = tmp_path / "dashboard.json", tmp_path / "dashboard.candidate.json"
    _payload(shipped, ["A", "B"])
    monkeypatch.setattr(gate, "DASHBOARD_JSON", shipped)
    monkeypatch.setattr(gate, "CANDIDATE_JSON", candidate)
    real_connect = store.connect
    monkeypatch.setattr(gate.store, "connect", lambda: real_connect(tmp_path / "s.db"))
    monkeypatch.setattr(gate, "stale_tickers", lambda: stale)
    stages = {}

    def stage(name, args, log, timings):
        stages[name] = args
        if name == "regress":
            Path(args[args.index("--json") + 1]).write_text(json.dumps({"changes": {}}))
        if name == "export":
            _payload(candidate, ["A", "B"])
        return 0

    monkeypatch.setattr(gate, "_stage", stage)
    assert gate.run(prices=True, accept=None, report_dir=tmp_path / "r", daily=True) == 0
    assert list(stages) == stages_run
    if stale:
        assert "--every" not in stages["derive"]
        for name in ("regress", "audit"):
            scope = next(arg for arg in stages[name] if arg.startswith("@"))
            assert Path(scope[1:]).read_text().split() == ["--ticker", "A"]
            assert "--all" not in stages[name]
