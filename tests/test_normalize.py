"""Tests de normalisation : précision décimale, dates strictes, rejets, totaux.

Ces tests n'utilisent que la bibliothèque standard : ils s'exécutent dans un
`pytest -q` nu, sans MySQL, sans Streamlit et sans dépendance d'exécution.

Ils couvrent :
* la précision décimale exacte (aucun flottant, centimes exacts, arrondi
  `ROUND_HALF_UP` du calcul de ligne) ;
* le format de date strict de chaque application ;
* les cas limites et rejets, avec la conservation d'une référence de facture
  lisible pour les lignes rejetées ;
* les totaux exacts par source et le cumul des 5 000 factures ;
* l'idempotence du profilage (rejeu stable, doublon identique non recompté).
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invoflow.normalize import (  # noqa: E402
    UNKNOWN_CLIENT_NAME,
    MalformedRecord,
    get_application,
    iter_normalized,
    iter_source_records,
    normalize_record,
    parse_decimal,
    profile_source,
)

DATA_DIR = ROOT / "Cours" / "donnees"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def retail_raw(**overrides):
    """Enregistrement canonique RETAIL valide, modifiable champ par champ."""
    raw = {
        "invoice_number": "RET-2026-00001",
        "invoice_date": "21/11/2026",
        "due_date": "21/12/2026",
        "document_type_code": "380",
        "currency_code": "EUR",
        "supplier_code": "INT-RETAIL-01",
        "supplier_name": "SOCIETE-FICTIVE-RETAIL",
        "client_name": "CLIENT-FICTIF-007",
        "service_name": "E-commerce",
        "status_raw": "REGLEE",
        "line_count": 1,
        "single_line_label": "PRESTATION-04",
        "single_line_quantity": "4",
        "single_line_unit_price": "151,28",
        "single_line_vat_rate": "5,5",
        "net_amount": "605,12",
        "vat_amount": "33,28",
        "ttc_source_amount": "638,40",
    }
    raw.update(overrides)
    return raw


def translog_raw(**overrides):
    """Enregistrement canonique TRANSLOG (montants déjà convertis en centimes)."""
    raw = {
        "invoice_number": "TRA-2026-00001",
        "invoice_date": "2026-11-13",
        "due_date": "2026-12-13",
        "document_type_code": "380",
        "currency_code": "EUR",
        "supplier_code": "INT-TRANSLOG-04",
        "supplier_name": "SOCIETE-FICTIVE-TRANSLOG",
        "client_name": "CLIENT-FICTIF-101",
        "service_name": "Fret",
        "status_raw": "processing",
        "line_count": 1,
        "single_line_label": "PRESTATION-16",
        "single_line_quantity": "4",
        "single_line_unit_price": "485,98",
        "single_line_vat_rate": "20",
        "net_amount": "1943,92",
        "vat_amount": "388,78",
        "ttc_source_amount": "2332,70",
    }
    raw.update(overrides)
    return raw


def rule_codes(outcome) -> set[str]:
    return {issue.rule_code for issue in outcome.issues}


# ---------------------------------------------------------------------------
# Précision décimale
# ---------------------------------------------------------------------------


def test_parse_decimal_refuses_float_and_ambiguous_separator():
    assert parse_decimal("1,5") == Decimal("1.5")
    assert parse_decimal(" 12.30 ") == Decimal("12.30")
    assert parse_decimal(Decimal("0.1")) == Decimal("0.1")

    with pytest.raises(ValueError):
        parse_decimal(1.5)  # aucun flottant sur un montant
    with pytest.raises(ValueError):
        parse_decimal("1.2.3")
    with pytest.raises(ValueError):
        parse_decimal("1,2,3")
    with pytest.raises(ValueError):
        parse_decimal("")
    with pytest.raises(ValueError):
        parse_decimal("NaN")
    with pytest.raises(ValueError):
        parse_decimal(True)


def test_amounts_are_exact_decimals_without_binary_error():
    outcome = normalize_record("RETAIL", retail_raw())
    assert outcome.accepted
    invoice = outcome.invoice
    assert invoice is not None
    assert invoice.net_amount == Decimal("605.12")
    assert invoice.vat_amount == Decimal("33.28")
    assert invoice.ttc_source_amount == Decimal("638.40")
    # Aucun artefact binaire : 0.1 + 0.2 != 0.3 en flottant.
    assert invoice.net_amount + invoice.vat_amount == Decimal("638.40")


def test_translog_cents_are_converted_without_float(tmp_path):
    """Les centimes JSON deviennent des décimaux exacts, jamais des flottants."""
    payload = [
        {
            "invoiceId": "TRA-CENTS-1",
            "issuedAt": "2026-11-13",
            "documentType": "380",
            "supplier": {"name": "SOCIETE", "internalId": "INT-1"},
            "customer": {"name": "CLIENT"},
            "amounts": {
                "netCents": 10,
                "taxCents": 1,
                "grossCents": 11,
                "currency": "EUR",
            },
            "status": "created",
            "department": "Fret",
            "lines": [
                {"label": "PRESTATION", "qty": 1, "unitCents": 10, "vatPercent": 10}
            ],
            "payment": {"dueDate": "2026-12-13"},
        }
    ]
    path = tmp_path / "translog.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    records = list(iter_source_records("TRANSLOG", path))
    assert len(records) == 1
    _row_number, raw = records[0]
    outcome = normalize_record("TRANSLOG", raw)
    assert outcome.accepted
    invoice = outcome.invoice
    assert invoice is not None
    assert isinstance(invoice.net_amount, Decimal)
    assert invoice.net_amount == Decimal("0.10")
    assert invoice.vat_amount == Decimal("0.01")
    assert invoice.ttc_source_amount == Decimal("0.11")
    assert invoice.single_line_unit_price == Decimal("0.10")


def test_amount_precision_beyond_two_decimals_is_rejected():
    outcome = normalize_record(
        "RETAIL",
        retail_raw(net_amount="605,125", ttc_source_amount="638,40"),
    )
    assert not outcome.accepted
    assert "EXCESS_PRECISION" in rule_codes(outcome)
    assert outcome.invoice_number == "RET-2026-00001"


def test_line_scales_are_quantity_three_price_four_rate_two():
    accepted = normalize_record(
        "RETAIL",
        retail_raw(
            single_line_quantity="1,000",
            single_line_unit_price="605,1250",
            single_line_vat_rate="5,50",
            net_amount="605,13",
            vat_amount="33,28",
        ),
    )
    assert accepted.accepted

    too_many_digits_quantity = normalize_record(
        "RETAIL", retail_raw(single_line_quantity="1,0001")
    )
    assert not too_many_digits_quantity.accepted
    assert "EXCESS_PRECISION" in rule_codes(too_many_digits_quantity)

    too_many_digits_price = normalize_record(
        "RETAIL", retail_raw(single_line_unit_price="605,12345")
    )
    assert not too_many_digits_price.accepted
    assert "EXCESS_PRECISION" in rule_codes(too_many_digits_price)

    too_many_digits_rate = normalize_record(
        "RETAIL", retail_raw(single_line_vat_rate="5,555")
    )
    assert not too_many_digits_rate.accepted
    assert "EXCESS_PRECISION" in rule_codes(too_many_digits_rate)


def test_line_net_uses_round_half_up_not_half_even():
    """0.125 * 1 = 0.13 en ROUND_HALF_UP (0.12 en ROUND_HALF_EVEN)."""
    accepted = normalize_record(
        "RETAIL",
        retail_raw(
            single_line_quantity="1",
            single_line_unit_price="0,125",
            single_line_vat_rate="0",
            net_amount="0,13",
            vat_amount="0,00",
            ttc_source_amount="0,13",
        ),
    )
    assert accepted.accepted
    assert accepted.invoice is not None
    assert accepted.invoice.net_amount == Decimal("0.13")

    rejected = normalize_record(
        "RETAIL",
        retail_raw(
            single_line_quantity="1",
            single_line_unit_price="0,125",
            single_line_vat_rate="0",
            net_amount="0,12",
            vat_amount="0,00",
            ttc_source_amount="0,12",
        ),
    )
    assert not rejected.accepted
    assert "LINE_NET_MISMATCH" in rule_codes(rejected)


def test_line_vat_mismatch_is_rejected():
    outcome = normalize_record(
        "RETAIL",
        retail_raw(
            single_line_quantity="1",
            single_line_unit_price="100,00",
            single_line_vat_rate="20",
            net_amount="100,00",
            vat_amount="19,00",
            ttc_source_amount="119,00",
        ),
    )
    assert not outcome.accepted
    assert "LINE_VAT_MISMATCH" in rule_codes(outcome)


# ---------------------------------------------------------------------------
# Dates strictes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("application", "invoice_date", "due_date"),
    [
        ("RETAIL", "21/11/2026", "21/12/2026"),
        ("TRANSLOG", "2026-11-13", "2026-12-13"),
        ("DIGISERV", "20261118", "20261218"),
        ("EQUIPRO", "11-24-2026", "12-24-2026"),
    ],
)
def test_each_application_accepts_its_own_strict_date_format(
    application, invoice_date, due_date
):
    outcome = normalize_record(
        application,
        translog_raw(invoice_date=invoice_date, due_date=due_date),
    )
    assert outcome.accepted, outcome.issues
    invoice = outcome.invoice
    assert invoice is not None
    assert invoice.invoice_date_key == int(invoice.invoice_date.strftime("%Y%m%d"))
    assert invoice.due_date_key == int(invoice.due_date.strftime("%Y%m%d"))


@pytest.mark.parametrize(
    ("application", "invoice_date"),
    [
        ("RETAIL", "2026-11-21"),
        ("RETAIL", "31/02/2026"),
        ("RETAIL", "21-11-2026"),
        ("TRANSLOG", "13/11/2026"),
        ("TRANSLOG", "2026-13-01"),
        ("DIGISERV", "2026-11-18"),
        ("DIGISERV", "20260230"),
        ("EQUIPRO", "2026-11-24"),
        ("EQUIPRO", "13-13-2026"),
    ],
)
def test_invalid_dates_are_rejected(application, invoice_date):
    outcome = normalize_record(
        application, translog_raw(invoice_date=invoice_date, due_date=None)
    )
    assert not outcome.accepted
    assert "INVALID_DATE" in rule_codes(outcome)


def test_due_date_is_optional_but_strict_when_present():
    without_due = normalize_record("RETAIL", retail_raw(due_date=None))
    assert without_due.accepted
    assert without_due.invoice is not None
    assert without_due.invoice.due_date is None
    assert without_due.invoice.due_date_key is None

    with_invalid_due = normalize_record("RETAIL", retail_raw(due_date="32/12/2026"))
    assert not with_invalid_due.accepted
    assert "INVALID_DATE" in rule_codes(with_invalid_due)


# ---------------------------------------------------------------------------
# Rejets, cas limites et référence lisible
# ---------------------------------------------------------------------------


def test_rejected_record_keeps_a_readable_invoice_reference():
    """Un rejet pour un autre motif conserve le numéro lisible de la facture."""
    outcome = normalize_record(
        "RETAIL", retail_raw(invoice_date="31/02/2026")
    )
    assert not outcome.accepted
    assert outcome.invoice is None
    assert outcome.invoice_number == "RET-2026-00001"
    assert outcome.reason_code == "INVALID_DATE"
    assert outcome.issues[0].source_value == "31/02/2026"


def test_rejected_record_without_readable_number_has_no_reference():
    for broken_number in ("", None, "RET 2026 0001", "RET-2026-Ω"):
        outcome = normalize_record(
            "RETAIL", retail_raw(invoice_number=broken_number)
        )
        assert not outcome.accepted
        assert outcome.invoice_number is None
        assert outcome.reason_code in (
            "MISSING_INVOICE_NUMBER",
            "UNSUPPORTED_INVOICE_NUMBER",
        )


def test_unsupported_currency_and_document_type_are_rejected():
    currency = normalize_record("RETAIL", retail_raw(currency_code="USD"))
    assert not currency.accepted
    assert "UNSUPPORTED_CURRENCY" in rule_codes(currency)

    document = normalize_record("RETAIL", retail_raw(document_type_code="381"))
    assert not document.accepted
    assert "UNSUPPORTED_DOCUMENT_TYPE" in rule_codes(document)


def test_negative_amounts_are_rejected():
    for field in ("net_amount", "vat_amount", "ttc_source_amount"):
        outcome = normalize_record("RETAIL", retail_raw(**{field: "-1,00"}))
        assert not outcome.accepted
        assert "NEGATIVE_AMOUNT" in rule_codes(outcome)


def test_vat_rate_out_of_range_is_rejected():
    too_high = normalize_record("RETAIL", retail_raw(single_line_vat_rate="120"))
    assert not too_high.accepted
    assert "VAT_RATE_OUT_OF_RANGE" in rule_codes(too_high)

    negative = normalize_record("RETAIL", retail_raw(single_line_vat_rate="-1"))
    assert not negative.accepted
    assert "VAT_RATE_OUT_OF_RANGE" in rule_codes(negative)


def test_missing_mandatory_fields_are_rejected():
    outcome = normalize_record("RETAIL", retail_raw(supplier_code=""))
    assert not outcome.accepted
    assert "MISSING_FIELD" in rule_codes(outcome)


def test_overlong_fields_are_rejected():
    outcome = normalize_record(
        "RETAIL", retail_raw(supplier_name="X" * 129)
    )
    assert not outcome.accepted
    assert "FIELD_TOO_LONG" in rule_codes(outcome)

    long_number = normalize_record("RETAIL", retail_raw(invoice_number="N" * 65))
    assert not long_number.accepted
    assert "FIELD_TOO_LONG" in rule_codes(long_number)


def test_malformed_row_is_rejected_with_readable_message():
    outcome = normalize_record(
        "TRANSLOG", MalformedRecord("ligne illisible")
    )
    assert not outcome.accepted
    assert outcome.reason_code == "MALFORMED_ROW"
    assert outcome.issues[0].message == "ligne illisible"
    assert outcome.invoice_number is None


def test_missing_client_maps_to_unknown_member_with_warning():
    outcome = normalize_record("RETAIL", retail_raw(client_name=""))
    assert outcome.accepted
    invoice = outcome.invoice
    assert invoice is not None
    assert invoice.client_name == UNKNOWN_CLIENT_NAME
    assert "BUYER_MISSING_UNKNOWN" in rule_codes(outcome)
    issue = next(
        issue
        for issue in outcome.issues
        if issue.rule_code == "BUYER_MISSING_UNKNOWN"
    )
    assert issue.severity == "WARNING"
    assert issue.resolution == "UNKNOWN_MEMBER"


def test_ttc_source_mismatch_is_kept_and_flagged():
    outcome = normalize_record(
        "RETAIL", retail_raw(ttc_source_amount="639,40")
    )
    assert outcome.accepted
    invoice = outcome.invoice
    assert invoice is not None
    assert invoice.ttc_source_amount == Decimal("639.40")
    assert invoice.net_amount + invoice.vat_amount == Decimal("638.40")
    assert "TTC_MISMATCH_RECALC" in rule_codes(outcome)
    issue = next(
        issue for issue in outcome.issues if issue.rule_code == "TTC_MISMATCH_RECALC"
    )
    assert issue.severity == "WARNING"
    assert issue.resolution == "RECALCULATED"


def test_unknown_source_is_rejected():
    with pytest.raises(ValueError):
        get_application("UNKNOWN_APP")
    assert get_application("retail").code == "RETAIL"
    assert get_application("TRANSLOG").code == "TRANSLOG"


# ---------------------------------------------------------------------------
# Totaux exacts par source et volumétrie de 5 000 factures
# ---------------------------------------------------------------------------


EXPECTED_SOURCES = {
    "RETAIL": {
        "rows": 1500,
        "net": Decimal("2113744.78"),
        "vat": Decimal("245397.83"),
        "ttc_source": Decimal("2359152.61"),
        "ttc_analytical": Decimal("2359142.61"),
        "buyer_missing": 7,
        "ttc_mismatch": 10,
    },
    "TRANSLOG": {
        "rows": 1250,
        "net": Decimal("1734030.74"),
        "vat": Decimal("209570.59"),
        "ttc_source": Decimal("1943610.33"),
        "ttc_analytical": Decimal("1943601.33"),
        "buyer_missing": 6,
        "ttc_mismatch": 9,
    },
    "DIGISERV": {
        "rows": 1250,
        "net": Decimal("1727448.11"),
        "vat": Decimal("203706.31"),
        "ttc_source": Decimal("1931163.42"),
        "ttc_analytical": Decimal("1931154.42"),
        "buyer_missing": 6,
        "ttc_mismatch": 9,
    },
    "EQUIPRO": {
        "rows": 1000,
        "net": Decimal("1387460.58"),
        "vat": Decimal("172586.91"),
        "ttc_source": Decimal("1560054.49"),
        "ttc_analytical": Decimal("1560047.49"),
        "buyer_missing": 5,
        "ttc_mismatch": 7,
    },
}


@pytest.mark.parametrize("application", sorted(EXPECTED_SOURCES))
def test_profile_totals_are_exact_per_source(application):
    expected = EXPECTED_SOURCES[application]
    spec = get_application(application)
    summary = profile_source(spec.code, DATA_DIR / spec.filename)

    assert summary.rows_read == expected["rows"]
    assert summary.rows_accepted == expected["rows"]
    assert summary.rows_rejected == 0
    assert summary.rows_duplicate == 0
    assert summary.total_net == expected["net"]
    assert summary.total_vat == expected["vat"]
    assert summary.total_ttc_source == expected["ttc_source"]
    assert summary.total_ttc_analytical == expected["ttc_analytical"]
    assert summary.warnings_by_rule["BUYER_MISSING_UNKNOWN"] == expected[
        "buyer_missing"
    ]
    assert summary.warnings_by_rule["TTC_MISMATCH_RECALC"] == expected[
        "ttc_mismatch"
    ]
    assert summary.consistent_counts


def test_profile_totals_of_the_5000_invoices_are_exact():
    totals = {
        "rows": 0,
        "net": Decimal("0"),
        "vat": Decimal("0"),
        "ttc_source": Decimal("0"),
        "ttc_analytical": Decimal("0"),
        "buyer_missing": 0,
        "ttc_mismatch": 0,
    }
    for application in sorted(EXPECTED_SOURCES):
        spec = get_application(application)
        summary = profile_source(spec.code, DATA_DIR / spec.filename)
        totals["rows"] += summary.rows_read
        totals["net"] += summary.total_net
        totals["vat"] += summary.total_vat
        totals["ttc_source"] += summary.total_ttc_source
        totals["ttc_analytical"] += summary.total_ttc_analytical
        totals["buyer_missing"] += summary.warnings_by_rule[
            "BUYER_MISSING_UNKNOWN"
        ]
        totals["ttc_mismatch"] += summary.warnings_by_rule["TTC_MISMATCH_RECALC"]

    assert totals["rows"] == 5000
    assert totals["net"] == Decimal("6962684.21")
    assert totals["vat"] == Decimal("831261.64")
    assert totals["ttc_source"] == Decimal("7793980.85")
    assert totals["ttc_analytical"] == Decimal("7793945.85")
    assert totals["buyer_missing"] == 24
    assert totals["ttc_mismatch"] == 35
    # L'écart TTC cumulé du jeu initial vaut exactement 35 x 1,00 EUR.
    assert totals["ttc_source"] - totals["ttc_analytical"] == Decimal("35.00")


def test_profile_is_idempotent_across_runs():
    spec = get_application("RETAIL")
    path = DATA_DIR / spec.filename
    first = profile_source(spec.code, path)
    second = profile_source(spec.code, path)
    assert first.to_dict() == second.to_dict()


def test_identical_duplicate_in_file_is_counted_once(tmp_path):
    """Un doublon identique dans le même fichier ne double pas les totaux."""
    payload = [
        {
            "invoiceId": "TRA-DUP-1",
            "issuedAt": "2026-11-13",
            "documentType": "380",
            "supplier": {"name": "SOCIETE", "internalId": "INT-1"},
            "customer": {"name": "CLIENT"},
            "amounts": {
                "netCents": 1000,
                "taxCents": 200,
                "grossCents": 1200,
                "currency": "EUR",
            },
            "status": "created",
            "department": "Fret",
            "lines": [
                {"label": "PRESTATION", "qty": 1, "unitCents": 1000, "vatPercent": 20}
            ],
            "payment": {"dueDate": "2026-12-13"},
        }
    ]
    path = tmp_path / "translog.json"
    path.write_text(json.dumps(payload + payload), encoding="utf-8")

    summary = profile_source("TRANSLOG", path)
    assert summary.rows_read == 2
    assert summary.rows_accepted == 1
    assert summary.rows_duplicate_identical == 1
    assert summary.rows_duplicate_conflicting == 0
    assert summary.total_net == Decimal("10.00")
    assert summary.total_ttc_source == Decimal("12.00")
    assert summary.consistent_counts


def test_conflicting_duplicate_is_reported_and_not_summed(tmp_path):
    base = {
        "invoiceId": "TRA-CFL-1",
        "issuedAt": "2026-11-13",
        "documentType": "380",
        "supplier": {"name": "SOCIETE", "internalId": "INT-1"},
        "customer": {"name": "CLIENT"},
        "status": "created",
        "department": "Fret",
        "lines": [
            {"label": "PRESTATION", "qty": 1, "unitCents": 1000, "vatPercent": 20}
        ],
        "payment": {"dueDate": "2026-12-13"},
    }
    first = dict(base)
    first["amounts"] = {
        "netCents": 1000,
        "taxCents": 200,
        "grossCents": 1200,
        "currency": "EUR",
    }
    second = json.loads(json.dumps(first))
    second["amounts"]["netCents"] = 2000
    second["amounts"]["taxCents"] = 400
    second["amounts"]["grossCents"] = 2400
    second["lines"][0]["unitCents"] = 2000
    path = tmp_path / "translog.json"
    path.write_text(json.dumps([first, second]), encoding="utf-8")

    summary = profile_source("TRANSLOG", path)
    assert summary.rows_read == 2
    assert summary.rows_accepted == 1
    assert summary.rows_duplicate_conflicting == 1
    assert summary.total_net == Decimal("10.00")


def test_iter_normalized_keeps_source_order_and_row_numbers():
    spec = get_application("RETAIL")
    rows = list(iter_normalized(spec.code, DATA_DIR / spec.filename))
    assert len(rows) == 1500
    assert rows[0][0] == 1
    assert rows[-1][0] == 1500
    assert [number for number, _outcome in rows] == list(range(1, 1501))
    assert all(outcome.accepted for _number, outcome in rows)
