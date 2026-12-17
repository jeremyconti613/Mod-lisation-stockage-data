"""Tests du tableau de bord : rendu Streamlit réel (AppTest) sur données simulées.

Le rendu est exercé avec la **vraie** API de test de Streamlit
(``streamlit.testing.v1.AppTest``) sur ``app.py``, mais la couche de lecture
MySQL est **simulée** : ``dashboard.open_connection``, ``read_snapshot``,
``fetch_filter_options`` et ``fetch_snapshot`` sont remplacés par des
doublures en mémoire. Aucun socket n'est ouvert, aucun fichier ``.env`` n'est
lu, aucune base n'est requise : le test est déterministe et s'exécute dans un
``pytest -q`` nu.

Les vérifications MySQL réelles du chemin de consultation
(``dashboard.fetch_snapshot`` avec une connexion en lecture seule) restent
dans ``tests/test_mysql.py``.

Les filtres sont vérifiés par leurs **clés de widget sémantiques**
(``filter_applications``, ``filter_services``, ...) et par les filtres
effectivement transmis à la couche de lecture.
"""
from __future__ import annotations

import sys
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invoflow import dashboard  # noqa: E402

APP_PATH = ROOT / "app.py"


# ---------------------------------------------------------------------------
# Jeu de données simulé : mêmes totaux que le jeu initial, par service
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SimulatedGroup:
    application_code: str
    activity_label: str
    service_key: int
    service_name: str
    client_key: int
    supplier_key: int
    status_key: int
    invoice_count: int
    net_amount: Decimal
    vat_amount: Decimal
    ttc_source_amount: Decimal
    ttc_mismatch_count: int
    unknown_client_count: int

    @property
    def ttc_analytical_amount(self) -> Decimal:
        return self.net_amount + self.vat_amount


APPLICATIONS = (
    ("RETAIL", "Vente au détail", ("E-commerce", "Magasins")),
    ("TRANSLOG", "Transport et logistique", ("Fret", "Livraison")),
    ("DIGISERV", "Services numériques", ("Cloud", "Support")),
    ("EQUIPRO", "Équipements et maintenance", ("Maintenance", "Vente")),
)
APPLICATION_TOTALS = {
    # code: (factures, HT, TVA, TTC source, écarts TTC, clients manquants)
    "RETAIL": (1500, "2113744.78", "245397.83", "2359152.61", 10, 7),
    "TRANSLOG": (1250, "1734030.74", "209570.59", "1943610.33", 9, 6),
    "DIGISERV": (1250, "1727448.11", "203706.31", "1931163.42", 9, 6),
    "EQUIPRO": (1000, "1387460.58", "172586.91", "1560054.49", 7, 5),
}


def _split(total: Decimal) -> tuple[Decimal, Decimal]:
    first = (total / 2).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return first, total - first


def _simulated_groups() -> tuple[SimulatedGroup, ...]:
    groups: list[SimulatedGroup] = []
    service_key = 1
    for index, (code, label, services) in enumerate(APPLICATIONS, start=1):
        count, net, vat, ttc_source, mismatches, unknown = APPLICATION_TOTALS[code]
        first_count, second_count = count // 2, count - count // 2
        first_net, second_net = _split(Decimal(net))
        first_vat, second_vat = _split(Decimal(vat))
        first_source, second_source = _split(Decimal(ttc_source))
        first_mismatch, second_mismatch = mismatches // 2, mismatches - mismatches // 2
        first_unknown, second_unknown = unknown // 2, unknown - unknown // 2
        for position, service_name in enumerate(services):
            values = (
                (first_count, first_net, first_vat, first_source, first_mismatch,
                 first_unknown),
                (second_count, second_net, second_vat, second_source,
                 second_mismatch, second_unknown),
            )[position]
            groups.append(
                SimulatedGroup(
                    application_code=code,
                    activity_label=label,
                    service_key=service_key,
                    service_name=service_name,
                    client_key=100 + index,
                    supplier_key=200 + index,
                    status_key=300 + index,
                    invoice_count=values[0],
                    net_amount=values[1],
                    vat_amount=values[2],
                    ttc_source_amount=values[3],
                    ttc_mismatch_count=values[4],
                    unknown_client_count=values[5],
                )
            )
            service_key += 1
    return tuple(groups)


SIMULATED_GROUPS = _simulated_groups()


def _matches(group: SimulatedGroup, filters: dashboard.DashboardFilters) -> bool:
    if filters.application_codes and group.application_code not in filters.application_codes:
        return False
    if filters.service_keys and group.service_key not in filters.service_keys:
        return False
    if filters.client_keys and group.client_key not in filters.client_keys:
        return False
    if filters.supplier_keys and group.supplier_key not in filters.supplier_keys:
        return False
    if filters.status_keys and group.status_key not in filters.status_keys:
        return False
    return True


def _simulated_snapshot(
    filters: dashboard.DashboardFilters,
) -> dashboard.DashboardSnapshot:
    groups = [group for group in SIMULATED_GROUPS if _matches(group, filters)]
    invoice_count = sum(group.invoice_count for group in groups)
    net_amount = sum((group.net_amount for group in groups), Decimal("0"))
    vat_amount = sum((group.vat_amount for group in groups), Decimal("0"))
    ttc_source = sum((group.ttc_source_amount for group in groups), Decimal("0"))
    ttc_analytical = net_amount + vat_amount
    mismatch_count = sum(group.ttc_mismatch_count for group in groups)
    mismatch_gap = sum(
        (group.ttc_source_amount - group.ttc_analytical_amount for group in groups),
        Decimal("0"),
    )
    unknown_count = sum(group.unknown_client_count for group in groups)

    kpis = dashboard.Kpis(
        invoice_count=invoice_count,
        net_amount=net_amount,
        vat_amount=vat_amount,
        ttc_analytical_amount=ttc_analytical,
        ttc_source_amount=ttc_source,
        average_basket=(net_amount / invoice_count) if invoice_count else None,
        average_vat_rate=(vat_amount / net_amount) if net_amount else None,
        ttc_mismatch_count=mismatch_count,
        ttc_mismatch_gap=mismatch_gap,
        unknown_client_invoice_count=unknown_count,
    )

    by_application = tuple(
        dashboard.ApplicationRow(
            application_code=group.application_code,
            activity_label=group.activity_label,
            invoice_count=group.invoice_count,
            net_amount=group.net_amount,
            vat_amount=group.vat_amount,
            ttc_analytical_amount=group.ttc_analytical_amount,
        )
        for group in groups
    )
    by_service = tuple(
        dashboard.ServiceRow(
            application_code=group.application_code,
            service_name=group.service_name,
            invoice_count=group.invoice_count,
            net_amount=group.net_amount,
            vat_amount=group.vat_amount,
            ttc_analytical_amount=group.ttc_analytical_amount,
        )
        for group in groups
    )
    by_status = tuple(
        dashboard.StatusRow(
            application_code=group.application_code,
            raw_status="SIM",
            invoice_count=group.invoice_count,
            net_amount=group.net_amount,
            vat_amount=group.vat_amount,
            ttc_analytical_amount=group.ttc_analytical_amount,
        )
        for group in groups
    )
    by_client = tuple(
        dashboard.ClientRow(
            application_code=group.application_code,
            client_name=f"CLIENT-{group.application_code}",
            invoice_count=group.invoice_count,
            net_amount=group.net_amount,
            vat_amount=group.vat_amount,
            ttc_analytical_amount=group.ttc_analytical_amount,
        )
        for group in groups
    )
    by_supplier = tuple(
        dashboard.SupplierRow(
            application_code=group.application_code,
            supplier_code=f"SUP-{group.application_code}",
            supplier_name="SIMULATED",
            invoice_count=group.invoice_count,
            net_amount=group.net_amount,
            vat_amount=group.vat_amount,
            ttc_analytical_amount=group.ttc_analytical_amount,
        )
        for group in groups
    )
    time_series = (
        dashboard.MonthlyRow(
            calendar_year=2026,
            calendar_quarter=4,
            calendar_month=11,
            month_name="novembre",
            invoice_count=invoice_count,
            net_amount=net_amount,
            vat_amount=vat_amount,
            ttc_analytical_amount=ttc_analytical,
        ),
    )
    quality_issues = (
        dashboard.QualityIssueRow(
            severity="WARNING",
            rule_code="TTC_MISMATCH_RECALC",
            resolution="RECALCULATED",
            issue_count=mismatch_count,
        ),
        dashboard.QualityIssueRow(
            severity="WARNING",
            rule_code="BUYER_MISSING_UNKNOWN",
            resolution="UNKNOWN_MEMBER",
            issue_count=unknown_count,
        ),
    )
    detail = tuple(
        dashboard.DetailRow(
            application_code=group.application_code,
            invoice_number=f"{group.application_code}-{group.service_key}",
            invoice_date=date(2026, 11, 1),
            due_date=date(2026, 12, 1),
            service_name=group.service_name,
            client_name=f"CLIENT-{group.application_code}",
            client_is_unknown=group.unknown_client_count > 0,
            supplier_code=f"SUP-{group.application_code}",
            supplier_name="SIMULATED",
            raw_status="SIM",
            currency_code="EUR",
            document_type_code="380",
            net_amount=group.net_amount,
            vat_amount=group.vat_amount,
            ttc_analytical_amount=group.ttc_analytical_amount,
            ttc_source_amount=group.ttc_source_amount,
            ttc_mismatch_amount=(
                group.ttc_source_amount - group.ttc_analytical_amount
            ),
            single_line_label="PRESTATION",
        )
        for group in groups
    )
    return dashboard.DashboardSnapshot(
        kpis=kpis,
        time_series=time_series,
        by_application=by_application,
        by_service=by_service,
        by_status=by_status,
        by_client=by_client,
        by_supplier=by_supplier,
        quality_issues=quality_issues,
        detail=detail,
    )


def _simulated_options() -> dashboard.FilterOptions:
    applications = tuple(
        dashboard.ApplicationOption(code=code, activity_label=label)
        for code, label, _services in APPLICATIONS
    )
    services = tuple(
        dashboard.FilterOption(
            key=group.service_key,
            application_code=group.application_code,
            label=group.service_name,
        )
        for group in SIMULATED_GROUPS
    )
    clients = tuple(
        dashboard.FilterOption(
            key=group.client_key,
            application_code=group.application_code,
            label=f"CLIENT-{group.application_code}",
        )
        for group in SIMULATED_GROUPS[::2]
    )
    suppliers = tuple(
        dashboard.FilterOption(
            key=group.supplier_key,
            application_code=group.application_code,
            label=f"SUP-{group.application_code}",
        )
        for group in SIMULATED_GROUPS[::2]
    )
    statuses = tuple(
        dashboard.FilterOption(
            key=group.status_key,
            application_code=group.application_code,
            label="SIM",
        )
        for group in SIMULATED_GROUPS[::2]
    )
    return dashboard.FilterOptions(
        applications=applications,
        services=services,
        clients=clients,
        suppliers=suppliers,
        statuses=statuses,
        min_date=date(2026, 11, 1),
        max_date=date(2026, 11, 30),
    )


# ---------------------------------------------------------------------------
# Contrat de filtres (sans base, sans Streamlit)
# ---------------------------------------------------------------------------


def test_default_filters_apply_no_restriction():
    where, params = dashboard.build_where(dashboard.DashboardFilters())
    assert where.strip() == "WHERE f.currency_code = %s"
    assert params == ("EUR",)


def test_build_where_parameterizes_every_filter():
    filters = dashboard.DashboardFilters(
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 30),
        application_codes=("RETAIL", "TRANSLOG"),
        service_keys=(1, 2),
        client_keys=(3,),
        supplier_keys=(4, 5),
        status_keys=(6,),
    )
    where, params = dashboard.build_where(filters)
    assert "d.full_date >= %s" in where
    assert "d.full_date <= %s" in where
    assert "a.application_code IN (%s, %s)" in where
    assert "f.service_key IN (%s, %s)" in where
    assert "f.client_key IN (%s)" in where
    assert "f.supplier_key IN (%s, %s)" in where
    assert "f.status_key IN (%s)" in where
    assert params[0] == "EUR"
    assert date(2026, 11, 1) in params
    assert date(2026, 11, 30) in params
    assert "RETAIL" in params and "TRANSLOG" in params
    assert 1 in params and 6 in params


def test_filter_options_expose_display_labels():
    option = dashboard.FilterOption(
        key=12, application_code="RETAIL", label="E-commerce"
    )
    assert option.display_label == "RETAIL · E-commerce"


class _FakeCursor:
    def __init__(self, connection: "FakeConnection") -> None:
        self._connection = connection
        self._rows: list[dict] = []

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def execute(self, sql: str, params=()) -> None:
        self._rows = self._connection.rows_for(sql)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict]:
        return list(self._rows)

    def close(self) -> None:
        pass


class FakeConnection:
    """Connexion factice : renvoie des lignes simulées selon la requête."""

    def __init__(self, kpi_row: dict | None = None) -> None:
        self.kpi_row = kpi_row

    def rows_for(self, sql: str) -> list[dict]:
        text = " ".join(sql.split())
        if "unknown_client_invoice_count" in text:
            return [self.kpi_row] if self.kpi_row else []
        return []

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_kpis_on_an_empty_dataset_do_not_divide_by_zero():
    connection = FakeConnection(kpi_row=None)
    kpis = dashboard.fetch_kpis(connection, dashboard.DashboardFilters())
    assert kpis.invoice_count == 0
    assert kpis.net_amount == Decimal("0")
    assert kpis.average_basket is None
    assert kpis.average_vat_rate is None
    assert kpis.ttc_mismatch_count == 0


def test_kpis_are_computed_from_simulated_rows():
    connection = FakeConnection(
        kpi_row={
            "invoice_count": 4,
            "net_amount": Decimal("400.00"),
            "vat_amount": Decimal("80.00"),
            "ttc_analytical_amount": Decimal("480.00"),
            "ttc_source_amount": Decimal("485.00"),
            "unknown_client_invoice_count": 1,
            "ttc_mismatch_count": 1,
            "ttc_mismatch_gap": Decimal("5.00"),
        }
    )
    kpis = dashboard.fetch_kpis(connection, dashboard.DashboardFilters())
    assert kpis.invoice_count == 4
    assert kpis.net_amount == Decimal("400.00")
    assert kpis.average_basket == Decimal("100")
    assert kpis.average_vat_rate == Decimal("0.2")
    assert kpis.ttc_mismatch_count == 1
    assert kpis.ttc_mismatch_gap == Decimal("5.00")
    assert kpis.unknown_client_invoice_count == 1


# ---------------------------------------------------------------------------
# Streamlit réel (AppTest) sur couche de lecture simulée
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def app_test_class():
    """Classe AppTest de Streamlit ; ignoré si Streamlit n'est pas installé."""
    module = pytest.importorskip(
        "streamlit.testing.v1",
        reason="Streamlit n'est pas installé : le rendu AppTest est ignoré.",
    )
    return module.AppTest


@pytest.fixture
def simulated_app(monkeypatch, app_test_class):
    """Remplace la couche MySQL par une doublure en mémoire.

    Les filtres transmis par l'application sont capturés dans
    ``captured_filters`` pour être vérifiés.
    """
    captured: dict[str, Any] = {"filters": [], "connections": 0}

    def fake_open_connection(*args, **kwargs):
        captured["connections"] += 1
        return object()

    def fake_read_snapshot(connection):
        return nullcontext()

    def fake_fetch_filter_options(connection):
        return _simulated_options()

    def fake_fetch_snapshot(connection, filters=None):
        captured["filters"].append(filters)
        return _simulated_snapshot(filters or dashboard.DashboardFilters())

    monkeypatch.setattr(dashboard, "open_connection", fake_open_connection)
    monkeypatch.setattr(dashboard, "read_snapshot", fake_read_snapshot)
    monkeypatch.setattr(dashboard, "fetch_filter_options", fake_fetch_filter_options)
    monkeypatch.setattr(dashboard, "fetch_snapshot", fake_fetch_snapshot)
    return captured


def _widget_by_label(app, label: str):
    for widget in app.sidebar.multiselect:
        if widget.label == label:
            return widget
    raise AssertionError(f"Widget de barre latérale introuvable : {label}")


def _metrics(app) -> dict[str, str]:
    return {metric.label: metric.value for metric in app.metric}


EXPECTED_SIMULATED_KPIS = {
    "Volume facturé": "5 000",
    "Montant HT": "6 962 684,21 €",
    "Montant TVA": "831 261,64 €",
    "Montant TTC analytique": "7 793 945,85 €",
    "TTC source (audit)": "7 793 980,85 €",
    "Factures avec écart TTC": "35",
    "Écart cumulé TTC": "+35,00 €",
    "Factures rattachées au membre __UNKNOWN__": "24",
}


def test_app_renders_the_expected_kpis(simulated_app, app_test_class):
    app = app_test_class.from_file(str(APP_PATH), default_timeout=120)
    app.run()
    assert not app.exception, app.exception

    assert app.title[0].value == "INVOFLOW — Tableau de bord de facturation"
    assert [tab.label for tab in app.tabs] == [
        "Synthèse",
        "Répartitions",
        "Audit qualité",
        "Détail factures",
    ]

    metrics = _metrics(app)
    for label, expected in EXPECTED_SIMULATED_KPIS.items():
        assert metrics.get(label) == expected, f"KPI « {label} »"


def test_app_exposes_semantic_filter_widget_keys(simulated_app, app_test_class):
    app = app_test_class.from_file(str(APP_PATH), default_timeout=120)
    app.run()
    assert not app.exception, app.exception

    for key in (
        "filter_applications",
        "filter_services",
        "filter_clients",
        "filter_suppliers",
        "filter_statuses",
    ):
        assert key in app.session_state

    applications = _widget_by_label(app, "Applications")
    assert applications.value == []
    assert len(applications.options) == 4


def test_app_reports_selected_filters_through_widget_keys(
    simulated_app, app_test_class
):
    app = app_test_class.from_file(str(APP_PATH), default_timeout=120)
    app.run()
    assert not app.exception, app.exception

    _widget_by_label(app, "Applications").set_value(["RETAIL"]).run()
    assert not app.exception, app.exception

    # Clé de widget sémantique : c'est elle qui porte la sélection.
    assert app.session_state["filter_applications"] == ["RETAIL"]
    # Et la sélection est bien transmise à la couche de lecture.
    filters = simulated_app["filters"][-1]
    assert filters is not None
    assert filters.application_codes == ("RETAIL",)
    assert filters.service_keys == ()

    metrics = _metrics(app)
    assert metrics["Volume facturé"] == "1 500"
    assert metrics["Montant HT"] == "2 113 744,78 €"
    assert metrics["Montant TTC analytique"] == "2 359 142,61 €"


def test_app_reports_an_empty_result_for_an_impossible_filter(
    simulated_app, app_test_class
):
    """Application RETAIL + service TRANSLOG : aucun résultat attendu."""
    app = app_test_class.from_file(str(APP_PATH), default_timeout=120)
    app.run()
    assert not app.exception, app.exception

    translog_service = next(
        group.service_key
        for group in SIMULATED_GROUPS
        if group.application_code == "TRANSLOG"
    )
    _widget_by_label(app, "Applications").set_value(["RETAIL"]).run()
    _widget_by_label(app, "Services").set_value([translog_service]).run()
    assert not app.exception, app.exception

    assert app.session_state["filter_applications"] == ["RETAIL"]
    assert app.session_state["filter_services"] == [translog_service]
    filters = simulated_app["filters"][-1]
    assert filters.application_codes == ("RETAIL",)
    assert filters.service_keys == (translog_service,)

    metrics = _metrics(app)
    assert metrics["Volume facturé"] == "0"
    assert metrics["Montant HT"] == "0,00 €"
    messages = [element.value for element in app.info]
    assert "Aucune facture ne correspond aux filtres sélectionnés." in messages


def test_app_detail_table_lists_the_invoices(simulated_app, app_test_class):
    app = app_test_class.from_file(str(APP_PATH), default_timeout=120)
    app.run()
    assert not app.exception, app.exception

    frames = [frame.value for frame in app.dataframe]
    assert frames, "Le tableau de bord doit exposer des tableaux de données."
    detail = frames[-1]
    assert "N° facture" in detail.columns
    assert len(detail) == len(SIMULATED_GROUPS)
    assert set(detail["Application"]) == {
        "RETAIL",
        "TRANSLOG",
        "DIGISERV",
        "EQUIPRO",
    }


def test_app_reports_a_connection_failure(monkeypatch, app_test_class):
    """Connexion indisponible : message d'erreur explicite, sans socket."""

    def failing_open_connection(*args, **kwargs):
        raise RuntimeError("base de données simulée indisponible")

    monkeypatch.setattr(dashboard, "open_connection", failing_open_connection)

    app = app_test_class.from_file(str(APP_PATH), default_timeout=120)
    app.run()
    assert not app.exception, app.exception
    errors = [element.value for element in app.error]
    assert errors, "Une erreur de connexion doit être affichée."
    assert any(
        "Connexion à la base de données indisponible" in text for text in errors
    )
