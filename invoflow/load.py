"""Chargement transactionnel des quatre sources INVOFLOW vers le schéma en étoile.

Commandes CLI :

    python -m invoflow.load prepare-db [--ddl sql/01_warehouse.sql]
    python -m invoflow.load import [--source all|retail|translog|digiserv|equipro]
    python -m invoflow.load profile [--source all|...]

Le chargement normal crée un lot `LOAD` par fichier source, résout les
dimensions, insère les faits par paquets transactionnels et trace chaque
enregistrement source. Un rejeu identique est tracé `DUPLICATE` sans modifier
`fact_invoice` ni marquer de groupe sale. Le chemin `CORRECTION` contrôlé
n'est pas implémenté ici : il relève du worker OLAP.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import db
from .normalize import (
    SOURCE_CHOICES,
    UNKNOWN_CLIENT_NAME,
    ApplicationDefinition,
    NormalizationOutcome,
    NormalizedInvoice,
    QualityIssue,
    date_dimension_row,
    get_application,
    iter_normalized,
    profile_source,
)

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "Cours" / "donnees"
DEFAULT_DDL_PATH = Path(__file__).resolve().parents[1] / "sql" / "01_warehouse.sql"
DEFAULT_DATASET_NAME = "invoflow_initial"
DEFAULT_BATCH_SIZE = 1000
MAX_BATCH_SIZE = 5000

FACT_PAYLOAD_COLUMNS = (
    "invoice_date_key",
    "due_date_key",
    "service_key",
    "client_key",
    "supplier_key",
    "status_key",
    "currency_code",
    "document_type_code",
    "vat_category_code",
    "single_line_label",
    "single_line_quantity",
    "single_line_unit_price",
    "single_line_vat_rate",
    "net_amount",
    "vat_amount",
    "ttc_source_amount",
)
FACT_INSERT_COLUMNS = (
    ("application_key", "invoice_number")
    + FACT_PAYLOAD_COLUMNS
    + ("last_load_batch_id",)
)
_FACT_INSERT_SQL = (
    f"INSERT INTO fact_invoice ({', '.join(FACT_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join(['%s'] * len(FACT_INSERT_COLUMNS))})"
)
_FACT_SELECT_PAYLOAD = ", ".join(FACT_PAYLOAD_COLUMNS)
_TRACE_INSERT_SQL = (
    "INSERT INTO etl_source_record "
    "(load_batch_id, source_row_number, invoice_key, invoice_number, "
    "disposition, reason_code) VALUES (%s, %s, %s, %s, %s, %s)"
)
_ISSUE_INSERT_SQL = (
    "INSERT INTO quality_issue "
    "(load_batch_id, source_row_number, rule_code, severity, field_name, "
    "source_value, expected_value, message, resolution) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_GROUP_MARK_SQL = (
    "INSERT INTO agg_refresh_group "
    "(date_key, service_key, first_marked_at, last_marked_at) "
    "VALUES (%s, %s, NOW(6), NOW(6)) "
    "ON DUPLICATE KEY UPDATE last_marked_at = NOW(6)"
)


def _scalar(row: Any) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()))
    if isinstance(row, (tuple, list)):
        return row[0]
    return row


def _clip_text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass
class Totals:
    invoice_count: int = 0
    net_amount: Decimal = Decimal("0")
    vat_amount: Decimal = Decimal("0")
    ttc_source_amount: Decimal = Decimal("0")
    ttc_analytical_amount: Decimal = Decimal("0")

    def add_invoice(self, invoice: NormalizedInvoice) -> None:
        self.invoice_count += 1
        self.net_amount += invoice.net_amount
        self.vat_amount += invoice.vat_amount
        self.ttc_source_amount += invoice.ttc_source_amount
        self.ttc_analytical_amount += invoice.net_amount + invoice.vat_amount

    @classmethod
    def merge(cls, totals_list: Sequence["Totals"]) -> "Totals":
        merged = cls()
        for totals in totals_list:
            merged.invoice_count += totals.invoice_count
            merged.net_amount += totals.net_amount
            merged.vat_amount += totals.vat_amount
            merged.ttc_source_amount += totals.ttc_source_amount
            merged.ttc_analytical_amount += totals.ttc_analytical_amount
        return merged

    def to_dict(self) -> dict[str, Any]:
        return {
            "invoice_count": self.invoice_count,
            "net_amount": str(self.net_amount),
            "vat_amount": str(self.vat_amount),
            "ttc_source_amount": str(self.ttc_source_amount),
            "ttc_analytical_amount": str(self.ttc_analytical_amount),
        }


@dataclass
class LoadSummary:
    application_code: str
    source_key: str
    source_file: str
    dataset_name: str
    load_batch_id: int
    status: str
    file_sha256: str | None = None
    rows_read: int = 0
    rows_accepted: int = 0
    rows_rejected: int = 0
    rows_duplicate_identical: int = 0
    rows_duplicate_conflicting: int = 0
    warning_count: int = 0
    error_issue_count: int = 0
    batch_totals: Totals = field(default_factory=Totals)
    application_totals: Totals = field(default_factory=Totals)

    @property
    def rows_duplicate(self) -> int:
        return self.rows_duplicate_identical + self.rows_duplicate_conflicting

    def to_dict(self) -> dict[str, Any]:
        return {
            "application_code": self.application_code,
            "source_key": self.source_key,
            "source_file": self.source_file,
            "dataset_name": self.dataset_name,
            "load_batch_id": self.load_batch_id,
            "status": self.status,
            "file_sha256": self.file_sha256,
            "rows_read": self.rows_read,
            "rows_accepted": self.rows_accepted,
            "rows_rejected": self.rows_rejected,
            "rows_duplicate": self.rows_duplicate,
            "rows_duplicate_identical": self.rows_duplicate_identical,
            "rows_duplicate_conflicting": self.rows_duplicate_conflicting,
            "warning_count": self.warning_count,
            "error_issue_count": self.error_issue_count,
            "batch_totals": self.batch_totals.to_dict(),
            "application_totals": self.application_totals.to_dict(),
        }


def _select_key(
    cursor: Any, sql: str, params: tuple[Any, ...]
) -> int:
    cursor.execute(sql, params)
    row = cursor.fetchone()
    key = _scalar(row)
    if key is None:
        raise RuntimeError("Clé de dimension introuvable après upsert.")
    return int(key)


def _ensure_application(cursor: Any, spec: ApplicationDefinition) -> int:
    cursor.execute(
        "INSERT INTO dim_application "
        "(application_code, activity_label, source_format) VALUES (%s, %s, %s) "
        "ON DUPLICATE KEY UPDATE "
        "activity_label = VALUES(activity_label), "
        "source_format = VALUES(source_format)",
        (spec.code, spec.activity_label, spec.source_format),
    )
    return _select_key(
        cursor,
        "SELECT application_key FROM dim_application WHERE application_code = %s",
        (spec.code,),
    )


def _ensure_currency(cursor: Any, currency_code: str, label: str) -> None:
    cursor.execute(
        "INSERT INTO dim_currency (currency_code, currency_label) VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE currency_label = VALUES(currency_label)",
        (currency_code, label),
    )


def _ensure_client(
    cursor: Any, application_key: int, client_name: str, is_unknown: bool
) -> int:
    cursor.execute(
        "INSERT INTO dim_client "
        "(application_key, client_name, is_unknown) VALUES (%s, %s, %s) "
        "ON DUPLICATE KEY UPDATE is_unknown = VALUES(is_unknown)",
        (application_key, client_name, 1 if is_unknown else 0),
    )
    return _select_key(
        cursor,
        "SELECT client_key FROM dim_client "
        "WHERE application_key = %s AND client_name = %s",
        (application_key, client_name),
    )


_DIMENSION_MISSING = object()


class _DimensionResolver:
    """Résout les dimensions en lecture puis n'écrit (SCD1) que pour les
    factures réellement acceptées dans le lot.

    `plan()` ne fait que des lookups (caches + SELECT ciblés sur les clés
    naturelles absentes) : aucun rejet ni doublon ne peut modifier un libellé
    de dimension. `apply()` n'est appelé que pour une facture acceptée.
    """

    def __init__(
        self,
        connection: Any,
        application_key: int,
        spec: ApplicationDefinition,
        *,
        unknown_client_key: int,
        currency_code: str,
    ) -> None:
        self.connection = connection
        self.application_key = application_key
        self.spec = spec
        self.ensured_dates: set[int] = set()
        self.services: dict[str, int | None] = {}
        self.clients: dict[str, int | None] = {UNKNOWN_CLIENT_NAME: unknown_client_key}
        self.suppliers: dict[str, int | None] = {}
        self.statuses: dict[str, int | None] = {}
        self.currencies: set[str] = {currency_code}
        self.ensured_services: set[str] = set()
        # Le client inconnu est créé dans la transaction d'ouverture du lot.
        self.ensured_clients: set[str] = {UNKNOWN_CLIENT_NAME}
        self.ensured_supplier_names: dict[str, str] = {}
        self.ensured_statuses: set[str] = set()

    def _lookup_key(
        self, cache: dict[str, int | None], natural: str, sql: str
    ) -> int | None:
        if natural in cache:
            return cache[natural]
        with self.connection.cursor() as cursor:
            cursor.execute(sql, (self.application_key, natural))
            row = cursor.fetchone()
        key = _scalar(row)
        key_int = int(key) if key is not None else None
        cache[natural] = key_int
        return key_int

    def _lookup_service(self, service_name: str) -> int | None:
        return self._lookup_key(
            self.services,
            service_name,
            "SELECT service_key FROM dim_service "
            "WHERE application_key = %s AND service_name = %s",
        )

    def _lookup_client(self, client_name: str) -> int | None:
        return self._lookup_key(
            self.clients,
            client_name,
            "SELECT client_key FROM dim_client "
            "WHERE application_key = %s AND client_name = %s",
        )

    def _lookup_supplier(self, supplier_code: str) -> int | None:
        return self._lookup_key(
            self.suppliers,
            supplier_code,
            "SELECT supplier_key FROM dim_supplier "
            "WHERE application_key = %s AND supplier_code = %s",
        )

    def _lookup_status(self, raw_status: str) -> int | None:
        return self._lookup_key(
            self.statuses,
            raw_status,
            "SELECT status_key FROM dim_status "
            "WHERE application_key = %s AND raw_status = %s",
        )

    @staticmethod
    def _identity(kind: str, natural: str, key: int | None) -> Any:
        if key is not None:
            return key
        # Sentinelle stable le temps du paquet pour une clé absente de la base.
        return ("__new_dimension__", kind, natural)

    def plan(self, invoice: NormalizedInvoice) -> dict[str, Any]:
        """Charge utile de comparaison sans aucune écriture de dimension."""
        service_key = self._lookup_service(invoice.service_name)
        client_key = self._lookup_client(invoice.client_name)
        supplier_key = self._lookup_supplier(invoice.supplier_code)
        status_key = self._lookup_status(invoice.raw_status)
        return {
            "invoice_date_key": invoice.invoice_date_key,
            "due_date_key": invoice.due_date_key,
            "service_key": self._identity("service", invoice.service_name, service_key),
            "client_key": self._identity("client", invoice.client_name, client_key),
            "supplier_key": self._identity(
                "supplier", invoice.supplier_code, supplier_key
            ),
            "status_key": self._identity("status", invoice.raw_status, status_key),
            "currency_code": invoice.currency_code,
            "document_type_code": invoice.document_type_code,
            "vat_category_code": None,
            "single_line_label": invoice.single_line_label,
            "single_line_quantity": invoice.single_line_quantity,
            "single_line_unit_price": invoice.single_line_unit_price,
            "single_line_vat_rate": invoice.single_line_vat_rate,
            "net_amount": invoice.net_amount,
            "vat_amount": invoice.vat_amount,
            "ttc_source_amount": invoice.ttc_source_amount,
        }

    def _apply_date(self, day: Any, date_key: int) -> int:
        if date_key in self.ensured_dates:
            return date_key
        with self.connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO dim_date "
                "(date_key, full_date, calendar_year, calendar_quarter, "
                "calendar_month, month_name, day_of_month, iso_week, "
                "day_of_week, day_name, is_weekend) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE date_key = VALUES(date_key)",
                date_dimension_row(day),
            )
        self.ensured_dates.add(date_key)
        return date_key

    def _apply_service(self, service_name: str) -> int:
        key = self.services.get(service_name, _DIMENSION_MISSING)
        if service_name not in self.ensured_services or not isinstance(key, int):
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO dim_service "
                    "(application_key, service_name, source_field) "
                    "VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE source_field = VALUES(source_field)",
                    (self.application_key, service_name, self.spec.service_field),
                )
                key = _select_key(
                    cursor,
                    "SELECT service_key FROM dim_service "
                    "WHERE application_key = %s AND service_name = %s",
                    (self.application_key, service_name),
                )
            self.services[service_name] = int(key)
            self.ensured_services.add(service_name)
        return int(key)

    def _apply_client(self, client_name: str) -> int:
        key = self.clients.get(client_name, _DIMENSION_MISSING)
        if client_name not in self.ensured_clients or not isinstance(key, int):
            with self.connection.cursor() as cursor:
                key = _ensure_client(
                    cursor,
                    self.application_key,
                    client_name,
                    client_name == UNKNOWN_CLIENT_NAME,
                )
            self.clients[client_name] = int(key)
            self.ensured_clients.add(client_name)
        return int(key)

    def _apply_supplier(self, supplier_code: str, supplier_name: str) -> int:
        key = self.suppliers.get(supplier_code, _DIMENSION_MISSING)
        last_name = self.ensured_supplier_names.get(supplier_code, _DIMENSION_MISSING)
        if last_name != supplier_name or not isinstance(key, int):
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO dim_supplier "
                    "(application_key, supplier_code, supplier_name) "
                    "VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE supplier_name = VALUES(supplier_name)",
                    (self.application_key, supplier_code, supplier_name),
                )
                key = _select_key(
                    cursor,
                    "SELECT supplier_key FROM dim_supplier "
                    "WHERE application_key = %s AND supplier_code = %s",
                    (self.application_key, supplier_code),
                )
            self.suppliers[supplier_code] = int(key)
            self.ensured_supplier_names[supplier_code] = supplier_name
        return int(key)

    def _apply_status(self, raw_status: str) -> int:
        key = self.statuses.get(raw_status, _DIMENSION_MISSING)
        if raw_status not in self.ensured_statuses or not isinstance(key, int):
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO dim_status "
                    "(application_key, raw_status, source_field) "
                    "VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE source_field = VALUES(source_field)",
                    (self.application_key, raw_status, self.spec.status_field),
                )
                key = _select_key(
                    cursor,
                    "SELECT status_key FROM dim_status "
                    "WHERE application_key = %s AND raw_status = %s",
                    (self.application_key, raw_status),
                )
            self.statuses[raw_status] = int(key)
            self.ensured_statuses.add(raw_status)
        return int(key)

    def _ensure_currency_if_needed(self, currency_code: str) -> None:
        if currency_code in self.currencies:
            return
        with self.connection.cursor() as cursor:
            _ensure_currency(cursor, currency_code, currency_code)
        self.currencies.add(currency_code)

    def apply(self, invoice: NormalizedInvoice) -> dict[str, Any]:
        """Crée/met à jour les dimensions SCD1 et retourne les clés réelles."""
        self._ensure_currency_if_needed(invoice.currency_code)
        invoice_date_key = self._apply_date(
            invoice.invoice_date, invoice.invoice_date_key
        )
        due_date_key = (
            self._apply_date(invoice.due_date, invoice.due_date_key)
            if invoice.due_date is not None and invoice.due_date_key is not None
            else None
        )
        service_key = self._apply_service(invoice.service_name)
        client_key = self._apply_client(invoice.client_name)
        supplier_key = self._apply_supplier(
            invoice.supplier_code, invoice.supplier_name
        )
        status_key = self._apply_status(invoice.raw_status)
        return {
            "invoice_date_key": invoice_date_key,
            "due_date_key": due_date_key,
            "service_key": service_key,
            "client_key": client_key,
            "supplier_key": supplier_key,
            "status_key": status_key,
            "currency_code": invoice.currency_code,
            "document_type_code": invoice.document_type_code,
            "vat_category_code": None,
            "single_line_label": invoice.single_line_label,
            "single_line_quantity": invoice.single_line_quantity,
            "single_line_unit_price": invoice.single_line_unit_price,
            "single_line_vat_rate": invoice.single_line_vat_rate,
            "net_amount": invoice.net_amount,
            "vat_amount": invoice.vat_amount,
            "ttc_source_amount": invoice.ttc_source_amount,
        }


@dataclass
class _ChunkItem:
    row_number: int
    disposition: str
    reason_code: str | None
    invoice_number: str | None
    key_ref: str | None = None
    existing_key: int | None = None
    resolved: dict[str, Any] | None = None
    issues: list[QualityIssue] = field(default_factory=list)


@dataclass
class _ChunkStats:
    rows_read: int = 0
    rows_accepted: int = 0
    rows_rejected: int = 0
    duplicate_identical: int = 0
    duplicate_conflicting: int = 0
    warning_count: int = 0
    error_issue_count: int = 0
    totals: Totals = field(default_factory=Totals)

    @property
    def rows_duplicate(self) -> int:
        return self.duplicate_identical + self.duplicate_conflicting


def _conflict_issue(invoice_number: str) -> QualityIssue:
    return QualityIssue(
        rule_code="CONFLICTING_DUPLICATE",
        severity="ERROR",
        field_name="invoice_number",
        source_value=_clip_text(invoice_number, 255),
        expected_value=None,
        message=(
            "Doublon de clé avec une charge utile différente : la facture "
            "existante n'est pas modifiée."
        ),
        resolution="NOT_APPLIED",
    )


def _fetch_existing(
    cursor: Any,
    application_key: int,
    invoice_numbers: Iterable[str],
) -> dict[str, tuple[int, tuple[Any, ...]]]:
    numbers = list(
        {number.casefold(): number for number in invoice_numbers}.values()
    )
    if not numbers:
        return {}
    placeholders = ", ".join(["%s"] * len(numbers))
    cursor.execute(
        f"SELECT invoice_key, invoice_number, {_FACT_SELECT_PAYLOAD} "
        f"FROM fact_invoice WHERE application_key = %s "
        f"AND invoice_number IN ({placeholders})",
        [application_key, *numbers],
    )
    existing: dict[str, tuple[int, tuple[Any, ...]]] = {}
    for row in cursor.fetchall():
        payload = tuple(row[column] for column in FACT_PAYLOAD_COLUMNS)
        existing[str(row["invoice_number"]).casefold()] = (
            int(row["invoice_key"]),
            payload,
        )
    return existing


def _flush_chunk(
    connection: Any,
    resolver: _DimensionResolver,
    application_key: int,
    batch_id: int,
    chunk: Sequence[tuple[int, NormalizationOutcome]],
) -> _ChunkStats:
    """Traite un paquet dans une transaction unique (faits + traces + file)."""
    stats = _ChunkStats(rows_read=len(chunk))
    accepted_numbers = [
        outcome.invoice.invoice_number
        for _row_number, outcome in chunk
        if outcome.invoice is not None
    ]

    with connection.cursor() as cursor:
        existing = _fetch_existing(cursor, application_key, accepted_numbers)

    # Phase lecture seule : tous les plans de comparaison du paquet sont
    # calculés avant toute écriture de dimension. Une sentinelle de clé absente
    # reste donc stable pour les doublons internes au paquet.
    plans: dict[int, dict[str, Any]] = {}
    for row_number, outcome in chunk:
        if outcome.invoice is not None:
            plans[row_number] = resolver.plan(outcome.invoice)

    new_seen_payloads: dict[str, tuple[Any, ...]] = {}
    new_invoices: list[tuple[NormalizedInvoice, dict[str, Any]]] = []
    pending: list[_ChunkItem] = []

    for row_number, outcome in chunk:
        if outcome.invoice is None:
            item = _ChunkItem(
                row_number=row_number,
                disposition="REJECTED",
                reason_code=outcome.reason_code or "REJECTED",
                invoice_number=outcome.invoice_number,
                issues=list(outcome.issues),
            )
            pending.append(item)
            stats.rows_rejected += 1
            continue

        invoice = outcome.invoice
        payload = tuple(
            plans[row_number][column] for column in FACT_PAYLOAD_COLUMNS
        )
        lookup = invoice.invoice_number.casefold()

        if lookup in existing:
            existing_key, existing_payload = existing[lookup]
            if existing_payload == payload:
                item = _ChunkItem(
                    row_number=row_number,
                    disposition="DUPLICATE",
                    reason_code="IDENTICAL_REPLAY",
                    invoice_number=invoice.invoice_number,
                    existing_key=existing_key,
                )
                stats.duplicate_identical += 1
            else:
                item = _ChunkItem(
                    row_number=row_number,
                    disposition="DUPLICATE",
                    reason_code="CONFLICTING_DUPLICATE",
                    invoice_number=invoice.invoice_number,
                    existing_key=existing_key,
                    issues=[_conflict_issue(invoice.invoice_number)],
                )
                stats.duplicate_conflicting += 1
            pending.append(item)
            continue

        if lookup in new_seen_payloads:
            if new_seen_payloads[lookup] == payload:
                item = _ChunkItem(
                    row_number=row_number,
                    disposition="DUPLICATE",
                    reason_code="IDENTICAL_REPLAY",
                    invoice_number=invoice.invoice_number,
                    key_ref=invoice.invoice_number,
                )
                stats.duplicate_identical += 1
            else:
                item = _ChunkItem(
                    row_number=row_number,
                    disposition="DUPLICATE",
                    reason_code="CONFLICTING_DUPLICATE",
                    invoice_number=invoice.invoice_number,
                    key_ref=invoice.invoice_number,
                    issues=[_conflict_issue(invoice.invoice_number)],
                )
                stats.duplicate_conflicting += 1
            pending.append(item)
            continue

        new_seen_payloads[lookup] = payload
        resolved = resolver.apply(invoice)
        item = _ChunkItem(
            row_number=row_number,
            disposition="ACCEPTED",
            reason_code=None,
            invoice_number=invoice.invoice_number,
            key_ref=invoice.invoice_number,
            resolved=resolved,
            issues=list(outcome.issues),
        )
        pending.append(item)
        new_invoices.append((invoice, resolved))
        stats.rows_accepted += 1
        stats.totals.add_invoice(invoice)

    new_keys: dict[str, int] = {}
    if new_invoices:
        insert_rows = [
            (
                application_key,
                invoice.invoice_number,
                *(resolved[column] for column in FACT_PAYLOAD_COLUMNS),
                batch_id,
            )
            for invoice, resolved in new_invoices
        ]
        numbers = list(
            {
                invoice.invoice_number.casefold(): invoice.invoice_number
                for invoice, _resolved in new_invoices
            }.values()
        )
        placeholders = ", ".join(["%s"] * len(numbers))
        with connection.cursor() as cursor:
            cursor.executemany(_FACT_INSERT_SQL, insert_rows)
            cursor.execute(
                "SELECT invoice_key, invoice_number FROM fact_invoice "
                f"WHERE application_key = %s AND invoice_number IN ({placeholders})",
                [application_key, *numbers],
            )
            for row in cursor.fetchall():
                new_keys[str(row["invoice_number"]).casefold()] = int(
                    row["invoice_key"]
                )
        if len(new_keys) != len(new_seen_payloads):
            raise RuntimeError(
                "Clés de factures insérées introuvables après insertion."
            )

    trace_rows: list[tuple[Any, ...]] = []
    issue_rows: list[tuple[Any, ...]] = []
    groups: set[tuple[int, int]] = set()
    for item in pending:
        if item.disposition == "REJECTED":
            invoice_key: int | None = None
        elif item.existing_key is not None:
            invoice_key = item.existing_key
        else:
            if item.key_ref is None:
                raise RuntimeError("Référence de facture absente pour la trace.")
            invoice_key = new_keys.get(item.key_ref.casefold())
            if invoice_key is None:
                raise RuntimeError(
                    f"Clé introuvable pour la trace de {item.key_ref!r}."
                )
        trace_rows.append(
            (
                batch_id,
                item.row_number,
                invoice_key,
                item.invoice_number,
                item.disposition,
                item.reason_code,
            )
        )
        for issue in item.issues:
            if issue.severity == "WARNING":
                stats.warning_count += 1
            elif issue.severity == "ERROR":
                stats.error_issue_count += 1
            issue_rows.append(
                (
                    batch_id,
                    item.row_number,
                    issue.rule_code,
                    issue.severity,
                    issue.field_name,
                    issue.source_value,
                    issue.expected_value,
                    issue.message,
                    issue.resolution,
                )
            )
        if item.disposition == "ACCEPTED":
            if item.resolved is None:
                raise RuntimeError("Charge utile résolue absente pour la facture.")
            groups.add(
                (
                    int(item.resolved["invoice_date_key"]),
                    int(item.resolved["service_key"]),
                )
            )

    with connection.cursor() as cursor:
        cursor.executemany(_TRACE_INSERT_SQL, trace_rows)
        if issue_rows:
            cursor.executemany(_ISSUE_INSERT_SQL, issue_rows)
        if groups:
            cursor.executemany(_GROUP_MARK_SQL, sorted(groups))
        cursor.execute(
            "UPDATE etl_load_batch SET "
            "rows_read = rows_read + %s, "
            "rows_accepted = rows_accepted + %s, "
            "rows_rejected = rows_rejected + %s, "
            "rows_duplicate = rows_duplicate + %s "
            "WHERE load_batch_id = %s",
            (
                stats.rows_read,
                stats.rows_accepted,
                stats.rows_rejected,
                stats.rows_duplicate,
                batch_id,
            ),
        )
    connection.commit()
    return stats


def _application_totals(cursor: Any, application_key: int) -> Totals:
    cursor.execute(
        "SELECT COUNT(*) AS invoice_count, "
        "COALESCE(SUM(net_amount), 0) AS net_amount, "
        "COALESCE(SUM(vat_amount), 0) AS vat_amount, "
        "COALESCE(SUM(ttc_source_amount), 0) AS ttc_source_amount, "
        "COALESCE(SUM(ttc_analytical_amount), 0) AS ttc_analytical_amount "
        "FROM fact_invoice WHERE application_key = %s",
        (application_key,),
    )
    row = cursor.fetchone()
    return Totals(
        invoice_count=int(row["invoice_count"]),
        net_amount=_to_decimal(row["net_amount"]),
        vat_amount=_to_decimal(row["vat_amount"]),
        ttc_source_amount=_to_decimal(row["ttc_source_amount"]),
        ttc_analytical_amount=_to_decimal(row["ttc_analytical_amount"]),
    )


def _load_locked(
    connection: Any,
    config: db.DatabaseConfig,
    spec: ApplicationDefinition,
    path: Path,
    *,
    dataset_name: str,
    batch_size: int,
    source_digest: str,
) -> LoadSummary:
    source_file = str(path)
    if len(source_file) > 255:
        source_file = _clip_text(source_file, 255) or path.name
    try:
        with connection.cursor() as cursor:
            application_key = _ensure_application(cursor, spec)
            _ensure_currency(cursor, "EUR", "Euro")
            unknown_client_key = _ensure_client(
                cursor, application_key, UNKNOWN_CLIENT_NAME, True
            )
            cursor.execute(
                "INSERT INTO etl_load_batch "
                "(dataset_name, source_file, application_key, load_mode, "
                "file_sha256, started_at, status) "
                "VALUES (%s, %s, %s, 'LOAD', %s, NOW(6), 'RUNNING')",
                (dataset_name, source_file, application_key, source_digest),
            )
            batch_id = int(cursor.lastrowid)
        connection.commit()
    except Exception:
        connection.rollback()
        raise

    resolver = _DimensionResolver(
        connection,
        application_key,
        spec,
        unknown_client_key=unknown_client_key,
        currency_code="EUR",
    )
    summary = LoadSummary(
        application_code=spec.code,
        source_key=spec.source_key,
        source_file=source_file,
        dataset_name=dataset_name,
        load_batch_id=batch_id,
        status="RUNNING",
        file_sha256=source_digest,
    )

    try:
        iterator = iter_normalized(spec.code, path)
        while True:
            chunk = list(itertools.islice(iterator, batch_size))
            if not chunk:
                break
            stats = _flush_chunk(
                connection, resolver, application_key, batch_id, chunk
            )
            summary.rows_read += stats.rows_read
            summary.rows_accepted += stats.rows_accepted
            summary.rows_rejected += stats.rows_rejected
            summary.rows_duplicate_identical += stats.duplicate_identical
            summary.rows_duplicate_conflicting += stats.duplicate_conflicting
            summary.warning_count += stats.warning_count
            summary.error_issue_count += stats.error_issue_count
            summary.batch_totals.invoice_count += stats.totals.invoice_count
            summary.batch_totals.net_amount += stats.totals.net_amount
            summary.batch_totals.vat_amount += stats.totals.vat_amount
            summary.batch_totals.ttc_source_amount += (
                stats.totals.ttc_source_amount
            )
            summary.batch_totals.ttc_analytical_amount += (
                stats.totals.ttc_analytical_amount
            )
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE etl_load_batch SET status = 'SUCCEEDED', "
                "finished_at = NOW(6) WHERE load_batch_id = %s",
                (batch_id,),
            )
        connection.commit()
        summary.status = "SUCCEEDED"
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE etl_load_batch SET status = 'FAILED', "
                    "finished_at = NOW(6) WHERE load_batch_id = %s",
                    (batch_id,),
                )
            connection.commit()
        except Exception:
            pass
        raise

    if summary.rows_read != (
        summary.rows_accepted
        + summary.rows_rejected
        + summary.rows_duplicate_identical
        + summary.rows_duplicate_conflicting
    ):
        raise RuntimeError("Compteurs de lot incohérents après chargement.")
    with connection.cursor() as cursor:
        summary.application_totals = _application_totals(cursor, application_key)
    return summary


def load_source(
    config: db.DatabaseConfig,
    source: str,
    path: str | Path,
    *,
    dataset_name: str = DEFAULT_DATASET_NAME,
    batch_size: int = DEFAULT_BATCH_SIZE,
    connection: Any = None,
    lock_timeout: int | None = None,
) -> LoadSummary:
    """Charge un fichier source sous verrou de sérialisation partagé.

    La connexion fournie éventuellement doit être dédiée au writer, sans
    transaction en cours ; toutes les écritures et le verrou utilisent cette
    même connexion. Sans connexion fournie, une connexion est ouverte puis
    fermée par la fonction.
    """
    spec = get_application(source)
    source_path = Path(path)
    if not source_path.is_file():
        raise FileNotFoundError(f"Fichier source introuvable: {source_path}")
    if not 1 <= int(batch_size) <= MAX_BATCH_SIZE:
        raise ValueError(
            f"batch_size doit être compris entre 1 et {MAX_BATCH_SIZE}."
        )
    if lock_timeout is not None and int(lock_timeout) < 0:
        raise ValueError("lock_timeout doit être positif ou nul.")
    if not str(dataset_name).strip():
        raise ValueError("dataset_name ne doit pas être vide.")
    if len(str(dataset_name)) > 64:
        raise ValueError("dataset_name ne doit pas dépasser 64 caractères.")

    digest = file_sha256(source_path)
    owns_connection = connection is None
    active_connection = connection if connection is not None else db.connect(config)
    try:
        with db.serialization_lock(
            active_connection,
            config.database,
            timeout=config.lock_timeout if lock_timeout is None else lock_timeout,
        ):
            return _load_locked(
                active_connection,
                config,
                spec,
                source_path,
                dataset_name=str(dataset_name).strip(),
                batch_size=int(batch_size),
                source_digest=digest,
            )
    finally:
        if owns_connection:
            active_connection.close()


def load_all(
    config: db.DatabaseConfig,
    sources: Sequence[str] | None = None,
    *,
    data_dir: str | Path = DEFAULT_DATA_DIR,
    dataset_name: str = DEFAULT_DATASET_NAME,
    batch_size: int = DEFAULT_BATCH_SIZE,
    connection: Any = None,
    lock_timeout: int | None = None,
) -> list[LoadSummary]:
    """Charge plusieurs sources, une par lot, en réutilisant la connexion."""
    selected = list(sources) if sources is not None else list(SOURCE_CHOICES)
    directory = Path(data_dir)
    owns_connection = connection is None
    active_connection = connection if connection is not None else db.connect(config)
    try:
        summaries: list[LoadSummary] = []
        for source in selected:
            spec = get_application(source)
            summaries.append(
                load_source(
                    config,
                    spec.source_key,
                    directory / spec.filename,
                    dataset_name=dataset_name,
                    batch_size=batch_size,
                    connection=active_connection,
                    lock_timeout=lock_timeout,
                )
            )
        return summaries
    finally:
        if owns_connection:
            active_connection.close()


def profile_sources(
    sources: Sequence[str] | None = None,
    *,
    data_dir: str | Path = DEFAULT_DATA_DIR,
) -> list[Any]:
    selected = list(sources) if sources is not None else list(SOURCE_CHOICES)
    directory = Path(data_dir)
    results = []
    for source in selected:
        spec = get_application(source)
        results.append(profile_source(spec.code, directory / spec.filename))
    return results


def _selected_sources(source: str, path: str | None, parser: argparse.ArgumentParser) -> tuple[list[str], Path | None]:
    if source == "all":
        if path is not None:
            parser.error("--path n'est utilisable qu'avec une source unique.")
        return list(SOURCE_CHOICES), None
    return [source], Path(path) if path is not None else None


def _source_file_path(
    source: str, explicit_path: Path | None, data_dir: Path
) -> Path:
    if explicit_path is not None:
        return explicit_path
    spec = get_application(source)
    return data_dir / spec.filename


def _print_import_summaries(summaries: Sequence[LoadSummary], as_json: bool) -> None:
    batch_total = Totals.merge([summary.batch_totals for summary in summaries])
    application_total = Totals.merge(
        [summary.application_totals for summary in summaries]
    )
    if as_json:
        print(
            json.dumps(
                {
                    "sources": [summary.to_dict() for summary in summaries],
                    "total_batch": batch_total.to_dict(),
                    "total_application": application_total.to_dict(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    for summary in summaries:
        print(
            f"{summary.application_code}: lot {summary.load_batch_id} "
            f"{summary.status} lus={summary.rows_read} "
            f"acceptés={summary.rows_accepted} rejetés={summary.rows_rejected} "
            f"doublons={summary.rows_duplicate} "
            f"(identiques={summary.rows_duplicate_identical}, "
            f"conflits={summary.rows_duplicate_conflicting}) "
            f"avertissements={summary.warning_count} "
            f"erreurs={summary.error_issue_count} "
            f"lot_HT={summary.batch_totals.net_amount} "
            f"lot_TVA={summary.batch_totals.vat_amount} "
            f"lot_TTC_source={summary.batch_totals.ttc_source_amount} "
            f"lot_TTC_analytique={summary.batch_totals.ttc_analytical_amount} "
            f"base_factures={summary.application_totals.invoice_count}"
        )
    print(
        f"TOTAL lot: lus={sum(s.rows_read for s in summaries)} "
        f"acceptés={sum(s.rows_accepted for s in summaries)} "
        f"rejetés={sum(s.rows_rejected for s in summaries)} "
        f"doublons={sum(s.rows_duplicate for s in summaries)} "
        f"HT={batch_total.net_amount} TVA={batch_total.vat_amount} "
        f"TTC_source={batch_total.ttc_source_amount} "
        f"TTC_analytique={batch_total.ttc_analytical_amount}"
    )
    print(
        f"TOTAL base: factures={application_total.invoice_count} "
        f"HT={application_total.net_amount} TVA={application_total.vat_amount} "
        f"TTC_source={application_total.ttc_source_amount} "
        f"TTC_analytique={application_total.ttc_analytical_amount}"
    )


def _print_profile_summaries(summaries: Sequence[Any], as_json: bool) -> None:
    total_read = sum(summary.rows_read for summary in summaries)
    total_accepted = sum(summary.rows_accepted for summary in summaries)
    total_rejected = sum(summary.rows_rejected for summary in summaries)
    total_duplicate = sum(summary.rows_duplicate for summary in summaries)
    total_net = sum((summary.total_net for summary in summaries), Decimal("0"))
    total_vat = sum((summary.total_vat for summary in summaries), Decimal("0"))
    total_ttc_source = sum(
        (summary.total_ttc_source for summary in summaries), Decimal("0")
    )
    total_ttc_analytical = sum(
        (summary.total_ttc_analytical for summary in summaries), Decimal("0")
    )
    if as_json:
        print(
            json.dumps(
                {
                    "sources": [summary.to_dict() for summary in summaries],
                    "total": {
                        "rows_read": total_read,
                        "rows_accepted": total_accepted,
                        "rows_rejected": total_rejected,
                        "rows_duplicate": total_duplicate,
                        "total_net": str(total_net),
                        "total_vat": str(total_vat),
                        "total_ttc_source": str(total_ttc_source),
                        "total_ttc_analytical": str(total_ttc_analytical),
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    for summary in summaries:
        print(
            f"{summary.application_code}: lus={summary.rows_read} "
            f"acceptés={summary.rows_accepted} rejetés={summary.rows_rejected} "
            f"doublons={summary.rows_duplicate} "
            f"avertissements={summary.warning_count} "
            f"HT={summary.total_net} TVA={summary.total_vat} "
            f"TTC_source={summary.total_ttc_source} "
            f"TTC_analytique={summary.total_ttc_analytical}"
        )
    print(
        f"TOTAL: lus={total_read} acceptés={total_accepted} "
        f"rejetés={total_rejected} doublons={total_duplicate} "
        f"HT={total_net} TVA={total_vat} "
        f"TTC_source={total_ttc_source} TTC_analytique={total_ttc_analytical}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m invoflow.load",
        description="Prépare le schéma MySQL et charge les sources INVOFLOW.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare = subparsers.add_parser(
        "prepare-db", help="Applique sql/01_warehouse.sql dans MYSQL_DATABASE."
    )
    prepare.add_argument("--ddl", type=Path, default=DEFAULT_DDL_PATH)
    prepare.add_argument("--env-file", type=Path, default=None)
    prepare.add_argument("--lock-timeout", type=int, default=None)
    prepare.add_argument("--json", action="store_true")

    import_parser = subparsers.add_parser(
        "import", help="Charge une ou toutes les sources dans le schéma."
    )
    import_parser.add_argument(
        "--source", choices=[*SOURCE_CHOICES, "all"], default="all"
    )
    import_parser.add_argument("--path", type=Path, default=None)
    import_parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    import_parser.add_argument("--dataset", default=DEFAULT_DATASET_NAME)
    import_parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE
    )
    import_parser.add_argument("--env-file", type=Path, default=None)
    import_parser.add_argument("--lock-timeout", type=int, default=None)
    import_parser.add_argument("--json", action="store_true")

    profile = subparsers.add_parser(
        "profile", help="Normalise et réconcilie les sources sans base."
    )
    profile.add_argument(
        "--source", choices=[*SOURCE_CHOICES, "all"], default="all"
    )
    profile.add_argument("--path", type=Path, default=None)
    profile.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    profile.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare-db":
            config = db.DatabaseConfig.from_env(args.env_file)
            statements = db.prepare_database(
                config, args.ddl, lock_timeout=args.lock_timeout
            )
            if args.json:
                print(
                    json.dumps(
                        {
                            "database": config.database,
                            "ddl": str(args.ddl),
                            "statements": statements,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(
                    f"Schéma appliqué dans {config.database}: "
                    f"{statements} instructions."
                )
            return 0
        if args.command == "profile":
            sources, explicit_path = _selected_sources(
                args.source, str(args.path) if args.path else None, parser
            )
            if explicit_path is not None:
                spec = get_application(sources[0])
                summaries = [profile_source(spec.code, explicit_path)]
            else:
                summaries = profile_sources(sources, data_dir=args.data_dir)
            _print_profile_summaries(summaries, args.json)
            return 0
        if args.command == "import":
            sources, explicit_path = _selected_sources(
                args.source, str(args.path) if args.path else None, parser
            )
            config = db.DatabaseConfig.from_env(args.env_file)
            summaries: list[LoadSummary] = []
            connection = db.connect(config)
            try:
                for source in sources:
                    path = _source_file_path(source, explicit_path, args.data_dir)
                    spec = get_application(source)
                    summaries.append(
                        load_source(
                            config,
                            spec.source_key,
                            path,
                            dataset_name=args.dataset,
                            batch_size=args.batch_size,
                            connection=connection,
                            lock_timeout=args.lock_timeout,
                        )
                    )
            finally:
                connection.close()
            _print_import_summaries(summaries, args.json)
            return 0
    except Exception as exc:
        print(f"Erreur: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
