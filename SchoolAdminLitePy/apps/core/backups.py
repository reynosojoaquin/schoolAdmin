import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from cryptography.fernet import Fernet, InvalidToken
from psycopg import sql

from django.conf import settings
from django.db import connections


class BackupError(Exception):
    pass


def _backup_cipher():
    key = settings.BACKUP_ENCRYPTION_KEY
    if not key:
        raise BackupError(
            "Configure BACKUP_ENCRYPTION_KEY antes de crear o restaurar respaldos."
        )
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise BackupError(
            "BACKUP_ENCRYPTION_KEY no es una clave Fernet valida."
        ) from exc


def _safe_backup_path(root, relative_path):
    if not isinstance(relative_path, str) or "\\" in relative_path or "\0" in relative_path:
        raise BackupError("El manifiesto contiene una ruta no valida.")
    path = Path(relative_path)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise BackupError("El manifiesto contiene una ruta fuera del respaldo.")
    root = Path(root).resolve()
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise BackupError("El manifiesto contiene un enlace simbolico.")
    destination = (root / path).resolve()
    if not destination.is_relative_to(root):
        raise BackupError("El manifiesto contiene una ruta fuera del respaldo.")
    return destination


def _store_file(source, section, relative_path, backup_dir, chunk_size_bytes):
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise BackupError("La ruta del archivo de respaldo no es valida.")

    cipher = _backup_cipher()
    plain_chunk_size = max(1, (chunk_size_bytes * 3 // 4) - 128)
    parts = []
    source_hash = hashlib.sha256()
    source_size = 0
    with source.open("rb") as source_file:
        part_number = 1
        while True:
            data = source_file.read(plain_chunk_size)
            if not data:
                break
            source_hash.update(data)
            source_size += len(data)
            encrypted = cipher.encrypt(data)

            part_path = Path(section) / relative_path.parent / (
                f"{relative_path.name}.part{part_number:06d}.enc"
            )
            destination = backup_dir / part_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("wb") as part_file:
                part_file.write(encrypted)

            parts.append(
                {
                    "path": part_path.as_posix(),
                    "size_bytes": len(encrypted),
                    "sha256": hashlib.sha256(encrypted).hexdigest(),
                    "plain_size_bytes": len(data),
                    "plain_sha256": hashlib.sha256(data).hexdigest(),
                }
            )
            part_number += 1

    if not parts:
        encrypted = cipher.encrypt(b"")
        part_path = (
            Path(section)
            / relative_path.parent
            / f"{relative_path.name}.part000001.enc"
        )
        destination = backup_dir / part_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(encrypted)
        parts.append(
            {
                "path": part_path.as_posix(),
                "size_bytes": len(encrypted),
                "sha256": hashlib.sha256(encrypted).hexdigest(),
                "plain_size_bytes": 0,
                "plain_sha256": hashlib.sha256(b"").hexdigest(),
            }
        )

    return {
        "section": section,
        "source": relative_path.as_posix(),
        "size_bytes": source_size,
        "sha256": source_hash.hexdigest(),
        "parts": parts,
    }


def _backup_sqlite(database, backup_dir, chunk_size_bytes):
    database.ensure_connection()
    snapshot_path = backup_dir / "sqlite-snapshot.tmp"
    snapshot = None
    source_connection = database.connection
    separate_source = False
    try:
        snapshot = sqlite3.connect(snapshot_path)
        database_name = str(database.settings_dict["NAME"])
        if database_name != ":memory:" and not database_name.startswith("file:"):
            source_uri = f"{Path(database_name).resolve().as_uri()}?mode=ro"
            source_connection = sqlite3.connect(source_uri, uri=True, timeout=30)
            separate_source = True
        source_connection.backup(snapshot)
    except sqlite3.Error as exc:
        raise BackupError(f"No se pudo crear la copia de SQLite: {exc}") from exc
    finally:
        if snapshot is not None:
            snapshot.close()
        if separate_source:
            source_connection.close()

    try:
        return _store_file(
            snapshot_path,
            "database",
            Path("db.sqlite3"),
            backup_dir,
            chunk_size_bytes,
        )
    finally:
        snapshot_path.unlink(missing_ok=True)


def _backup_postgresql(database, backup_dir, chunk_size_bytes):
    database_settings = database.settings_dict
    dump_dir = backup_dir / "postgres-dump"
    command = [
        "pg_dump",
        "--format=directory",
        "--compress=6",
        "--no-password",
        "--file",
        str(dump_dir),
    ]
    if database_settings.get("HOST"):
        command.extend(["--host", str(database_settings["HOST"])])
    if database_settings.get("PORT"):
        command.extend(["--port", str(database_settings["PORT"])])
    if database_settings.get("USER"):
        command.extend(["--username", str(database_settings["USER"])])
    command.append(str(database_settings["NAME"]))

    environment = os.environ.copy()
    environment.pop("PGPASSWORD", None)
    if database_settings.get("PASSWORD"):
        environment["PGPASSWORD"] = str(database_settings["PASSWORD"])

    try:
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )
    except FileNotFoundError as exc:
        raise BackupError(
            "No se encontro pg_dump. Instale PostgreSQL client en el servidor."
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise BackupError(f"pg_dump no pudo crear el respaldo: {detail}") from exc

    entries = []
    for source in sorted(path for path in dump_dir.rglob("*") if path.is_file()):
        relative_path = Path("postgres") / source.relative_to(dump_dir)
        entries.append(
            _store_file(source, "database", relative_path, backup_dir, chunk_size_bytes)
        )
    shutil.rmtree(dump_dir)
    return entries


def create_local_backup(
    backup_root=None,
    media_root=None,
    chunk_size_bytes=None,
):
    backup_root = Path(backup_root or settings.BACKUP_ROOT)
    media_root = Path(media_root or settings.MEDIA_ROOT)
    chunk_size_bytes = (
        chunk_size_bytes
        if chunk_size_bytes is not None
        else settings.BACKUP_CHUNK_SIZE_BYTES
    )
    if chunk_size_bytes < 1:
        raise BackupError("El tamano maximo de cada parte debe ser mayor que cero.")

    backup_root.mkdir(parents=True, exist_ok=True)
    backup_name = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    working_dir = backup_root / f".incomplete-{backup_name}"
    completed_dir = backup_root / backup_name
    working_dir.mkdir()

    try:
        database = connections["default"]
        if database.vendor == "sqlite":
            files = [
                _backup_sqlite(database, working_dir, chunk_size_bytes),
            ]
        elif database.vendor == "postgresql":
            files = _backup_postgresql(database, working_dir, chunk_size_bytes)
        else:
            raise BackupError(
                f"No se admite el motor de base de datos {database.vendor}."
            )

        if media_root.is_symlink():
            raise BackupError("La carpeta multimedia no puede ser un enlace simbolico.")
        if media_root.exists():
            if not media_root.is_dir():
                raise BackupError("La ruta de archivos multimedia no es una carpeta.")
            for source in sorted(media_root.rglob("*")):
                if source.is_symlink():
                    raise BackupError(
                        f"No se puede respaldar un enlace simbolico: {source.name}"
                    )
                if source.is_file():
                    files.append(
                        _store_file(
                            source,
                            "media",
                            source.relative_to(media_root),
                            working_dir,
                            chunk_size_bytes,
                        )
                    )

        manifest = {
            "format_version": 2,
            "encrypted": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "database_engine": database.vendor,
            "chunk_size_bytes": chunk_size_bytes,
            "files": files,
            "file_count": sum(len(item["parts"]) for item in files),
            "total_size_bytes": sum(
                part["size_bytes"] for item in files for part in item["parts"]
            ),
        }
        (working_dir / "manifest.json.enc").write_bytes(
            _backup_cipher().encrypt(
                json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
            )
        )
        working_dir.rename(completed_dir)
    finally:
        if working_dir.exists():
            shutil.rmtree(working_dir)

    return completed_dir


def load_backup_manifest(backup_dir):
    backup_dir = Path(backup_dir)
    encrypted_manifest = backup_dir / "manifest.json.enc"
    plain_manifest = backup_dir / "manifest.json"
    try:
        if encrypted_manifest.is_file():
            contents = _backup_cipher().decrypt(encrypted_manifest.read_bytes())
        elif plain_manifest.is_file():
            contents = plain_manifest.read_bytes()
        else:
            raise BackupError("No se encontro el manifiesto del respaldo.")
        manifest = json.loads(contents.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, InvalidToken) as exc:
        raise BackupError(
            "El manifiesto no se puede leer: clave incorrecta o archivo danado."
        ) from exc

    if not isinstance(manifest, dict):
        raise BackupError("El manifiesto del respaldo no tiene un formato valido.")
    if manifest.get("format_version") not in {1, 2}:
        raise BackupError("La version del manifiesto no es compatible.")
    if not isinstance(manifest.get("files"), list):
        raise BackupError("El manifiesto no contiene una lista de archivos valida.")
    for entry in manifest["files"]:
        if not isinstance(entry, dict):
            raise BackupError("El manifiesto contiene una entrada de archivo no valida.")
        if not isinstance(entry.get("parts"), list) or not entry["parts"]:
            raise BackupError("El manifiesto contiene un archivo sin partes.")
        if any(not isinstance(part, dict) for part in entry["parts"]):
            raise BackupError("El manifiesto contiene una parte no valida.")
    manifest["encrypted"] = encrypted_manifest.is_file()
    return manifest


def _materialize_backup(
    backup_dir,
    manifest,
    staging_dir,
    require_database=True,
    sections=None,
):
    cipher = _backup_cipher() if manifest["encrypted"] else None
    seen_destinations = set()
    database_files = []
    media_files = []

    for entry in manifest["files"]:
        if not isinstance(entry, dict):
            raise BackupError("El manifiesto contiene una entrada de archivo no valida.")
        section = entry.get("section")
        if section not in {"database", "media"}:
            raise BackupError("El manifiesto contiene una seccion no valida.")
        if sections is not None and section not in sections:
            continue
        source = entry.get("source")
        source_relative = Path(source) if isinstance(source, str) else None
        if (
            source_relative is None
            or source_relative.is_absolute()
            or "\\" in source
            or "\0" in source
            or ".." in source_relative.parts
            or not source_relative.parts
        ):
            raise BackupError("El manifiesto contiene una ruta de origen no valida.")

        destination_relative = Path(section) / source_relative
        destination = _safe_backup_path(staging_dir, destination_relative.as_posix())
        if destination in seen_destinations:
            raise BackupError("El manifiesto repite una ruta de archivo.")
        seen_destinations.add(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        parts = entry.get("parts")
        if not isinstance(parts, list) or not parts:
            raise BackupError("El manifiesto contiene un archivo sin partes.")

        source_hash = hashlib.sha256()
        source_size = 0
        with destination.open("wb") as target:
            for part in parts:
                if not isinstance(part, dict):
                    raise BackupError("El manifiesto contiene una parte no valida.")
                part_path = _safe_backup_path(backup_dir, part.get("path"))
                if part_path.is_symlink() or not part_path.is_file():
                    raise BackupError("Falta una parte del respaldo o no es un archivo.")
                payload = part_path.read_bytes()
                if (
                    len(payload) != part.get("size_bytes")
                    or hashlib.sha256(payload).hexdigest() != part.get("sha256")
                ):
                    raise BackupError("Una parte del respaldo no supera la verificacion SHA-256.")
                if cipher:
                    try:
                        payload = cipher.decrypt(payload)
                    except InvalidToken as exc:
                        raise BackupError(
                            "No se pudo descifrar el respaldo; compruebe la clave."
                        ) from exc
                    if (
                        len(payload) != part.get("plain_size_bytes")
                        or hashlib.sha256(payload).hexdigest()
                        != part.get("plain_sha256")
                    ):
                        raise BackupError("Una parte descifrada no coincide con su hash.")
                source_hash.update(payload)
                source_size += len(payload)
                target.write(payload)

        if source_size != entry.get("size_bytes", source_size):
            raise BackupError("El tamano reconstruido no coincide con el manifiesto.")
        if source_hash.hexdigest() != entry.get("sha256", source_hash.hexdigest()):
            raise BackupError("El archivo reconstruido no coincide con su hash.")
        (database_files if section == "database" else media_files).append(destination)

    if require_database and not database_files:
        raise BackupError("El respaldo no contiene archivos de base de datos.")
    return database_files, media_files


def _clear_directory(directory):
    directory.mkdir(parents=True, exist_ok=True)
    for path in directory.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def _replace_media_directory(staged_media, media_root):
    media_root = Path(media_root)
    if media_root.is_symlink():
        raise BackupError("La carpeta multimedia destino no puede ser un enlace simbolico.")
    if media_root.exists() and not media_root.is_dir():
        raise BackupError("La ruta multimedia destino no es una carpeta.")
    media_root.mkdir(parents=True, exist_ok=True)
    try:
        _clear_directory(media_root)
        shutil.copytree(staged_media, media_root, dirs_exist_ok=True)
    except Exception:
        _clear_directory(media_root)
        raise


def _restore_media_from_backup(backup_dir, media_root, backup_root):
    manifest = load_backup_manifest(backup_dir)
    with tempfile.TemporaryDirectory(prefix=".media-rollback-", dir=backup_root) as temporary:
        _, media_files = _materialize_backup(
            backup_dir,
            manifest,
            Path(temporary),
            require_database=False,
            sections={"media"},
        )
        staged_media = Path(temporary) / "media"
        staged_media.mkdir(exist_ok=True)
        _replace_media_directory(staged_media, media_root)


def _rollback_media_directory(media_root, safety_backup, backup_root):
    _clear_directory(media_root)
    _restore_media_from_backup(safety_backup, media_root, backup_root)


def _restore_sqlite(database, staged_database):
    database_name = str(database.settings_dict["NAME"])
    if database_name == ":memory:" or database_name.startswith("file:"):
        raise BackupError("No se puede restaurar una base SQLite en memoria.")
    database_path = Path(database_name).expanduser()
    if database_path.is_symlink():
        raise BackupError("No se puede restaurar sobre un enlace simbolico de SQLite.")
    database_path = database_path.resolve()

    restored = None
    try:
        restored = sqlite3.connect(staged_database)
        result = restored.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error as exc:
        raise BackupError(f"No se pudo validar la base SQLite del respaldo: {exc}") from exc
    finally:
        if restored is not None:
            restored.close()
    if not result or result[0] != "ok":
        raise BackupError("La base SQLite del respaldo no paso la verificacion de integridad.")

    database.close()
    restore_copy = database_path.parent / f".{database_path.name}.restore-{uuid.uuid4().hex}"
    shutil.copy2(staged_database, restore_copy)
    previous_database = database_path.parent / (
        f"{database_path.name}.pre-restore-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        f"-{uuid.uuid4().hex[:8]}"
    )
    wal_path = Path(f"{database_path}-wal")
    shm_path = Path(f"{database_path}-shm")
    try:
        if database_path.exists():
            os.replace(database_path, previous_database)
        wal_path.unlink(missing_ok=True)
        shm_path.unlink(missing_ok=True)
        os.replace(restore_copy, database_path)
    except OSError:
        restore_copy.unlink(missing_ok=True)
        if previous_database.exists() and not database_path.exists():
            os.replace(previous_database, database_path)
        raise
    return previous_database if previous_database.exists() else None


def _postgres_connection_params(database, database_name):
    config = database.settings_dict
    params = {
        "dbname": database_name,
        "user": config.get("USER") or None,
        "password": config.get("PASSWORD") or None,
        "host": config.get("HOST") or None,
        "port": config.get("PORT") or None,
        "connect_timeout": 15,
    }
    params.update(config.get("OPTIONS", {}))
    return {key: value for key, value in params.items() if value is not None}


def _restore_postgresql(database, staged_dump):
    config = database.settings_dict
    target_name = str(config["NAME"])
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,62}", target_name):
        raise BackupError("El nombre de la base PostgreSQL no es valido para restauracion.")

    pg_restore = [
        "pg_restore",
        "--no-owner",
        "--no-acl",
        "--exit-on-error",
    ]
    try:
        subprocess.run(
            [*pg_restore, "--list", str(staged_dump)],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise BackupError("No se encontro pg_restore en el servidor.") from exc
    except subprocess.CalledProcessError as exc:
        raise BackupError(
            f"El volcado PostgreSQL no es valido: {(exc.stderr or '').strip()}"
        ) from exc

    suffix = uuid.uuid4().hex[:10]
    staging_name = f"restore_{suffix}"
    previous_name = f"pre_restore_{suffix}"
    maintenance_db = config.get("OPTIONS", {}).get("maintenance_db", "postgres")
    connection_params = _postgres_connection_params(database, maintenance_db)
    database.close()
    staging_created = False
    previous_renamed = False
    try:
        with psycopg.connect(**connection_params, autocommit=True) as connection:
            owner = config.get("USER")
            create_database = sql.SQL("CREATE DATABASE {}").format(
                sql.Identifier(staging_name)
            )
            if owner:
                create_database += sql.SQL(" OWNER {}").format(sql.Identifier(str(owner)))
            connection.execute(create_database)
        staging_created = True

        restore_command = [
            *pg_restore,
            "--dbname",
            staging_name,
            str(staged_dump),
        ]
        if config.get("HOST"):
            restore_command.extend(["--host", str(config["HOST"])])
        if config.get("PORT"):
            restore_command.extend(["--port", str(config["PORT"])])
        if config.get("USER"):
            restore_command.extend(["--username", str(config["USER"])])
        environment = os.environ.copy()
        environment.pop("PGPASSWORD", None)
        if config.get("PASSWORD"):
            environment["PGPASSWORD"] = str(config["PASSWORD"])
        for option, value in config.get("OPTIONS", {}).items():
            if isinstance(value, (str, int, float)):
                environment[f"PG{option.upper()}"] = str(value)
        subprocess.run(
            restore_command,
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )

        with psycopg.connect(**connection_params, autocommit=True) as connection:
            connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (target_name,),
            )
            connection.execute(
                sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                    sql.Identifier(target_name),
                    sql.Identifier(previous_name),
                )
            )
            previous_renamed = True
            connection.execute(
                sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                    sql.Identifier(staging_name),
                    sql.Identifier(target_name),
                )
            )
            staging_created = False
    except (psycopg.Error, OSError, subprocess.CalledProcessError) as exc:
        if previous_renamed:
            try:
                with psycopg.connect(**connection_params, autocommit=True) as connection:
                    database_names = {
                        row[0]
                        for row in connection.execute(
                            "SELECT datname FROM pg_database "
                            "WHERE datname IN (%s, %s, %s)",
                            (target_name, staging_name, previous_name),
                        ).fetchall()
                    }
                    if target_name in database_names:
                        connection.execute(
                            sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                                sql.Identifier(target_name),
                                sql.Identifier(staging_name),
                            )
                        )
                    connection.execute(
                        sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                            sql.Identifier(previous_name),
                            sql.Identifier(target_name),
                        )
                    )
            except psycopg.Error:
                raise BackupError(
                    f"Fallo la restauracion y no se pudo revertir la base anterior: {exc}"
                ) from exc
        raise BackupError(f"No se pudo restaurar PostgreSQL: {exc}") from exc
    finally:
        if staging_created:
            try:
                with psycopg.connect(**connection_params, autocommit=True) as connection:
                    connection.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = %s AND pid <> pg_backend_pid()",
                        (staging_name,),
                    )
                    connection.execute(
                        sql.SQL("DROP DATABASE IF EXISTS {}").format(
                            sql.Identifier(staging_name)
                        )
                    )
            except psycopg.Error:
                pass
    return previous_name


def restore_local_backup(backup_name, backup_root=None, media_root=None):
    backup_root = Path(backup_root or settings.BACKUP_ROOT).resolve()
    backup_dir = _safe_backup_path(backup_root, backup_name)
    if backup_dir.parent != backup_root or not backup_dir.is_dir() or backup_dir.is_symlink():
        raise BackupError("El respaldo solicitado no existe en la carpeta configurada.")
    manifest = load_backup_manifest(backup_dir)
    database = connections["default"]
    if manifest.get("database_engine") != database.vendor:
        raise BackupError("El respaldo usa otro motor de base de datos.")

    with tempfile.TemporaryDirectory(prefix=".restore-", dir=backup_root) as temporary:
        staging_dir = Path(temporary)
        database_files, _ = _materialize_backup(backup_dir, manifest, staging_dir)
        staged_media = staging_dir / "media"
        staged_media.mkdir(exist_ok=True)
        if database.vendor == "sqlite":
            staged_database = staging_dir / "database" / "db.sqlite3"
            if not staged_database.is_file():
                raise BackupError("El respaldo SQLite no contiene db.sqlite3.")
        elif database.vendor == "postgresql":
            staged_database = staging_dir / "database" / "postgres"
            if not (staged_database / "toc.dat").is_file():
                raise BackupError("El respaldo PostgreSQL no contiene un directorio completo.")
        else:
            raise BackupError(f"No se admite el motor {database.vendor} para restauracion.")

        target_media = Path(media_root or settings.MEDIA_ROOT)
        safety_backup = create_local_backup(
            backup_root=backup_root,
            media_root=target_media,
        )
        try:
            _replace_media_directory(staged_media, target_media)
            if database.vendor == "sqlite":
                previous_database = _restore_sqlite(database, staged_database)
            else:
                previous_database = _restore_postgresql(database, staged_database)
        except Exception:
            _rollback_media_directory(target_media, safety_backup, backup_root)
            raise

    return {
        "backup_name": backup_dir.name,
        "safety_backup": safety_backup.name,
        "previous_database": str(previous_database) if previous_database else "",
    }


def list_local_backups(backup_root=None, limit=10):
    backup_root = Path(backup_root or settings.BACKUP_ROOT)
    if not backup_root.exists():
        return []

    backups = []
    for backup_dir in sorted(
        (
            path
            for path in backup_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        ),
        reverse=True,
    ):
        try:
            manifest = load_backup_manifest(backup_dir)
        except BackupError:
            continue
        backups.append(
            {
                "name": backup_dir.name,
                "created_at": manifest["created_at"],
                "file_count": manifest["file_count"],
                "total_size_bytes": manifest["total_size_bytes"],
                "encrypted": manifest["encrypted"],
            }
        )
        if len(backups) == limit:
            break
    return backups
