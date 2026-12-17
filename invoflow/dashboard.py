"""Couche de consultation en lecture seule du tableau de bord INVOFLOW.

Toutes les requêtes sont des ``SELECT`` paramétrés et bornés (``LIMIT``) sur le
contrat de connexion ``invoflow.db`` (``DatabaseConfig.from_env`` puis
``connect``, résultats en dictionnaires). Les indicateurs suivent
``docs/model.md`` : période sur la date de facture, devise EUR, TTC analytique
``ttc_analytical_amount`` comme mesure de pilotage, états bruts par application.

Un instantané complet est chargé dans une transaction explicite en lecture seule
(``REPEATABLE READ`` + ``WITH CONSISTENT SNAPSHOT``) afin que KPI et répartitions
restent cohérents même pendant un import. Chaque membre lance Streamlit
localement ; seul MySQL est joint via le tunnel SSH/Tailscale.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Iterator

from . import db

SUPPORTED_CURRENCY = "EUR"
MAX_FILTER_OPTIONS = 2000
MAX_GROUP_ROWS = 1000
MAX_TIME_ROWS = 1000
MAX_DETAIL_ROWS = 500
MAX_AUDIT_ROWS = 200
ZERO = Decimal("0")

BASE_FROM = """
FROM fact_invoice f
JOIN dim_application a ON a.application_key = f.application_key
JOIN dim_date d ON d.date_key = f.invoice_date_key
JOIN dim_service s ON s.service_key = f.service_key
JOIN dim_client c ON c.client_key = f.client_key
JOIN dim_supplier su ON su.supplier_key = f.supplier_key
JOIN dim_status st ON st.status_key = f.status_key
"""

BREAKDOWN_MEASURES = """
    COUNT(*) AS invoice_count,
    COALESCE(SUM(f.net_amount), 0) AS net_amount,
    COALESCE(SUM(f.vat_amount), 0) AS vat_amount,
    COALESCE(SUM(f.ttc_analytical_amount), 0) AS ttc_analytical_amount
"""


@dataclass(frozen=True)
class ApplicationOption:
    code: str
    activity_label: str


@dataclass(frozen=True)
class FilterOption:
    key: int
    application_code: str
    label: str

    @property
    def display_label(self) -> str:
        return f"{self.application_code} · {self.label}"


@dataclass(frozen=True)
class FilterOptions:
    applications: tuple[ApplicationOption, ...] = ()
    services: tuple[FilterOption, ...] = ()
    clients: tuple[FilterOption, ...] = ()
    suppliers: tuple[FilterOption, ...] = ()
    statuses: tuple[FilterOption, ...] = ()
    min_date: date | None = None
    max_date: date | None = None


@dataclass(frozen=True)
class DashboardFilters:
    """Filtres approuvés ; un tuple vide signifie « aucune restriction »."""

    start_date: date | None = None
    end_date: date | None = None
    application_codes: tuple[str, ...] = ()
    service_keys: tuple[int, ...] = ()
    client_keys: tuple[int, ...] = ()
    supplier_keys: tuple[int, ...] = ()
    status_keys: tuple[int, ...] = ()


@dataclass(frozen=True)
class Kpis:
    invoice_count: int = 0
    net_amount: Decimal = ZERO
    vat_amount: Decimal = ZERO
    ttc_analytical_amount: Decimal = ZERO
    ttc_source_amount: Decimal = ZERO
    average_basket: Decimal | None = None
    average_vat_rate: Decimal | None = None
    ttc_mismatch_count: int = 0
    ttc_mismatch_gap: Decimal = ZERO
    unknown_client_invoice_count: int = 0


@dataclass(frozen=True)
class MonthlyRow:
    calendar_year: int
    calendar_quarter: int
    calendar_month: int
    month_name: str
    invoice_count: int = 0
    net_amount: Decimal = ZERO
    vat_amount: Decimal = ZERO
    ttc_analytical_amount: Decimal = ZERO


@dataclass(frozen=True)
class ApplicationRow:
    application_code: str
    activity_label: str
    invoice_count: int = 0
    net_amount: Decimal = ZERO
    vat_amount: Decimal = ZERO
    ttc_analytical_amount: Decimal = ZERO


@dataclass(frozen=True)
class ServiceRow:
    application_code: str
    service_name: str
    invoice_count: int = 0
    net_amount: Decimal = ZERO
    vat_amount: Decimal = ZERO
    ttc_analytical_amount: Decimal = ZERO


@dataclass(frozen=True)
class StatusRow:
    application_code: str
    raw_status: str
    invoice_count: int = 0
    net_amount: Decimal = ZERO
    vat_amount: Decimal = ZERO
    ttc_analytical_amount: Decimal = ZERO


@dataclass(frozen=True)
class ClientRow:
    application_code: str
    client_name: str
    is_unknown: bool = False
    invoice_count: int = 0
    net_amount: Decimal = ZERO
    vat_amount: Decimal = ZERO
    ttc_analytical_amount: Decimal = ZERO


@dataclass(frozen=True)
class SupplierRow:
    application_code: str
    supplier_code: str
    supplier_name: str
    invoice_count: int = 0
    net_amount: Decimal = ZERO
    vat_amount: Decimal = ZERO
    ttc_analytical_amount: Decimal = ZERO


@dataclass(frozen=True)
class DetailRow:
    application_code: str
    invoice_number: str
    invoice_date: date | None
    due_date: date | None
    service_name: str
    client_name: str
    client_is_unknown: bool
    supplier_code: str
    supplier_name: str
    raw_status: str
    currency_code: str
    document_type_code: str
    net_amount: Decimal
    vat_amount: Decimal
    ttc_analytical_amount: Decimal
    ttc_source_amount: Decimal
    ttc_mismatch_amount: Decimal
    single_line_label: str | None = None


@dataclass(frozen=True)
class QualityIssueRow:
    severity: str
    rule_code: str
    resolution: str
    issue_count: int = 0


@dataclass(frozen=True)
class DashboardSnapshot:
    kpis: Kpis = field(default_factory=Kpis)
    time_series: tuple[MonthlyRow, ...] = ()
    by_application: tuple[ApplicationRow, ...] = ()
    by_service: tuple[ServiceRow, ...] = ()
    by_status: tuple[StatusRow, ...] = ()
    by_client: tuple[ClientRow, ...] = ()
    by_supplier: tuple[SupplierRow, ...] = ()
    quality_issues: tuple[QualityIssueRow, ...] = ()
    detail: tuple[DetailRow, ...] = ()


def open_connection(env_file: str | None = None) -> Any:
    """Ouvre une connexion de lecture via le contrat ``invoflow.db``."""
    config = db.DatabaseConfig.from_env(env_file)
    return db.connect(config, autocommit=True)


@contextmanager
def read_snapshot(connection: Any) -> Iterator[Any]:
    """Transaction de lecture cohérente pour l'instantané complet du dashboard.

    La transaction est explicitement en lecture seule et ``REPEATABLE READ``
    avec un snapshot cohérent, puis annulée (rollback) à la sortie : aucune
    écriture n'est possible et aucune transaction longue ne reste ouverte
    pendant le rendu des résultats.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute(
                "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"
            )
        yield connection
    finally:
        try:
            connection.rollback()
        except Exception:
            pass


def close_connection(connection: Any) -> None:
    """Ferme une connexion sans masquer une éventuelle erreur applicative."""
    if connection is None:
        return
    try:
        connection.close()
    except Exception:
        pass


def _dec(value: Any) -> Decimal:
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _int(value: Any) -> int:
    if value is None:
        return 0
    return int(value)


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _fetchall(
    connection: Any, sql: str, params: Iterable[Any] = ()
) -> list[dict[str, Any]]:
    with connection.cursor() as cursor:
        cursor.execute(sql, tuple(params))
        rows = cursor.fetchall()
    return list(rows or ())


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _measure_fields(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "invoice_count": _int(row.get("invoice_count")),
        "net_amount": _dec(row.get("net_amount")),
        "vat_amount": _dec(row.get("vat_amount")),
        "ttc_analytical_amount": _dec(row.get("ttc_analytical_amount")),
    }


def _int_values(values: Iterable[Any]) -> tuple[int, ...]:
    return tuple(int(value) for value in values)


def build_where(filters: DashboardFilters) -> tuple[str, tuple[Any, ...]]:
    """Construit un WHERE paramétré sur le périmètre approuvé."""
    clauses: list[str] = ["f.currency_code = %s"]
    params: list[Any] = [SUPPORTED_CURRENCY]
    if filters.start_date is not None:
        clauses.append("d.full_date >= %s")
        params.append(filters.start_date)
    if filters.end_date is not None:
        clauses.append("d.full_date <= %s")
        params.append(filters.end_date)
    if filters.application_codes:
        codes = tuple(str(code) for code in filters.application_codes)
        placeholders = ", ".join(["%s"] * len(codes))
        clauses.append(f"a.application_code IN ({placeholders})")
        params.extend(codes)
    for column, values in (
        ("f.service_key", _int_values(filters.service_keys)),
        ("f.client_key", _int_values(filters.client_keys)),
        ("f.supplier_key", _int_values(filters.supplier_keys)),
        ("f.status_key", _int_values(filters.status_keys)),
    ):
        if values:
            placeholders = ", ".join(["%s"] * len(values))
            clauses.append(f"{column} IN ({placeholders})")
            params.extend(values)
    return " WHERE " + " AND ".join(clauses), tuple(params)


def fetch_filter_options(connection: Any) -> FilterOptions:
    application_rows = _fetchall(
        connection,
        f"""
        SELECT application_code, activity_label
        FROM dim_application
        ORDER BY application_code
        LIMIT {MAX_FILTER_OPTIONS}
        """,
    )
    service_rows = _fetchall(
        connection,
        f"""
        SELECT s.service_key, a.application_code, s.service_name
        FROM dim_service s
        JOIN dim_application a ON a.application_key = s.application_key
        ORDER BY a.application_code, s.service_name
        LIMIT {MAX_FILTER_OPTIONS}
        """,
    )
    client_rows = _fetchall(
        connection,
        f"""
        SELECT c.client_key, a.application_code, c.client_name
        FROM dim_client c
        JOIN dim_application a ON a.application_key = c.application_key
        ORDER BY a.application_code, c.is_unknown, c.client_name
        LIMIT {MAX_FILTER_OPTIONS}
        """,
    )
    supplier_rows = _fetchall(
        connection,
        f"""
        SELECT su.supplier_key, a.application_code, su.supplier_code, su.supplier_name
        FROM dim_supplier su
        JOIN dim_application a ON a.application_key = su.application_key
        ORDER BY a.application_code, su.supplier_code
        LIMIT {MAX_FILTER_OPTIONS}
        """,
    )
    status_rows = _fetchall(
        connection,
        f"""
        SELECT st.status_key, a.application_code, st.raw_status
        FROM dim_status st
        JOIN dim_application a ON a.application_key = st.application_key
        ORDER BY a.application_code, st.raw_status
        LIMIT {MAX_FILTER_OPTIONS}
        """,
    )
    range_rows = _fetchall(
        connection,
        f"""
        SELECT MIN(d.full_date) AS min_date, MAX(d.full_date) AS max_date
        FROM fact_invoice f
        JOIN dim_date d ON d.date_key = f.invoice_date_key
        WHERE f.currency_code = %s
        LIMIT 1
        """,
        (SUPPORTED_CURRENCY,),
    )

    min_date = None
    max_date = None
    if range_rows:
        min_date = _as_date(range_rows[0].get("min_date"))
        max_date = _as_date(range_rows[0].get("max_date"))
    return FilterOptions(
        applications=tuple(
            ApplicationOption(
                code=_text(row.get("application_code")),
                activity_label=_text(row.get("activity_label")),
            )
            for row in application_rows
        ),
        services=tuple(
            FilterOption(
                key=_int(row.get("service_key")),
                application_code=_text(row.get("application_code")),
                label=_text(row.get("service_name")),
            )
            for row in service_rows
        ),
        clients=tuple(
            FilterOption(
                key=_int(row.get("client_key")),
                application_code=_text(row.get("application_code")),
                label=_text(row.get("client_name")),
            )
            for row in client_rows
        ),
        suppliers=tuple(
            FilterOption(
                key=_int(row.get("supplier_key")),
                application_code=_text(row.get("application_code")),
                label=(
                    f"{_text(row.get('supplier_code'))} — "
                    f"{_text(row.get('supplier_name'))}"
                ),
            )
            for row in supplier_rows
        ),
        statuses=tuple(
            FilterOption(
                key=_int(row.get("status_key")),
                application_code=_text(row.get("application_code")),
                label=_text(row.get("raw_status")),
            )
            for row in status_rows
        ),
        min_date=min_date,
        max_date=max_date,
    )


def fetch_kpis(connection: Any, filters: DashboardFilters) -> Kpis:
    where, params = build_where(filters)
    rows = _fetchall(
        connection,
        f"""
        SELECT
            COUNT(*) AS invoice_count,
            COALESCE(SUM(f.net_amount), 0) AS net_amount,
            COALESCE(SUM(f.vat_amount), 0) AS vat_amount,
            COALESCE(SUM(f.ttc_analytical_amount), 0) AS ttc_analytical_amount,
            COALESCE(SUM(f.ttc_source_amount), 0) AS ttc_source_amount,
            COALESCE(SUM(CASE WHEN c.is_unknown = 1 THEN 1 ELSE 0 END), 0)
                AS unknown_client_invoice_count,
            COALESCE(SUM(
                CASE WHEN f.ttc_source_amount <> f.ttc_analytical_amount
                     THEN 1 ELSE 0 END
            ), 0) AS ttc_mismatch_count,
            COALESCE(SUM(
                CASE WHEN f.ttc_source_amount <> f.ttc_analytical_amount
                     THEN f.ttc_source_amount - f.ttc_analytical_amount
                     ELSE 0 END
            ), 0) AS ttc_mismatch_gap
        {BASE_FROM}
        {where}
        LIMIT 1
        """,
        params,
    )
    row = rows[0] if rows else {}
    invoice_count = _int(row.get("invoice_count"))
    net_amount = _dec(row.get("net_amount"))
    vat_amount = _dec(row.get("vat_amount"))
    average_basket = (
        net_amount / Decimal(invoice_count) if invoice_count > 0 else None
    )
    average_vat_rate = vat_amount / net_amount if net_amount > 0 else None
    return Kpis(
        invoice_count=invoice_count,
        net_amount=net_amount,
        vat_amount=vat_amount,
        ttc_analytical_amount=_dec(row.get("ttc_analytical_amount")),
        ttc_source_amount=_dec(row.get("ttc_source_amount")),
        average_basket=average_basket,
        average_vat_rate=average_vat_rate,
        ttc_mismatch_count=_int(row.get("ttc_mismatch_count")),
        ttc_mismatch_gap=_dec(row.get("ttc_mismatch_gap")),
        unknown_client_invoice_count=_int(
            row.get("unknown_client_invoice_count")
        ),
    )


def fetch_time_series(
    connection: Any, filters: DashboardFilters
) -> tuple[MonthlyRow, ...]:
    where, params = build_where(filters)
    rows = _fetchall(
        connection,
        f"""
        SELECT
            d.calendar_year AS calendar_year,
            d.calendar_quarter AS calendar_quarter,
            d.calendar_month AS calendar_month,
            d.month_name AS month_name,
            COUNT(*) AS invoice_count,
            COALESCE(SUM(f.net_amount), 0) AS net_amount,
            COALESCE(SUM(f.vat_amount), 0) AS vat_amount,
            COALESCE(SUM(f.ttc_analytical_amount), 0) AS ttc_analytical_amount
        {BASE_FROM}
        {where}
        GROUP BY
            d.calendar_year, d.calendar_quarter, d.calendar_month, d.month_name
        ORDER BY d.calendar_year, d.calendar_quarter, d.calendar_month
        LIMIT {MAX_TIME_ROWS}
        """,
        params,
    )
    return tuple(
        MonthlyRow(
            calendar_year=_int(row.get("calendar_year")),
            calendar_quarter=_int(row.get("calendar_quarter")),
            calendar_month=_int(row.get("calendar_month")),
            month_name=_text(row.get("month_name")),
            invoice_count=_int(row.get("invoice_count")),
            net_amount=_dec(row.get("net_amount")),
            vat_amount=_dec(row.get("vat_amount")),
            ttc_analytical_amount=_dec(row.get("ttc_analytical_amount")),
        )
        for row in rows
    )


def _fetch_breakdown_rows(
    connection: Any,
    filters: DashboardFilters,
    projection: str,
    tail: str,
) -> list[dict[str, Any]]:
    where, params = build_where(filters)
    return _fetchall(
        connection,
        f"""
        SELECT
            {projection},
            {BREAKDOWN_MEASURES}
        {BASE_FROM}
        {where}
        {tail}
        LIMIT {MAX_GROUP_ROWS}
        """,
        params,
    )


def fetch_by_application(
    connection: Any, filters: DashboardFilters
) -> tuple[ApplicationRow, ...]:
    rows = _fetch_breakdown_rows(
        connection,
        filters,
        "a.application_code AS application_code, "
        "a.activity_label AS activity_label",
        "GROUP BY a.application_key, a.application_code, a.activity_label "
        "ORDER BY ttc_analytical_amount DESC, a.application_code",
    )
    return tuple(
        ApplicationRow(
            application_code=_text(row.get("application_code")),
            activity_label=_text(row.get("activity_label")),
            **_measure_fields(row),
        )
        for row in rows
    )


def fetch_by_service(
    connection: Any, filters: DashboardFilters
) -> tuple[ServiceRow, ...]:
    rows = _fetch_breakdown_rows(
        connection,
        filters,
        "a.application_code AS application_code, "
        "s.service_name AS service_name",
        "GROUP BY s.service_key, a.application_code, s.service_name "
        "ORDER BY a.application_code, ttc_analytical_amount DESC, s.service_name",
    )
    return tuple(
        ServiceRow(
            application_code=_text(row.get("application_code")),
            service_name=_text(row.get("service_name")),
            **_measure_fields(row),
        )
        for row in rows
    )


def fetch_by_status(
    connection: Any, filters: DashboardFilters
) -> tuple[StatusRow, ...]:
    rows = _fetch_breakdown_rows(
        connection,
        filters,
        "a.application_code AS application_code, "
        "st.raw_status AS raw_status",
        "GROUP BY st.status_key, a.application_code, st.raw_status "
        "ORDER BY a.application_code, st.raw_status",
    )
    return tuple(
        StatusRow(
            application_code=_text(row.get("application_code")),
            raw_status=_text(row.get("raw_status")),
            **_measure_fields(row),
        )
        for row in rows
    )


def fetch_by_client(
    connection: Any, filters: DashboardFilters
) -> tuple[ClientRow, ...]:
    rows = _fetch_breakdown_rows(
        connection,
        filters,
        "a.application_code AS application_code, "
        "c.client_name AS client_name, c.is_unknown AS is_unknown",
        "GROUP BY c.client_key, a.application_code, c.client_name, c.is_unknown "
        "ORDER BY ttc_analytical_amount DESC, a.application_code, c.client_name",
    )
    return tuple(
        ClientRow(
            application_code=_text(row.get("application_code")),
            client_name=_text(row.get("client_name")),
            is_unknown=bool(_int(row.get("is_unknown"))),
            **_measure_fields(row),
        )
        for row in rows
    )


def fetch_by_supplier(
    connection: Any, filters: DashboardFilters
) -> tuple[SupplierRow, ...]:
    rows = _fetch_breakdown_rows(
        connection,
        filters,
        "a.application_code AS application_code, "
        "su.supplier_code AS supplier_code, "
        "su.supplier_name AS supplier_name",
        "GROUP BY su.supplier_key, a.application_code, "
        "su.supplier_code, su.supplier_name "
        "ORDER BY ttc_analytical_amount DESC, a.application_code, "
        "su.supplier_code",
    )
    return tuple(
        SupplierRow(
            application_code=_text(row.get("application_code")),
            supplier_code=_text(row.get("supplier_code")),
            supplier_name=_text(row.get("supplier_name")),
            **_measure_fields(row),
        )
        for row in rows
    )


def fetch_quality_issues(
    connection: Any, filters: DashboardFilters
) -> tuple[QualityIssueRow, ...]:
    where, params = build_where(filters)
    rows = _fetchall(
        connection,
        f"""
        SELECT
            qi.severity AS severity,
            qi.rule_code AS rule_code,
            qi.resolution AS resolution,
            COUNT(*) AS issue_count
        FROM quality_issue qi
        JOIN etl_source_record esr
          ON esr.load_batch_id = qi.load_batch_id
         AND esr.source_row_number = qi.source_row_number
        JOIN fact_invoice f ON f.invoice_key = esr.invoice_key
        JOIN dim_application a ON a.application_key = f.application_key
        JOIN dim_date d ON d.date_key = f.invoice_date_key
        JOIN dim_service s ON s.service_key = f.service_key
        JOIN dim_client c ON c.client_key = f.client_key
        JOIN dim_supplier su ON su.supplier_key = f.supplier_key
        JOIN dim_status st ON st.status_key = f.status_key
        {where}
        GROUP BY qi.severity, qi.rule_code, qi.resolution
        ORDER BY qi.severity, qi.rule_code, qi.resolution
        LIMIT {MAX_AUDIT_ROWS}
        """,
        params,
    )
    return tuple(
        QualityIssueRow(
            severity=_text(row.get("severity")),
            rule_code=_text(row.get("rule_code")),
            resolution=_text(row.get("resolution")),
            issue_count=_int(row.get("issue_count")),
        )
        for row in rows
    )


def fetch_detail(
    connection: Any, filters: DashboardFilters
) -> tuple[DetailRow, ...]:
    where, params = build_where(filters)
    rows = _fetchall(
        connection,
        f"""
        SELECT
            a.application_code AS application_code,
            f.invoice_number AS invoice_number,
            d.full_date AS invoice_date,
            dd.full_date AS due_date,
            s.service_name AS service_name,
            c.client_name AS client_name,
            c.is_unknown AS client_is_unknown,
            su.supplier_code AS supplier_code,
            su.supplier_name AS supplier_name,
            st.raw_status AS raw_status,
            f.currency_code AS currency_code,
            f.document_type_code AS document_type_code,
            f.net_amount AS net_amount,
            f.vat_amount AS vat_amount,
            f.ttc_analytical_amount AS ttc_analytical_amount,
            f.ttc_source_amount AS ttc_source_amount,
            (f.ttc_source_amount - f.ttc_analytical_amount)
                AS ttc_mismatch_amount,
            f.single_line_label AS single_line_label
        {BASE_FROM}
        LEFT JOIN dim_date dd ON dd.date_key = f.due_date_key
        {where}
        ORDER BY d.full_date DESC, a.application_code, f.invoice_number
        LIMIT {MAX_DETAIL_ROWS}
        """,
        params,
    )
    return tuple(
        DetailRow(
            application_code=_text(row.get("application_code")),
            invoice_number=_text(row.get("invoice_number")),
            invoice_date=_as_date(row.get("invoice_date")),
            due_date=_as_date(row.get("due_date")),
            service_name=_text(row.get("service_name")),
            client_name=_text(row.get("client_name")),
            client_is_unknown=bool(_int(row.get("client_is_unknown"))),
            supplier_code=_text(row.get("supplier_code")),
            supplier_name=_text(row.get("supplier_name")),
            raw_status=_text(row.get("raw_status")),
            currency_code=_text(row.get("currency_code")),
            document_type_code=_text(row.get("document_type_code")),
            net_amount=_dec(row.get("net_amount")),
            vat_amount=_dec(row.get("vat_amount")),
            ttc_analytical_amount=_dec(row.get("ttc_analytical_amount")),
            ttc_source_amount=_dec(row.get("ttc_source_amount")),
            ttc_mismatch_amount=_dec(row.get("ttc_mismatch_amount")),
            single_line_label=(
                None
                if row.get("single_line_label") is None
                else str(row.get("single_line_label"))
            ),
        )
        for row in rows
    )


def fetch_snapshot(
    connection: Any, filters: DashboardFilters | None = None
) -> DashboardSnapshot:
    """Charge tous les indicateurs et tableaux du périmètre filtré."""
    active_filters = filters or DashboardFilters()
    return DashboardSnapshot(
        kpis=fetch_kpis(connection, active_filters),
        time_series=fetch_time_series(connection, active_filters),
        by_application=fetch_by_application(connection, active_filters),
        by_service=fetch_by_service(connection, active_filters),
        by_status=fetch_by_status(connection, active_filters),
        by_client=fetch_by_client(connection, active_filters),
        by_supplier=fetch_by_supplier(connection, active_filters),
        quality_issues=fetch_quality_issues(connection, active_filters),
        detail=fetch_detail(connection, active_filters),
    )
