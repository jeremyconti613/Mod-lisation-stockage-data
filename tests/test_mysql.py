"""Tests d'intégration MySQL : schéma, totaux, rejeu, contraintes, agrégats.

Sécurité et préconditions (fail closed)
---------------------------------------
Ce module **ne supprime jamais** une table, une base ou un compte existant,
et **n'escalade aucun privilège** : il ne crée ni base, ni marqueur, ni
compte, en dehors du compte lecteur de test décrit plus bas. La base de test
est un espace de noms **dédié et jetable**, préparé **en dehors de pytest**,
puis vérifié avant toute écriture :

1. ``INVOFLOW_TEST_MYSQL_HOST`` doit être une adresse de boucle locale
   (``127.0.0.1``, ``localhost`` ou ``::1``) ; tout autre hôte est refusé.
2. ``INVOFLOW_TEST_MYSQL_DATABASE`` doit respecter le nommage
   ``invoflow_verify_<suffixe>`` : aucune base ``invoflow`` (production) ni
   base partagée ne peut être visée.
3. Le compte ``INVOFLOW_TEST_MYSQL_USER`` est un compte **dédié non
   administrateur** ; un compte ``root`` est refusé comme compte écrivain.
4. Un **jeton de propriété aléatoire** (``INVOFLOW_TEST_MYSQL_TOKEN``,
   16 caractères minimum) doit avoir été déposé **par le propriétaire**, en
   dehors de pytest, dans la table marqueuse ``invoflow_test_marker`` de la
   base dédiée. Le fixture compare le jeton lu en base au jeton attendu :
   toute divergence est un échec, pas un skip.
5. Avant l'application du DDL et le chargement, le fixture exige que la
   base ne contienne **que** la table marqueuse. Une base déjà peuplée est
   refusée : il faut un espace de noms neuf à chaque exécution.

Séquence de préparation (exécutée par le propriétaire, hors pytest)
---------------------------------------------------------------------
Les secrets sont fournis par l'environnement et ne sont jamais écrits dans ce
fichier.

1. Instance Compose jetable dédiée (projet, port et volume propres) ::

       export COMPOSE_PROJECT_NAME=invoflow-verify-<uuid>
       export MYSQL_PORT=<port dédié>
       export MYSQL_DATABASE=invoflow_verify_<uuid>
       export MYSQL_USER=invoflow
       export MYSQL_PASSWORD=<secret>
       export MYSQL_ROOT_PASSWORD=<secret>
       docker compose -f compose.yaml up -d --wait

   L'image officielle accorde déjà au compte ``MYSQL_USER`` tous les droits
   sur ``MYSQL_DATABASE`` : aucune escalade n'est nécessaire.

2. Confirmation de l'identité du conteneur (avant tout accès aux données) ::

       docker compose -p "$COMPOSE_PROJECT_NAME" ps
       docker inspect --format '{{.Name}} {{.Config.Image}}' \\
           "$COMPOSE_PROJECT_NAME-mysql-1"

3. Dépôt du jeton de propriété **avec le compte écrivain**, hors pytest ::

       export INVOFLOW_TEST_MYSQL_TOKEN="$(openssl rand -hex 16)"
       docker compose -p "$COMPOSE_PROJECT_NAME" exec -T mysql \\
           mysql -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE" \\
           -e "CREATE TABLE invoflow_test_marker (marker VARCHAR(128) NOT NULL PRIMARY KEY, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP); INSERT INTO invoflow_test_marker (marker) VALUES ('$INVOFLOW_TEST_MYSQL_TOKEN');"

4. Exécution des tests (le fixture ne fait que vérifier, puis écrire) ::

       export INVOFLOW_TEST_MYSQL_HOST=127.0.0.1
       export INVOFLOW_TEST_MYSQL_PORT="$MYSQL_PORT"
       export INVOFLOW_TEST_MYSQL_DATABASE="$MYSQL_DATABASE"
       export INVOFLOW_TEST_MYSQL_USER="$MYSQL_USER"
       export INVOFLOW_TEST_MYSQL_PASSWORD="$MYSQL_PASSWORD"
       export INVOFLOW_TEST_MYSQL_ROOT_USER=root
       export INVOFLOW_TEST_MYSQL_ROOT_PASSWORD="$MYSQL_ROOT_PASSWORD"
       pytest -q tests/test_mysql.py

   ``INVOFLOW_TEST_MYSQL_ROOT_USER`` / ``_ROOT_PASSWORD`` ne servent qu'au
   test du compte lecteur : sans eux, ce seul test est ignoré explicitement.
"""
from __future__ import annotations

import csv
import os
import re
import secrets
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invoflow import db, dashboard, load, refresh  # noqa: E402

DATA_DIR = ROOT / "Cours" / "donnees"
WAREHOUSE_DDL = ROOT / "sql" / "01_warehouse.sql"
AGGREGATES_DDL = ROOT / "sql" / "04_aggregates.sql"
MARKER_TABLE = "invoflow_test_marker"

ENV_PREFIX = "INVOFLOW_TEST_MYSQL_"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1"}
NAMESPACE_PATTERN = re.compile(r"^invoflow_verify_[A-Za-z0-9_]{1,32}$")
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")

REQUIRED_ENV = ("HOST", "PORT", "DATABASE", "USER", "PASSWORD", "TOKEN")
_MISSING = [
    name for name in REQUIRED_ENV if not os.environ.get(ENV_PREFIX + name)
]
if _MISSING:
    pytest.skip(
        "MySQL de test non configuré (variables manquantes : "
        + ", ".join(ENV_PREFIX + name for name in _MISSING)
        + ") ; instance Compose dédiée absente.",
        allow_module_level=True,
    )

try:  # pragma: no cover - dépend de l'environnement d'exécution
    import pymysql
except ImportError:  # pragma: no cover
    pytest.skip(
        "PyMySQL n'est pas installé : les tests MySQL réels ne peuvent pas "
        "tourner.",
        allow_module_level=True,
    )


EXPECTED_TOTALS = {
    "invoice_count": 5000,
    "net_amount": Decimal("6962684.21"),
    "vat_amount": Decimal("831261.64"),
    "ttc_source_amount": Decimal("7793980.85"),
    "ttc_analytical_amount": Decimal("7793945.85"),
}
EXPECTED_APPLICATION_ROWS = {
    "RETAIL": 1500,
    "TRANSLOG": 1250,
    "DIGISERV": 1250,
    "EQUIPRO": 1000,
}


def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(ENV_PREFIX + name, default)


@dataclass(frozen=True)
class ServerIdentity:
    server_uuid: str
    version: str
    database: str


@dataclass
class MySQLContext:
    config: db.DatabaseConfig
    identity: ServerIdentity
    token: str
    batch_ids: dict[str, int]

    def connect(self):
        # Connexion en autocommit : chaque lecture voit l'état courant de la
        # base (pas d'instantané REPEATABLE READ obsolète entre deux tests).
        return db.connect(self.config, autocommit=True)


# ---------------------------------------------------------------------------
# Préconditions : loopback, espace de noms dédié, jeton de propriété
# ---------------------------------------------------------------------------


def _require_loopback(host: str) -> None:
    if host not in LOOPBACK_HOSTS:
        pytest.fail(
            f"Refus d'exécuter les tests MySQL sur l'hôte {host!r} : seule la "
            "boucle locale (127.0.0.1, localhost, ::1) est acceptée."
        )


def _require_namespace(database: str) -> None:
    if not NAMESPACE_PATTERN.match(database):
        pytest.fail(
            f"Refus d'exécuter les tests MySQL sur la base {database!r} : le "
            "nom doit respecter le nommage dédié 'invoflow_verify_<suffixe>'."
        )
    if not IDENTIFIER_PATTERN.match(database):
        pytest.fail(f"Nom de base invalide : {database!r}.")


def _require_token(token: str) -> None:
    if len(token.strip()) < 16:
        pytest.fail(
            "INVOFLOW_TEST_MYSQL_TOKEN doit faire au moins 16 caractères : "
            "il sert de jeton de propriété de l'instance jetable."
        )


def _root_config(config: db.DatabaseConfig) -> db.DatabaseConfig:
    """Compte administrateur, réservé au test du compte lecteur."""
    root_password = _env("ROOT_PASSWORD")
    if not root_password:
        pytest.fail(
            "INVOFLOW_TEST_MYSQL_ROOT_PASSWORD est requis pour le test du "
            "compte lecture seule."
        )
    return db.DatabaseConfig(
        host=config.host,
        port=config.port,
        database=config.database,
        user=_env("ROOT_USER") or "root",
        password=root_password,
        connect_timeout=config.connect_timeout,
    )


def _verify_ownership(config: db.DatabaseConfig, token: str) -> ServerIdentity:
    """Vérifie jeton de propriété et base vierge ; échec fermé sinon."""
    connection = db.connect(config, autocommit=True)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@server_uuid AS uuid, @@version AS version")
            row = cursor.fetchone()
            identity = ServerIdentity(
                server_uuid=str(row["uuid"]),
                version=str(row["version"]),
                database=config.database,
            )
            if not identity.version.startswith("8."):
                pytest.fail(
                    "Version MySQL inattendue pour l'instance de test : "
                    f"{identity.version}"
                )
            cursor.execute(
                "SELECT COUNT(*) AS marker_count FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                (MARKER_TABLE,),
            )
            if int(cursor.fetchone()["marker_count"]) != 1:
                pytest.fail(
                    "La table marqueuse "
                    f"{MARKER_TABLE} est absente de la base dédiée : le "
                    "fixture ne peut pas prouver la propriété de l'instance."
                )
            cursor.execute(f"SELECT marker FROM `{MARKER_TABLE}`")
            markers = [str(item["marker"]) for item in cursor.fetchall()]
            if markers != [token]:
                pytest.fail(
                    "Jeton de propriété non conforme : la base dédiée "
                    f"{config.database!r} ne porte pas le jeton attendu "
                    "(INVOFLOW_TEST_MYSQL_TOKEN). Refus de poursuivre."
                )
            cursor.execute(
                "SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE()"
            )
            tables = {str(item["TABLE_NAME"]) for item in cursor.fetchall()}
            if tables != {MARKER_TABLE}:
                pytest.fail(
                    "La base dédiée n'est pas vierge : tables présentes = "
                    f"{sorted(tables)}. Utiliser un espace de noms neuf "
                    "(invoflow_verify_<suffixe>) pour chaque exécution."
                )
    finally:
        connection.close()
    return identity


@pytest.fixture(scope="session")
def mysql_context() -> MySQLContext:
    """Base dédiée vérifiée, schéma appliqué, 5 000 factures chargées.

    Aucune création, aucune escalade, aucune suppression : le fixture ne
    fait que **vérifier** le marqueur de propriété et la virginité de la
    base, puis charger.
    """
    database = (_env("DATABASE") or "").strip()
    token = (_env("TOKEN") or "").strip()
    writer_user = (_env("USER") or "").strip()
    _require_loopback((_env("HOST") or "").strip())
    _require_namespace(database)
    _require_token(token)
    if writer_user.lower() == "root":
        pytest.fail(
            "Le compte écrivain ne doit pas être 'root' : les tests MySQL "
            "n'utilisent pas de privilèges administrateur pour charger."
        )

    config = db.DatabaseConfig(
        host=(_env("HOST") or "").strip(),
        port=int(_env("PORT") or "3306"),
        database=database,
        user=writer_user,
        password=_env("PASSWORD") or "",
        connect_timeout=10,
        lock_timeout=30,
    )

    # Échec fermé : jeton de propriété et base vierge avant toute écriture.
    identity = _verify_ownership(config, token)

    db.prepare_database(config, WAREHOUSE_DDL)
    db.prepare_database(config, AGGREGATES_DDL)

    summaries = load.load_all(
        config,
        dataset_name="invoflow_initial",
        data_dir=DATA_DIR,
    )
    batch_ids = {
        summary.application_code: summary.load_batch_id for summary in summaries
    }
    refresh.refresh_full(config)

    return MySQLContext(
        config=config, identity=identity, token=token, batch_ids=batch_ids
    )


# ---------------------------------------------------------------------------
# Utilitaires SQL
# ---------------------------------------------------------------------------


def _scalar(connection, sql: str, params: tuple = ()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()))
    return row[0]


def _fact_totals(connection) -> dict[str, object]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS invoice_count, "
            "COALESCE(SUM(net_amount), 0) AS net_amount, "
            "COALESCE(SUM(vat_amount), 0) AS vat_amount, "
            "COALESCE(SUM(ttc_source_amount), 0) AS ttc_source_amount, "
            "COALESCE(SUM(ttc_analytical_amount), 0) AS ttc_analytical_amount "
            "FROM fact_invoice"
        )
        row = cursor.fetchone()
    return {
        "invoice_count": int(row["invoice_count"]),
        "net_amount": Decimal(str(row["net_amount"])),
        "vat_amount": Decimal(str(row["vat_amount"])),
        "ttc_source_amount": Decimal(str(row["ttc_source_amount"])),
        "ttc_analytical_amount": Decimal(str(row["ttc_analytical_amount"])),
    }


def _group_marks(connection) -> dict[tuple[int, int], str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT date_key, service_key, first_marked_at FROM agg_refresh_group"
        )
        return {
            (int(row["date_key"]), int(row["service_key"])): str(
                row["first_marked_at"]
            )
            for row in cursor.fetchall()
        }


def _retail_row_copy(destination: Path) -> Path:
    """Copie le CSV RETAIL en modifiant la première facture (net différent)."""
    source = DATA_DIR / "retail.csv"
    with source.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    assert rows, "Le fichier RETAIL de référence est vide."
    first = rows[0]
    # Quantité et prix cohérents entre eux et avec l'en-tête : le rejet ne
    # doit pas venir d'un contrôle de ligne mais d'un doublon conflictuel.
    first["quantite"] = "5"
    first["prix_unitaire"] = "121,00"
    first["ht"] = "605,00"
    first["tva"] = "33,28"
    first["ttc"] = "638,28"
    with destination.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)
    return destination


# ---------------------------------------------------------------------------
# Instance dédiée
# ---------------------------------------------------------------------------


def test_server_is_a_proven_dedicated_instance(mysql_context: MySQLContext):
    """Le serveur est bien l'instance jetable marquée par le jeton attendu."""
    connection = mysql_context.connect()
    try:
        assert mysql_context.identity.version.startswith("8.")
        assert mysql_context.identity.database.startswith("invoflow_verify_")
        marker = _scalar(
            connection,
            f"SELECT COUNT(*) FROM `{MARKER_TABLE}` WHERE marker = %s",
            (mysql_context.token,),
        )
        assert int(marker) == 1
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Totaux exacts
# ---------------------------------------------------------------------------


def test_exact_totals_of_the_5000_invoices(mysql_context: MySQLContext):
    connection = mysql_context.connect()
    try:
        totals = _fact_totals(connection)
        assert totals == EXPECTED_TOTALS
        # L'écart TTC source / TTC analytique du jeu initial vaut 35,00 EUR.
        assert (
            totals["ttc_source_amount"] - totals["ttc_analytical_amount"]
            == Decimal("35.00")
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT a.application_code AS application_code, "
                "COUNT(*) AS invoice_count "
                "FROM fact_invoice f JOIN dim_application a "
                "ON a.application_key = f.application_key "
                "GROUP BY a.application_code"
            )
            per_application = {
                str(row["application_code"]): int(row["invoice_count"])
                for row in cursor.fetchall()
            }
        assert per_application == EXPECTED_APPLICATION_ROWS
    finally:
        connection.close()


def test_source_traces_and_quality_messages(mysql_context: MySQLContext):
    connection = mysql_context.connect()
    try:
        batch_ids = tuple(mysql_context.batch_ids.values())
        placeholders = ", ".join(["%s"] * len(batch_ids))
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) AS total, "
                "SUM(disposition = 'ACCEPTED') AS accepted, "
                "SUM(disposition = 'REJECTED') AS rejected, "
                "SUM(disposition = 'DUPLICATE') AS duplicated "
                f"FROM etl_source_record WHERE load_batch_id IN ({placeholders})",
                batch_ids,
            )
            row = cursor.fetchone()
            assert int(row["total"]) == 5000
            assert int(row["accepted"]) == 5000
            assert int(row["rejected"]) == 0
            assert int(row["duplicated"]) == 0

            cursor.execute(
                "SELECT rule_code, severity, COUNT(*) AS issue_count "
                "FROM quality_issue GROUP BY rule_code, severity"
            )
            issues = {
                (str(item["rule_code"]), str(item["severity"])): int(
                    item["issue_count"]
                )
                for item in cursor.fetchall()
            }
        assert issues[("TTC_MISMATCH_RECALC", "WARNING")] == 35
        assert issues[("BUYER_MISSING_UNKNOWN", "WARNING")] == 24
        assert all(severity == "WARNING" for _rule, severity in issues)
    finally:
        connection.close()


def test_batch_counters_are_consistent(mysql_context: MySQLContext):
    connection = mysql_context.connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT load_batch_id, dataset_name, load_mode, status, "
                "rows_read, rows_accepted, rows_rejected, rows_duplicate "
                "FROM etl_load_batch"
            )
            batches = list(cursor.fetchall())
        initial = [
            row
            for row in batches
            if str(row["dataset_name"]) == "invoflow_initial"
        ]
        assert len(initial) == 4
        assert sum(int(row["rows_read"]) for row in initial) == 5000
        for row in initial:
            assert str(row["status"]) == "SUCCEEDED"
            assert str(row["load_mode"]) == "LOAD"
            assert int(row["rows_read"]) == (
                int(row["rows_accepted"])
                + int(row["rows_rejected"])
                + int(row["rows_duplicate"])
            )
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Rejeu stable et doublon conflictuel
# ---------------------------------------------------------------------------


def test_identical_replay_is_stable_and_does_not_touch_the_fact(
    mysql_context: MySQLContext,
):
    connection = mysql_context.connect()
    try:
        before_totals = _fact_totals(connection)
        before_marks = _group_marks(connection)

        summary = load.load_source(
            mysql_context.config,
            "retail",
            DATA_DIR / "retail.csv",
            dataset_name="invoflow_replay",
        )
        assert summary.rows_read == 1500
        assert summary.rows_accepted == 0
        assert summary.rows_rejected == 0
        assert summary.rows_duplicate_identical == 1500
        assert summary.rows_duplicate_conflicting == 0

        assert _fact_totals(connection) == before_totals
        # Un rejeu identique ne marque aucun groupe sale.
        assert _group_marks(connection) == before_marks

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT disposition, reason_code, COUNT(*) AS row_count "
                "FROM etl_source_record WHERE load_batch_id = %s "
                "GROUP BY disposition, reason_code",
                (summary.load_batch_id,),
            )
            traces = list(cursor.fetchall())
        assert len(traces) == 1
        assert str(traces[0]["disposition"]) == "DUPLICATE"
        assert str(traces[0]["reason_code"]) == "IDENTICAL_REPLAY"
        assert int(traces[0]["row_count"]) == 1500
    finally:
        connection.close()


def test_conflicting_duplicate_never_overwrites_the_existing_invoice(
    mysql_context: MySQLContext, tmp_path: Path
):
    conflicting = _retail_row_copy(tmp_path / "retail_conflict.csv")
    connection = mysql_context.connect()
    try:
        invoice_number = "RET-2026-00001"
        before = _scalar(
            connection,
            "SELECT net_amount FROM fact_invoice WHERE invoice_number = %s",
            (invoice_number,),
        )
        assert Decimal(str(before)) == Decimal("605.12")

        summary = load.load_source(
            mysql_context.config,
            "retail",
            conflicting,
            dataset_name="invoflow_conflict",
        )
        assert summary.rows_read == 1500
        assert summary.rows_accepted == 0
        assert summary.rows_duplicate_conflicting == 1
        assert summary.rows_duplicate_identical == 1499
        assert summary.error_issue_count == 1

        after = _scalar(
            connection,
            "SELECT net_amount FROM fact_invoice WHERE invoice_number = %s",
            (invoice_number,),
        )
        assert Decimal(str(after)) == Decimal("605.12")

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT disposition, reason_code FROM etl_source_record "
                "WHERE load_batch_id = %s AND reason_code = %s",
                (summary.load_batch_id, "CONFLICTING_DUPLICATE"),
            )
            trace = cursor.fetchone()
            assert trace is not None
            assert str(trace["disposition"]) == "DUPLICATE"

            cursor.execute(
                "SELECT severity, resolution, rule_code FROM quality_issue "
                "WHERE load_batch_id = %s",
                (summary.load_batch_id,),
            )
            issue = cursor.fetchone()
            assert issue is not None
            assert str(issue["severity"]) == "ERROR"
            assert str(issue["resolution"]) == "NOT_APPLIED"
            assert str(issue["rule_code"]) == "CONFLICTING_DUPLICATE"
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Contraintes du schéma
# ---------------------------------------------------------------------------


def test_schema_constraints_are_enforced(mysql_context: MySQLContext):
    connection = mysql_context.connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT f.application_key AS application_key, "
                "f.invoice_number AS invoice_number, "
                "f.invoice_date_key AS invoice_date_key, "
                "f.service_key AS service_key, f.client_key AS client_key, "
                "f.supplier_key AS supplier_key, f.status_key AS status_key, "
                "f.last_load_batch_id AS last_load_batch_id "
                "FROM fact_invoice f WHERE f.invoice_number = %s",
                ("RET-2026-00001",),
            )
            template = cursor.fetchone()
            assert template is not None

            # 1) Unicité de la clé métier (application_key, invoice_number).
            with pytest.raises(pymysql.err.MySQLError) as excinfo:
                cursor.execute(
                    "INSERT INTO fact_invoice (application_key, invoice_number, "
                    "invoice_date_key, service_key, client_key, supplier_key, "
                    "status_key, currency_code, document_type_code, "
                    "net_amount, vat_amount, ttc_source_amount, "
                    "last_load_batch_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'EUR', '380', "
                    "1.00, 0.20, 1.20, %s)",
                    (
                        template["application_key"],
                        template["invoice_number"],
                        template["invoice_date_key"],
                        template["service_key"],
                        template["client_key"],
                        template["supplier_key"],
                        template["status_key"],
                        template["last_load_batch_id"],
                    ),
                )
            assert excinfo.value.args[0] == 1062
            connection.rollback()

            # 2) Contrôle CHECK des montants non négatifs.
            with pytest.raises(pymysql.err.MySQLError) as excinfo:
                cursor.execute(
                    "INSERT INTO fact_invoice (application_key, invoice_number, "
                    "invoice_date_key, service_key, client_key, supplier_key, "
                    "status_key, currency_code, document_type_code, "
                    "net_amount, vat_amount, ttc_source_amount, "
                    "last_load_batch_id) "
                    "VALUES (%s, 'TEST-CHECK-NEGATIVE', %s, %s, %s, %s, %s, "
                    "'EUR', '380', -1.00, 0.00, -1.00, %s)",
                    (
                        template["application_key"],
                        template["invoice_date_key"],
                        template["service_key"],
                        template["client_key"],
                        template["supplier_key"],
                        template["status_key"],
                        template["last_load_batch_id"],
                    ),
                )
            assert excinfo.value.args[0] == 3819
            connection.rollback()

            # 3) Intégrité référentielle croisée : un service d'une autre
            #    application ne peut pas référencer la facture.
            cursor.execute(
                "SELECT service_key FROM dim_service s "
                "JOIN dim_application a ON a.application_key = s.application_key "
                "WHERE a.application_code = 'TRANSLOG' LIMIT 1"
            )
            foreign_service = cursor.fetchone()
            assert foreign_service is not None
            with pytest.raises(pymysql.err.MySQLError) as excinfo:
                cursor.execute(
                    "INSERT INTO fact_invoice (application_key, invoice_number, "
                    "invoice_date_key, service_key, client_key, supplier_key, "
                    "status_key, currency_code, document_type_code, "
                    "net_amount, vat_amount, ttc_source_amount, "
                    "last_load_batch_id) "
                    "VALUES (%s, 'TEST-FK-CROSS', %s, %s, %s, %s, %s, "
                    "'EUR', '380', 1.00, 0.20, 1.20, %s)",
                    (
                        template["application_key"],
                        template["invoice_date_key"],
                        foreign_service["service_key"],
                        template["client_key"],
                        template["supplier_key"],
                        template["status_key"],
                        template["last_load_batch_id"],
                    ),
                )
            assert excinfo.value.args[0] == 1452
            connection.rollback()

            # 4) Contrôle CHECK des compteurs de lot.
            with pytest.raises(pymysql.err.MySQLError) as excinfo:
                cursor.execute(
                    "INSERT INTO etl_load_batch (dataset_name, source_file, "
                    "application_key, load_mode, started_at, status, rows_read, "
                    "rows_accepted) VALUES ('test', 'test', %s, 'LOAD', NOW(6), "
                    "'SUCCEEDED', 10, 3)",
                    (template["application_key"],),
                )
            assert excinfo.value.args[0] == 3819
            connection.rollback()
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Verrou de sérialisation
# ---------------------------------------------------------------------------


def test_serialization_lock_is_exclusive(mysql_context: MySQLContext):
    first = mysql_context.connect()
    second = mysql_context.connect()
    try:
        name = db.acquire_serialization_lock(
            first, mysql_context.config.database, timeout=0
        )
        assert name == db.lock_name(mysql_context.config.database)
        with pytest.raises(db.SerializationLockError):
            db.acquire_serialization_lock(
                second, mysql_context.config.database, timeout=0
            )
        assert db.release_serialization_lock(first, name) is True
        # Le verrou est de nouveau disponible pour la seconde connexion.
        acquired = db.acquire_serialization_lock(
            second, mysql_context.config.database, timeout=0
        )
        assert acquired == name
        db.release_serialization_lock(second, acquired)
    finally:
        first.close()
        second.close()


# ---------------------------------------------------------------------------
# Compte lecture seule
# ---------------------------------------------------------------------------


def test_read_only_account_can_read_but_never_write(mysql_context: MySQLContext):
    """Compte neuf, aléatoire, strictement en lecture, sur ce serveur.

    Le compte administrateur est d'abord contrôlé : même ``@@server_uuid``
    que le compte écrivain. Un compte de nom aléatoire est créé (il ne peut
    pas s'agir d'un compte préexistant, qui ne serait jamais supprimé) et il
    est retiré dans le ``finally``.
    """
    if not _env("ROOT_PASSWORD"):
        pytest.skip(
            "INVOFLOW_TEST_MYSQL_ROOT_PASSWORD absent : impossible de créer "
            "un compte lecture seule dédié pour ce test."
        )
    root_config = _root_config(mysql_context.config)
    reader_user = f"invoflow_ro_{secrets.token_hex(6)}"
    reader_password = secrets.token_urlsafe(18)
    assert re.match(r"^[A-Za-z0-9_]+$", reader_user), reader_user
    # Spécification de compte : le mot de passe est paramétré, le nom est
    # généré par le test et validé par expression régulière. Le "%%" est la
    # forme échappée du "%" de l'hôte, requise par le paramétrage PyMySQL.
    account_spec = f"'{reader_user}'@'%%'"
    created = False

    root_connection = db.connect(root_config, database=False, autocommit=True)
    try:
        # Le compte administrateur doit parler au même serveur que l'écrivain.
        with root_connection.cursor() as cursor:
            cursor.execute("SELECT @@server_uuid AS uuid")
            root_uuid = str(cursor.fetchone()["uuid"])
        assert root_uuid == mysql_context.identity.server_uuid, (
            "Le compte administrateur ne parle pas au même serveur que le "
            "compte écrivain : aucun compte n'est créé."
        )

        with root_connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS account_count FROM mysql.user "
                "WHERE user = %s AND host = %s",
                (reader_user, "%"),
            )
            assert int(cursor.fetchone()["account_count"]) == 0, (
                "Un compte de ce nom existe déjà : il ne sera jamais "
                "supprimé par ce test."
            )
            cursor.execute(
                f"CREATE USER {account_spec} IDENTIFIED BY %s",
                (reader_password,),
            )
            created = True
            cursor.execute(
                f"GRANT SELECT ON `{mysql_context.config.database}`.* "
                f"TO '{reader_user}'@'%'"
            )
    finally:
        root_connection.close()

    reader_config = db.DatabaseConfig(
        host=mysql_context.config.host,
        port=mysql_context.config.port,
        database=mysql_context.config.database,
        user=reader_user,
        password=reader_password,
        connect_timeout=10,
    )
    reader = db.connect(reader_config, autocommit=True)
    try:
        # Ancrage de confiance : même serveur, marqueur de propriété visible.
        assert (
            str(_scalar(reader, "SELECT @@server_uuid"))
            == mysql_context.identity.server_uuid
        )
        marker = _scalar(
            reader,
            f"SELECT COUNT(*) FROM `{MARKER_TABLE}` WHERE marker = %s",
            (mysql_context.token,),
        )
        assert int(marker) == 1

        with reader.cursor() as cursor:
            cursor.execute("SHOW GRANTS FOR CURRENT_USER")
            grants = " ".join(
                str(next(iter(row.values())))
                for row in cursor.fetchall()
            )
        assert "SELECT" in grants.upper()
        for forbidden in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER"):
            assert forbidden not in grants.upper()

        # Lecture complète du tableau de bord par le compte lecture seule
        # (vérification MySQL réelle du chemin de consultation).
        snapshot = dashboard.fetch_snapshot(reader)
        assert snapshot.kpis.invoice_count == 5000
        assert snapshot.kpis.net_amount == EXPECTED_TOTALS["net_amount"]
        assert (
            snapshot.kpis.ttc_analytical_amount
            == EXPECTED_TOTALS["ttc_analytical_amount"]
        )
        assert snapshot.kpis.ttc_mismatch_count == 35
        assert snapshot.kpis.unknown_client_invoice_count == 24

        # Écriture directe refusée.
        with pytest.raises(pymysql.err.OperationalError) as excinfo:
            with reader.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO dim_currency (currency_code, currency_label) "
                    "VALUES ('XXX', 'Test')"
                )
        assert excinfo.value.args[0] in (1142, 1143)
        reader.rollback()

        # Écriture refusée également dans une transaction explicitement
        # en lecture seule (instantané du tableau de bord).
        with pytest.raises(pymysql.err.OperationalError) as excinfo:
            with dashboard.read_snapshot(reader):
                with reader.cursor() as cursor:
                    cursor.execute(
                        "UPDATE fact_invoice SET net_amount = net_amount"
                    )
        assert excinfo.value.args[0] in (1290, 1142, 1143)
        reader.rollback()
    finally:
        reader.close()
        if created:
            cleanup = db.connect(root_config, database=False, autocommit=True)
            try:
                with cleanup.cursor() as cursor:
                    cursor.execute(
                        "SELECT COUNT(*) AS account_count FROM mysql.user "
                        "WHERE user = %s AND host = %s",
                        (reader_user, "%"),
                    )
                    if int(cursor.fetchone()["account_count"]) == 1:
                        cursor.execute(f"DROP USER '{reader_user}'@'%'")
            finally:
                cleanup.close()


# ---------------------------------------------------------------------------
# Correction contrôlée, groupe singleton vidé, détail/synthèse
# ---------------------------------------------------------------------------


def _singleton_target(connection, application_code: str = "RETAIL"):
    """Renvoie (date_key, date_key_cible, service_key) d'un groupe vide."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT s.service_key AS service_key FROM dim_service s "
            "JOIN dim_application a ON a.application_key = s.application_key "
            "WHERE a.application_code = %s ORDER BY s.service_key LIMIT 1",
            (application_code,),
        )
        service = cursor.fetchone()
        assert service is not None
        service_key = int(service["service_key"])
        cursor.execute(
            "SELECT d.date_key AS date_key FROM dim_date d "
            "WHERE d.date_key BETWEEN 20261201 AND 20261231 "
            "AND NOT EXISTS (SELECT 1 FROM fact_invoice f "
            "WHERE f.invoice_date_key = d.date_key "
            "AND f.service_key = %s) "
            "ORDER BY d.date_key LIMIT 2",
            (service_key,),
        )
        dates = cursor.fetchall()
    assert len(dates) >= 2, "Deux dates de décembre sans facture sont attendues."
    return int(dates[0]["date_key"]), int(dates[1]["date_key"]), service_key


def _insert_synthetic_invoice(
    connection, invoice_number: str, date_key: int, service_key: int
) -> None:
    """Insère une facture de test cohérente (écriture de test uniquement)."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT f.application_key AS application_key, "
            "f.client_key AS client_key, f.supplier_key AS supplier_key, "
            "f.status_key AS status_key, f.last_load_batch_id AS batch_id "
            "FROM fact_invoice f WHERE f.invoice_number = %s",
            ("RET-2026-00001",),
        )
        template = cursor.fetchone()
        assert template is not None
        cursor.execute(
            "INSERT INTO fact_invoice (application_key, invoice_number, "
            "invoice_date_key, service_key, client_key, supplier_key, "
            "status_key, currency_code, document_type_code, net_amount, "
            "vat_amount, ttc_source_amount, last_load_batch_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 'EUR', '380', 100.00, "
            "20.00, 120.00, %s)",
            (
                template["application_key"],
                invoice_number,
                date_key,
                service_key,
                template["client_key"],
                template["supplier_key"],
                template["status_key"],
                template["batch_id"],
            ),
        )
        cursor.execute(
            "INSERT INTO agg_refresh_group (date_key, service_key) "
            "VALUES (%s, %s)",
            (date_key, service_key),
        )


def _cleanup_synthetic_invoice(
    mysql_context: MySQLContext, invoice_number: str
) -> None:
    """Retire uniquement les factures de test créées par ce module."""
    connection = mysql_context.connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE qi FROM quality_issue qi JOIN etl_source_record esr "
                "ON esr.load_batch_id = qi.load_batch_id "
                "AND esr.source_row_number = qi.source_row_number "
                "WHERE esr.invoice_number = %s",
                (invoice_number,),
            )
            cursor.execute(
                "DELETE FROM etl_source_record WHERE invoice_number = %s",
                (invoice_number,),
            )
            cursor.execute(
                "DELETE FROM fact_invoice WHERE invoice_number = %s",
                (invoice_number,),
            )
    finally:
        connection.close()
    try:
        refresh.refresh_full(mysql_context.config)
    except Exception:  # pragma: no cover - le nettoyage ne doit pas masquer
        pass


def test_controlled_correction_empties_a_singleton_group(
    mysql_context: MySQLContext,
):
    invoice_number = "TEST-SINGLETON-0001"
    connection = mysql_context.connect()
    try:
        old_date_key, new_date_key, service_key = _singleton_target(connection)
        _insert_synthetic_invoice(
            connection, invoice_number, old_date_key, service_key
        )

        # La facture isolée est d'abord matérialisée dans la synthèse.
        refresh.refresh_incremental(mysql_context.config)
        row = _scalar(
            connection,
            "SELECT invoice_count FROM agg_invoice_date_service "
            "WHERE date_key = %s AND service_key = %s",
            (old_date_key, service_key),
        )
        assert int(row) == 1

        totals_before = _fact_totals(connection)

        result = refresh.correct_invoice(
            mysql_context.config,
            "RETAIL",
            invoice_number,
            new_invoice_date=new_date_key,
            dataset_name="invoflow_correction",
        )
        assert result.totals_consistent is True
        assert result.reason_code == "CONTROLLED_CORRECTION"
        assert result.old_date_key == old_date_key
        assert result.new_date_key == new_date_key
        assert result.old_service_key == service_key
        assert result.new_service_key == service_key
        assert (old_date_key, service_key) in result.changed_groups
        assert (new_date_key, service_key) in result.changed_groups

        # La correction ne change aucun total du fait.
        assert _fact_totals(connection) == totals_before

        # Trace de correction et lot dédié.
        trace = _scalar(
            connection,
            "SELECT disposition FROM etl_source_record "
            "WHERE load_batch_id = %s AND invoice_number = %s",
            (result.load_batch_id, invoice_number),
        )
        assert str(trace) == "ACCEPTED"
        mode = _scalar(
            connection,
            "SELECT load_mode FROM etl_load_batch WHERE load_batch_id = %s",
            (result.load_batch_id,),
        )
        assert str(mode) == "CORRECTION"

        # Le groupe singleton vidé perd sa ligne de synthèse.
        refresh.refresh_incremental(mysql_context.config)
        assert (
            _scalar(
                connection,
                "SELECT COUNT(*) FROM agg_invoice_date_service "
                "WHERE date_key = %s AND service_key = %s",
                (old_date_key, service_key),
            )
            == 0
        )
        assert (
            _scalar(
                connection,
                "SELECT invoice_count FROM agg_invoice_date_service "
                "WHERE date_key = %s AND service_key = %s",
                (new_date_key, service_key),
            )
            == 1
        )

        verification = refresh.verify_aggregates(mysql_context.config)
        assert verification.consistent is True
        assert verification.mismatched_groups == ()
        assert verification.detail_totals == verification.summary_totals
    finally:
        _cleanup_synthetic_invoice(mysql_context, invoice_number)
        connection.close()


def test_detail_and_summary_are_equivalent_after_insertion_and_move(
    mysql_context: MySQLContext,
):
    invoice_number = "TEST-EQUIV-0001"
    connection = mysql_context.connect()
    try:
        old_date_key, new_date_key, service_key = _singleton_target(connection)
        _insert_synthetic_invoice(
            connection, invoice_number, old_date_key, service_key
        )

        # Insertion : le détail et la synthèse concordent.
        refresh.refresh_full(mysql_context.config)
        verification = refresh.verify_aggregates(mysql_context.config)
        assert verification.consistent is True
        assert verification.detail_totals == verification.summary_totals
        totals = _fact_totals(connection)
        assert verification.summary_totals["invoice_count"] == totals[
            "invoice_count"
        ]
        assert Decimal(verification.summary_totals["net_amount"]) == totals[
            "net_amount"
        ]
        assert Decimal(
            verification.summary_totals["ttc_analytical_amount"]
        ) == totals["ttc_analytical_amount"]

        # Déplacement : la synthèse suit la facture déplacée.
        refresh.correct_invoice(
            mysql_context.config,
            "RETAIL",
            invoice_number,
            new_invoice_date=new_date_key,
            dataset_name="invoflow_correction",
        )
        refresh.refresh_incremental(mysql_context.config)
        verification = refresh.verify_aggregates(mysql_context.config)
        assert verification.consistent is True
        assert verification.detail_totals == verification.summary_totals
        totals_after = _fact_totals(connection)
        assert verification.summary_totals["invoice_count"] == totals_after[
            "invoice_count"
        ]
        assert Decimal(verification.summary_totals["net_amount"]) == totals_after[
            "net_amount"
        ]
    finally:
        _cleanup_synthetic_invoice(mysql_context, invoice_number)
        connection.close()
