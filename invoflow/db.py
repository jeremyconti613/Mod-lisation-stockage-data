"""Accès MySQL, schéma et sérialisation des écritures INVOFLOW.

Le verrou de sérialisation est un verrou consultatif MySQL (`GET_LOCK`) porté
par la connexion et par la base : `invoflow:<database>:serialize`. Il reste
acquis sur la même connexion entre les commits et se libère avec
`RELEASE_LOCK` ou à la fermeture de la connexion. Les écrivains (loader) et le
rafraîchisseur d'agrégats partagent donc le même mécanisme, avec la même
connexion pour toutes les écritures de leur transaction.
"""
from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator


class DatabaseConfigError(ValueError):
    """Configuration MySQL absente ou invalide."""


class SerializationLockError(RuntimeError):
    """Verrou consultatif de sérialisation indisponible ou non détenu."""


def _parse_env_fallback(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _read_env_values(env_file: str | Path | None) -> dict[str, str]:
    """Lit un fichier .env sans modifier `os.environ`.

    Sans argument explicite, seul `.env` du répertoire courant est considéré
    (aucune recherche dans les parents). Un `env_file` explicite introuvable
    échoue ; les variables d'environnement du processus restent prioritaires
    lors de la fusion effectuée par `from_env`.
    """
    explicit = env_file is not None
    path = Path(env_file) if explicit else Path.cwd() / ".env"
    if not path.is_file():
        if explicit:
            raise DatabaseConfigError(
                f"Fichier d'environnement introuvable: {path}"
            )
        return {}
    try:
        from dotenv import dotenv_values
    except ImportError:
        return _parse_env_fallback(path)
    raw_values = dotenv_values(dotenv_path=path)
    return {
        str(key): str(value)
        for key, value in raw_values.items()
        if key is not None and value is not None
    }


@dataclass(frozen=True)
class DatabaseConfig:
    host: str = "127.0.0.1"
    port: int = 3306
    database: str = "invoflow"
    user: str = "invoflow"
    password: str = field(repr=False, default="")
    charset: str = "utf8mb4"
    connect_timeout: int = 10
    lock_timeout: int = 60

    def __post_init__(self) -> None:
        if not self.password:
            raise DatabaseConfigError(
                "MYSQL_PASSWORD est requis et ne doit pas être vide."
            )

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "DatabaseConfig":
        file_values = _read_env_values(env_file)
        merged: dict[str, Any] = dict(file_values)
        # Variables du processus prioritaires, fusionnées sans mutation globale.
        merged.update(os.environ)

        def text(name: str, default: str | None = None) -> str:
            value = merged.get(name)
            if value is None:
                return "" if default is None else default
            return str(value)

        def required(name: str, default: str | None = None) -> str:
            value = text(name, default).strip()
            if not value:
                raise DatabaseConfigError(f"{name} est requis et ne doit pas être vide.")
            return value

        # Le mot de passe est conservé tel quel (pas de strip des espaces).
        password = text("MYSQL_PASSWORD", "")
        if not password:
            raise DatabaseConfigError(
                "MYSQL_PASSWORD est requis et ne doit pas être vide."
            )
        try:
            port = int(required("MYSQL_PORT", "3306"))
        except ValueError as exc:
            raise DatabaseConfigError("MYSQL_PORT doit être un entier.") from exc
        if not 1 <= port <= 65535:
            raise DatabaseConfigError("MYSQL_PORT doit être compris entre 1 et 65535.")
        try:
            lock_timeout = int(text("INVOFLOW_LOCK_TIMEOUT", "60").strip())
        except ValueError as exc:
            raise DatabaseConfigError("INVOFLOW_LOCK_TIMEOUT doit être un entier.") from exc
        if lock_timeout < 0:
            raise DatabaseConfigError("INVOFLOW_LOCK_TIMEOUT doit être positif ou nul.")
        return cls(
            host=required("MYSQL_HOST", "127.0.0.1"),
            port=port,
            database=required("MYSQL_DATABASE", "invoflow"),
            user=required("MYSQL_USER", "invoflow"),
            password=password,
            charset="utf8mb4",
            lock_timeout=lock_timeout,
        )


def connect(
    config: DatabaseConfig,
    *,
    database: bool = True,
    autocommit: bool = False,
    cursor_class: Any = None,
):
    """Ouvre une connexion PyMySQL, DictCursor par défaut, transactions explicites."""
    try:
        import pymysql
        import pymysql.cursors
    except ImportError as exc:  # pragma: no cover - dépend de l'environnement
        raise RuntimeError("PyMySQL est requis pour accéder à MySQL.") from exc
    kwargs: dict[str, Any] = {
        "host": config.host,
        "port": config.port,
        "user": config.user,
        "password": config.password,
        "charset": config.charset,
        "autocommit": autocommit,
        "connect_timeout": config.connect_timeout,
        "cursorclass": cursor_class or pymysql.cursors.DictCursor,
    }
    if database:
        kwargs["database"] = config.database
    return pymysql.connect(**kwargs)


def lock_name(database: str) -> str:
    """Nom stable (<= 64 caractères) du verrou de sérialisation de la base."""
    name = f"invoflow:{database}:serialize"
    if len(name) <= 64:
        return name
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:40]
    return f"invoflow:serialize:{digest}"


def _scalar(row: Any) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()))
    if isinstance(row, (tuple, list)):
        return row[0]
    return row


def acquire_serialization_lock(
    connection: Any, database: str, timeout: int | None = None
) -> str:
    """Acquière le verrou consultatif sur cette connexion et le retourne."""
    name = lock_name(database)
    wait_seconds = 60 if timeout is None else int(timeout)
    if wait_seconds < 0:
        raise ValueError("timeout doit être positif ou nul.")
    with connection.cursor() as cursor:
        cursor.execute("SELECT GET_LOCK(%s, %s)", (name, wait_seconds))
        acquired = _scalar(cursor.fetchone())
    if acquired != 1:
        raise SerializationLockError(
            f"Verrou de sérialisation indisponible: {name} "
            f"(délai {wait_seconds}s)."
        )
    return name


def release_serialization_lock(connection: Any, name: str) -> bool:
    """Libère le verrou porté par la connexion ; échoue s'il n'est pas détenu."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT RELEASE_LOCK(%s)", (name,))
        released = _scalar(cursor.fetchone())
    if released != 1:
        raise SerializationLockError(
            f"Le verrou {name} n'était pas détenu par cette connexion."
        )
    return True


@contextmanager
def serialization_lock(
    connection: Any, database: str, timeout: int | None = None
) -> Iterator[str]:
    """Contexte de sérialisation : même connexion pour toutes les écritures.

    Exemple pour le rafraîchisseur d'agrégats ::

        conn = db.connect(config)
        with db.serialization_lock(conn, config.database):
            with conn.cursor() as cur:
                ...
            conn.commit()
    """
    name = acquire_serialization_lock(connection, database, timeout=timeout)
    try:
        yield name
    except BaseException:
        try:
            release_serialization_lock(connection, name)
        except Exception:
            pass
        raise
    else:
        release_serialization_lock(connection, name)


def split_sql_statements(script: str) -> list[str]:
    """Découpe un script SQL en instructions, en ignorant commentaires et chaînes."""
    statements: list[str] = []
    buffer: list[str] = []
    index = 0
    length = len(script)
    quote: str | None = None
    while index < length:
        char = script[index]
        if quote:
            buffer.append(char)
            if char == "\\" and quote in ("'", '"') and index + 1 < length:
                buffer.append(script[index + 1])
                index += 2
                continue
            if char == quote:
                if index + 1 < length and script[index + 1] == quote:
                    buffer.append(script[index + 1])
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if char in ("'", '"', "`"):
            quote = char
            buffer.append(char)
            index += 1
            continue
        if char == "-" and index + 1 < length and script[index + 1] == "-":
            if index + 2 == length or script[index + 2] in " \t\r\n":
                newline = script.find("\n", index)
                if newline == -1:
                    break
                index = newline + 1
                continue
        if char == "#":
            newline = script.find("\n", index)
            if newline == -1:
                break
            index = newline + 1
            continue
        if char == "/" and index + 1 < length and script[index + 1] == "*":
            end = script.find("*/", index + 2)
            if end == -1:
                raise ValueError("Commentaire SQL non fermé.")
            index = end + 2
            continue
        if char == ";":
            statement = "".join(buffer).strip()
            if statement:
                statements.append(statement)
            buffer = []
            index += 1
            continue
        buffer.append(char)
        index += 1
    statement = "".join(buffer).strip()
    if statement:
        statements.append(statement)
    return statements


def prepare_database(
    config: DatabaseConfig,
    ddl_path: str | Path,
    *,
    lock_timeout: int | None = None,
) -> int:
    """Applique le DDL dans la base configurée, sous verrou de sérialisation.

    Retourne le nombre d'instructions exécutées.
    """
    path = Path(ddl_path)
    script = path.read_text(encoding="utf-8")
    statements = split_sql_statements(script)
    connection = connect(config)
    try:
        with serialization_lock(
            connection,
            config.database,
            timeout=config.lock_timeout if lock_timeout is None else lock_timeout,
        ):
            with connection.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)
            connection.commit()
    finally:
        connection.close()
    return len(statements)
