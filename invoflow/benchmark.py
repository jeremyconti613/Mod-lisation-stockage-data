"""Benchmark local INVOFLOW : treillis d'agrégats, requêtes et rafraîchissement.

Commande CLI approuvée :

    python -m invoflow.benchmark --local --sizes 5000 500000 --repeats 5 \
        [--output CHEMIN] [--timeout 120]

Prérequis : un moteur Docker local accessible par le socket Unix Linux
`/var/run/docker.sock`, avec l'image `mysql:8.4` déjà présente localement
(`--pull never`, aucun téléchargement). Le lanceur ignore explicitement les
variables `DOCKER_HOST`/`DOCKER_CONTEXT`/TLS ambiantes, utilise un
`DOCKER_CONFIG` vide, et passe `--host unix:///var/run/docker.sock` à chaque
commande Docker, y compris `inspect` et le nettoyage. Aucun contexte Docker
distant ne peut donc être ciblé, même si `~/.docker/config.json` en définit un.

Le lanceur crée sa propre instance MySQL via un projet Docker Compose unique
(`invoflow-bench-<jeton>`), avec identifiants, port et volume éphémères. Il ne
lit jamais `.env` ni une configuration MySQL existante. Il vérifie que le
serveur joint est bien le conteneur créé (nom d'hôte MySQL, étiquette de projet
Compose et publication de port), puis supprime uniquement son projet et son
volume (`docker compose down -v`). Aucune cible partagée n'est acceptée.

Pour chaque volume demandé (multiple de 5 000 entre 5 000 et 500 000), le
volume 5 000 utilise les fichiers originaux `Cours/donnees` ; les volumes
supérieurs sont générés dans un répertoire temporaire isolé. Le schéma est vidé
puis rechargé avant chaque volume, et trois états sont mesurés :

* `baseline` : schéma `sql/01_warehouse.sql` seul, requêtes brutes B01..B06 ;
* `indexed` : après `sql/03_indexes.sql`, mêmes requêtes brutes ;
* `summary` : après `sql/04_aggregates.sql` et rafraîchissement FULL, variantes
  `summary` (B01..B03) et `summary_fallback` (B04..B06).

Chaque requête subit un préchauffage non chronométré, puis est exécutée
`--repeats` fois (5 par défaut). Le chrono est arrêté après `execute`+`fetchall`
et la canonicalisation Python s'effectue hors chrono. Les lignes canoniques
sont comparées exactement entre variantes, et `EXPLAIN ANALYZE` ainsi que les
tailles InnoDB approximatives (`information_schema.TABLES`/`STATISTICS`,
statistiques rafraîchies par `ANALYZE TABLE` avec
`information_schema_stats_expiry=0`) sont enregistrés dans le JSON brut. Le
treillis logique comporte 96 cuboids (4 niveaux temps x 3 niveaux activité x
2 état x 2 client x 2 fournisseur) ; leurs cardinalités exactes sont comptées
sans matérialisation, accompagnées d'une estimation de stockage aux hypothèses
explicites et comparées à `agg_invoice_date_service` réellement mesurée.

Le coût FULL/INCREMENTAL est comparé depuis un état pré-rafraîchissement
équivalent : après une insertion et une correction contrôlées, l'état des
agrégats et de la file est restauré avant chaque variante ; les contrôles de
cohérence et d'égalité des résultats s'effectuent hors chronométrage.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import db, load, refresh

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PATH = ROOT / "compose.yaml"
GENERATOR_PATH = ROOT / "Cours" / "outil" / "generer_volumetrie.py"
WAREHOUSE_DDL = ROOT / "sql" / "01_warehouse.sql"
ANALYTICS_SQL = ROOT / "sql" / "02_analytics.sql"
INDEXES_DDL = ROOT / "sql" / "03_indexes.sql"
AGGREGATES_DDL = ROOT / "sql" / "04_aggregates.sql"
MYSQL_IMAGE = "mysql:8.4"
LOCAL_DOCKER_SOCKET = "/var/run/docker.sock"
ORIGINAL_DATA_DIR = ROOT / "Cours" / "donnees"

BASE_ROWS = 5_000
MAX_FACTOR = 100
DEFAULT_SIZES = (5000, 500000)
DEFAULT_REPEATS = 5
DEFAULT_TIMEOUT = 120
EXPECTED_SOURCE_ROWS = {
    "RETAIL": 1500,
    "TRANSLOG": 1250,
    "DIGISERV": 1250,
    "EQUIPRO": 1000,
}

MEASURE_BYTES = 52
ROW_OVERHEAD_BYTES = 13
INDEX_ENTRY_OVERHEAD_BYTES = 13
TRELLIS_TIME_LEVELS = ("all", "year", "month", "day")
TRELLIS_ACTIVITY_LEVELS = ("all", "application", "service")
TRELLIS_BINARY_AXES = ("status", "client", "supplier")

_AGG_COLUMNS = (
    "date_key",
    "service_key",
    "invoice_count",
    "net_amount",
    "vat_amount",
    "ttc_analytical_amount",
    "ttc_source_amount",
    "refreshed_at",
)
_AGG_LOGICAL_COLUMNS = _AGG_COLUMNS[:-1]
_QUEUE_COLUMNS = (
    "date_key",
    "service_key",
    "first_marked_at",
    "last_marked_at",
)

_MARKER_RE = re.compile(
    r"^--\s*(name|query_id|pair|variant|accesses)\s*:\s*(.+?)\s*$"
)


class BenchmarkError(RuntimeError):
    """Erreur bloquante du benchmark local."""


@dataclass(frozen=True)
class QuerySpec:
    name: str
    query_id: str
    pair: str
    variant: str
    accesses: str
    sql: str


def _clip(text: Any, limit: int = 500) -> str:
    value = str(text)
    return value if len(value) <= limit else value[: limit - 3] + "..."


def _canonical_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        if value == 0:
            return "0"
        return format(value.normalize(), "f")
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, (int, float, str, bool)):
        return value
    return str(value)


def _row_values(cursor: Any, row: Any) -> list[Any]:
    columns = [description[0] for description in cursor.description]
    if isinstance(row, dict):
        return [row[column] for column in columns]
    return list(row)


def _canonical_rows(cursor: Any, raw_rows: Iterable[Any]) -> list[list[Any]]:
    return [
        [_canonical_value(value) for value in _row_values(cursor, row)]
        for row in raw_rows
    ]


def _rows_digest(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    payload = json.dumps(
        {"columns": list(columns), "rows": rows},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def parse_queries(sql_path: str | Path) -> list[QuerySpec]:
    """Extrait les requêtes B01..B06 et leurs marqueurs depuis le catalogue."""
    path = Path(sql_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    metadata: dict[str, str] = {}
    buffer: list[str] = []
    queries: list[QuerySpec] = []

    def flush() -> None:
        nonlocal buffer, metadata
        text = "\n".join(buffer).strip()
        buffer = []
        statements = db.split_sql_statements(text)
        if len(statements) != 1:
            raise BenchmarkError(
                f"Requête SQL inattendue ({len(statements)} instructions): "
                f"{_clip(text, 120)}"
            )
        if not metadata.get("name") or not metadata.get("query_id"):
            raise BenchmarkError("Marqueurs name/query_id absents avant un SELECT.")
        sql = statements[0].strip()
        if sql.endswith(";"):
            sql = sql[:-1].strip()
        queries.append(
            QuerySpec(
                name=metadata["name"],
                query_id=metadata["query_id"],
                pair=metadata.get("pair", ""),
                variant=metadata.get("variant", ""),
                accesses=metadata.get("accesses", ""),
                sql=sql,
            )
        )
        metadata = {}

    for line in lines:
        if not buffer:
            marker = _MARKER_RE.match(line.strip())
            if marker:
                metadata[marker.group(1)] = marker.group(2).strip()
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("--"):
                continue
            buffer.append(line)
            if stripped.endswith(";"):
                flush()
            continue
        buffer.append(line)
        if line.strip().endswith(";"):
            flush()
    if buffer:
        raise BenchmarkError("Dernière requête SQL non terminée par un point-virgule.")
    return [
        query
        for query in queries
        if re.fullmatch(r"B0[1-6]", query.query_id) and query.variant
    ]


def _bench_query_sets(
    queries: Sequence[QuerySpec],
) -> tuple[list[QuerySpec], dict[str, QuerySpec], dict[str, QuerySpec]]:
    raw: dict[str, QuerySpec] = {}
    variant: dict[str, QuerySpec] = {}
    for query in queries:
        if query.variant == "raw":
            if query.query_id in raw:
                raise BenchmarkError(f"Variante raw en double pour {query.query_id}.")
            raw[query.query_id] = query
        elif query.variant in ("summary", "summary_fallback"):
            if query.query_id in variant:
                raise BenchmarkError(
                    f"Variante synthèse en double pour {query.query_id}."
                )
            variant[query.query_id] = query
    if sorted(raw) != ["B01", "B02", "B03", "B04", "B05", "B06"]:
        raise BenchmarkError(f"Requêtes brutes B01..B06 incomplètes: {sorted(raw)}")
    if sorted(variant) != sorted(raw):
        raise BenchmarkError(
            f"Variantes de synthèse manquantes: {sorted(set(raw) - set(variant))}"
        )
    for query_id in sorted(raw):
        if raw[query_id].pair != variant[query_id].pair:
            raise BenchmarkError(f"Paires incohérentes pour {query_id}.")
    raw_queries = [raw[key] for key in sorted(raw)]
    return raw_queries, raw, variant


def parse_volumes(values: str | Sequence[str]) -> list[int]:
    tokens = values.split(",") if isinstance(values, str) else list(values)
    volumes: list[int] = []
    for token in tokens:
        for part in str(token).split(","):
            text = part.strip()
            if not text:
                continue
            try:
                volume = int(text)
            except ValueError as exc:
                raise BenchmarkError(f"Volume invalide: {text!r}.") from exc
            if volume < BASE_ROWS or volume % BASE_ROWS != 0:
                raise BenchmarkError(
                    f"Le volume doit être un multiple de {BASE_ROWS} (reçu {volume})."
                )
            factor = volume // BASE_ROWS
            if factor > MAX_FACTOR:
                raise BenchmarkError(
                    f"Le volume maximal est {BASE_ROWS * MAX_FACTOR} factures."
                )
            if volume not in volumes:
                volumes.append(volume)
    if not volumes:
        raise BenchmarkError("Aucun volume demandé.")
    return volumes


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _local_docker_env(workdir: Path, values: dict[str, str]) -> dict[str, str]:
    """Environnement Docker sans héritage distant, config vide et locale."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MYSQL_")
        and not key.startswith("COMPOSE_")
        and not key.startswith("DOCKER_")
    }
    env.update(values)
    docker_config_dir = workdir / "docker-config"
    docker_config_dir.mkdir(parents=True, exist_ok=True)
    env["DOCKER_CONFIG"] = str(docker_config_dir)
    return env


class BenchmarkInstance:
    """Instance MySQL locale éphémère, isolée par projet Compose unique."""

    def __init__(self, workdir: Path, timeout: int) -> None:
        self.workdir = workdir
        self.timeout = int(timeout)
        token = secrets.token_hex(6)
        self.project = f"invoflow-bench-{token}"
        self.database = f"invoflow_bench_{token}"
        self.user = f"bench_{token}"
        self.password = secrets.token_hex(16)
        self.root_password = secrets.token_hex(16)
        self.port = _free_port()
        self.container_id: str | None = None
        self.identity: dict[str, Any] = {}
        self._up_attempted = False
        self.env_file = workdir / "benchmark.env"
        values = {
            "MYSQL_DATABASE": self.database,
            "MYSQL_USER": self.user,
            "MYSQL_PASSWORD": self.password,
            "MYSQL_ROOT_PASSWORD": self.root_password,
            "MYSQL_PORT": str(self.port),
            "MYSQL_HOST": "127.0.0.1",
            "TZ": "Europe/Paris",
        }
        self.env_file.write_text(
            "".join(f"{key}={value}\n" for key, value in values.items()),
            encoding="utf-8",
        )
        self.env = _local_docker_env(workdir, values)
        self._docker_prefix = [
            "docker",
            "--host",
            f"unix://{LOCAL_DOCKER_SOCKET}",
        ]
        self._compose_base = [
            *self._docker_prefix,
            "compose",
            "-p",
            self.project,
            "-f",
            str(COMPOSE_PATH),
            "--project-directory",
            str(workdir),
            "--env-file",
            str(self.env_file),
        ]

    def _docker(
        self, args: Sequence[str], timeout: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [*self._docker_prefix, *args],
                cwd=self.workdir,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=timeout or 60,
                check=False,
            )
        except FileNotFoundError as exc:
            raise BenchmarkError(
                "Moteur Docker local requis (socket /var/run/docker.sock)."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise BenchmarkError(
                f"docker {' '.join(args)} a dépassé le délai."
            ) from exc

    def _compose(
        self, args: Sequence[str], timeout: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [*self._compose_base, *args],
                cwd=self.workdir,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=timeout or 60,
                check=False,
            )
        except FileNotFoundError as exc:
            raise BenchmarkError(
                "Moteur Docker local requis (socket /var/run/docker.sock)."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise BenchmarkError(
                f"docker compose {' '.join(args)} a dépassé le délai."
            ) from exc

    def _inspect(self, container_id: str) -> dict[str, Any]:
        result = self._docker(["inspect", container_id], timeout=30)
        if result.returncode != 0:
            raise BenchmarkError(
                f"docker inspect a échoué pour {container_id}: "
                f"{_clip(result.stderr)}"
            )
        payload = json.loads(result.stdout)
        if not isinstance(payload, list) or not payload:
            raise BenchmarkError(f"Conteneur introuvable: {container_id}.")
        return payload[0]

    def start(self) -> None:
        self._up_attempted = True
        image_check = self._docker(["image", "inspect", MYSQL_IMAGE], timeout=30)
        if image_check.returncode != 0:
            raise BenchmarkError(
                f"Image locale {MYSQL_IMAGE} absente du moteur Docker local "
                "(aucun pull réseau autorisé)."
            )
        result = self._compose(
            [
                "up",
                "-d",
                "--pull",
                "never",
                "--wait",
                "--wait-timeout",
                str(self.timeout),
                "mysql",
            ],
            timeout=self.timeout + 60,
        )
        if result.returncode != 0:
            raise BenchmarkError(
                "Démarrage MySQL local impossible: "
                f"{_clip(result.stderr or result.stdout)}"
            )
        listing = self._compose(["ps", "-q", "mysql"])
        ids = [line.strip() for line in listing.stdout.splitlines() if line.strip()]
        if listing.returncode != 0 or len(ids) != 1:
            raise BenchmarkError(
                f"Conteneur MySQL unique introuvable: {ids or listing.stderr}"
            )
        self.container_id = ids[0]
        info = self._inspect(self.container_id)
        labels = info.get("Config", {}).get("Labels") or {}
        bound = False
        ports = info.get("NetworkSettings", {}).get("Ports") or {}
        for mapping in ports.get("3306/tcp") or []:
            host_ip = str(mapping.get("HostIp", ""))
            host_port = str(mapping.get("HostPort", ""))
            if host_port == str(self.port) and host_ip in (
                "127.0.0.1",
                "::ffff:127.0.0.1",
            ):
                bound = True
        project_ok = labels.get("com.docker.compose.project") == self.project
        if not bound or not project_ok:
            raise BenchmarkError(
                "Isolation Compose non vérifiée "
                f"(projet={project_ok}, port_lié={bound})."
            )
        container_hostname = str(info.get("Config", {}).get("Hostname") or "")
        config = self.config()
        deadline = time.monotonic() + max(10, min(self.timeout, 60))
        last_error: Exception | None = None
        row: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            connection = None
            try:
                connection = db.connect(config)
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT @@hostname AS hostname, @@port AS port, "
                        "@@server_uuid AS server_uuid, DATABASE() AS db, "
                        "CURRENT_USER() AS user"
                    )
                    row = cursor.fetchone()
                break
            except Exception as exc:  # MySQL peut être encore en cours d'ouverture
                last_error = exc
                time.sleep(0.5)
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        pass
        if row is None:
            raise BenchmarkError(
                f"Connexion MySQL locale impossible: {last_error}"
            )
        server_hostname = str(row["hostname"])
        server_user = str(row["user"])
        hostname_ok = (
            server_hostname == container_hostname
            or (len(server_hostname) >= 8 and self.container_id.startswith(server_hostname))
            or (len(container_hostname) >= 8 and server_hostname.startswith(container_hostname))
        )
        database_ok = str(row["db"]) == self.database
        user_ok = server_user.startswith(self.user)
        if not (hostname_ok and database_ok and user_ok and int(row["port"]) == 3306):
            raise BenchmarkError(
                "Identité du serveur MySQL non vérifiée "
                f"(hôte={hostname_ok}, base={database_ok}, "
                f"utilisateur={user_ok}, port_interne={row['port']})."
            )
        self.identity = {
            "project": self.project,
            "container_id": self.container_id[:12],
            "docker_endpoint": f"unix://{LOCAL_DOCKER_SOCKET}",
            "docker_context_ignored": True,
            "docker_config_isolated": True,
            "image": MYSQL_IMAGE,
            "image_pull": "never",
            "host": "127.0.0.1",
            "port": self.port,
            "database": self.database,
            "user": self.user,
            "compose_project_label": labels.get("com.docker.compose.project"),
            "port_binding_loopback": bound,
            "container_hostname": container_hostname,
            "server_hostname": server_hostname,
            "server_port": int(row["port"]),
            "server_uuid": str(row["server_uuid"]),
            "server_database": str(row["db"]),
            "server_user": server_user,
            "verified": True,
        }

    def config(self) -> db.DatabaseConfig:
        """Configuration directe, sans lecture d'environnement ni de `.env`."""
        return db.DatabaseConfig(
            host="127.0.0.1",
            port=self.port,
            database=self.database,
            user=self.user,
            password=self.password,
            connect_timeout=10,
            lock_timeout=60,
        )

    def stop(self) -> dict[str, Any]:
        if not self._up_attempted:
            return {"ran": False, "returncode": None}
        try:
            result = self._compose(
                ["down", "-v", "--remove-orphans"], timeout=90
            )
        except Exception as exc:
            return {"ran": True, "returncode": None, "stderr": str(exc)}
        return {
            "ran": True,
            "returncode": result.returncode,
            "stderr": _clip(result.stderr) if result.stderr else "",
            "stdout": _clip(result.stdout) if result.stdout else "",
            "project": self.project,
            "docker_endpoint": f"unix://{LOCAL_DOCKER_SOCKET}",
        }


def _reset_schema(connection: Any) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name AS table_name FROM information_schema.TABLES "
            "WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        )
        tables = [str(row["table_name"]) for row in cursor.fetchall()]
        if tables:
            cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
            for table in tables:
                escaped = table.replace("`", "``")
                cursor.execute(f"DROP TABLE IF EXISTS `{escaped}`")
            cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
    connection.commit()
    return tables


def _prepare_dataset(
    volume: int, workdir: Path
) -> tuple[Path, dict[str, Any]]:
    factor = volume // BASE_ROWS
    if volume == BASE_ROWS:
        if not ORIGINAL_DATA_DIR.is_dir():
            raise BenchmarkError(
                f"Jeu original introuvable: {ORIGINAL_DATA_DIR}."
            )
        return ORIGINAL_DATA_DIR, {
            "origin": "original",
            "directory": str(ORIGINAL_DATA_DIR.relative_to(ROOT)),
            "factor": 1,
        }
    destination = workdir / f"donnees_{volume}_{secrets.token_hex(3)}"
    result = subprocess.run(
        [
            sys.executable,
            str(GENERATOR_PATH),
            "--facteur",
            str(factor),
            "--sortie",
            str(destination),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if result.returncode != 0:
        raise BenchmarkError(
            f"Génération synthétique impossible (volume {volume}): "
            f"{_clip(result.stderr or result.stdout)}"
        )
    return destination, {
        "origin": "generated",
        "directory": destination.name,
        "factor": factor,
    }


def _collect_space(connection: Any) -> dict[str, Any]:
    with connection.cursor() as cursor:
        cursor.execute("SET SESSION information_schema_stats_expiry = 0")
        cursor.execute(
            "SELECT table_name AS table_name FROM information_schema.TABLES "
            "WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        )
        table_names = [str(row["table_name"]) for row in cursor.fetchall()]
        for table in table_names:
            escaped = table.replace("`", "``")
            cursor.execute(f"ANALYZE TABLE `{escaped}`")
            cursor.fetchall()
        cursor.execute(
            "SELECT table_name AS table_name, engine AS engine, "
            "table_rows AS table_rows, avg_row_length AS avg_row_length, "
            "data_length AS data_length, index_length AS index_length, "
            "data_free AS data_free "
            "FROM information_schema.TABLES "
            "WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        )
        table_rows = cursor.fetchall()
        cursor.execute(
            "SELECT table_name AS table_name, index_name AS index_name, "
            "non_unique AS non_unique, seq_in_index AS seq_in_index, "
            "column_name AS column_name, cardinality AS cardinality, "
            "index_type AS index_type "
            "FROM information_schema.STATISTICS "
            "WHERE table_schema = DATABASE() "
            "ORDER BY table_name, index_name, seq_in_index"
        )
        index_rows = cursor.fetchall()
        exact_rows: dict[str, int] = {}
        for table in table_names:
            escaped = table.replace("`", "``")
            cursor.execute(f"SELECT COUNT(*) AS total FROM `{escaped}`")
            exact_rows[table] = int(cursor.fetchone()["total"])

    indexes: dict[str, dict[str, dict[str, Any]]] = {}
    for row in index_rows:
        table = str(row["table_name"])
        index_name = str(row["index_name"])
        entry = indexes.setdefault(table, {}).setdefault(
            index_name,
            {
                "name": index_name,
                "unique": not bool(row["non_unique"]),
                "type": str(row["index_type"]),
                "columns": [],
            },
        )
        cardinality = row["cardinality"]
        entry["columns"].append(
            {
                "column": str(row["column_name"]),
                "cardinality": None if cardinality is None else int(cardinality),
            }
        )

    tables: dict[str, Any] = {}
    total_data = 0
    total_index = 0
    for row in table_rows:
        table = str(row["table_name"])
        data_length = int(row["data_length"] or 0)
        index_length = int(row["index_length"] or 0)
        total_data += data_length
        total_index += index_length
        tables[table] = {
            "exact_rows": exact_rows.get(table, 0),
            "estimated_rows": int(row["table_rows"] or 0),
            "avg_row_length": int(row["avg_row_length"] or 0),
            "data_allocated_bytes_approx": data_length,
            "index_allocated_bytes_approx": index_length,
            "total_allocated_bytes_approx": data_length + index_length,
            "data_free_allocated_bytes_approx": int(row["data_free"] or 0),
            "indexes": list(indexes.get(table, {}).values()),
        }
    return {
        "approximate_allocations": True,
        "size_semantics": (
            "allocations InnoDB approximatives (information_schema.TABLES/"
            "STATISTICS, information_schema_stats_expiry=0, ANALYZE TABLE hors "
            "chronométrage) ; data/index_length ne sont pas des tailles "
            "logiques exactes"
        ),
        "tables": tables,
        "totals": {
            "data_allocated_bytes_approx": total_data,
            "index_allocated_bytes_approx": total_index,
            "total_allocated_bytes_approx": total_data + total_index,
        },
    }


def _trellis_group_spec(
    time_level: str,
    activity_level: str,
    has_status: bool,
    has_client: bool,
    has_supplier: bool,
) -> tuple[bool, list[tuple[str, str, int]]]:
    join_date = time_level in ("year", "month")
    columns: list[tuple[str, str, int]] = []
    if time_level == "year":
        columns.append(("d.calendar_year", "calendar_year", 2))
    elif time_level == "month":
        columns.append(("d.calendar_year", "calendar_year", 2))
        columns.append(("d.calendar_month", "calendar_month", 1))
    elif time_level == "day":
        columns.append(("f.invoice_date_key", "invoice_date_key", 4))
    if activity_level == "application":
        columns.append(("f.application_key", "application_key", 2))
    elif activity_level == "service":
        columns.append(("f.service_key", "service_key", 2))
    if has_status:
        columns.append(("f.status_key", "status_key", 2))
    if has_client:
        columns.append(("f.client_key", "client_key", 4))
    if has_supplier:
        columns.append(("f.supplier_key", "supplier_key", 2))
    return join_date, columns


def _exact_group_count(
    connection: Any,
    join_date: bool,
    group_expressions: Sequence[str],
    fact_count: int,
) -> int:
    if not group_expressions:
        return 1 if fact_count > 0 else 0
    sql = "SELECT 1 FROM fact_invoice AS f"
    if join_date:
        sql += " JOIN dim_date AS d ON d.date_key = f.invoice_date_key"
    sql += " GROUP BY " + ", ".join(group_expressions)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) AS total FROM ({sql}) AS grp")
        return int(cursor.fetchone()["total"])


def _materialized_trellis_match(
    cuboids: Sequence[dict[str, Any]], summarized_space: dict[str, Any]
) -> dict[str, Any]:
    target = next(
        cuboid
        for cuboid in cuboids
        if cuboid["time_level"] == "day"
        and cuboid["activity_level"] == "service"
        and not cuboid["axes"]["status"]
        and not cuboid["axes"]["client"]
        and not cuboid["axes"]["supplier"]
    )
    agg = summarized_space["tables"].get("agg_invoice_date_service")
    if agg is None:
        return {"materialized_cuboid": target["id"], "measured": False}
    return {
        "materialized_cuboid": target["id"],
        "measured": True,
        "observed_group_count": target["group_count"],
        "measured_table_rows": agg["exact_rows"],
        "group_count_matches": target["group_count"] == agg["exact_rows"],
        "estimated_total_bytes": target["estimated_total_bytes"],
        "measured_data_allocated_bytes_approx": agg[
            "data_allocated_bytes_approx"
        ],
        "measured_index_allocated_bytes_approx": agg[
            "index_allocated_bytes_approx"
        ],
        "measured_total_allocated_bytes_approx": agg[
            "total_allocated_bytes_approx"
        ],
    }


def compute_trellis(
    connection: Any, summarized_space: dict[str, Any]
) -> dict[str, Any]:
    """Cardinalités exactes des 96 cuboids et estimations de stockage."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS total FROM fact_invoice")
        fact_count = int(cursor.fetchone()["total"])
    cuboids: list[dict[str, Any]] = []
    for time_level in TRELLIS_TIME_LEVELS:
        for activity_level in TRELLIS_ACTIVITY_LEVELS:
            for has_status in (False, True):
                for has_client in (False, True):
                    for has_supplier in (False, True):
                        join_date, columns = _trellis_group_spec(
                            time_level,
                            activity_level,
                            has_status,
                            has_client,
                            has_supplier,
                        )
                        group_expressions = [expr for expr, _name, _size in columns]
                        group_count = _exact_group_count(
                            connection, join_date, group_expressions, fact_count
                        )
                        key_bytes = sum(size for _expr, _name, size in columns)
                        payload_bytes = key_bytes + MEASURE_BYTES
                        estimated_data = group_count * (
                            payload_bytes + ROW_OVERHEAD_BYTES
                        )
                        estimated_index = group_count * (
                            key_bytes + INDEX_ENTRY_OVERHEAD_BYTES
                        )
                        axes = {
                            "status": has_status,
                            "client": has_client,
                            "supplier": has_supplier,
                        }
                        cuboid_id = (
                            f"T{TRELLIS_TIME_LEVELS.index(time_level)}"
                            f"_A{TRELLIS_ACTIVITY_LEVELS.index(activity_level)}"
                            f"_S{int(has_status)}_C{int(has_client)}"
                            f"_U{int(has_supplier)}"
                        )
                        cuboids.append(
                            {
                                "id": cuboid_id,
                                "time_level": time_level,
                                "activity_level": activity_level,
                                "axes": axes,
                                "group_columns": [name for _e, name, _s in columns],
                                "key_bytes_per_row": key_bytes,
                                "group_count": group_count,
                                "estimated_payload_bytes_per_row": payload_bytes,
                                "estimated_data_bytes": estimated_data,
                                "estimated_secondary_index_bytes": estimated_index,
                                "estimated_total_bytes": (
                                    estimated_data + estimated_index
                                ),
                                "derivable_from_materialized": not (
                                    has_status or has_client or has_supplier
                                ),
                            }
                        )
    estimated_data_all = sum(c["estimated_data_bytes"] for c in cuboids)
    estimated_index_all = sum(
        c["estimated_secondary_index_bytes"] for c in cuboids
    )
    return {
        "cuboid_count": len(cuboids),
        "formula": "4 niveaux temps x 3 niveaux activite x 2 etat x 2 client x 2 fournisseur = 96",
        "totals": {
            "estimated_data_bytes_all_cuboids": estimated_data_all,
            "estimated_secondary_index_bytes_all_cuboids": estimated_index_all,
            "estimated_total_bytes_all_cuboids": (
                estimated_data_all + estimated_index_all
            ),
            "cuboids_derivable_from_materialized": sum(
                1 for c in cuboids if c["derivable_from_materialized"]
            ),
            "cuboids_requiring_detail_fallback": sum(
                1 for c in cuboids if not c["derivable_from_materialized"]
            ),
        },
        "time_levels": list(TRELLIS_TIME_LEVELS),
        "activity_levels": list(TRELLIS_ACTIVITY_LEVELS),
        "binary_axes": list(TRELLIS_BINARY_AXES),
        "storage_assumptions": {
            "measures_bytes_per_row": MEASURE_BYTES,
            "measure_layout": "BIGINT 8 octets + 4 x DECIMAL(24,2) ~11 octets = 52",
            "row_overhead_bytes": ROW_OVERHEAD_BYTES,
            "index_entry_overhead_bytes": INDEX_ENTRY_OVERHEAD_BYTES,
            "key_storage": {
                "day": "invoice_date_key INT 4 octets",
                "month": "calendar_year SMALLINT 2 + calendar_month TINYINT 1",
                "year": "calendar_year SMALLINT 2",
                "application": "application_key SMALLINT 2",
                "service": "service_key SMALLINT 2",
                "status": "status_key SMALLINT 2",
                "client": "client_key INT 4",
                "supplier": "supplier_key SMALLINT 2",
            },
            "estimated_data_formula": "group_count x (key_bytes + 52 + 13)",
            "estimated_index_formula": "group_count x (key_bytes + 13)",
            "estimated_index_assumption": (
                "un index secondaire supposé sur les colonnes de groupe ; "
                "la clé primaire groupée est supposée portée par la ligne"
            ),
        },
        "query_mapping": {
            "B01": "temps=month, activite=service (dérivable de day x service)",
            "B02": "temps=year, activite=all (dérivable de day x service)",
            "B03": "temps=all, activite=service (dérivable de day x service)",
            "B04": "temps=all (filtré 2026), activite=application, état brut (repli détail)",
            "B05": "temps=all (filtré 2026), activite=application, client (repli détail)",
            "B06": "temps=all (filtré 2026), activite=application, fournisseur (repli détail)",
        },
        "cuboids": cuboids,
        "materialized_comparison": _materialized_trellis_match(
            cuboids, summarized_space
        ),
    }


def _explain_analyze(connection: Any, sql: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute("EXPLAIN ANALYZE " + sql)
        rows = cursor.fetchall()
    lines = []
    for row in rows:
        values = list(row.values()) if isinstance(row, dict) else list(row)
        lines.append(str(values[0]) if values else "")
    return "\n".join(lines)


def measure_query(
    connection: Any, query: QuerySpec, repetitions: int
) -> dict[str, Any]:
    """Préchauffe, exécute N fois et capture le plan et les lignes stables.

    Le chronomètre couvre uniquement `execute` + `fetchall` ; le préchauffage,
    la canonicalisation Python et `EXPLAIN ANALYZE` restent hors chrono.
    """
    durations: list[float] = []
    columns: list[str] = []
    first_rows: list[list[Any]] | None = None
    stable = True
    with connection.cursor() as cursor:
        # Une exécution non chronométrée pour amorcer caches/tampons.
        cursor.execute(query.sql)
        cursor.fetchall()
        for _ in range(repetitions):
            started = time.perf_counter()
            cursor.execute(query.sql)
            raw_rows = cursor.fetchall()
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            current_columns = [
                description[0] for description in cursor.description
            ]
            rows = _canonical_rows(cursor, raw_rows)
            durations.append(round(elapsed_ms, 3))
            if first_rows is None:
                columns = current_columns
                first_rows = rows
            elif current_columns != columns or rows != first_rows:
                stable = False
    assert first_rows is not None
    plan = _explain_analyze(connection, query.sql)
    return {
        "query_name": query.name,
        "query_id": query.query_id,
        "pair": query.pair,
        "variant": query.variant,
        "accesses": query.accesses,
        "warmup_performed": True,
        "timed_operations": "execute+fetchall",
        "canonicalization_outside_timing": True,
        "columns": columns,
        "row_count": len(first_rows),
        "rows": first_rows,
        "rows_sha256": _rows_digest(columns, first_rows),
        "stable_across_repetitions": stable,
        "durations_ms": durations,
        "median_ms": round(statistics.median(durations), 3),
        "min_ms": round(min(durations), 3),
        "max_ms": round(max(durations), 3),
        "explain_analyze": plan,
    }


def _measure_queries(
    connection: Any,
    queries: Sequence[QuerySpec],
    repetitions: int,
) -> dict[str, dict[str, Any]]:
    return {
        query.query_id: measure_query(connection, query, repetitions)
        for query in queries
    }


def _compare_phases(
    baseline: dict[str, dict[str, Any]],
    indexed: dict[str, dict[str, Any]],
    summary: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    comparisons: list[dict[str, Any]] = []
    failures: list[str] = []
    for query_id in sorted(baseline):
        raw_base = baseline[query_id]
        raw_indexed = indexed[query_id]
        summary_variant = summary[query_id]
        baseline_equals_indexed = (
            raw_base["columns"] == raw_indexed["columns"]
            and raw_base["rows"] == raw_indexed["rows"]
        )
        summary_equals_raw = (
            summary_variant["columns"] == raw_base["columns"]
            and summary_variant["rows"] == raw_base["rows"]
        )
        stable = (
            raw_base["stable_across_repetitions"]
            and raw_indexed["stable_across_repetitions"]
            and summary_variant["stable_across_repetitions"]
        )
        equal = baseline_equals_indexed and summary_equals_raw and stable
        comparisons.append(
            {
                "query_id": query_id,
                "pair": raw_base["pair"],
                "variant": summary_variant["variant"],
                "baseline_sha256": raw_base["rows_sha256"],
                "indexed_sha256": raw_indexed["rows_sha256"],
                "summary_sha256": summary_variant["rows_sha256"],
                "baseline_equals_indexed": baseline_equals_indexed,
                "summary_equals_raw": summary_equals_raw,
                "stable_across_repetitions": stable,
                "rows_equal": equal,
            }
        )
        if not equal:
            failures.append(f"Résultats incohérents pour {query_id}.")
    return comparisons, failures


def _write_control_insert_csv(source: Path, destination: Path, number: str) -> None:
    with source.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        fields = list(reader.fieldnames or [])
        row = next(reader)
    row["numero"] = number
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";")
        writer.writeheader()
        writer.writerow(row)


def _snapshot_rows(
    connection: Any, table: str, columns: Sequence[str]
) -> list[tuple[Any, ...]]:
    column_sql = ", ".join(f"`{column}`" for column in columns)
    order_sql = ", ".join(f"`{column}`" for column in columns[:2])
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT {column_sql} FROM `{table}` ORDER BY {order_sql}"
        )
        rows = cursor.fetchall()
        result = []
        for row in rows:
            if isinstance(row, dict):
                result.append(tuple(row[column] for column in columns))
            else:
                result.append(tuple(row))
    connection.commit()
    return result


def _restore_rows(
    connection: Any,
    table: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
) -> None:
    column_sql = ", ".join(f"`{column}`" for column in columns)
    placeholders = ", ".join(["%s"] * len(columns))
    with connection.cursor() as cursor:
        cursor.execute(f"DELETE FROM `{table}`")
        if rows:
            cursor.executemany(
                f"INSERT INTO `{table}` ({column_sql}) VALUES ({placeholders})",
                [tuple(row) for row in rows],
            )
    connection.commit()


def _logical_aggregate_rows(connection: Any) -> list[list[Any]]:
    rows = _snapshot_rows(
        connection, "agg_invoice_date_service", _AGG_LOGICAL_COLUMNS
    )
    return [[_canonical_value(value) for value in row] for row in rows]


def _apply_controlled_change(
    config: db.DatabaseConfig,
    connection: Any,
    data_dir: Path,
    workdir: Path,
    token: str,
) -> dict[str, Any]:
    inserted_number = f"BENCH-CTRL-{token}-INSERT"
    control_csv = workdir / f"control_insert_{token}.csv"
    _write_control_insert_csv(
        data_dir / "retail.csv", control_csv, inserted_number
    )
    connection.commit()
    insert_summary = load.load_source(
        config,
        "retail",
        control_csv,
        dataset_name=f"benchmark_control_{token}",
        connection=connection,
    )
    if (
        insert_summary.rows_read != 1
        or insert_summary.rows_accepted != 1
        or insert_summary.rows_rejected != 0
        or insert_summary.rows_duplicate != 0
    ):
        raise BenchmarkError(
            "Insertion contrôlée non acceptée exactement une fois "
            f"(lus={insert_summary.rows_read}, "
            f"acceptés={insert_summary.rows_accepted}, "
            f"rejetés={insert_summary.rows_rejected}, "
            f"doublons={insert_summary.rows_duplicate})."
        )
    connection.commit()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT f.invoice_number, f.invoice_date_key, f.service_key, "
            "a.application_code, f.application_key "
            "FROM fact_invoice AS f "
            "JOIN dim_application AS a ON a.application_key = f.application_key "
            "WHERE f.invoice_number <> %s "
            "ORDER BY f.invoice_key LIMIT 1",
            (inserted_number,),
        )
        invoice = cursor.fetchone()
        if invoice is None:
            raise BenchmarkError("Aucune facture disponible pour la correction.")
        cursor.execute(
            "SELECT date_key FROM dim_date WHERE date_key <> %s "
            "ORDER BY date_key LIMIT 1",
            (int(invoice["invoice_date_key"]),),
        )
        target_date_row = cursor.fetchone()
        cursor.execute(
            "SELECT service_name FROM dim_service "
            "WHERE application_key = %s AND service_key <> %s "
            "ORDER BY service_key LIMIT 1",
            (int(invoice["application_key"]), int(invoice["service_key"])),
        )
        target_service_row = cursor.fetchone()
    connection.commit()
    new_date = (
        int(target_date_row["date_key"]) if target_date_row else None
    )
    new_service = (
        str(target_service_row["service_name"]) if target_service_row else None
    )
    if new_date is None and new_service is None:
        raise BenchmarkError("Aucune cible de correction disponible.")
    correction = refresh.correct_invoice(
        config,
        str(invoice["application_code"]),
        str(invoice["invoice_number"]),
        new_invoice_date=new_date,
        new_service_name=new_service,
        dataset_name=f"benchmark_control_{token}",
        connection=connection,
    )
    connection.commit()
    return {
        "inserted": {
            "application_code": insert_summary.application_code,
            "invoice_number": inserted_number,
            "load_batch_id": insert_summary.load_batch_id,
            "rows_accepted": insert_summary.rows_accepted,
        },
        "correction": correction.to_dict(),
    }


def _refresh_scenario(
    config: db.DatabaseConfig,
    connection: Any,
    data_dir: Path,
    workdir: Path,
    token: str,
    repetitions: int,
) -> tuple[dict[str, Any], list[str]]:
    failures: list[str] = []
    change = _apply_controlled_change(
        config, connection, data_dir, workdir, token
    )
    pre_aggregates = _snapshot_rows(
        connection, "agg_invoice_date_service", _AGG_COLUMNS
    )
    pre_queue = _snapshot_rows(connection, "agg_refresh_group", _QUEUE_COLUMNS)
    if not pre_queue:
        failures.append("File de rafraîchissement vide après changement contrôlé.")
    incremental_runs: list[dict[str, Any]] = []
    full_runs: list[dict[str, Any]] = []
    incremental_snapshots: list[list[list[Any]]] = []
    full_snapshots: list[list[list[Any]]] = []
    for repetition in range(repetitions):
        _restore_rows(
            connection,
            "agg_invoice_date_service",
            _AGG_COLUMNS,
            pre_aggregates,
        )
        _restore_rows(connection, "agg_refresh_group", _QUEUE_COLUMNS, pre_queue)
        started = time.perf_counter()
        inc_result = refresh.refresh_incremental(config, connection=connection)
        inc_ms = (time.perf_counter() - started) * 1000.0
        inc_verification = refresh.verify_aggregates(
            config, connection=connection
        )
        inc_snapshot = _logical_aggregate_rows(connection)
        if not inc_verification.consistent:
            failures.append(
                f"Vérification incrémentale incohérente (répétition {repetition + 1})."
            )
        if inc_result.processed_group_count != len(pre_queue):
            failures.append(
                "Groupes traités en incrémental différents de la file "
                f"(répétition {repetition + 1})."
            )
        if inc_result.processed_group_count != (
            inc_result.upserted_group_count + inc_result.deleted_group_count
        ):
            failures.append(
                "Compteurs incrémentaux incohérents "
                f"(répétition {repetition + 1})."
            )
        incremental_runs.append(
            {
                "duration_ms": round(inc_ms, 3),
                "result": inc_result.to_dict(),
                "verified": inc_verification.consistent,
                "checked_group_count": inc_verification.checked_group_count,
                "rows_sha256": _rows_digest(
                    _AGG_LOGICAL_COLUMNS, inc_snapshot
                ),
            }
        )
        incremental_snapshots.append(inc_snapshot)

        _restore_rows(
            connection,
            "agg_invoice_date_service",
            _AGG_COLUMNS,
            pre_aggregates,
        )
        _restore_rows(connection, "agg_refresh_group", _QUEUE_COLUMNS, pre_queue)
        started = time.perf_counter()
        full_result = refresh.refresh_full(config, connection=connection)
        full_ms = (time.perf_counter() - started) * 1000.0
        full_verification = refresh.verify_aggregates(
            config, connection=connection
        )
        full_snapshot = _logical_aggregate_rows(connection)
        if not full_verification.consistent:
            failures.append(
                f"Vérification complète incohérente (répétition {repetition + 1})."
            )
        if full_result.processed_group_count != (
            full_result.upserted_group_count + full_result.deleted_group_count
        ):
            failures.append(
                "Compteurs FULL incohérents "
                f"(répétition {repetition + 1})."
            )
        if len(full_snapshot) != full_result.upserted_group_count:
            failures.append(
                "Nombre de groupes agrégés après FULL inattendu "
                f"({len(full_snapshot)} au lieu de "
                f"{full_result.upserted_group_count}, répétition "
                f"{repetition + 1})."
            )
        if full_snapshot != inc_snapshot:
            failures.append(
                "Agrégats finaux différents entre FULL et INCREMENTAL "
                f"(répétition {repetition + 1})."
            )
        full_runs.append(
            {
                "duration_ms": round(full_ms, 3),
                "result": full_result.to_dict(),
                "verified": full_verification.consistent,
                "checked_group_count": full_verification.checked_group_count,
                "rows_sha256": _rows_digest(
                    _AGG_LOGICAL_COLUMNS, full_snapshot
                ),
            }
        )
        full_snapshots.append(full_snapshot)

    inc_durations = [run["duration_ms"] for run in incremental_runs]
    full_durations = [run["duration_ms"] for run in full_runs]
    results_equal = all(
        inc == full
        for inc, full in zip(incremental_snapshots, full_snapshots)
    )
    if not results_equal:
        failures.append("Résultats FULL/INCREMENTAL non équivalents.")
    return {
        "controlled_change": change,
        "pre_refresh_state": {
            "aggregate_group_count": len(pre_aggregates),
            "queue_group_count": len(pre_queue),
            "equivalent_state_restored_before_each_variant": True,
        },
        "variants": {
            "incremental": {
                "durations_ms": inc_durations,
                "median_ms": round(statistics.median(inc_durations), 3),
                "min_ms": round(min(inc_durations), 3),
                "max_ms": round(max(inc_durations), 3),
                "runs": incremental_runs,
            },
            "full": {
                "durations_ms": full_durations,
                "median_ms": round(statistics.median(full_durations), 3),
                "min_ms": round(min(full_durations), 3),
                "max_ms": round(max(full_durations), 3),
                "runs": full_runs,
            },
        },
        "results_equal": results_equal,
        "coherence_verified_outside_timing": True,
        "failures": failures,
    }, failures


def _table_count(connection: Any, table: str) -> int:
    escaped = table.replace("`", "``")
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) AS total FROM `{escaped}`")
        return int(cursor.fetchone()["total"])


def _verify_load_counts(
    load_summaries: Sequence[Any], volume: int
) -> list[str]:
    failures: list[str] = []
    factor = volume // BASE_ROWS
    expected = {
        code: rows * factor for code, rows in EXPECTED_SOURCE_ROWS.items()
    }
    by_code = {summary.application_code: summary for summary in load_summaries}
    if set(by_code) != set(expected):
        failures.append(
            "Sources chargées inattendues: "
            f"{sorted(by_code)} au lieu de {sorted(expected)}."
        )
    for code in sorted(expected):
        summary = by_code.get(code)
        if summary is None:
            continue
        expected_rows = expected[code]
        if (
            summary.rows_read != expected_rows
            or summary.rows_accepted != expected_rows
            or summary.rows_rejected != 0
            or summary.rows_duplicate != 0
        ):
            failures.append(
                f"Compteurs de chargement inattendus pour {code}: "
                f"lus={summary.rows_read}, acceptés={summary.rows_accepted}, "
                f"rejetés={summary.rows_rejected}, "
                f"doublons={summary.rows_duplicate}, attendus={expected_rows}."
            )
    total_read = sum(summary.rows_read for summary in load_summaries)
    total_accepted = sum(summary.rows_accepted for summary in load_summaries)
    if total_read != volume or total_accepted != volume:
        failures.append(
            f"Total chargé inattendu: lus={total_read}, "
            f"acceptés={total_accepted}, attendus={volume}."
        )
    return failures


def run_volume(
    instance: BenchmarkInstance,
    config: db.DatabaseConfig,
    volume: int,
    repetitions: int,
    workdir: Path,
    raw_queries: Sequence[QuerySpec],
    summary_queries: Sequence[QuerySpec],
) -> tuple[dict[str, Any], list[str]]:
    failures: list[str] = []
    token = secrets.token_hex(4)
    dataset_dir, dataset_meta = _prepare_dataset(volume, workdir)
    writer = db.connect(config)
    measure = db.connect(config, autocommit=True)
    try:
        with measure.cursor() as cursor:
            cursor.execute("SET SESSION information_schema_stats_expiry = 0")
        dropped_tables = _reset_schema(writer)
        warehouse_statements = db.prepare_database(config, WAREHOUSE_DDL)
        load_summaries = load.load_all(
            config,
            data_dir=dataset_dir,
            dataset_name=f"benchmark_{token}_v{volume}",
            connection=writer,
        )
        writer.commit()
        load_count_failures = _verify_load_counts(load_summaries, volume)
        failures.extend(load_count_failures)
        fact_count = _table_count(measure, "fact_invoice")
        if fact_count != volume:
            failures.append(
                f"Compteur fact_invoice inattendu: {fact_count} "
                f"au lieu de {volume}."
            )
        row_counts_ok = not load_count_failures and fact_count == volume
        baseline_space = _collect_space(measure)
        baseline_queries = _measure_queries(measure, raw_queries, repetitions)
        index_statements = db.prepare_database(config, INDEXES_DDL)
        indexed_space = _collect_space(measure)
        indexed_queries = _measure_queries(measure, raw_queries, repetitions)

        aggregate_statements = db.prepare_database(config, AGGREGATES_DDL)
        started = time.perf_counter()
        initial_refresh = refresh.refresh_full(config, connection=writer)
        initial_refresh_ms = (time.perf_counter() - started) * 1000.0
        initial_verification = refresh.verify_aggregates(
            config, connection=writer
        )
        if not initial_verification.consistent:
            failures.append(
                f"Vérification initiale incohérente (volume {volume})."
            )

        summary_queries_results = _measure_queries(
            measure, summary_queries, repetitions
        )
        summarized_space = _collect_space(measure)
        comparisons, compare_failures = _compare_phases(
            baseline_queries, indexed_queries, summary_queries_results
        )
        failures.extend(compare_failures)
        trellis = compute_trellis(measure, summarized_space)
        if trellis["cuboid_count"] != 96:
            failures.append("Le treillis ne comporte pas 96 cuboids.")
        materialized = trellis["materialized_comparison"]
        if not materialized.get("group_count_matches"):
            failures.append(
                "Cardinalité du cuboid day x service différente de la table mesurée."
            )

        refresh_scenario, refresh_failures = _refresh_scenario(
            config,
            writer,
            dataset_dir,
            workdir,
            token,
            repetitions,
        )
        failures.extend(refresh_failures)
        return {
            "volume": volume,
            "factor": volume // BASE_ROWS,
            "row_counts_ok": row_counts_ok,
            "dataset": {
                **dataset_meta,
                "rows_loaded": sum(s.rows_read for s in load_summaries),
                "rows_accepted": sum(s.rows_accepted for s in load_summaries),
                "rows_rejected": sum(s.rows_rejected for s in load_summaries),
                "rows_duplicate": sum(s.rows_duplicate for s in load_summaries),
                "sources": [summary.to_dict() for summary in load_summaries],
            },
            "schema": {
                "dropped_tables_before_load": dropped_tables,
                "warehouse_statements": warehouse_statements,
                "index_statements": index_statements,
                "aggregate_statements": aggregate_statements,
            },
            "spaces": {
                "baseline": baseline_space,
                "indexed": indexed_space,
                "summarized": summarized_space,
            },
            "measurements": {
                "baseline": baseline_queries,
                "indexed": indexed_queries,
                "summary": summary_queries_results,
            },
            "comparisons": comparisons,
            "trellis": trellis,
            "refresh": {
                "initial_full": {
                    "duration_ms": round(initial_refresh_ms, 3),
                    "result": initial_refresh.to_dict(),
                    "verification": initial_verification.to_dict(),
                },
                **refresh_scenario,
            },
        }, failures
    finally:
        try:
            writer.close()
        except Exception:
            pass
        try:
            measure.close()
        except Exception:
            pass


def _resolve_output_path(output: str | None) -> Path:
    if output is None:
        evidence_dir = Path(tempfile.mkdtemp(prefix="invoflow-benchmark-evidence-"))
        return evidence_dir / "evidence.json"
    path = Path(output).expanduser().resolve()
    if path.suffix.lower() == ".json":
        if path.exists():
            raise BenchmarkError(
                f"Fichier de preuves existant refusé (aucun écrasement): {path}"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    if path.exists() and not path.is_dir():
        raise BenchmarkError(
            f"Chemin de sortie existant non répertoire refusé: {path}"
        )
    path.mkdir(parents=True, exist_ok=True)
    candidate = path / "evidence.json"
    if candidate.exists():
        raise BenchmarkError(
            "Fichier de preuves existant refusé "
            f"(aucun écrasement): {candidate}"
        )
    return candidate


def _write_evidence(path: Path, evidence: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(evidence, ensure_ascii=False, indent=2, default=str)
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(payload + "\n")
    except FileExistsError as exc:
        raise BenchmarkError(
            f"Fichier de preuves existant refusé (aucun écrasement): {path}"
        ) from exc


def _stdout_summary(evidence: dict[str, Any], path: Path) -> dict[str, Any]:
    return {
        "evidence_path": str(path),
        "isolation": evidence.get("isolation", {}),
        "volumes": [
            {
                "volume": volume["volume"],
                "row_counts_ok": volume.get("row_counts_ok"),
                "comparisons_equal": all(
                    item["rows_equal"] for item in volume["comparisons"]
                ),
                "refresh_results_equal": volume["refresh"]["results_equal"],
                "trellis_cuboids": volume["trellis"]["cuboid_count"],
                "materialized_match": volume["trellis"][
                    "materialized_comparison"
                ].get("group_count_matches"),
                "median_ms": {
                    "baseline": {
                        key: value["median_ms"]
                        for key, value in volume["measurements"]["baseline"].items()
                    },
                    "indexed": {
                        key: value["median_ms"]
                        for key, value in volume["measurements"]["indexed"].items()
                    },
                    "summary": {
                        key: value["median_ms"]
                        for key, value in volume["measurements"]["summary"].items()
                    },
                },
                "refresh_median_ms": {
                    "incremental": volume["refresh"]["variants"]["incremental"][
                        "median_ms"
                    ],
                    "full": volume["refresh"]["variants"]["full"]["median_ms"],
                },
            }
            for volume in evidence.get("volumes", [])
        ],
        "verification": evidence.get("verification", {}),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m invoflow.benchmark",
        description=(
            "Étudie le treillis d'agrégats et compare les requêtes et le "
            "rafraîchissement dans une instance MySQL locale éphémère. "
            "Prérequis : Docker Engine local via /var/run/docker.sock et image "
            f"{MYSQL_IMAGE} déjà présente (aucun pull réseau)."
        ),
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help=(
            "Confirme le ciblage du moteur Docker local via socket Unix "
            "(obligatoire ; aucun contexte distant)."
        ),
    )
    parser.add_argument(
        "--sizes",
        "--volumes",
        dest="sizes",
        nargs="+",
        default=[str(value) for value in DEFAULT_SIZES],
        help=(
            "Volumes de factures, multiples de 5 000 jusqu'à "
            f"{BASE_ROWS * MAX_FACTOR} (défaut: "
            f"{' '.join(str(v) for v in DEFAULT_SIZES)})."
        ),
    )
    parser.add_argument(
        "--repeats",
        "--repetitions",
        dest="repeats",
        type=int,
        default=DEFAULT_REPEATS,
        help=(
            "Répétitions chronométrées par requête et par variante "
            f"(défaut: {DEFAULT_REPEATS})."
        ),
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Fichier JSON ou dossier de sortie des preuves brutes "
            "(défaut: répertoire temporaire ; aucun fichier existant écrasé)."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help="Délai d'attente de l'instance MySQL en secondes.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Affiche le résumé du benchmark en JSON sur stdout.",
    )
    return parser


def run(args: argparse.Namespace) -> tuple[dict[str, Any], Path, list[str]]:
    if not getattr(args, "local", True):
        raise BenchmarkError(
            "--local est obligatoire : ce benchmark ne cible que le moteur "
            "Docker local via /var/run/docker.sock."
        )
    repeat_values = getattr(
        args, "repeats", getattr(args, "repetitions", DEFAULT_REPEATS)
    )
    repeats = int(repeat_values)
    if repeats < 1:
        raise BenchmarkError("--repeats doit être un entier positif.")
    if args.timeout < 1:
        raise BenchmarkError("--timeout doit être un entier positif.")
    size_values = getattr(args, "sizes", getattr(args, "volumes", DEFAULT_SIZES))
    volumes = parse_volumes(size_values)
    queries = parse_queries(ANALYTICS_SQL)
    raw_queries, _raw_map, variant_map = _bench_query_sets(queries)
    summary_queries = [variant_map[key] for key in sorted(variant_map)]
    output_path = _resolve_output_path(args.output)
    workdir = Path(tempfile.mkdtemp(prefix="invoflow-benchmark-"))
    instance = BenchmarkInstance(workdir, args.timeout)
    evidence: dict[str, Any] = {
        "schema_version": 2,
        "tool": "invoflow.benchmark",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cli": {
            "local": True,
            "sizes": volumes,
            "repeats": repeats,
        },
        "assumptions": {
            "local_engine": (
                "Docker Engine local requis via unix:///var/run/docker.sock ; "
                "DOCKER_HOST/DOCKER_CONTEXT/TLS ambiants ignorés, "
                "DOCKER_CONFIG vide, image mysql:8.4 locale avec --pull never"
            ),
            "timing": (
                "une exécution de préchauffage non chronométrée par requête, "
                "puis N répétitions ; perf_counter arrêté après execute+fetchall, "
                "canonicalisation Python, EXPLAIN ANALYZE, ANALYZE TABLE, "
                "vérifications et restaurations hors chrono"
            ),
            "result_equality": (
                "lignes canoniques complètes comparées après normalisation "
                "décimale exacte, colonnes et ordre déterministe des requêtes"
            ),
            "space": (
                "tailles InnoDB approximatives (allocations de pages) via "
                "information_schema.TABLES/STATISTICS avec "
                "information_schema_stats_expiry=0 et ANALYZE TABLE hors chrono"
            ),
            "refresh": (
                "FULL et INCREMENTAL chronométrés depuis le même état "
                "pré-rafraîchissement (faits modifiés, agrégats anciens et "
                "file sale restaurés), cohérence vérifiée après chaque mesure"
            ),
            "volumes_isolation": (
                "volume 5 000 lu dans les fichiers originaux Cours/donnees ; "
                "volumes synthétiques générés dans un répertoire temporaire "
                "propre ; schéma vidé avant chaque volume"
            ),
        },
        "queries": {
            "catalogue": str(ANALYTICS_SQL.relative_to(ROOT)),
            "raw": [query.name for query in raw_queries],
            "variants": [query.name for query in summary_queries],
        },
        "isolation": {},
        "volumes": [],
        "verification": {},
    }
    failures: list[str] = []
    write_error: Exception | None = None
    try:
        instance.start()
        evidence["isolation"] = dict(instance.identity)
        config = instance.config()
        for volume in volumes:
            volume_evidence, volume_failures = run_volume(
                instance,
                config,
                volume,
                repeats,
                workdir,
                raw_queries,
                summary_queries,
            )
            evidence["volumes"].append(volume_evidence)
            failures.extend(
                f"volume {volume}: {failure}" for failure in volume_failures
            )
    except Exception as exc:
        failures.append(f"{type(exc).__name__}: {exc}")
        evidence["error"] = failures[-1]
    finally:
        cleanup = instance.stop()
        evidence["isolation"]["cleanup"] = cleanup
        cleanup_ok = bool(cleanup.get("ran")) and cleanup.get("returncode") == 0
        if not cleanup_ok:
            failures.append(
                f"Nettoyage de l'instance locale échoué: {_clip(cleanup)}"
            )
        evidence["verification"] = {
            "identity_verified": bool(
                evidence.get("isolation", {}).get("verified")
            ),
            "cleanup_ok": cleanup_ok,
            "row_counts_ok": bool(evidence["volumes"])
            and all(
                volume.get("row_counts_ok", False)
                for volume in evidence["volumes"]
            ),
            "volumes_completed": len(evidence["volumes"]),
            "all_failures": failures,
            "passed": not failures and bool(evidence["volumes"]),
        }
        try:
            _write_evidence(output_path, evidence)
        except Exception as exc:
            write_error = exc
            failures.append(f"Écriture des preuves impossible: {exc}")
            evidence["verification"]["all_failures"] = failures
            evidence["verification"]["passed"] = False
        shutil.rmtree(workdir, ignore_errors=True)
    if write_error is not None:
        raise write_error
    return evidence, output_path, failures


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        evidence, output_path, failures = run(args)
    except Exception as exc:
        print(f"Erreur: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(
            json.dumps(
                _stdout_summary(evidence, output_path),
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    else:
        isolation = evidence.get("isolation", {})
        if isolation.get("verified"):
            print(
                "Instance locale dédiée vérifiée: "
                f"projet={isolation['project']} "
                f"conteneur={isolation['container_id']} "
                f"port={isolation['port']} "
                f"hôte_mysql={isolation['server_hostname']}"
            )
        for volume in evidence.get("volumes", []):
            refresh_data = volume["refresh"]
            median_baseline = ", ".join(
                f"{key}={value['median_ms']}ms"
                for key, value in volume["measurements"]["baseline"].items()
            )
            median_indexed = ", ".join(
                f"{key}={value['median_ms']}ms"
                for key, value in volume["measurements"]["indexed"].items()
            )
            median_summary = ", ".join(
                f"{key}={value['median_ms']}ms"
                for key, value in volume["measurements"]["summary"].items()
            )
            print(
                f"Volume {volume['volume']}: "
                f"lignes={volume['dataset']['rows_accepted']} "
                f"cuboids={volume['trellis']['cuboid_count']} "
                f"comparaisons_ok={all(c['rows_equal'] for c in volume['comparisons'])} "
                f"materialisé_ok={volume['trellis']['materialized_comparison'].get('group_count_matches')} "
                f"FULL/INCR_ok={refresh_data['results_equal']}"
            )
            print(f"  baseline ms: {median_baseline}")
            print(f"  indexed ms: {median_indexed}")
            print(f"  summary ms: {median_summary}")
            print(
                "  refresh médian ms: "
                f"incremental={refresh_data['variants']['incremental']['median_ms']} "
                f"full={refresh_data['variants']['full']['median_ms']}"
            )
        print(f"Preuves brutes: {output_path}")
        cleanup = isolation.get("cleanup", {})
        if cleanup.get("returncode") not in (0, None):
            print(f"Avertissement nettoyage: {_clip(cleanup)}", file=sys.stderr)
    if failures:
        for failure in failures:
            print(f"Échec: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
