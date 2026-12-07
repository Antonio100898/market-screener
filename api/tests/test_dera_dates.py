import json
import zipfile

from screener.sources import dera
from helpers import source_files, store_dera_sidecar


def test_dera_periods_start_on_the_first_day_after_the_earlier_month_end():
    assert dera._period("20240630", "1") == ("2024-04-01", "2024-06-30")
    assert dera._period("20240630", "2") == ("2024-01-01", "2024-06-30")
    assert dera._period("20240930", "2") == ("2024-04-01", "2024-09-30")
    assert dera._period("20250228", "1") == ("2024-12-01", "2025-02-28")
    assert dera._period("20240131", "3") == ("2023-05-01", "2024-01-31")
    assert dera._period("20240630", "4") == ("2023-07-01", "2024-06-30")
    assert dera._period("20240331", "0") == (None, "2024-03-31")


def test_dera_entries_state_that_their_end_is_a_month_end(tmp_path):
    archive = tmp_path / "2024q3.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("sub.txt", "adsh\tcik\tform\tfiled\nq-1\t1\t10-Q\t20240805\n")
        z.writestr("num.txt",
                   "adsh\ttag\tversion\tcoreg\tvalue\tddate\tqtrs\tuom\tsegments\n"
                   "q-1\tRevenues\tus-gaap/2024\t\t100\t20240630\t2\tUSD\t\n")
    entry = dera.harvest(archive, {"0000000001"}, frozenset({"Revenues"}))[
        "0000000001"]["facts"]["us-gaap"]["Revenues"]["units"]["USD"][0]
    assert (entry["start"], entry["end"], entry["end_rounded_to_month"]) == (
        "2024-01-01", "2024-06-30", True)


def test_dera_sidecars_written_by_older_code_are_repaired(tmp_path):
    cik = "0000000001"
    old = {"accn": "q-1", "start": "2023-12-31", "end": "2024-06-30", "val": 100.0,
           "segments": ""}
    annual = {"accn": "k-1", "start": "2023-07-01", "end": "2024-06-30", "val": 400.0,
              "segments": ""}
    files = source_files()
    store_dera_sidecar(files, cik, {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [old, annual]}}}}, "quarters": ["2024q3"]})
    entries = dera.load_sidecar(files, cik)["facts"]["us-gaap"]["Revenues"]["units"]["USD"]
    assert [e["start"] for e in entries] == ["2024-01-01", "2023-07-01"]
    assert all(e["end_rounded_to_month"] for e in entries)

    # the corrected entry harvested again is the same fact, not a second one
    fresh = dict(old, start="2024-01-01", end_rounded_to_month=True)
    dera.merge_into_sidecars({cik: {"facts": {"us-gaap": {"Revenues": {"units": {
        "USD": [fresh]}}}}}}, files, dera.Quarter(2024, 4))
    stored = json.loads(files.read(files.latest(dera.SIDECAR_KIND, cik)))
    assert len(stored["facts"]["us-gaap"]["Revenues"]["units"]["USD"]) == 2
