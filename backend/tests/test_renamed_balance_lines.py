def test_a_renamed_investment_line_continues_only_on_the_filings_own_proof():
    from screener.engine.normalize import _with_renamed_balance_lines
    accn = "0000000001-26-000001"
    gaap = {
        "MarketableSecuritiesCurrent": {"units": {"USD": [
            {"end": "2025-01-26", "val": 34621, "accn": "0000000001-25-000001", "form": "10-K"}]}},
        "Assets": {"units": {"USD": [
            {"end": "2026-01-25", "val": 9, "accn": accn, "form": "10-K"},
            {"end": "2025-01-26", "val": 8, "accn": accn, "form": "10-K"}]}},
    }

    def sidecar(prior):
        return {"facts": {f"ext:{accn}": {"MarketableSecuritiesAndOther": {"units": {"USD": [
            {"end": "2026-01-31", "val": 51951, "accn": accn, "form": "10-K", "segments": ""},
            {"end": "2025-01-31", "val": prior, "accn": accn, "form": "10-K", "segments": ""},
        ]}}}}}

    renamed = _with_renamed_balance_lines(gaap, sidecar(34621))
    added = [e for e in renamed["MarketableSecuritiesCurrent"]["units"]["USD"]
             if e["end"] == "2026-01-25"]
    assert [e["val"] for e in added] == [51951]
    assert added[0]["_source_tag"] == "MarketableSecuritiesAndOther"
    # a prior-year value that differs from the standard line proves nothing
    assert _with_renamed_balance_lines(gaap, sidecar(34620)) is gaap
