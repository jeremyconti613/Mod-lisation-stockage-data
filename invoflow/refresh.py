"""Rafraîchissement explicite des agrégats INVOFLOW et corrections contrôlées.

Commandes CLI :

    python -m invoflow.refresh apply-ddl [--ddl sql/04_aggregates.sql]
    python -m invoflow.refresh full [--verify]
    python -m invoflow.refresh incremental [--verify]
    python -m invoflow.refresh correct --application RETAIL \\
        --invoice-number DEMO-001 [--new-date 20261115] [--new-service Magasins]
    python -m invoflow.refresh delete --application RETAIL \\
        --invoice-number DEMO-001

Le module ne met en place ni trigger, ni EVENT MySQL, ni ordonnanceur : le
recalcul n'a lieu que sur appel explicite de `refresh_full`,
`refresh_incremental` (ou de leurs sous-commandes CLI). Toutes les écritures
partagent le verrou consultatif `invoflow.db.serialization_lock` avec le
loader ETL, sur la même connexion que la transaction de rafraîchissement ou de
correction. Les scripts SQL sont appliqués dans la base configurée par
l'appelant, sans `CREATE DATABASE` ni `USE`.

Contrat de rafraîchissement (docs/model.md, section 12.2)
----------------------------------------------------------
* Mode INCREMENTAL : lit la file `agg_refresh_group`, recalcule chaque groupe
  `(date_key, service_key)` depuis `fact_invoice`, insère ou met à jour sa ligne
  dans `agg_invoice_date_service` et supprime la ligne d'agrégat si le groupe
  n'a plus aucune facture. Les lignes de file traitées sont supprimées, puis
  une ligne `agg_refresh_run` (`INCREMENTAL`) est écrite dans la même
  transaction.
* Mode FULL : recalcule tous les groupes depuis `fact_invoice`, supprime les
  lignes devenues vides, vide la file (tous les groupes sont couverts) et
  écrit `agg_refresh_run` (`FULL`) dans la même transaction.
* En cas d'erreur ou de rollback, la file reste intacte et aucune métadonnée
  `agg_refresh_run` n'est commitée.
* `processed_group_count` compte les groupes traités : nombre de groupes de la
  file en mode INCREMENTAL (y compris un groupe disparu à supprimer), et en
  mode FULL le nombre de groupes recalculés (lignes de synthèse produites)
  plus les éventuelles lignes devenues vides supprimées.

Chemin de correction contrôlée (docs/model.md, sections 6 et 12.1)
-------------------------------------------------------------------
`correct_invoice` expose volontairement un périmètre étroit : déplacer une
facture existante vers une autre date de facture et/ou un autre service déjà
présent dans les dimensions. Les montants (`net_amount`, `vat_amount`,
`ttc_source_amount`, `ttc_analytical_amount`), la devise, le type de document,
le client, le fournisseur et l'état brut ne sont pas modifiés ; aucune règle
de qualité de montant n'est donc réexposée par cette API, et les totaux du
fait restent strictement identiques avant/après (vérifié dans la transaction).
Une évolution future de montants devrait repasser par la normalisation et les
contrôles de qualité complets avant d'être proposée ici.

Dans une même transaction : lecture de l'ancien groupe, création du lot
`CORRECTION`, mise à jour de `fact_invoice` (dont `last_load_batch_id`), trace
`ACCEPTED` avec `reason_code = 'CONTROLLED_CORRECTION'`, marquage du nouveau
groupe et, s'il diffère, de l'ancien groupe dans `agg_refresh_group`. Un
groupe ainsi vidé reste donc dans la file et verra sa ligne d'agrégat
supprimée au prochain rafraîchissement incrémental.

`delete_invoice` fournit la suppression contrôlée complémentaire : dans une
même transaction, marquage de l'ancien groupe, suppression de la facture, lot
`CORRECTION` et trace `ACCEPTED` avec `reason_code = 'CONTROLLED_DELETION'`.
Le groupe vidé sera nettoyé au rafraîchissement suivant.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import db

DEFAULT_AGGREGATES_DDL_PATH = (
    Path(__file__).resolve().parents[1] / "sql" / "04_aggregates.sql"
)
DEFAULT_CORRECTION_DATASET = "controlled_correction"
CORRECTION_REASON_CODE = "CONTROLLED_CORRECTION"
DELETION_REASON_CODE = "CONTROLLED_DELETION"

AGGREGATE_TABLE = "agg_invoice_date_service"
GROUP_MARK_SQL = (
    "INSERT INTO agg_refresh_group "
    "(date_key, service_key, first_marked_at, last_marked_at) "
    "VALUES (%s, %s, NOW(6), NOW(6)) "
    "ON DUPLICATE KEY UPDATE last_marked_at = NOW(6)"
)
_AGG_UPSERT_SQL = (
    f"INSERT INTO {AGGREGATE_TABLE} "
    "(date_key, service_key, invoice_count, net_amount, vat_amount, "
    "ttc_analytical_amount, ttc_source_amount, refreshed_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(6)) "
    "ON DUPLICATE KEY UPDATE "
    "invoice_count = VALUES(invoice_count), "
    "net_amount = VALUES(net_amount), "
    "vat_amount = VALUES(vat_amount), "
    "ttc_analytical_amount = VALUES(ttc_analytical_amount), "
    "ttc_source_amount = VALUES(ttc_source_amount), "
    "refreshed_at = VALUES(refreshed_at)"
)
_TRACE_INSERT_SQL = (
    "INSERT INTO etl_source_record "
    "(load_batch_id, source_row_number, invoice_key, invoice_number, "
    "disposition, reason_code) VALUES (%s, %s, %s, %s, %s, %s)"
)


class RefreshError(RuntimeError):
    """Erreur bloquante de rafraîchissement ou de correction contrôlée."""


class InvoiceNotFoundError(RefreshError):
    """Facture introuvable pour une correction ou une suppression contrôlée."""


class CorrectionError(RefreshError):
    """Correction contrôlée hors du périmètre autorisé."""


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


def _as_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


def _now(cursor: Any) -> datetime:
    cursor.execute("SELECT NOW(6)")
    value = _scalar(cursor.fetchone())
    if not isinstance(value, datetime):
        raise RefreshError("Horodatage MySQL invalide pour NOW(6).")
    return value


def _fact_totals(cursor: Any) -> tuple[int, Decimal, Decimal, Decimal, Decimal]:
    cursor.execute(
        "SELECT COUNT(*) AS invoice_count, "
        "COALESCE(SUM(net_amount), 0) AS net_amount, "
        "COALESCE(SUM(vat_amount), 0) AS vat_amount, "
        "COALESCE(SUM(ttc_source_amount), 0) AS ttc_source_amount, "
        "COALESCE(SUM(ttc_analytical_amount), 0) AS ttc_analytical_amount "
        "FROM fact_invoice"
    )
    row = cursor.fetchone()
    return (
        int(row["invoice_count"]),
        _as_decimal(row["net_amount"]),
        _as_decimal(row["vat_amount"]),
        _as_decimal(row["ttc_source_amount"]),
        _as_decimal(row["ttc_analytical_amount"]),
    )


def _totals_dict(
    totals: tuple[int, Decimal, Decimal, Decimal, Decimal]
) -> dict[str, str | int]:
    return {
        "invoice_count": totals[0],
        "net_amount": str(totals[1]),
        "vat_amount": str(totals[2]),
        "ttc_source_amount": str(totals[3]),
        "ttc_analytical_amount": str(totals[4]),
    }


@dataclass(frozen=True)
class RefreshResult:
    refresh_run_id: int
    refresh_mode: str
    started_at: datetime
    committed_at: datetime
    processed_group_count: int
    upserted_group_count: int
    deleted_group_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "refresh_run_id": self.refresh_run_id,
            "refresh_mode": self.refresh_mode,
            "started_at": self.started_at.isoformat(sep=" "),
            "committed_at": self.committed_at.isoformat(sep=" "),
            "processed_group_count": self.processed_group_count,
            "upserted_group_count": self.upserted_group_count,
            "deleted_group_count": self.deleted_group_count,
        }


@dataclass(frozen=True)
class CorrectionResult:
    action: str
    load_batch_id: int
    invoice_key: int
    application_code: str
    invoice_number: str
    old_date_key: int
    old_service_key: int
    new_date_key: int | None
    new_service_key: int | None
    changed_groups: tuple[tuple[int, int], ...]
    reason_code: str
    totals_consistent: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "load_batch_id": self.load_batch_id,
            "invoice_key": self.invoice_key,
            "application_code": self.application_code,
            "invoice_number": self.invoice_number,
            "old_date_key": self.old_date_key,
            "old_service_key": self.old_service_key,
            "new_date_key": self.new_date_key,
            "new_service_key": self.new_service_key,
            "changed_groups": [
                {"date_key": date_key, "service_key": service_key}
                for date_key, service_key in self.changed_groups
            ],
            "reason_code": self.reason_code,
            "totals_consistent": self.totals_consistent,
        }


@dataclass(frozen=True)
class AggregateVerification:
    consistent: bool
    checked_group_count: int
    mismatched_groups: tuple[dict[str, Any], ...]
    detail_totals: dict[str, str | int]
    summary_totals: dict[str, str | int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "consistent": self.consistent,
            "checked_group_count": self.checked_group_count,
            "mismatched_group_count": len(self.mismatched_groups),
            "mismatched_groups": list(self.mismatched_groups),
            "detail_totals": self.detail_totals,
            "summary_totals": self.summary_totals,
        }


def apply_aggregate_ddl(
    config: db.DatabaseConfig,
    ddl_path: str | Path = DEFAULT_AGGREGATES_DDL_PATH,
    *,
    lock_timeout: int | None = None,
) -> int:
    """Applique le DDL d'agrégats dans la base configurée (verrou partagé)."""
    return db.prepare_database(config, ddl_path, lock_timeout=lock_timeout)


def _commit_refresh_run(
    cursor: Any,
    mode: str,
    started_at: datetime,
    processed_group_count: int,
) -> tuple[int, datetime]:
    cursor.execute(
        "INSERT INTO agg_refresh_run "
        "(refresh_mode, started_at, committed_at, processed_group_count) "
        "VALUES (%s, %s, NOW(6), %s)",
        (mode, started_at, processed_group_count),
    )
    run_id = int(cursor.lastrowid)
    cursor.execute(
        "SELECT committed_at FROM agg_refresh_run WHERE refresh_run_id = %s",
        (run_id,),
    )
    row = cursor.fetchone()
    committed_at = row["committed_at"]
    if not isinstance(committed_at, datetime):
        raise RefreshError("Horodatage committed_at introuvable.")
    return run_id, committed_at


def _refresh_full_locked(connection: Any, started_at: datetime) -> RefreshResult:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT date_key, service_key FROM agg_invoice_date_service"
        )
        previous_groups = {
            (int(row["date_key"]), int(row["service_key"]))
            for row in cursor.fetchall()
        }
        cursor.execute("DELETE FROM agg_invoice_date_service")
        cursor.execute(
            f"INSERT INTO {AGGREGATE_TABLE} "
            "(date_key, service_key, invoice_count, net_amount, vat_amount, "
            "ttc_analytical_amount, ttc_source_amount, refreshed_at) "
            "SELECT f.invoice_date_key, f.service_key, COUNT(*), "
            "CAST(SUM(f.net_amount) AS DECIMAL(24, 2)), "
            "CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)), "
            "CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)), "
            "CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)), NOW(6) "
            "FROM fact_invoice f "
            "GROUP BY f.invoice_date_key, f.service_key"
        )
        cursor.execute(
            "SELECT date_key, service_key FROM agg_invoice_date_service"
        )
        current_groups = {
            (int(row["date_key"]), int(row["service_key"]))
            for row in cursor.fetchall()
        }
        cursor.execute("DELETE FROM agg_refresh_group")
        deleted_group_count = len(previous_groups - current_groups)
        upserted_group_count = len(current_groups)
        processed_group_count = upserted_group_count + deleted_group_count
        run_id, committed_at = _commit_refresh_run(
            cursor, "FULL", started_at, processed_group_count
        )
    return RefreshResult(
        refresh_run_id=run_id,
        refresh_mode="FULL",
        started_at=started_at,
        committed_at=committed_at,
        processed_group_count=processed_group_count,
        upserted_group_count=upserted_group_count,
        deleted_group_count=deleted_group_count,
    )


def _delete_queue_groups(cursor: Any, groups: Sequence[tuple[int, int]]) -> None:
    chunk_size = 500
    for index in range(0, len(groups), chunk_size):
        chunk = groups[index : index + chunk_size]
        placeholders = ", ".join(["(%s, %s)"] * len(chunk))
        params: list[int] = []
        for date_key, service_key in chunk:
            params.extend((date_key, service_key))
        cursor.execute(
            "DELETE FROM agg_refresh_group "
            f"WHERE (date_key, service_key) IN ({placeholders})",
            params,
        )


def _refresh_incremental_locked(
    connection: Any, started_at: datetime
) -> RefreshResult:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT date_key, service_key FROM agg_refresh_group "
            "ORDER BY date_key, service_key FOR UPDATE"
        )
        groups = [
            (int(row["date_key"]), int(row["service_key"]))
            for row in cursor.fetchall()
        ]
        upserted_group_count = 0
        deleted_group_count = 0
        for date_key, service_key in groups:
            cursor.execute(
                "SELECT COUNT(*) AS invoice_count, "
                "CAST(COALESCE(SUM(net_amount), 0) AS DECIMAL(24, 2)) "
                "AS net_amount, "
                "CAST(COALESCE(SUM(vat_amount), 0) AS DECIMAL(24, 2)) "
                "AS vat_amount, "
                "CAST(COALESCE(SUM(ttc_analytical_amount), 0) "
                "AS DECIMAL(24, 2)) AS ttc_analytical_amount, "
                "CAST(COALESCE(SUM(ttc_source_amount), 0) AS DECIMAL(24, 2)) "
                "AS ttc_source_amount "
                "FROM fact_invoice "
                "WHERE invoice_date_key = %s AND service_key = %s",
                (date_key, service_key),
            )
            row = cursor.fetchone()
            invoice_count = int(row["invoice_count"])
            if invoice_count == 0:
                cursor.execute(
                    f"DELETE FROM {AGGREGATE_TABLE} "
                    "WHERE date_key = %s AND service_key = %s",
                    (date_key, service_key),
                )
                if cursor.rowcount:
                    deleted_group_count += 1
                continue
            cursor.execute(
                _AGG_UPSERT_SQL,
                (
                    date_key,
                    service_key,
                    invoice_count,
                    _as_decimal(row["net_amount"]),
                    _as_decimal(row["vat_amount"]),
                    _as_decimal(row["ttc_analytical_amount"]),
                    _as_decimal(row["ttc_source_amount"]),
                ),
            )
            upserted_group_count += 1
        _delete_queue_groups(cursor, groups)
        processed_group_count = len(groups)
        run_id, committed_at = _commit_refresh_run(
            cursor, "INCREMENTAL", started_at, processed_group_count
        )
    return RefreshResult(
        refresh_run_id=run_id,
        refresh_mode="INCREMENTAL",
        started_at=started_at,
        committed_at=committed_at,
        processed_group_count=processed_group_count,
        upserted_group_count=upserted_group_count,
        deleted_group_count=deleted_group_count,
    )


def _run_locked_refresh(
    config: db.DatabaseConfig,
    mode: str,
    *,
    connection: Any = None,
    lock_timeout: int | None = None,
) -> RefreshResult:
    if mode not in ("FULL", "INCREMENTAL"):
        raise ValueError("mode doit être 'FULL' ou 'INCREMENTAL'.")
    if lock_timeout is not None and int(lock_timeout) < 0:
        raise ValueError("lock_timeout doit être positif ou nul.")
    owns_connection = connection is None
    active_connection = connection if connection is not None else db.connect(config)
    try:
        with db.serialization_lock(
            active_connection,
            config.database,
            timeout=(
                config.lock_timeout if lock_timeout is None else lock_timeout
            ),
        ):
            active_connection.begin()
            try:
                with active_connection.cursor() as cursor:
                    started_at = _now(cursor)
                if mode == "FULL":
                    result = _refresh_full_locked(active_connection, started_at)
                else:
                    result = _refresh_incremental_locked(
                        active_connection, started_at
                    )
                active_connection.commit()
                return result
            except BaseException:
                try:
                    active_connection.rollback()
                except Exception:
                    pass
                raise
    finally:
        if owns_connection:
            active_connection.close()


def refresh_full(
    config: db.DatabaseConfig,
    *,
    connection: Any = None,
    lock_timeout: int | None = None,
) -> RefreshResult:
    """Recalcul complet de tous les groupes, sous verrou de sérialisation."""
    return _run_locked_refresh(
        config, "FULL", connection=connection, lock_timeout=lock_timeout
    )


def refresh_incremental(
    config: db.DatabaseConfig,
    *,
    connection: Any = None,
    lock_timeout: int | None = None,
) -> RefreshResult:
    """Recalcul incrémental des seuls groupes présents dans la file."""
    return _run_locked_refresh(
        config, "INCREMENTAL", connection=connection, lock_timeout=lock_timeout
    )


def verify_aggregates(
    config: db.DatabaseConfig,
    *,
    connection: Any = None,
    lock_timeout: int | None = None,
) -> AggregateVerification:
    """Compare exactement chaque groupe et les totaux synthèse au détail."""
    owns_connection = connection is None
    active_connection = connection if connection is not None else db.connect(config)
    try:
        with db.serialization_lock(
            active_connection,
            config.database,
            timeout=(
                config.lock_timeout if lock_timeout is None else lock_timeout
            ),
        ):
            active_connection.begin()
            try:
                with active_connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT invoice_date_key AS date_key, service_key, "
                        "COUNT(*) AS invoice_count, "
                        "CAST(SUM(net_amount) AS DECIMAL(24, 2)) AS net_amount, "
                        "CAST(SUM(vat_amount) AS DECIMAL(24, 2)) AS vat_amount, "
                        "CAST(SUM(ttc_analytical_amount) AS DECIMAL(24, 2)) "
                        "AS ttc_analytical_amount, "
                        "CAST(SUM(ttc_source_amount) AS DECIMAL(24, 2)) "
                        "AS ttc_source_amount "
                        "FROM fact_invoice "
                        "GROUP BY invoice_date_key, service_key "
                        "ORDER BY invoice_date_key, service_key"
                    )
                    detail_rows = {
                        (int(row["date_key"]), int(row["service_key"])): (
                            int(row["invoice_count"]),
                            _as_decimal(row["net_amount"]),
                            _as_decimal(row["vat_amount"]),
                            _as_decimal(row["ttc_analytical_amount"]),
                            _as_decimal(row["ttc_source_amount"]),
                        )
                        for row in cursor.fetchall()
                    }
                    cursor.execute(
                        "SELECT date_key, service_key, invoice_count, "
                        "net_amount, vat_amount, ttc_analytical_amount, "
                        "ttc_source_amount "
                        f"FROM {AGGREGATE_TABLE} "
                        "ORDER BY date_key, service_key"
                    )
                    summary_rows = {
                        (int(row["date_key"]), int(row["service_key"])): (
                            int(row["invoice_count"]),
                            _as_decimal(row["net_amount"]),
                            _as_decimal(row["vat_amount"]),
                            _as_decimal(row["ttc_analytical_amount"]),
                            _as_decimal(row["ttc_source_amount"]),
                        )
                        for row in cursor.fetchall()
                    }
                active_connection.commit()
            except BaseException:
                try:
                    active_connection.rollback()
                except Exception:
                    pass
                raise
    finally:
        if owns_connection:
            active_connection.close()

    mismatches: list[dict[str, Any]] = []
    for date_key, service_key in sorted(
        set(detail_rows) | set(summary_rows)
    ):
        detail = detail_rows.get((date_key, service_key))
        summary = summary_rows.get((date_key, service_key))
        if detail == summary:
            continue
        mismatches.append(
            {
                "date_key": date_key,
                "service_key": service_key,
                "detail": None if detail is None else [str(value) for value in detail],
                "summary": (
                    None if summary is None else [str(value) for value in summary]
                ),
            }
        )

    def _sum_rows(
        rows: dict[tuple[int, int], tuple[int, Decimal, Decimal, Decimal, Decimal]]
    ) -> dict[str, str | int]:
        invoice_count = sum(values[0] for values in rows.values())
        net_amount = sum((values[1] for values in rows.values()), Decimal("0"))
        vat_amount = sum((values[2] for values in rows.values()), Decimal("0"))
        ttc_analytical = sum(
            (values[3] for values in rows.values()), Decimal("0")
        )
        ttc_source = sum((values[4] for values in rows.values()), Decimal("0"))
        return {
            "invoice_count": invoice_count,
            "net_amount": str(net_amount),
            "vat_amount": str(vat_amount),
            "ttc_analytical_amount": str(ttc_analytical),
            "ttc_source_amount": str(ttc_source),
        }

    return AggregateVerification(
        consistent=not mismatches,
        checked_group_count=len(set(detail_rows) | set(summary_rows)),
        mismatched_groups=tuple(mismatches),
        detail_totals=_sum_rows(detail_rows),
        summary_totals=_sum_rows(summary_rows),
    )


def _resolve_application_key(cursor: Any, application_code: str) -> int:
    code = str(application_code).strip()
    if not code:
        raise CorrectionError("Code application vide.")
    cursor.execute(
        "SELECT application_key FROM dim_application "
        "WHERE application_code = %s",
        (code,),
    )
    key = _scalar(cursor.fetchone())
    if key is None:
        raise RefreshError(f"Application inconnue: {application_code!r}.")
    return int(key)


def _resolve_date_key(cursor: Any, value: date | str | int) -> int:
    if isinstance(value, datetime):
        day = value.date()
        date_key = int(day.strftime("%Y%m%d"))
    elif isinstance(value, date):
        date_key = int(value.strftime("%Y%m%d"))
    elif isinstance(value, bool):
        raise CorrectionError("Date invalide pour la correction.")
    elif isinstance(value, int):
        text = str(value)
        if len(text) != 8 or not text.isdigit():
            raise CorrectionError(
                "La date doit être une date YYYYMMDD ou YYYY-MM-DD valide."
            )
        try:
            day = datetime.strptime(text, "%Y%m%d").date()
        except ValueError as exc:
            raise CorrectionError(f"Date invalide: {value!r}.") from exc
        date_key = int(day.strftime("%Y%m%d"))
    elif isinstance(value, str):
        text = value.strip()
        try:
            if len(text) == 8 and text.isdigit():
                day = datetime.strptime(text, "%Y%m%d").date()
            else:
                day = datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError as exc:
            raise CorrectionError(
                "La date doit être une date YYYYMMDD ou YYYY-MM-DD valide."
            ) from exc
        date_key = int(day.strftime("%Y%m%d"))
    else:
        raise CorrectionError("Type de date non pris en charge.")
    cursor.execute(
        "SELECT date_key FROM dim_date WHERE date_key = %s", (date_key,)
    )
    if _scalar(cursor.fetchone()) is None:
        raise CorrectionError(
            f"Date absente de dim_date: {date_key} "
            "(la correction ne crée pas de membre de dimension)."
        )
    return date_key


def _resolve_service_key(
    cursor: Any, application_key: int, service_name: str
) -> int:
    name = str(service_name).strip()
    if not name:
        raise CorrectionError("Nom de service vide.")
    if len(name) > 64:
        raise CorrectionError("Nom de service trop long (64 caractères max).")
    cursor.execute(
        "SELECT service_key FROM dim_service "
        "WHERE application_key = %s AND service_name = %s",
        (application_key, name),
    )
    key = _scalar(cursor.fetchone())
    if key is None:
        raise CorrectionError(
            f"Service absent de dim_service pour l'application: {service_name!r} "
            "(la correction ne crée pas de membre de dimension)."
        )
    return int(key)


def _validate_correction_labels(
    dataset_name: str, source_file: str | None
) -> tuple[str, str | None]:
    dataset = str(dataset_name).strip()
    if not dataset:
        raise ValueError("dataset_name ne doit pas être vide.")
    if len(dataset) > 64:
        raise ValueError("dataset_name ne doit pas dépasser 64 caractères.")
    if source_file is None:
        return dataset, None
    clipped = _clip_text(str(source_file).strip(), 255)
    if not clipped:
        raise ValueError("source_file ne doit pas être vide.")
    return dataset, clipped


def correct_invoice(
    config: db.DatabaseConfig,
    application_code: str,
    invoice_number: str,
    *,
    new_invoice_date: date | str | int | None = None,
    new_service_name: str | None = None,
    dataset_name: str = DEFAULT_CORRECTION_DATASET,
    source_file: str | None = None,
    connection: Any = None,
    lock_timeout: int | None = None,
) -> CorrectionResult:
    """Correction contrôlée limitée au déplacement date/service d'une facture.

    Les montants et les autres attributs ne sont pas modifiables par cette
    API ; les totaux du fait sont contrôlés identiques avant/après dans la
    transaction. La date cible et le service cible doivent déjà exister dans
    les dimensions. Le lot, la trace `ACCEPTED` (`CONTROLLED_CORRECTION`),
    la mise à jour du fait et le marquage des groupes ancien/nouveau sont
    validés ensemble, ou intégralement annulés en cas d'échec.
    """
    if new_invoice_date is None and new_service_name is None:
        raise CorrectionError(
            "La correction doit préciser une nouvelle date et/ou un nouveau "
            "service."
        )
    number = str(invoice_number).strip()
    if not number:
        raise CorrectionError("Numéro de facture vide.")
    dataset, explicit_source = _validate_correction_labels(
        dataset_name, source_file
    )
    if lock_timeout is not None and int(lock_timeout) < 0:
        raise ValueError("lock_timeout doit être positif ou nul.")

    owns_connection = connection is None
    active_connection = connection if connection is not None else db.connect(config)
    try:
        with db.serialization_lock(
            active_connection,
            config.database,
            timeout=(
                config.lock_timeout if lock_timeout is None else lock_timeout
            ),
        ):
            active_connection.begin()
            try:
                with active_connection.cursor() as cursor:
                    application_key = _resolve_application_key(
                        cursor, application_code
                    )
                    cursor.execute(
                        "SELECT invoice_key, invoice_number, invoice_date_key, "
                        "service_key, net_amount, vat_amount, "
                        "ttc_source_amount, ttc_analytical_amount "
                        "FROM fact_invoice "
                        "WHERE application_key = %s AND invoice_number = %s "
                        "FOR UPDATE",
                        (application_key, number),
                    )
                    invoice = cursor.fetchone()
                    if invoice is None:
                        raise InvoiceNotFoundError(
                            f"Facture introuvable: {application_code}/"
                            f"{invoice_number}."
                        )
                    invoice_key = int(invoice["invoice_key"])
                    old_date_key = int(invoice["invoice_date_key"])
                    old_service_key = int(invoice["service_key"])
                    canonical_number = str(invoice["invoice_number"])
                    new_date_key = (
                        old_date_key
                        if new_invoice_date is None
                        else _resolve_date_key(cursor, new_invoice_date)
                    )
                    new_service_key = (
                        old_service_key
                        if new_service_name is None
                        else _resolve_service_key(
                            cursor, application_key, new_service_name
                        )
                    )
                    if (
                        new_date_key == old_date_key
                        and new_service_key == old_service_key
                    ):
                        raise CorrectionError(
                            "La correction ne modifie pas le groupe "
                            "(date, service) de la facture."
                        )

                    totals_before = _fact_totals(cursor)
                    source_label = explicit_source or _clip_text(
                        f"correction:{application_code}:{invoice_number}", 255
                    )
                    cursor.execute(
                        "INSERT INTO etl_load_batch "
                        "(dataset_name, source_file, application_key, load_mode, "
                        "started_at, status) "
                        "VALUES (%s, %s, %s, 'CORRECTION', NOW(6), 'RUNNING')",
                        (dataset, source_label, application_key),
                    )
                    batch_id = int(cursor.lastrowid)
                    cursor.execute(
                        "UPDATE fact_invoice "
                        "SET invoice_date_key = %s, service_key = %s, "
                        "last_load_batch_id = %s "
                        "WHERE invoice_key = %s",
                        (
                            new_date_key,
                            new_service_key,
                            batch_id,
                            invoice_key,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise RefreshError(
                            "Mise à jour de la facture non appliquée."
                        )
                    groups = sorted(
                        {
                            (old_date_key, old_service_key),
                            (new_date_key, new_service_key),
                        }
                    )
                    cursor.executemany(GROUP_MARK_SQL, groups)
                    cursor.execute(
                        _TRACE_INSERT_SQL,
                        (
                            batch_id,
                            1,
                            invoice_key,
                            canonical_number,
                            "ACCEPTED",
                            CORRECTION_REASON_CODE,
                        ),
                    )
                    cursor.execute(
                        "UPDATE etl_load_batch SET "
                        "rows_read = 1, rows_accepted = 1, "
                        "status = 'SUCCEEDED', finished_at = NOW(6) "
                        "WHERE load_batch_id = %s",
                        (batch_id,),
                    )
                    totals_after = _fact_totals(cursor)
                    if totals_after != totals_before:
                        raise RefreshError(
                            "Les totaux de fact_invoice ont changé pendant la "
                            "correction ; transaction annulée."
                        )
                active_connection.commit()
            except BaseException:
                try:
                    active_connection.rollback()
                except Exception:
                    pass
                raise
    finally:
        if owns_connection:
            active_connection.close()

    return CorrectionResult(
        action="CORRECTION",
        load_batch_id=batch_id,
        invoice_key=invoice_key,
        application_code=str(application_code).strip(),
        invoice_number=canonical_number,
        old_date_key=old_date_key,
        old_service_key=old_service_key,
        new_date_key=new_date_key,
        new_service_key=new_service_key,
        changed_groups=tuple(groups),
        reason_code=CORRECTION_REASON_CODE,
        totals_consistent=True,
    )


def delete_invoice(
    config: db.DatabaseConfig,
    application_code: str,
    invoice_number: str,
    *,
    dataset_name: str = DEFAULT_CORRECTION_DATASET,
    source_file: str | None = None,
    connection: Any = None,
    lock_timeout: int | None = None,
) -> CorrectionResult:
    """Suppression contrôlée : marque l'ancien groupe puis supprime la facture.

    La suppression, le lot `CORRECTION`, la trace `ACCEPTED`
    (`CONTROLLED_DELETION`) et le marquage du groupe sont dans la même
    transaction. Le contrôle arithmétique vérifie que les totaux restants
    égalent les totaux précédents diminués exactement de la facture supprimée.
    """
    number = str(invoice_number).strip()
    if not number:
        raise CorrectionError("Numéro de facture vide.")
    dataset, explicit_source = _validate_correction_labels(
        dataset_name, source_file
    )
    if lock_timeout is not None and int(lock_timeout) < 0:
        raise ValueError("lock_timeout doit être positif ou nul.")

    owns_connection = connection is None
    active_connection = connection if connection is not None else db.connect(config)
    try:
        with db.serialization_lock(
            active_connection,
            config.database,
            timeout=(
                config.lock_timeout if lock_timeout is None else lock_timeout
            ),
        ):
            active_connection.begin()
            try:
                with active_connection.cursor() as cursor:
                    application_key = _resolve_application_key(
                        cursor, application_code
                    )
                    cursor.execute(
                        "SELECT invoice_key, invoice_number, invoice_date_key, "
                        "service_key, net_amount, vat_amount, "
                        "ttc_source_amount, ttc_analytical_amount "
                        "FROM fact_invoice "
                        "WHERE application_key = %s AND invoice_number = %s "
                        "FOR UPDATE",
                        (application_key, number),
                    )
                    invoice = cursor.fetchone()
                    if invoice is None:
                        raise InvoiceNotFoundError(
                            f"Facture introuvable: {application_code}/"
                            f"{invoice_number}."
                        )
                    invoice_key = int(invoice["invoice_key"])
                    canonical_number = str(invoice["invoice_number"])
                    old_date_key = int(invoice["invoice_date_key"])
                    old_service_key = int(invoice["service_key"])
                    deleted_net = _as_decimal(invoice["net_amount"])
                    deleted_vat = _as_decimal(invoice["vat_amount"])
                    deleted_ttc_source = _as_decimal(
                        invoice["ttc_source_amount"]
                    )
                    deleted_ttc_analytical = _as_decimal(
                        invoice["ttc_analytical_amount"]
                    )
                    totals_before = _fact_totals(cursor)
                    source_label = explicit_source or _clip_text(
                        f"deletion:{application_code}:{invoice_number}", 255
                    )
                    cursor.execute(
                        "INSERT INTO etl_load_batch "
                        "(dataset_name, source_file, application_key, load_mode, "
                        "started_at, status) "
                        "VALUES (%s, %s, %s, 'CORRECTION', NOW(6), 'RUNNING')",
                        (dataset, source_label, application_key),
                    )
                    batch_id = int(cursor.lastrowid)
                    groups = sorted({(old_date_key, old_service_key)})
                    cursor.executemany(GROUP_MARK_SQL, groups)
                    cursor.execute(
                        "DELETE FROM fact_invoice WHERE invoice_key = %s",
                        (invoice_key,),
                    )
                    if cursor.rowcount != 1:
                        raise RefreshError(
                            "Suppression de la facture non appliquée."
                        )
                    cursor.execute(
                        _TRACE_INSERT_SQL,
                        (
                            batch_id,
                            1,
                            None,
                            canonical_number,
                            "ACCEPTED",
                            DELETION_REASON_CODE,
                        ),
                    )
                    cursor.execute(
                        "UPDATE etl_load_batch SET "
                        "rows_read = 1, rows_accepted = 1, "
                        "status = 'SUCCEEDED', finished_at = NOW(6) "
                        "WHERE load_batch_id = %s",
                        (batch_id,),
                    )
                    totals_after = _fact_totals(cursor)
                    expected_totals = (
                        totals_before[0] - 1,
                        totals_before[1] - deleted_net,
                        totals_before[2] - deleted_vat,
                        totals_before[3] - deleted_ttc_source,
                        totals_before[4] - deleted_ttc_analytical,
                    )
                    if totals_after != expected_totals:
                        raise RefreshError(
                            "Les totaux de fact_invoice ne correspondent pas "
                            "à la suppression attendue ; transaction annulée."
                        )
                active_connection.commit()
            except BaseException:
                try:
                    active_connection.rollback()
                except Exception:
                    pass
                raise
    finally:
        if owns_connection:
            active_connection.close()

    return CorrectionResult(
        action="DELETION",
        load_batch_id=batch_id,
        invoice_key=invoice_key,
        application_code=str(application_code).strip(),
        invoice_number=canonical_number,
        old_date_key=old_date_key,
        old_service_key=old_service_key,
        new_date_key=None,
        new_service_key=None,
        changed_groups=tuple(groups),
        reason_code=DELETION_REASON_CODE,
        totals_consistent=True,
    )


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m invoflow.refresh",
        description=(
            "Rafraîchit explicitement les agrégats INVOFLOW et applique les "
            "corrections contrôlées."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    apply_parser = subparsers.add_parser(
        "apply-ddl",
        help="Applique sql/04_aggregates.sql dans MYSQL_DATABASE.",
    )
    apply_parser.add_argument(
        "--ddl", type=Path, default=DEFAULT_AGGREGATES_DDL_PATH
    )
    apply_parser.add_argument("--env-file", type=Path, default=None)
    apply_parser.add_argument("--lock-timeout", type=int, default=None)
    apply_parser.add_argument("--json", action="store_true")

    for name, help_text in (
        ("full", "Recalcul complet de tous les groupes."),
        ("incremental", "Recalcul des seuls groupes marqués dans la file."),
    ):
        refresh_parser = subparsers.add_parser(name, help=help_text)
        refresh_parser.add_argument("--env-file", type=Path, default=None)
        refresh_parser.add_argument("--lock-timeout", type=int, default=None)
        refresh_parser.add_argument(
            "--verify",
            action="store_true",
            help="Compare les agrégats au détail après le rafraîchissement.",
        )
        refresh_parser.add_argument("--json", action="store_true")

    correct_parser = subparsers.add_parser(
        "correct",
        help=(
            "Déplace une facture existante vers une autre date/service "
            "existants (montants inchangés)."
        ),
    )
    correct_parser.add_argument("--application", required=True)
    correct_parser.add_argument("--invoice-number", required=True)
    correct_parser.add_argument(
        "--new-date",
        "--date",
        dest="new_invoice_date",
        default=None,
        help="Date cible déjà présente dans dim_date (YYYYMMDD ou YYYY-MM-DD).",
    )
    correct_parser.add_argument(
        "--new-service",
        "--service",
        dest="new_service_name",
        default=None,
        help="Service cible déjà présent dans dim_service pour l'application.",
    )
    correct_parser.add_argument(
        "--dataset", default=DEFAULT_CORRECTION_DATASET
    )
    correct_parser.add_argument("--source-file", default=None)
    correct_parser.add_argument("--env-file", type=Path, default=None)
    correct_parser.add_argument("--lock-timeout", type=int, default=None)
    correct_parser.add_argument("--json", action="store_true")

    delete_parser = subparsers.add_parser(
        "delete", help="Supprime une facture par le chemin contrôlé."
    )
    delete_parser.add_argument("--application", required=True)
    delete_parser.add_argument("--invoice-number", required=True)
    delete_parser.add_argument(
        "--dataset", default=DEFAULT_CORRECTION_DATASET
    )
    delete_parser.add_argument("--source-file", default=None)
    delete_parser.add_argument("--env-file", type=Path, default=None)
    delete_parser.add_argument("--lock-timeout", type=int, default=None)
    delete_parser.add_argument("--json", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    connection = None
    try:
        config = db.DatabaseConfig.from_env(args.env_file)
        if args.command == "apply-ddl":
            statements = apply_aggregate_ddl(
                config, args.ddl, lock_timeout=args.lock_timeout
            )
            if args.json:
                _print_json(
                    {
                        "database": config.database,
                        "ddl": str(args.ddl),
                        "statements": statements,
                    }
                )
            else:
                print(
                    f"Agrégats appliqués dans {config.database}: "
                    f"{statements} instructions."
                )
            return 0
        if args.command in ("full", "incremental"):
            connection = db.connect(config)
            if args.command == "full":
                result = refresh_full(
                    config,
                    connection=connection,
                    lock_timeout=args.lock_timeout,
                )
            else:
                result = refresh_incremental(
                    config,
                    connection=connection,
                    lock_timeout=args.lock_timeout,
                )
            payload: dict[str, Any] = {"refresh": result.to_dict()}
            if args.verify:
                verification = verify_aggregates(
                    config,
                    connection=connection,
                    lock_timeout=args.lock_timeout,
                )
                payload["verification"] = verification.to_dict()
                if not verification.consistent:
                    if args.json:
                        _print_json(payload)
                    print(
                        "Erreur: agrégats incohérents avec le détail "
                        f"({len(verification.mismatched_groups)} groupes).",
                        file=sys.stderr,
                    )
                    return 1
            if args.json:
                _print_json(payload)
            else:
                print(
                    f"Rafraîchissement {result.refresh_mode} commité: "
                    f"run={result.refresh_run_id} "
                    f"groupes_traités={result.processed_group_count} "
                    f"upserts={result.upserted_group_count} "
                    f"suppressions={result.deleted_group_count}"
                )
                if args.verify:
                    print(
                        f"Vérification: {verification.checked_group_count} "
                        "groupes cohérents avec le détail."
                    )
            return 0
        if args.command == "correct":
            connection = db.connect(config)
            result = correct_invoice(
                config,
                args.application,
                args.invoice_number,
                new_invoice_date=args.new_invoice_date,
                new_service_name=args.new_service_name,
                dataset_name=args.dataset,
                source_file=args.source_file,
                connection=connection,
                lock_timeout=args.lock_timeout,
            )
        else:
            connection = db.connect(config)
            result = delete_invoice(
                config,
                args.application,
                args.invoice_number,
                dataset_name=args.dataset,
                source_file=args.source_file,
                connection=connection,
                lock_timeout=args.lock_timeout,
            )
        payload = {"correction": result.to_dict()}
        if args.json:
            _print_json(payload)
        else:
            print(
                f"{result.action} lot={result.load_batch_id} "
                f"facture={result.application_code}/{result.invoice_number} "
                f"ancien_groupe=({result.old_date_key},"
                f"{result.old_service_key}) "
                f"nouveau_groupe="
                f"({result.new_date_key},{result.new_service_key}) "
                f"groupes_marqués={list(result.changed_groups)} "
                f"raison={result.reason_code}"
            )
            print(
                "Agrégats à rafraîchir explicitement via la commande "
                "incremental ou full."
            )
        return 0
    except Exception as exc:
        print(f"Erreur: {exc}", file=sys.stderr)
        return 1
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
