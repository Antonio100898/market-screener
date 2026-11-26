"""The independent payload checker must compare like dates and shown precision."""

import json
from datetime import date
from decimal import Decimal

from screener import audit, coverage
import pytest


def physical_views(printed, tagged, headings, unit="USD"):
    """Statement fixtures include the physical evidence required by callers."""
    rows = [(label, None, values) for label, values in printed]
    rows += [(concept, concept, values) for concept, values in tagged.items()]
    body = ''.join('<tr><td>' + (f'<a href="defref_{concept}">{label}</a>' if concept else label)
                   + '</td>' + ''.join(f'<td>{"" if value is None else value}</td>' for value in values)
                   + '</tr>' for label, concept, values in rows)
    document = '<table><tr><th>' + unit + '</th>' + ''.join(
        f'<th>12 Months Ended {heading.isoformat()}</th>' for heading in headings) + '</tr>' + body + '</table>'
    parsed = audit.statements.read(document)
    return (audit.statements.lines(parsed), audit.statements.elements(parsed)), list(range(len(headings))), headings, None


def test_caption_never_flips_a_printed_sign_and_numeric_tolerance_is_unchanged():
    assert not audit._agrees(-10, 10, "Net loss")
    assert not audit._agrees(10, -10, "Net income")
    assert audit._agrees(10, 10, "Net loss")
    assert audit._agrees(-10, -10, "Net income")
    assert audit._agrees(100, 100.5, "Income")
    assert not audit._agrees(100, 102, "Income")


def test_native_accession_qualified_qname_resolves_exact_namespace_across_callers():
    namespace = "ext:0001193125-26-103635"
    tag = "DepreciationAndAmortizationOfPropertyPlantAndEquipmentAndComputerPrograms"
    source = {"tag": f"{namespace}:{tag}", "accn": "0001193125-26-103635",
              "end": "2025-12-31", "unit": "USD"}
    facts = {"facts": {namespace: {tag: {"units": {"USD": [
        {"val": 1695000, "accn": source["accn"], "end": source["end"]}], "EUR": [
        {"val": 1000000, "accn": source["accn"], "end": source["end"]}]}}},
        "ext": {tag: {"units": {"USD": [{"val": 99, "accn": source["accn"], "end": source["end"]}]}}}}}
    assert audit._source_qname(source["tag"]) == (namespace, tag)
    assert audit._source_qname("Assets") == ("us-gaap", "Assets")
    assert audit._fact_in_filing(facts, source) == 1695000
    assert audit._source_values(facts, source) == [1695000]
    assert audit._at_period_end(facts, source["tag"], source["end"]) == 1695000
    assert audit._same_concept_in_another_filed_unit(facts, source, 1695000, [1000000])
    assert audit._source_values(facts, {**source, "tag": "ext:unknown:" + tag}) == []


def test_native_qname_historical_lookup_requires_supplied_exact_context():
    namespace = 'ext:0001193125-26-103635'
    source = {'tag': namespace + ':OperatingIncome', 'accn': 'current', 'end': '2025-12-31'}
    facts = {'facts': {namespace: {'OperatingIncome': {'units': {'USD': [
        {'val': 123, 'accn': 'retained-annual', 'start': '2024-01-01', 'end': '2024-12-31', 'form': '10-K', 'filed': '2025-03-01'}]}}},
        'ext': {'OperatingIncome': {'units': {'USD': [
        {'val': 123, 'accn': 'wrong-namespace', 'start': '2024-01-01', 'end': '2024-12-31', 'form': '10-K', 'filed': '2026-03-01'}]}}}}}
    exact = {**source, 'accn': 'retained-annual', 'end': '2024-12-31', 'start': '2024-01-01', 'unit': 'USD'}
    assert audit._source_values(facts, exact) == [123]
    assert audit._source_values(facts, {**exact, 'tag': 'ext:unknown:OperatingIncome'}) == []


def test_statement_is_parsed_once_and_sparse_cell_does_not_become_next_year(monkeypatch):
    calls = []
    owner = audit.statements.read
    def parse_once(document):
        calls.append(document)
        return owner(document)
    monkeypatch.setattr(audit.statements, "read", parse_once)
    class Edgar:
        def _get_text(self, url):
            if url.endswith("FilingSummary.xml"):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Balance Sheets</ShortName></Report></Reports>'
            return '''<table><tr><th>USD ($)</th><th>Dec. 31, 2025</th><th>Dec. 31, 2024</th></tr>
              <tr><td>Total assets</td><td></td><td>12</td></tr>
              <tr><td>Cash</td><td>3</td><td></td></tr></table>'''
    row = {"cik": "123", "sources": {"total_assets": {"accn": "a", "end": "2025-12-31"}}}
    (printed, _), matching, _, why = audit._read_statement(row, Edgar(), "balance_sheet")
    # Compatibility projections receive the same parsed value; only one string is parsed.
    assert sum(isinstance(value, str) for value in calls) == 1
    assert matching == [0] and why is None
    assert audit.statements.value_for(printed, "Total assets", column=0) is None
    assert audit.statements.value_for(printed, "Total assets", column=1)[1] == 12


def test_undated_statement_is_unavailable_instead_of_assuming_column_zero():
    class Edgar:
        def _get_text(self, url):
            if url.endswith("FilingSummary.xml"):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Balance Sheets</ShortName></Report></Reports>'
            return '<table><tr><td>Total assets</td><td>12</td></tr></table>'
    row = {"cik": "123", "total_assets": 12, "sources": {"total_assets": {"accn": "a", "end": "2025-12-31"}}}
    (printed, _), matching, _, why = audit._read_statement(row, Edgar(), "balance_sheet")
    assert printed is None and matching is None
    assert 'not among the identifiable printed table periods' in why
    assert audit.against_filing(row, Edgar())[0][0] == 'FILING?'


@pytest.mark.parametrize('end', [None, '', 'not-a-period'])
def test_unknown_source_period_is_unavailable_before_any_statement_fetch(end):
    class Edgar:
        def _get_text(self, url):
            raise AssertionError('Missing source period cannot select a statement context')
    row = {'cik': '123', 'total_assets': 12,
           'sources': {'total_assets': {'accn': 'a', 'end': end}}}
    (printed, _), matching, _, why = audit._read_statement(row, Edgar(), 'balance_sheet')
    assert printed is None and matching is None
    assert why == 'no identifiable source period for the statement'
    assert audit.against_filing(row, Edgar())[0][0] == 'FILING?'


def test_unknown_printed_column_never_overrides_exact_known_source_period():
    class Edgar:
        def _get_text(self, url):
            if url.endswith('FilingSummary.xml'):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Balance Sheets</ShortName></Report></Reports>'
            return '''<table><tr><th>USD ($)</th><th>Unknown</th><th>Dec. 31, 2024</th></tr>
              <tr><td>Total assets</td><td>12</td><td>10</td></tr></table>'''
    row = {'cik': '123', 'total_assets': 12,
           'sources': {'total_assets': {'accn': 'a', 'end': '2025-12-31'}}}
    (printed, _), matching, _, why = audit._read_statement(row, Edgar(), 'balance_sheet')
    assert printed is None and matching is None and 'not among the identifiable printed table periods' in why
    assert audit.against_filing(row, Edgar())[0][0] == 'FILING?'


def test_table_candidates_cannot_borrow_an_amount_from_another_printed_period():
    class Edgar:
        def _get_text(self, url):
            if url.endswith('FilingSummary.xml'):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Balance Sheets</ShortName></Report></Reports>'
            return '''<table><tr><th>USD ($)</th><th>Dec. 31, 2025</th></tr>
            <tr><td><a onclick="defref_us-gaap_Assets">Total assets</a></td><td>7</td></tr></table>
            <table><tr><th>USD ($)</th><th>Dec. 31, 2024</th></tr>
            <tr><td><a onclick="defref_us-gaap_Assets">Total assets</a></td><td>9</td></tr></table>'''
    row = {'cik': '123', 'total_assets': 9,
           'sources': {'total_assets': {'tag': 'us-gaap:Assets', 'accn': 'a', 'end': '2025-12-31', 'unit': 'USD'}}}
    result = audit.against_filing(row, Edgar())
    assert result[0][0] == 'FILING' and result[0][3] == 7


def test_same_table_two_years_keeps_exact_period_positive_control():
    class Edgar:
        def _get_text(self, url):
            if url.endswith('FilingSummary.xml'):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Balance Sheets</ShortName></Report></Reports>'
            return '''<table><tr><th>USD ($)</th><th>Dec. 31, 2025</th><th>Dec. 31, 2024</th></tr>
            <tr><td><a onclick="defref_us-gaap_Assets">Total assets</a></td><td>7</td><td>9</td></tr></table>'''
    row = {'cik': '123', 'total_assets': 7,
           'sources': {'total_assets': {'tag': 'us-gaap:Assets', 'accn': 'a', 'end': '2025-12-31', 'unit': 'USD'}}}
    assert audit.against_filing(row, Edgar())[0][0] == 'FILING-OK'


def test_multiple_eligible_tables_need_a_table_witness_even_if_amount_matches():
    class Edgar:
        def _get_text(self, url):
            if url.endswith('FilingSummary.xml'):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Balance Sheets</ShortName></Report></Reports>'
            return '''<table><tr><th>USD ($)</th><th>Dec. 31, 2025</th></tr>
            <tr><td>Total assets</td><td>7</td></tr></table>
            <table><tr><th>USD ($)</th><th>Dec. 31, 2025</th></tr>
            <tr><td>Total assets</td><td>9</td></tr></table>'''
    row = {'cik': '123', 'total_assets': 9,
           'sources': {'total_assets': {'accn': 'a', 'end': '2025-12-31'}}}
    result = audit.against_filing(row, Edgar())
    assert result[0][0] == 'FILING?' and 'multiple printed tables' in result[0][4]


def test_printed_cashflow_outflow_keeps_existing_definition_owned_convention():
    class Edgar:
        def _get_text(self, url):
            if url.endswith("FilingSummary.xml"):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Statements of Cash Flows</ShortName></Report></Reports>'
            return '''<table><tr><th>USD ($) $ in Thousands</th><th>12 Months Ended Dec. 31, 2025</th></tr>
              <tr><td><a onclick="defref_us-gaap_NetCashProvidedByUsedInOperatingActivities">Cash from operations</a></td><td>10</td></tr>
              <tr><td><a onclick="defref_us-gaap_PaymentsToAcquirePropertyPlantAndEquipment">Capital payments</a></td><td>(2)</td></tr></table>'''
    row = {"cik": "123", "sources": {"eps": {"accn": "a", "end": "2025-12-31"}},
           "annual_ratios": {"2025": {"end": "2025-12-31"}},
           "owner_earnings": {"fiscal_year": 2025, "components": [
               ["operating cash flow", 10000], ["- total capital expenditure", -2000]],
               "sources": {key: {"accn": "a", "end": "2025-12-31", "start": "2025-01-01", "unit": "USD", "tag": tag}
                           for key, tag in [("operating_cash_flow", "us-gaap:NetCashProvidedByUsedInOperatingActivities"),
                                            ("total_capex", "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment")]}}}
    result = audit.against_cash_flow(row, Edgar())
    assert len(result) == 2 and all(check[0] == 'FILING-OK' for check in result)


@pytest.mark.parametrize('shown', [0.2, 2.07, 0.3])
def test_receipt_with_two_explicit_same_period_units_cannot_choose_by_value(shown):
    class Edgar:
        def _get_text(self, url):
            if url.endswith("FilingSummary.xml"):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Statements of Income</ShortName></Report></Reports>'
            return '''<table><tr><th>Income</th><th>Dec. 31, 2025 CNY (¥)</th><th>Dec. 31, 2025 USD ($)</th></tr>
              <tr><td><a onclick="defref_us-gaap_EarningsPerShareDiluted">Diluted</a></td><td>¥ 2.07</td><td>$ .3</td></tr></table>'''
    row = {"cik": "123", "sources": {"eps": {"tag": "us-gaap:EarningsPerShareDiluted", "form": "20-F", "accn": "a", "end": "2025-12-31"}},
           "receipt": {"ratio": 2 / 3}, "annual_eps": {"2025": shown}, "annual_ratios": {"2025": {"end": "2025-12-31"}}}
    result = audit.against_income(row, Edgar())
    assert len(result) == 1 and result[0][:4] == ('FILING?', 'FY2025 eps', shown, None)
    assert 'CNY, USD' in result[0][4] and 'no exact selected-unit/basis witness' in result[0][4]


@pytest.mark.parametrize('printed,shown', [('.3', .6), ('(.3)', -.6)])
def test_single_explicit_unit_receipt_disclosure_keeps_positive_and_negative_sign(printed, shown):
    class Edgar:
        def _get_text(self, url):
            if url.endswith("FilingSummary.xml"):
                return '<Reports><Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Statements of Income</ShortName></Report></Reports>'
            return f'''<table><tr><th>Income USD ($)</th><th>12 Months Ended Dec. 31, 2025</th></tr>
              <tr><td><a onclick="defref_us-gaap_EarningsPerShareDiluted">Diluted</a></td><td>{printed}</td></tr></table>'''
    row = {"cik": "123", "sources": {"eps": {"tag": "us-gaap:EarningsPerShareDiluted", "form": "20-F", "accn": "a", "end": "2025-12-31", "start": "2025-01-01", "unit": "USD/shares"}},
           "receipt": {"ratio": 2}, "annual_eps": {"2025": shown}, "annual_ratios": {"2025": {"end": "2025-12-31"}}}
    result = audit.against_income(row, Edgar())
    assert len(result) == 1 and result[0][0] == 'FILING?' and 'per receipt' in result[0][4]
    assert result[0][3] == shown / 2


def test_filing_audit_opens_exact_incorporated_source_not_annual_wrapper(monkeypatch):
    requested = []

    class Edgar:
        def _get_text(self, url):
            requested.append(url)
            return "statement"

    monkeypatch.setattr(audit.statements, "find", lambda summary, kind: "R1.htm")
    monkeypatch.setattr(audit.statements, "lines", lambda document: [("Assets", [10])])
    monkeypatch.setattr(audit.statements, "columns", lambda document: [date(2025, 12, 31)])
    monkeypatch.setattr(audit.statements, "elements", lambda document: {})
    row = {
        "cik": "0000000123",
        "sources": {"total_assets": {
            "accn": "0000000123-26-000009",
            "annual_accn": "0000000123-26-000010",
            "end": "2025-12-31",
        }},
    }

    audit._read_statement(row, Edgar(), "balance_sheet")

    assert requested
    assert all("000000012326000009" in url for url in requested)
    assert all("000000012326000010" not in url for url in requested)


def test_audit_cli_can_validate_a_candidate_without_replacing_the_ui_payload(
        tmp_path, monkeypatch):
    dashboard = tmp_path / "candidate.json"
    candidate_rows = [{"ticker": "TEST"}, {"ticker": "OTHER"}]
    dashboard.write_text(json.dumps({"rows": candidate_rows}), encoding="utf-8")
    seen = {}

    class FakeEdgar:
        cache_dir = tmp_path

    def fake_audit(rows, cache_dir, quiet, edgar, workers):
        seen.update(rows=list(rows), cache_dir=cache_dir, quiet=quiet, edgar=edgar)
        return {"totals": {
            "sourced_ok": 0, "sourced_bad": 0, "derived_ok": 0,
            "derived_bad": 0, "mixed_dates": 0, "filing_ok": 0,
            "filing_bad": 0, "filing_unknown": 0, "unchecked": 0,
        }, "problems": []}

    monkeypatch.setattr(audit, "EdgarClient", FakeEdgar)
    monkeypatch.setattr(audit, "audit", fake_audit)

    assert audit.main(["--dashboard", str(dashboard), "--all", "--quiet"]) == 0
    assert seen["rows"] == candidate_rows
    assert seen["cache_dir"] == tmp_path


def test_dimensioned_share_source_is_checked_against_the_exact_dera_class(tmp_path):
    cik = "0000000001"
    tag = "WeightedAverageNumberOfDilutedSharesOutstanding"
    base = {
        "end": "2025-12-31", "accn": "test-2025", "form": "10-K",
        "filed": "2026-02-01", "start": "2025-01-01",
    }
    (tmp_path / f"companyfacts_{cik}.json").write_text(json.dumps({
        "facts": {"us-gaap": {tag: {"units": {"shares": [
            {**base, "val": 1_500_000},
        ]}}}},
    }), encoding="utf-8")
    (tmp_path / f"dimensioned_{cik}.json").write_text(json.dumps({
        "facts": {"us-gaap": {tag: {"units": {"shares": [
            {**base, "val": 1_500_000,
             "segments": "ClassOfStock=CommonClassA;"},
            {**base, "val": 10_000_000,
             "segments": "ClassOfStock=CommonClassB;"},
        ]}}}},
    }), encoding="utf-8")
    row = {
        "cik": cik, "ticker": "CLASS-B", "shares": 10_000_000,
        "sources": {"shares": {
            "tag": f"us-gaap:{tag}", "accn": "test-2025",
            "form": "10-K", "start": "2025-01-01", "end": "2025-12-31",
            "segments": "ClassOfStock=CommonClassB;",
        }},
    }

    result = audit.audit([row], tmp_path, quiet=True)

    assert result["totals"]["sourced_ok"] == 1
    assert result["totals"]["sourced_bad"] == 0
    assert result["totals"]["unchecked"] == 0


def test_payload_audit_allows_one_fact_on_both_sides_of_a_ratio(
        tmp_path, monkeypatch):
    payload = {"rows": [{
        "ticker": "LEASE",
        "sources": {"fixed_charge_coverage": {
            "tag": (
                "(us-gaap:OperatingIncomeLoss + us-gaap:OperatingLeaseCost) / "
                "(us-gaap:InterestExpense + us-gaap:OperatingLeaseCost)"),
        }},
    }, {
        "ticker": "DOUBLE",
        "sources": {"bad_sum": {
            "tag": "us-gaap:Cash + us-gaap:Cash",
        }},
    }, {
        "ticker": "RECONCILED",
        "sources": {"operating_income": {
            "tag": (
                "us-gaap:GrossProfit - us-gaap:OperatingExpenses; reconciled "
                "with us-gaap:NonoperatingIncomeExpense to "
                "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxes"),
            "concept": "Operating income (derived and reconciled to pretax income)",
            "components": [
                {"tag": "us-gaap:GrossProfit"},
                {"tag": "us-gaap:OperatingExpenses"},
                {"tag": "us-gaap:NonoperatingIncomeExpense"},
                {"tag": "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxes"},
                {"tag": "us-gaap:OperatingIncomeLoss"},
            ],
        }},
    }, {
        "ticker": "ADAPTER",
        "sources": {"total_liabilities": {
            "tag": (
                "adidas-workbook:Total liabilities and equity - "
                "adidas-workbook:Total equity"),
            "components": [
                {"tag": "adidas-workbook:Total liabilities and equity"},
                {"tag": "adidas-workbook:Total equity"},
            ],
        }},
    }]}
    dashboard = tmp_path / "dashboard.json"
    dashboard.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(coverage, "DASHBOARD", dashboard)

    problems = coverage.audit_payload()

    assert not any(problem.startswith("LEASE:") for problem in problems)
    assert not any(problem.startswith("RECONCILED:") for problem in problems)
    assert not any(problem.startswith("ADAPTER:") for problem in problems)
    assert "DOUBLE: bad_sum counts Cash twice" in problems


def test_income_audit_does_not_compare_one_share_class_with_another(monkeypatch):
    row = {
        "cik": "0001067983",
        "ticker": "BRK-B",
        "annual_eps": {"2025": 31.04},
        "annual_ratios": {"2025": {"end": "2025-12-31"}},
        "sources": {"eps": {
            "tag": "us-gaap:EarningsPerShareBasic",
            "form": "10-K",
            "accn": "brk-2025",
            "end": "2025-12-31",
            "segments": "ClassOfStock=EquivalentClassB;",
        }},
    }
    row["sources"]["eps"].update(start="2025-01-01", unit="USD/shares")
    printed = [("Basic earnings per share — Class A", [Decimal("46563")])]
    tagged = {"us-gaap_EarningsPerShareBasic": [Decimal("46563")]}
    monkeypatch.setattr(
        audit,
        "_read_statement",
        lambda *_: physical_views(printed, tagged, [date(2025, 12, 31)]),
    )

    result = audit.against_income(row, object())

    assert result == [("FILING?", "FY2025 eps", 31.04, None,
                       "selected class/dimension has no exact printed context witness")]


def test_income_audit_rebuilds_reconciled_operating_income(monkeypatch):
    row = {
        "cik": "0000320187",
        "ticker": "NKE",
        "annual_operating_income": {"2026": 3_797.0},
        "annual_ratios": {"2026": {"end": "2026-05-31"}},
        "sources": {
            "eps": {
                "tag": "us-gaap:EarningsPerShareDiluted", "form": "10-K",
                "accn": "nke-2026", "end": "2026-05-31",
            },
            "operating_income": {
                "concept": (
                    "Operating income (derived and reconciled to pretax income; "
                    "direct comparative had an exact 1000x presentation-scale "
                    "contradiction)"),
                "tag": "derived expression",
                "components": [
                    {"tag": "us-gaap:GrossProfit"},
                    {"tag": "us-gaap:SellingGeneralAndAdministrativeExpense"},
                    {"tag": ("us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxes"
                             "ExtraordinaryItemsNoncontrollingInterest")},
                    {"tag": "us-gaap:InterestIncomeExpenseNonoperatingNet"},
                    {"tag": "us-gaap:OtherNonoperatingIncomeExpense"},
                    # The contradictory direct fact stays in provenance for audit
                    # visibility; statement arithmetic, not this bad value, wins.
                    {"tag": "us-gaap:OperatingIncomeLoss"},
                ],
            },
        },
    }
    tagged = {
        "us-gaap_GrossProfit": [Decimal("19911")],
        "us-gaap_SellingGeneralAndAdministrativeExpense": [Decimal("16114")],
        "us-gaap_IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": [Decimal("3900")],
        # The rendered expense rows show income in parentheses even though the
        # source facts used by the extraction reconciliation are positive income.
        "us-gaap_InterestIncomeExpenseNonoperatingNet": [Decimal("-50")],
        "us-gaap_OtherNonoperatingIncomeExpense": [Decimal("-53")],
        "us-gaap_OperatingIncomeLoss": [Decimal("3.797")],
    }
    selected = row["sources"]["operating_income"]
    selected.update(accn="nke-2026", end="2026-05-31", start="2025-06-01", unit="USD")
    for component in selected["components"]:
        component.update(accn="nke-2026", end="2026-05-31", start="2025-06-01", unit="USD")
    monkeypatch.setattr(
        audit,
        "_read_statement",
        lambda *_: physical_views([], tagged, [date(2026, 5, 31)]),
    )

    result = audit.against_income(row, object())

    assert result == [("FILING-OK", "FY2026 operating_income", 3_797.0,
                       3_797.0, None)]


def test_income_audit_rebuilds_jnj_inverse_operating_bridge(monkeypatch):
    row = {
        "cik": "0000200406",
        "ticker": "JNJ",
        "annual_operating_income": {"2025": 25_287.0},
        "annual_ratios": {"2025": {"end": "2025-12-28"}},
        "sources": {
            "eps": {
                "tag": "us-gaap:EarningsPerShareDiluted", "form": "10-K",
                "accn": "jnj-2025", "end": "2025-12-28",
            },
            "operating_income": {
                "concept": (
                    "Operating income (derived and reconciled from pretax less "
                    "complete nonoperating lines)"),
                "tag": "derived expression",
                "components": [
                    {"tag": "us-gaap:GrossProfit"},
                    {"tag": "us-gaap:SellingGeneralAndAdministrativeExpense"},
                    {"tag": (
                        "us-gaap:ResearchAndDevelopmentExpenseExcludingAcquired"
                        "InProcessCost")},
                    {"tag": "us-gaap:RestructuringCharges"},
                    {"tag": (
                        "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxes"
                        "ExtraordinaryItemsNoncontrollingInterest")},
                    {"tag": "us-gaap:InvestmentIncomeInterest"},
                    {"tag": "us-gaap:InterestExpenseNonoperating"},
                    {"tag": "us-gaap:OtherNonoperatingIncomeExpense"},
                ],
            },
        },
    }
    tagged = {
        "us-gaap_GrossProfit": [Decimal("63937")],
        "us-gaap_SellingGeneralAndAdministrativeExpense": [Decimal("23676")],
        "us-gaap_ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost": [
            Decimal("14665")],
        "us-gaap_RestructuringCharges": [Decimal("228")],
        "us-gaap_IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": [Decimal("32581")],
        "us-gaap_InvestmentIncomeInterest": [Decimal("-1056")],
        "us-gaap_InterestExpenseNonoperating": [Decimal("971")],
        "us-gaap_OtherNonoperatingIncomeExpense": [Decimal("-7209")],
    }
    selected = row["sources"]["operating_income"]
    selected.update(accn="jnj-2025", end="2025-12-28", start="2024-12-29", unit="USD")
    for component in selected["components"]:
        component.update(accn="jnj-2025", end="2025-12-28", start="2024-12-29", unit="USD")
    monkeypatch.setattr(
        audit,
        "_read_statement",
        lambda *_: physical_views([], tagged, [date(2025, 12, 28)]),
    )

    result = audit.against_income(row, object())

    assert result == [("FILING-OK", "FY2025 operating_income", 25_287.0,
                       25_287.0, None)]


def test_income_audit_withholds_fresh_start_sum_without_selected_interval(monkeypatch):
    row = {
        "cik": "0001498710", "ticker": "FLYYQ",
        "annual_net_income": {"2025": -2_760_453_000.0},
        "annual_ratios": {"2025": {"end": "2025-12-31"}},
        "sources": {
            "eps": {
                "tag": "us-gaap:EarningsPerShareDiluted", "form": "10-K",
                "accn": "flyy-2025", "end": "2024-12-31",
            },
            "net_income": {
                "tag": "us-gaap:NetIncomeLoss", "form": "10-K/A",
                "accn": "flyy-2025a", "end": "2025-12-31",
            },
        },
    }
    printed = [("Net income (loss)", [
        Decimal("72216000"), Decimal("-2832669000"),
        Decimal("-1229495000"),
    ])]
    headings = [date(2025, 3, 12), date(2025, 12, 31),
                date(2024, 12, 31)]
    monkeypatch.setattr(
        audit, "_read_statement",
        lambda *_: ((printed, {}), [1], headings, None),
    )

    result = audit.against_income(row, object())

    assert result == [("FILING?", "FY2025 net_income", -2_760_453_000.0,
                       None, "no exact selected source duration")]


def test_balance_audit_reads_each_fields_own_source_accession(monkeypatch):
    row = {
        "cik": "1", "ticker": "TEST", "intangibles": 399.0,
        "sources": {
            "total_assets": {"tag": "us-gaap:Assets", "accn": "later-q",
                             "end": "2026-06-30"},
            "intangibles": {
                "tag": "us-gaap:IntangibleAssetsNetExcludingGoodwill",
                "accn": "source-k", "end": "2025-12-31",
            },
        },
    }
    for selected in row["sources"].values():
        selected["unit"] = "USD"
    calls = []

    def read(_row, _edgar, _kind, source_override=None):
        accn = (source_override or row["sources"]["total_assets"])["accn"]
        calls.append(accn)
        if accn == "source-k":
            return physical_views([], {"us-gaap_IntangibleAssetsNetExcludingGoodwill": [Decimal("399")]}, [date(2025, 12, 31)])
        return physical_views([], {"us-gaap_IntangibleAssetsNetExcludingGoodwill": [Decimal("242")]}, [date(2026, 6, 30)])

    monkeypatch.setattr(audit, "_read_statement", read)

    result = audit.against_filing(row, object())

    assert result == [("FILING-OK", "intangibles", 399.0, 399.0,
                       "printed as 'us-gaap_IntangibleAssetsNetExcludingGoodwill'")]
    assert calls == ["later-q", "source-k"]


def test_balance_audit_uses_visible_row_when_element_link_misses_a_column(
        monkeypatch):
    row = {
        "cik": "1", "ticker": "TEST", "intangibles": 121_590.0,
        "sources": {
            "total_assets": {"tag": "us-gaap:Assets", "accn": "k25",
                             "end": "2025-09-30"},
            "intangibles": {"tag": "us-gaap:OtherIntangibleAssetsNet",
                            "accn": "k25", "end": "2025-09-30"},
        },
    }
    for selected in row["sources"].values():
        selected["unit"] = "USD"
    monkeypatch.setattr(
        audit, "_read_statement",
        lambda *_: physical_views([("Other intangible assets, net", [Decimal("121590"), Decimal("126913")])], {"us-gaap_OtherIntangibleAssetsNet": [None, Decimal("126913")]}, [date(2025, 9, 30), date(2024, 9, 30)]),
    )

    result = audit.against_filing(row, object())

    assert result[0][:4] == ("FILING-OK", "intangibles", 121_590.0, 121_590.0)


def test_income_audit_distinguishes_dual_currency_facts(monkeypatch):
    source = {
        "tag": "us-gaap:GrossProfit", "form": "20-F", "accn": "foreign-k",
        "start": "2025-01-01", "end": "2025-12-31",
    }
    source["unit"] = "USD"
    row = {
        "cik": "1", "ticker": "TEST",
        "annual_gross_profit": {"2025": 100.0},
        "annual_ratios": {"2025": {"end": "2025-12-31"}},
        "sources": {"eps": source, "gross_profit": source},
    }
    facts = {"facts": {"us-gaap": {"GrossProfit": {"units": {
        "USD": [{"start": "2025-01-01", "end": "2025-12-31",
                 "val": 100, "accn": "foreign-k"}],
        "CNY": [{"start": "2025-01-01", "end": "2025-12-31",
                 "val": 700, "accn": "foreign-k"}],
    }}}}}
    monkeypatch.setattr(
        audit, "_read_statement",
        lambda *_: physical_views([], {"us-gaap_GrossProfit": [Decimal("700")]}, [date(2025, 12, 31)], unit="CNY"),
    )

    result = audit.against_income(row, object(), facts)

    assert result == [("FILING?", "FY2025 gross_profit", 100.0, None, "no matching line")]


def test_income_audit_accepts_annual_value_in_duplicate_end_date_column(
        monkeypatch):
    """A 10-K can render the latest quarter and full year under one end date."""
    source = {
        "tag": "us-gaap:GrossProfit", "form": "10-K", "accn": "annual-k",
        "end": "2025-12-31",
    }
    source.update(start="2025-01-01", unit="USD")
    row = {
        "cik": "1", "ticker": "TEST",
        "annual_gross_profit": {"2025": 100.0},
        "annual_ratios": {"2025": {"end": "2025-12-31"}},
        "sources": {"eps": source, "gross_profit": source},
    }
    monkeypatch.setattr(
        audit, "_read_statement",
        lambda *_: physical_views([("Gross profit", [Decimal("25"), Decimal("100")])], {"us-gaap_GrossProfit": [Decimal("25"), Decimal("100")]}, [date(2025, 12, 31), date(2025, 12, 31)]),
    )

    assert audit.against_income(row, object()) == [
        ("FILING-OK", "FY2025 gross_profit", 100.0, 100.0, None)]


def test_cash_flow_audit_ignores_empty_tagged_comparative_cell(monkeypatch):
    row = {
        "cik": "1", "ticker": "TEST",
        "annual_ratios": {"2025": {"end": "2025-12-31"}},
        "owner_earnings": {
            "fiscal_year": 2025,
            "components": [["operating cash flow", 100.0]],
        },
    }
    row["owner_earnings"]["sources"] = {"operating_cash_flow": {
        "accn": "a", "unit": "USD", "end": "2025-12-31", "start": "2025-01-01",
        "tag": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}}
    monkeypatch.setattr(
        audit, "_read_statement",
        lambda *_: physical_views([], {"us-gaap_NetCashProvidedByUsedInOperatingActivities": [None, Decimal("100")]}, [date(2025, 12, 31), date(2024, 12, 31)]),
    )

    assert audit.against_cash_flow(row, object()) == [(
        "FILING?", "all-capex evidence operating cash flow", 100.0, None,
        "no numeric matching concept in the selected source context",
    )]


def test_income_audit_withholds_historical_translation_without_selected_context(
        monkeypatch):
    source = {
        "tag": "us-gaap:GrossProfit", "form": "20-F", "accn": "latest-k",
        "end": "2026-12-31",
    }
    row = {
        "cik": "1", "ticker": "TEST",
        "annual_gross_profit": {"2025": 100.0},
        "annual_ratios": {"2025": {"end": "2025-12-31"}},
        "sources": {"eps": source, "gross_profit": source},
    }
    facts = {"facts": {"us-gaap": {"GrossProfit": {"units": {
        "USD": [{"start": "2025-01-01", "end": "2025-12-31",
                 "val": 100, "accn": "older-k"}],
        "CNY": [{"start": "2025-01-01", "end": "2025-12-31",
                 "val": 700, "accn": "latest-k"}],
    }}}}}
    monkeypatch.setattr(
        audit, "_read_statement",
        lambda *_: (([], {"us-gaap_GrossProfit": [Decimal("700")]}),
                    [0], [date(2025, 12, 31)], None),
    )

    result = audit.against_income(row, object(), facts)

    assert result == [("FILING?", "FY2025 gross_profit", 100.0, None,
                       "no exact selected-year source context in the serialized series")]


def test_income_audit_does_not_select_historical_source_by_displayed_value(
        monkeypatch):
    latest = {
        "tag": "us-gaap:GrossProfit", "form": "10-K",
        "accn": "latest-k", "end": "2013-12-31",
    }
    row = {
        "cik": "0001545236", "ticker": "AHII",
        "annual_gross_profit": {"2012": 16_375.0},
        "annual_ratios": {"2012": {"end": "2012-12-31"}},
        "sources": {"eps": latest, "gross_profit": latest},
    }
    facts = {"facts": {"us-gaap": {"GrossProfit": {"units": {
        "USD": [{
            "start": "2012-01-01", "end": "2012-12-31", "val": 16_375,
            "accn": "source-k", "form": "10-K", "filed": "2013-03-04",
        }],
    }}}}}
    calls = []

    def read(_row, _edgar, _kind, source_override=None):
        calls.append((source_override or {}).get("accn"))
        if source_override:
            return (([("Gross profit", [Decimal("16375")])],
                     {"us-gaap_GrossProfit": [Decimal("16375")]}),
                    [0], [date(2012, 12, 31)], None)
        return (([("Gross profit", [Decimal("13")])],
                 {"us-gaap_GrossProfit": [Decimal("13")]}),
                [0], [date(2012, 12, 31)], None)

    monkeypatch.setattr(audit, "_read_statement", read)

    result = audit.against_income(row, object(), facts)

    assert result == [("FILING?", "FY2012 gross_profit", 16_375.0, None,
                       "no exact selected-year source context in the serialized series")]
    assert calls == [None]


def test_balance_audit_does_not_index_a_one_cell_element_as_column_zero(
        monkeypatch):
    row = {
        "cik": "1", "ticker": "TEST", "intangibles": 121_590.0,
        "sources": {
            "total_assets": {"tag": "us-gaap:Assets", "accn": "k25",
                             "end": "2025-09-30"},
            "intangibles": {"tag": "us-gaap:OtherIntangibleAssetsNet",
                            "accn": "k25", "end": "2025-09-30"},
        },
    }
    for selected in row["sources"].values():
        selected["unit"] = "USD"
    monkeypatch.setattr(
        audit, "_read_statement",
        lambda *_: physical_views([], {"us-gaap_OtherIntangibleAssetsNet": [None, Decimal("126913")]}, [date(2025, 9, 30), date(2024, 9, 30)]),
    )

    result = audit.against_filing(row, object())

    assert result[0][0] == "FILING?"
    assert "no matching line" in result[0][4]


def test_debt_identity_does_not_add_older_components_to_a_newer_rollup():
    row = {
        "debt": 10.0,
        "total_debt": 10.0,
        "long_term_debt": 100.0,
        "short_term_debt": 20.0,
        "sources": {
            "total_debt": {"end": "2026-06-30"},
            "long_term_debt": {"end": "2025-12-31"},
            "short_term_debt": {"end": "2025-12-31"},
        },
    }

    debt = next(item for item in audit._identities(row) if item[0] == "debt")

    assert debt[1] == 10.0
    assert debt[2] == 10.0


def test_debt_identity_takes_the_filed_total_over_a_larger_sum_of_parts():
    """AMD files a $7,079M total beside $7,079M long-term and $874M short-term
    lines; the engine shows the company's own total, so the audit must too."""
    same_date = {"end": "2026-09-26"}
    row = {"debt": 7079.0, "total_debt": 7079.0, "long_term_debt": 7079.0, "short_term_debt": 874.0,
           "sources": {"total_debt": same_date, "long_term_debt": same_date, "short_term_debt": same_date}}
    debt = next(item for item in audit._identities(row) if item[0] == "debt")
    assert debt[1:3] == (7079.0, 7079.0)

    del row["total_debt"]
    row["debt"] = 7953.0
    debt = next(item for item in audit._identities(row) if item[0] == "debt")
    assert debt[1:3] == (7953.0, 7953.0)


def test_ratio_slack_includes_four_decimal_price_rounding():
    slack = audit._rounding_slack(0.0011, 0.0057)

    assert audit._close(0.20, round(0.0011 / 0.0057, 2), slack)


def test_ratio_slack_allows_either_side_of_a_half_cent_boundary():
    slack = audit._rounding_slack(5.3, 8.48)

    assert audit._close(0.63, round(5.3 / 8.48, 2), slack)


def test_current_valuation_audit_uses_the_statement_currency_price():
    row = {
        "price": 200.0,
        "price_reporting_currency": 30_000.0,
        "reporting_currency": "JPY",
        "quote_currency": "USD",
        "fx": {"base": "USD", "counter": "JPY", "rate": 150.0},
        "ttm_eps": 2_000.0,
        "tbvps": 20_000.0,
        "pe": 15.0,
        "ptbv": 1.5,
    }

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._identities(row)}

    assert checks["price_reporting_currency"] == (30_000.0, 30_000.0)
    assert checks["pe"] == (15.0, 15.0)
    assert checks["ptbv"] == (1.5, 1.5)


def test_composite_source_keeps_candidates_from_each_filed_currency():
    facts = {"facts": {"us-gaap": {
        "MinorityInterest": {"units": {
            "CNY": [{"end": "2025-12-31", "val": 4_700, "accn": "a"}],
            "USD": [{"end": "2025-12-31", "val": 670, "accn": "a"}],
        }},
        "RedeemableNoncontrollingInterestEquityCarryingAmount": {"units": {
            "CNY": [{"end": "2025-12-31", "val": 107, "accn": "a"}],
            "USD": [{"end": "2025-12-31", "val": 17, "accn": "a"}],
        }},
    }}}
    source = {
        "tag": ("us-gaap:MinorityInterest + "
                "us-gaap:RedeemableNoncontrollingInterestEquityCarryingAmount"),
        "components": [
            {"tag": "us-gaap:MinorityInterest", "accn": "a", "end": "2025-12-31"},
            {"tag": "us-gaap:RedeemableNoncontrollingInterestEquityCarryingAmount",
             "accn": "a", "end": "2025-12-31"},
        ],
    }

    assert 687 in audit._source_values(facts, source)
    assert 4_807 in audit._source_values(facts, source)


def test_derived_source_subtracts_each_filed_currency_candidate():
    facts = {"facts": {"us-gaap": {
        "FiniteLivedIntangibleAssetsGross": {"units": {
            "CNY": [{"end": "2025-12-31", "val": 140, "accn": "a"}],
            "USD": [{"end": "2025-12-31", "val": 20, "accn": "a"}],
        }},
        "FiniteLivedIntangibleAssetsAccumulatedAmortization": {"units": {
            "CNY": [{"end": "2025-12-31", "val": 21, "accn": "a"}],
            "USD": [{"end": "2025-12-31", "val": 3, "accn": "a"}],
        }},
    }}}
    source = {
        "tag": ("us-gaap:FiniteLivedIntangibleAssetsGross - "
                "us-gaap:FiniteLivedIntangibleAssetsAccumulatedAmortization"),
        "accn": "a", "end": "2025-12-31",
        "components": [
            {"tag": "us-gaap:FiniteLivedIntangibleAssetsGross", "accn": "a",
             "end": "2025-12-31"},
            {"tag": "us-gaap:FiniteLivedIntangibleAssetsAccumulatedAmortization",
             "accn": "a", "end": "2025-12-31"},
        ],
    }

    assert 17 in audit._source_values(facts, source)
    assert 119 in audit._source_values(facts, source)
    source.pop("components")
    assert 17 in audit._source_values(facts, source)


def test_duration_source_start_distinguishes_quarter_from_ytd_in_same_filing():
    facts = {"facts": {"us-gaap": {
        "CommonStockDividendsPerShareDeclared": {"units": {"USD/shares": [
            {"start": "2026-01-01", "end": "2026-06-30", "val": 0.44,
             "accn": "q226"},
            {"start": "2026-04-01", "end": "2026-06-30", "val": 0.22,
             "accn": "q226"},
        ]}}
    }}}
    source = {
        "tag": "us-gaap:CommonStockDividendsPerShareDeclared",
        "accn": "q226", "start": "2026-04-01", "end": "2026-06-30",
    }

    assert audit._source_values(facts, source) == [0.22]


def test_duration_source_unit_distinguishes_usd_rate_from_foreign_currency():
    facts = {"facts": {"us-gaap": {
        "CommonStockDividendsPerShareDeclared": {"units": {
            "CAD/shares": [{"start": "2026-04-01", "end": "2026-06-30",
                            "val": 0, "accn": "q226"}],
            "USD/shares": [{"start": "2026-04-01", "end": "2026-06-30",
                            "val": 0.03, "accn": "q226"}],
        }}
    }}}
    source = {
        "tag": "us-gaap:CommonStockDividendsPerShareDeclared", "accn": "q226",
        "start": "2026-04-01", "end": "2026-06-30", "unit": "USD/shares",
    }

    assert audit._source_values(facts, source) == [0.03]


def test_audit_recomputes_finkle_return_from_payload_evidence():
    row = {
        "total_assets": 200.0,
        "total_liabilities": 140.0,
        "long_term_debt": 30.0,
        "short_term_debt": 5.0,
        "debt": 35.0,
        "goodwill": 10.0,
        "intangibles": 5.0,
        "annual_net_income": {"2025": 12.0},
        "annual_revenue": {"2025": 100.0},
        "profitability": {
            "fiscal_year": 2025,
            "net_tangible_assets": 45.0,
            "on_net_tangible_assets": 26.67,
            "average_common_equity": 50.0,
            "on_equity": 24.0,
        },
        "debt_to_equity": 35 / 60,
    }

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._identities(row)}

    assert checks["profitability.net_tangible_assets"] == (45.0, 45.0)
    assert checks["return_on_net_tangible_assets"] == (26.67, 12 / 45 * 100)
    assert checks["return_on_equity"] == (24.0, 24.0)
    assert checks["debt_to_equity"] == (35 / 60, 35 / 60)


def test_audit_recomputes_historical_revenue_and_gross_margin():
    row = {
        "annual_revenue": {"2025": 100.0},
        "annual_gross_profit": {"2025": 40.0},
        "annual_ratios": {"2025": {"revenue": 100.0, "gross_margin": 40.0}},
    }

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._derived_series(row)}

    assert checks["annual_ratios.2025.revenue"] == (100.0, 100.0)
    assert checks["annual_ratios.2025.gross_margin"] == (40.0, 40.0)


def test_audit_recomputes_historical_nopat_roic_and_ronta():
    row = {"annual_ratios": {"2025": {
        "operating_income_for_nopat": 100.0,
        "normalized_tax_rate": 25.0,
        "nopat": 75.0,
        "invested_capital": 250.0,
        "capital_including_cash": 300.0,
        "average_net_tangible_operating_assets": 200.0,
        "average_lease_neutral_net_tangible_operating_assets": 150.0,
        "nopat_roic": 30.0,
        "nopat_return_including_cash": 25.0,
        "ronta": 37.5,
        "lease_neutral_ronta": 50.0,
        "operating_return_evidence": {
            "invested_capital_beginning": {"value": 200.0},
            "invested_capital_ending": {"value": 300.0},
            "capital_including_cash_beginning": {"value": 250.0},
            "capital_including_cash_ending": {"value": 350.0},
            "net_tangible_operating_assets_beginning": {"value": 150.0},
            "net_tangible_operating_assets_ending": {"value": 250.0},
            "lease_neutral_net_tangible_operating_assets_beginning": {"value": 100.0},
            "lease_neutral_net_tangible_operating_assets_ending": {"value": 200.0},
        },
    }}}

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._derived_series(row)}

    assert checks["annual_ratios.2025.nopat"] == (75.0, 75.0)
    assert checks["annual_ratios.2025.invested_capital"] == (250.0, 250.0)
    assert checks["annual_ratios.2025.nopat_roic"] == (30.0, 30.0)
    assert checks["annual_ratios.2025.ronta"] == (37.5, 37.5)
    assert checks["annual_ratios.2025.lease_neutral_ronta"] == (50.0, 50.0)


def test_audit_recomputes_and_guards_conservative_operating_returns():
    row = {
        "operating_returns": {"nopat": 75.0, "nopat_roic": None, "ronta": None},
        "operating_returns_estimate": {
            "status": "CONSERVATIVE_LOWER_BOUND",
            "operating_income_for_nopat": 100.0,
            "normalized_tax_rate": 25.0,
            "nopat": 75.0,
            "invested_capital": 250.0,
            "capital_including_cash": 300.0,
            "average_net_tangible_operating_assets": 200.0,
            "nopat_roic": 30.0,
            "ronta": 37.5,
            "operating_return_assumptions": ["intangibles"],
        },
    }

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._derived_series(row)}
    assert checks["operating_returns_estimate.nopat"] == (75.0, 75.0)
    assert checks["operating_returns_estimate.nopat_roic"] == (30.0, 30.0)
    assert checks["operating_returns_estimate.ronta"] == (37.5, 37.5)
    assert checks["operating_returns_estimate.denominator_floor_guard"] == (1, 1)
    assert checks["operating_returns_estimate.assumption_guard"] == (1, 1)
    assert checks["operating_returns_estimate.strict_gap_guard"] == (1, 1)
    assert checks["operating_returns_estimate.positive_guard"] == (1, 1)


def test_audit_guards_the_return_quality_assumption_overlay():
    row = {
        "profitability": {"on_equity": 30.0},
        "operating_returns": {"nopat_roic": None, "ronta": 40.0},
        "debt_to_equity": None,
        "return_quality_assumption": {
            "status": "APPLIED",
            "roe": 30.0,
            "nopat_roic": 20.0,
            "ronta": 40.0,
            "debt_to_equity": 0.0,
            "applied": ["debt", "intangibles"],
            "input_assumptions": {
                "roe": [],
                "nopat_roic": ["intangibles"],
                "ronta": [],
                "debt_to_equity": ["debt"],
            },
        },
    }

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._derived_series(row)}

    assert checks["return_quality_assumption.status_guard"] == (1, 1)
    assert checks["return_quality_assumption.disclosure_guard"] == (1, 1)
    assert checks["return_quality_assumption.roe_strict_guard"] == (1, 1)
    assert checks["return_quality_assumption.roe.strict_match"] == (30.0, 30.0)
    assert checks["return_quality_assumption.ronta.strict_match"] == (40.0, 40.0)


def test_audit_recomputes_each_displayed_fcf_method_and_spread():
    row = {"owner_earnings": {"fcf_reconciliation": {
        "spread": 2.0,
        "methods": {
            "cash_flow_statement": {
                "value": 8.0, "formula": "CFO - capex",
                "components": [["CFO", 10.0], ["- capex", -2.0]],
            },
            "nopat_less_investment": {
                "value": 10.0, "formula": "NOPAT - investment",
                "components": [["NOPAT", 12.0], ["- investment", -2.0]],
            },
            "revenue_less_costs_and_investment": {
                "value": 10.0, "formula": "revenue - costs - investment",
                "components": [["revenue", 20.0], ["- costs", -8.0],
                               ["- investment", -2.0]],
            },
        },
    }}}

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._derived_series(row)}

    assert checks["owner_earnings.fcf_reconciliation.cash_flow_statement"] == (8.0, 8.0)
    assert checks["owner_earnings.fcf_reconciliation.nopat_less_investment"] == (10.0, 10.0)
    assert checks["owner_earnings.fcf_reconciliation.spread"] == (2.0, 2.0)


def test_audit_recomputes_average_ntoa_and_ronta_from_payload_evidence():
    row = {"owner_earnings": {
        "nopat": 75.0,
        "average_net_tangible_operating_assets": 250.0,
        "net_tangible_operating_assets_evidence": {
            "beginning": {"value": 200.0},
            "ending": {"value": 300.0},
        },
        "ronta": 30.0,
        "average_lease_neutral_net_tangible_operating_assets": 200.0,
        "lease_neutral_net_tangible_operating_assets_evidence": {
            "beginning": {"value": 150.0},
            "ending": {"value": 250.0},
        },
        "lease_neutral_ronta": 37.5,
    }}

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._derived_series(row)}

    assert checks["owner_earnings.average_net_tangible_operating_assets"] == (250.0, 250.0)
    assert checks["owner_earnings.ronta"] == (30.0, 30.0)
    assert checks["owner_earnings.lease_neutral_ronta"] == (37.5, 37.5)


def test_audit_recomputes_the_annual_owner_cash_bridge():
    point = lambda value: {"value": value, "source": {"tag": "test"}}
    row = {"owner_earnings": {"annual_per_share": {"2025": {
        "cash_flow_bridge": {
            "net_income": point(70.0),
            "depreciation_and_amortisation": point(12.0),
            "stock_compensation": point(5.0),
            "other_operating_cash_flow_adjustments": point(-8.0),
            "working_capital_cash_effect": point(-4.0),
            "operating_cash_flow": point(75.0),
            "total_capital_expenditure": point(12.0),
            "free_cash_flow": point(63.0),
        },
    }}}}

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._derived_series(row)}

    assert checks[
        "owner_earnings.annual_per_share.2025.cash_flow_bridge.operating_cash_flow"
    ] == (75.0, 75.0)
    assert checks[
        "owner_earnings.annual_per_share.2025.cash_flow_bridge.free_cash_flow"
    ] == (63.0, 63.0)


def test_pe_exactly_on_a_half_cent_is_consistent_with_either_display():
    row = {"price": 0.6532, "ttm_eps": 1.84, "pe": 0.35}

    pe = next(item for item in audit._identities(row) if item[0] == "pe")

    assert audit._close(pe[1], pe[2], pe[4])


def test_a_wrong_ptbv_is_a_derived_defect():
    row = {"price": 12.0, "tbvps": 10.0, "ptbv": 1.5}

    checks = {name: (shown, expected) for name, shown, expected, *_ in
              audit._identities(row)}

    assert checks["ptbv"] == (1.5, 1.2)
    assert not audit._close(1.5, 1.2)


def test_a_discontinued_piece_older_than_the_balance_sheet_window_is_flagged():
    row = {"balance_sheet_date": "2026-03-31", "long_term_debt": 44.0,
           "sources": {"long_term_debt": {"end": "2026-03-31", "components": [
               {"tag": "us-gaap:SecuredLongTermDebt", "end": "2021-12-31"},
               {"tag": "us-gaap:FinanceLeaseLiability", "end": "2026-03-31"}]}}}

    assert [name for name, *_ in audit._one_date(row)] == ["long_term_debt"]


def test_a_ratio_struck_across_dates_is_counted_but_not_a_defect(tmp_path):
    row = {"cik": "0000000001", "ticker": "T", "current_assets": 10.0,
           "current_liabilities": 2.0,
           "sources": {"current_assets": {"end": "2026-09-30"},
                       "current_liabilities": {"end": "2026-06-30"}}}

    assert "current_ratio" in [name for name, *_ in audit._mixed_dates(row)]
    result = audit.audit([row], tmp_path, quiet=True)
    assert result["totals"]["mixed_info"] >= 1
    assert result["problems"] == []


def test_superseded_piece_is_looked_up_in_its_own_filed_currency():
    facts = {"facts": {"us-gaap": {"OtherIndefiniteLivedIntangibleAssets": {"units": {
        "JPY": [{"end": "2026-03-31", "val": 5, "form": "20-F", "accn": "a"}]}}}}}
    row = {"reporting_currency": "JPY", "sources": {"intangibles": {
        "end": "2026-03-31", "components": [{
            "tag": "us-gaap:OtherIndefiniteLivedIntangibleAssets",
            "end": "2011-03-31", "unit": "JPY"}]}}}

    assert [name for name, *_ in audit._one_moment(row, facts)] == ["intangibles"]


def test_a_current_part_splitting_its_whole_is_judged_with_the_whole():
    """WDC: LongTermDebt less LongTermDebtCurrent, both July, beside October's
    current maturities. Only a piece left behind by its own tag is superseded, and
    only by a value the row's balance sheet could have used."""
    entries = {"LongTermDebtCurrent": [{"end": "2026-07-03", "form": "10-Q"},
                                       {"end": "2026-10-02", "form": "10-Q"}],
               "LongTermDebt": [{"end": "2026-07-03", "form": "10-K"},
                                {"end": "2026-12-31", "form": "10-K"}]}
    facts = {"facts": {"us-gaap": {tag: {"units": {"USD": rows}}
                                   for tag, rows in entries.items()}}}

    def flagged(tag, components):
        row = {"balance_sheet_date": "2026-10-02", "sources": {"total_debt": {
            "end": "2026-10-02", "tag": tag, "components": [
                {"tag": f"us-gaap:{t}", "end": e} for t, e in components]}}}
        return [name for name, *_ in audit._one_moment(row, facts)]

    assert flagged("us-gaap:LongTermDebt - us-gaap:LongTermDebtCurrent + us-gaap:LongTermDebtCurrent",
                   [("LongTermDebt", "2026-07-03"), ("LongTermDebtCurrent", "2026-07-03"),
                    ("LongTermDebtCurrent", "2026-10-02")]) == []
    assert flagged("us-gaap:LongTermDebtCurrent + us-gaap:LongTermDebt",
                   [("LongTermDebtCurrent", "2026-07-03"),
                    ("LongTermDebt", "2026-10-02")]) == ["total_debt"]


def test_combined_goodwill_line_is_checked_against_the_filed_fact(tmp_path):
    cik = "0000000001"
    facts = {"facts": {"us-gaap": {"IntangibleAssetsNetIncludingGoodwill": {"units": {
        "USD": [{"end": "2025-12-31", "val": 100, "accn": "k", "form": "10-K"}]}}}}}
    (tmp_path / f"companyfacts_{cik}.json").write_text(json.dumps(facts))
    source = {"tag": "us-gaap:IntangibleAssetsNetIncludingGoodwill", "accn": "k",
              "end": "2025-12-31",
              "concept": "Goodwill (contained in the combined intangibles line)"}
    row = {"cik": cik, "ticker": "T", "goodwill": 0.0, "intangibles": 90.0,
           "sources": {"goodwill": source}}

    result = audit.audit([row], tmp_path, quiet=True)

    assert result["totals"]["sourced_bad"] == 1


def test_newest_annual_eps_is_checked_against_its_source(tmp_path):
    cik = "0000000001"
    facts = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {
        "USD/shares": [{"start": "2025-01-01", "end": "2025-12-31", "val": 1.84,
                        "accn": "k", "form": "10-K"}]}}}}}
    (tmp_path / f"companyfacts_{cik}.json").write_text(json.dumps(facts))
    row = {"cik": cik, "ticker": "T", "annual_eps": {"2024": 0.07, "2025": 1.94},
           "sources": {"eps": {"tag": "us-gaap:EarningsPerShareDiluted", "accn": "k",
                               "end": "2025-12-31"}}}

    result = audit.audit([row], tmp_path, quiet=True)

    assert result["totals"]["sourced_bad"] == 1


def test_quiet_audit_prints_the_failing_line(tmp_path, capsys):
    row = {"cik": "0000000001", "ticker": "T", "price": 0.6532, "ttm_eps": 1.84,
           "pe": 0.50}

    audit.audit([row], tmp_path, quiet=True)

    assert "pe" in capsys.readouterr().out


def test_unknown_ticker_fails_instead_of_auditing_nothing(tmp_path, monkeypatch):
    dashboard = tmp_path / "d.json"
    dashboard.write_text(json.dumps({"rows": [{"ticker": "TEST"}]}), encoding="utf-8")
    monkeypatch.setattr(audit, "EdgarClient", type("E", (), {"cache_dir": tmp_path}))

    assert audit.main(["--dashboard", str(dashboard), "--ticker", "TSET"]) == 2


def _eps_row(tmp_path, entries, shown, concept=None):
    cik = "0000000001"
    facts = {"facts": {"us-gaap": {"EarningsPerShareBasic": {"units": {"USD/shares": entries}}}}}
    (tmp_path / f"companyfacts_{cik}.json").write_text(json.dumps(facts))
    source = {"tag": "us-gaap:EarningsPerShareBasic", "accn": "k", "end": "2025-12-31",
              "filed": "2026-04-16"}
    if concept:
        source["concept"] = concept
    return {"cik": cik, "ticker": "T", "annual_eps": {"2025": shown},
            "sources": {"eps": source}}


def test_eps_rebased_for_a_reverse_split_the_filer_later_restated_is_accepted(tmp_path):
    entries = [
        {"start": "2025-01-01", "end": "2025-12-31", "val": -4.12, "accn": "k",
         "form": "10-K", "filed": "2026-04-16"},
        {"start": "2025-07-01", "end": "2025-09-30", "val": -1.22, "accn": "q",
         "form": "10-Q", "filed": "2026-08-12"},
        {"start": "2025-07-01", "end": "2025-09-30", "val": -36.6, "accn": "r",
         "form": "10-Q", "filed": "2026-11-12"},
    ]

    result = audit.audit([_eps_row(tmp_path, entries, -123.6)], tmp_path, quiet=True)

    assert result["totals"]["sourced_bad"] == 0


def test_disclosed_sign_correction_matches_the_negated_filed_eps(tmp_path):
    entries = [{"start": "2025-01-01", "end": "2025-12-31", "val": 0.48, "accn": "k",
                "form": "10-K", "filed": "2026-04-16"}]
    concept = "EarningsPerShareDiluted (sign corrected: primary statement presentation verified)"

    assert audit.audit([_eps_row(tmp_path, entries, -0.48, concept)], tmp_path,
                       quiet=True)["totals"]["sourced_bad"] == 0
    assert audit.audit([_eps_row(tmp_path, entries, -0.48)], tmp_path,
                       quiet=True)["totals"]["sourced_bad"] == 1


def test_dera_sidecar_fact_matches_a_source_ending_earlier_in_the_same_month(tmp_path):
    cik = "0000000001"
    tag = "WeightedAverageNumberOfDilutedSharesOutstanding"
    (tmp_path / f"companyfacts_{cik}.json").write_text(json.dumps({"facts": {
        "us-gaap": {tag: {"units": {"shares": [
            {"end": "2025-11-30", "start": "2024-12-01", "accn": "k",
             "val": 9_000_000, "segments": "ClassOfStock=CommonClassB;"}]}}}}}))
    # written by older code: no flag, and a start on the last day of a month
    (tmp_path / f"dimensioned_{cik}.json").write_text(json.dumps({"facts": {
        "us-gaap": {tag: {"units": {"shares": [
            {"end": "2025-12-31", "start": "2024-12-31", "accn": "k",
             "val": 10_000_000, "segments": "ClassOfStock=CommonClassB;"}]}}}}}))
    source = {"tag": f"us-gaap:{tag}", "accn": "k", "start": "2024-12-29",
              "end": "2025-12-27", "segments": "ClassOfStock=CommonClassB;"}
    facts = audit._facts(cik, tmp_path)

    assert audit._values_in_filing(facts, "us-gaap", tag, source) == [10_000_000.0]
    assert audit._values_in_filing(facts, "us-gaap", tag,
                                   dict(source, end="2025-11-27")) == []


def test_derived_formula_signs_honour_brackets():
    from screener.audit import _operand_signs
    assert _operand_signs(
        "us-gaap:DebtCurrent - (us-gaap:LongTermDebt - us-gaap:LongTermDebtNoncurrent)"
    ) == [1, -1, 1]
    assert _operand_signs("us-gaap:Assets - us-gaap:Liabilities") == [1, -1]
