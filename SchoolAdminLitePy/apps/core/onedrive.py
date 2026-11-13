import hashlib
import shutil
import time
import re
from pathlib import Path
from urllib.parse import quote

import msal
import requests
from cryptography.fernet import Fernet, InvalidToken

from django.conf import settings
from django.db import transaction

from .backups import BackupError, _safe_backup_path, load_backup_manifest
from .models import OneDriveAppSettings, OneDriveConnection


GRAPH_ROOT = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPES = ["Files.ReadWrite", "User.Read"]
REQUEST_TIMEOUT = (15, 120)
UPLOAD_RETRIES = 5


class OneDriveError(Exception):
    pass


def _client_configuration():
    configuration = _application_settings()
    missing = [
        name
        for name, value in configuration.items()
        if name != "backup_folder" and not value
    ]
    if missing:
        raise OneDriveError(
            "Completa la configuracion de OneDrive desde la pagina de respaldos."
        )
    return {
        "client_id": configuration["client_id"],
        "client_credential": configuration["client_secret"],
        "authority": (
            "https://login.microsoftonline.com/" + configuration["tenant_id"]
        ),
    }


def _application_settings():
    stored = OneDriveAppSettings.objects.filter(pk=1).first()
    if stored is None:
        return {
            "client_id": settings.ONEDRIVE_CLIENT_ID,
            "client_secret": settings.ONEDRIVE_CLIENT_SECRET,
            "tenant_id": settings.ONEDRIVE_TENANT_ID,
            "redirect_uri": settings.ONEDRIVE_REDIRECT_URI,
            "backup_folder": settings.ONEDRIVE_BACKUP_FOLDER,
        }

    try:
        client_secret = _token_cipher().decrypt(
            stored.client_secret_encrypted.encode("ascii")
        ).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError) as exc:
        raise OneDriveError(
            "No se pudieron descifrar las credenciales de OneDrive. "
            "Verifica ONEDRIVE_TOKEN_ENCRYPTION_KEY."
        ) from exc
    return {
        "client_id": stored.client_id,
        "client_secret": client_secret,
        "tenant_id": stored.tenant_id,
        "redirect_uri": stored.redirect_uri,
        "backup_folder": stored.backup_folder,
    }


def save_application_settings(
    *,
    client_id,
    tenant_id,
    client_secret,
    redirect_uri,
    backup_folder,
):
    cipher = _token_cipher()
    stored = OneDriveAppSettings.objects.filter(pk=1).first()
    if stored:
        old_client_id = stored.client_id
        old_tenant_id = stored.tenant_id
        if client_secret:
            try:
                old_secret = cipher.decrypt(
                    stored.client_secret_encrypted.encode("ascii")
                ).decode("utf-8")
            except (InvalidToken, UnicodeDecodeError):
                old_secret = ""
            secret = client_secret
            encrypted_secret = cipher.encrypt(secret.encode("utf-8")).decode("ascii")
        else:
            try:
                secret = cipher.decrypt(
                    stored.client_secret_encrypted.encode("ascii")
                ).decode("utf-8")
            except (InvalidToken, UnicodeDecodeError) as exc:
                raise OneDriveError(
                    "No se puede descifrar el secreto guardado. Ingresa de nuevo "
                    "el secreto actual y verifica ONEDRIVE_TOKEN_ENCRYPTION_KEY."
                ) from exc
            old_secret = ""
            encrypted_secret = stored.client_secret_encrypted
    else:
        old_client_id = settings.ONEDRIVE_CLIENT_ID
        old_tenant_id = settings.ONEDRIVE_TENANT_ID
        old_secret = settings.ONEDRIVE_CLIENT_SECRET
        secret = client_secret or old_secret
        encrypted_secret = (
            cipher.encrypt(secret.encode("utf-8")).decode("ascii") if secret else ""
        )

    if not secret:
        raise OneDriveError("Ingresa el secreto de cliente de Microsoft Entra.")

    identity_changed = any(
        (
            old_client_id != client_id,
            old_tenant_id != tenant_id,
            bool(client_secret and old_secret != secret),
        )
    )

    configuration = stored or OneDriveAppSettings(pk=1)
    configuration.client_id = client_id
    configuration.tenant_id = tenant_id
    configuration.client_secret_encrypted = encrypted_secret
    configuration.redirect_uri = redirect_uri
    configuration.backup_folder = backup_folder
    with transaction.atomic():
        configuration.save()
        if identity_changed:
            OneDriveConnection.objects.all().delete()
    return configuration, identity_changed


def _token_cipher():
    key = settings.ONEDRIVE_TOKEN_ENCRYPTION_KEY
    if not key:
        raise OneDriveError(
            "Configure ONEDRIVE_TOKEN_ENCRYPTION_KEY para guardar la conexion segura."
        )
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise OneDriveError(
            "ONEDRIVE_TOKEN_ENCRYPTION_KEY no es una clave Fernet valida."
        ) from exc


def create_auth_flow():
    _token_cipher()
    configuration = _application_settings()
    app = msal.ConfidentialClientApplication(**_client_configuration())
    return app.initiate_auth_code_flow(
        GRAPH_SCOPES,
        redirect_uri=configuration["redirect_uri"],
    )


def complete_auth_flow(flow, auth_response):
    try:
        app = msal.ConfidentialClientApplication(**_client_configuration())
        result = app.acquire_token_by_auth_code_flow(flow, auth_response)
    except (ValueError, KeyError) as exc:
        raise OneDriveError(
            "La respuesta de autenticacion de Microsoft no es valida o expiro."
        ) from exc
    if not result or "access_token" not in result:
        detail = (result or {}).get("error_description", "Microsoft rechazo el acceso.")
        raise OneDriveError(detail)

    try:
        drive_response = requests.get(
            f"{GRAPH_ROOT}/me/drive",
            headers={"Authorization": f"Bearer {result['access_token']}"},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise OneDriveError(f"No se pudo verificar el acceso a OneDrive: {exc}") from exc
    if not drive_response.ok:
        raise OneDriveError(
            f"Microsoft Graph no autorizo OneDrive ({drive_response.status_code})."
        )

    account = (result.get("id_token_claims") or {}).get("preferred_username", "")
    connection = OneDriveConnection.objects.filter(pk=1).first()
    if connection is None:
        connection = OneDriveConnection(pk=1)
    connection.token_cache_encrypted = _token_cipher().encrypt(
        app.token_cache.serialize().encode("utf-8")
    ).decode("ascii")
    connection.account_username = account[:254]
    connection.save()
    return connection


def get_connection():
    return OneDriveConnection.objects.filter(pk=1).first()


def disconnect_onedrive():
    OneDriveConnection.objects.all().delete()


def _get_access_token(connection=None):
    connection = connection or get_connection()
    if connection is None:
        raise OneDriveError("No hay una cuenta OneDrive conectada.")
    try:
        cached_data = _token_cipher().decrypt(
            connection.token_cache_encrypted.encode("ascii")
        ).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError) as exc:
        raise OneDriveError(
            "No se pudo descifrar la conexion de OneDrive; vuelva a conectarla."
        ) from exc

    cache = msal.SerializableTokenCache()
    cache.deserialize(cached_data)
    app = msal.ConfidentialClientApplication(
        **_client_configuration(),
        token_cache=cache,
    )
    accounts = app.get_accounts()
    if not accounts:
        raise OneDriveError("La sesion de OneDrive expiro; vuelva a conectarla.")
    result = app.acquire_token_silent(GRAPH_SCOPES, account=accounts[0])
    if not result or "access_token" not in result:
        raise OneDriveError(
            "Microsoft no pudo renovar el acceso; vuelva a conectar OneDrive."
        )
    if cache.has_state_changed:
        connection.token_cache_encrypted = _token_cipher().encrypt(
            cache.serialize().encode("utf-8")
        ).decode("ascii")
        connection.save(update_fields=["token_cache_encrypted", "updated_at"])
    return result["access_token"]


def _graph_request(method, path, connection=None, **kwargs):
    token = _get_access_token(connection)
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.request(
            method,
            f"{GRAPH_ROOT}{path}",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            **kwargs,
        )
    except requests.RequestException as exc:
        raise OneDriveError(f"No se pudo conectar con Microsoft Graph: {exc}") from exc
    if not response.ok:
        try:
            error = response.json().get("error", {})
            message = error.get("message") or response.reason
        except ValueError:
            message = response.reason
        raise OneDriveError(
            f"Microsoft Graph respondio {response.status_code}: {message}"
        )
    return response


def _folder_segments():
    configured = _application_settings()["backup_folder"].strip().strip("/")
    segments = [part for part in configured.split("/") if part]
    if not segments or any(part in {".", ".."} or "\\" in part for part in segments):
        raise OneDriveError("ONEDRIVE_BACKUP_FOLDER no es una ruta valida.")
    return segments


def _find_child(parent_id, name, connection):
    url = f"{GRAPH_ROOT}/me/drive/items/{quote(parent_id, safe='')}/children"
    while url:
        response = _graph_request(
            "GET",
            url.removeprefix(GRAPH_ROOT),
            connection=connection,
            params={"$select": "id,name,folder"} if url.endswith("/children") else None,
        )
        for item in response.json().get("value", []):
            if item.get("name") == name and item.get("folder") is not None:
                return item["id"]
        url = response.json().get("@odata.nextLink", "")
        if url.startswith(GRAPH_ROOT):
            url = url.removeprefix(GRAPH_ROOT)
    return None


def _ensure_folder(parent_id, name, connection):
    existing = _find_child(parent_id, name, connection)
    if existing:
        return existing
    response = _graph_request(
        "POST",
        f"/me/drive/items/{quote(parent_id, safe='')}/children",
        connection=connection,
        json={
            "name": name,
            "folder": {},
            "@microsoft.graph.conflictBehavior": "fail",
        },
    )
    return response.json()["id"]


def _ensure_path_folder(segments, connection):
    root = _graph_request("GET", "/me/drive/root?$select=id", connection=connection)
    parent_id = root.json()["id"]
    for segment in segments:
        parent_id = _ensure_folder(parent_id, segment, connection)
    return parent_id


def _retry_after(response, attempt):
    value = response.headers.get("Retry-After", "")
    try:
        delay = min(30, max(1, int(value)))
    except ValueError:
        delay = min(30, 2**attempt)
    time.sleep(delay)


def _upload_file(file_path, parent_id, remote_name, connection):
    encoded_name = quote(remote_name, safe="")
    response = _graph_request(
        "POST",
        f"/me/drive/items/{quote(parent_id, safe='')}:/{encoded_name}:/createUploadSession",
        connection=connection,
        json={
            "item": {
                "name": remote_name,
                "@microsoft.graph.conflictBehavior": "replace",
            }
        },
    )
    upload_url = response.json().get("uploadUrl")
    if not upload_url:
        raise OneDriveError("Microsoft Graph no devolvio una URL de carga.")

    total = file_path.stat().st_size
    start = 0
    with file_path.open("rb") as source:
        while start < total:
            source.seek(start)
            data = source.read(min(settings.ONEDRIVE_UPLOAD_CHUNK_SIZE_BYTES, total - start))
            if not data:
                raise OneDriveError("No se pudo leer una parte del archivo local.")
            end = start + len(data) - 1
            response = None
            for attempt in range(UPLOAD_RETRIES):
                try:
                    response = requests.put(
                        upload_url,
                        data=data,
                        headers={
                            "Content-Length": str(len(data)),
                            "Content-Range": f"bytes {start}-{end}/{total}",
                            "Content-Type": "application/octet-stream",
                        },
                        timeout=REQUEST_TIMEOUT,
                    )
                except requests.RequestException as exc:
                    if attempt + 1 == UPLOAD_RETRIES:
                        raise OneDriveError(
                            f"Se interrumpio la carga de {remote_name}: {exc}"
                        ) from exc
                    response = _upload_session_status(upload_url)
                    if response is not None:
                        expected = response.get("nextExpectedRanges", [])
                        if expected:
                            start = int(expected[0].split("-", 1)[0])
                            break
                    time.sleep(min(30, 2**attempt))
                    continue
                if response.status_code in {200, 201}:
                    return response.json()
                if response.status_code == 202:
                    expected = response.json().get("nextExpectedRanges", [])
                    if expected:
                        start = int(expected[0].split("-", 1)[0])
                    else:
                        start = end + 1
                    break
                if response.status_code == 416:
                    session = _upload_session_status(upload_url)
                    expected = session.get("nextExpectedRanges", []) if session else []
                    if expected:
                        start = int(expected[0].split("-", 1)[0])
                        break
                if response.status_code in {429, 500, 502, 503, 504}:
                    if attempt + 1 < UPLOAD_RETRIES:
                        _retry_after(response, attempt)
                        continue
                try:
                    message = response.json().get("error", {}).get("message")
                except ValueError:
                    message = response.reason
                raise OneDriveError(
                    f"Fallo la carga de {remote_name} ({response.status_code}): {message}"
                )
            else:
                raise OneDriveError(f"No se completo la carga de {remote_name}.")
    raise OneDriveError(f"Microsoft Graph no confirmo la carga de {remote_name}.")


def _upload_session_status(upload_url):
    try:
        response = requests.get(upload_url, timeout=REQUEST_TIMEOUT)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    return response.json()


def upload_local_backup(backup_dir, connection=None):
    backup_dir = Path(backup_dir)
    manifest = load_backup_manifest(backup_dir)
    if not manifest["encrypted"]:
        raise BackupError("No se permite subir un respaldo local sin cifrar.")
    connection = connection or get_connection()
    if connection is None:
        raise OneDriveError("No hay una cuenta OneDrive conectada.")

    parent_id = _ensure_path_folder(
        [*_folder_segments(), backup_dir.name],
        connection,
    )
    local_files = sorted(
        path
        for path in backup_dir.rglob("*")
        if path.is_file() and path.name != "manifest.json.enc"
    )
    for path in local_files:
        if path.is_symlink():
            raise BackupError("No se puede subir un enlace simbolico.")
        relative = path.relative_to(backup_dir)
        parent_parts = list(relative.parts[:-1])
        target_id = parent_id
        if parent_parts:
            target_id = _ensure_path_folder(
                [*_folder_segments(), backup_dir.name, *parent_parts],
                connection,
            )
        _upload_file(path, target_id, path.name, connection)

    _upload_file(
        backup_dir / "manifest.json.enc",
        parent_id,
        "manifest.json.enc",
        connection,
    )
    return len(local_files) + 1


def _list_children(parent_id, connection):
    url = f"{GRAPH_ROOT}/me/drive/items/{quote(parent_id, safe='')}/children"
    while url:
        response = _graph_request(
            "GET",
            url.removeprefix(GRAPH_ROOT),
            connection=connection,
            params={"$select": "id,name,folder,file"} if url.endswith("/children") else None,
        )
        yield from response.json().get("value", [])
        url = response.json().get("@odata.nextLink", "")
        if url.startswith(GRAPH_ROOT):
            url = url.removeprefix(GRAPH_ROOT)


def download_onedrive_backup(backup_name, backup_root=None, connection=None):
    if not re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", backup_name or ""):
        raise OneDriveError("El nombre del respaldo OneDrive no es valido.")
    backup_root = Path(backup_root or settings.BACKUP_ROOT).resolve()
    if not backup_root.is_dir():
        backup_root.mkdir(parents=True, exist_ok=True)
    destination = backup_root / backup_name
    if destination.exists():
        raise OneDriveError("Ya existe una carpeta local con ese nombre.")
    connection = connection or get_connection()
    if connection is None:
        raise OneDriveError("No hay una cuenta OneDrive conectada.")

    parent_id = _ensure_path_folder(_folder_segments(), connection)
    backup_id = _find_child(parent_id, backup_name, connection)
    if backup_id is None:
        raise OneDriveError("No se encontro el respaldo solicitado en OneDrive.")

    working = backup_root / f".download-{backup_name}-{id(connection):x}"
    if working.exists():
        raise OneDriveError("Ya existe una descarga incompleta con ese nombre.")
    working.mkdir()
    try:
        pending = [(backup_id, Path())]
        while pending:
            folder_id, relative_folder = pending.pop()
            for item in _list_children(folder_id, connection):
                relative = relative_folder / item["name"]
                if item.get("folder") is not None:
                    pending.append((item["id"], relative))
                    continue
                path = _safe_backup_path(working, relative.as_posix())
                path.parent.mkdir(parents=True, exist_ok=True)
                response = _graph_request(
                    "GET",
                    f"/me/drive/items/{quote(item['id'], safe='')}/content",
                    connection=connection,
                    stream=True,
                )
                try:
                    with path.open("wb") as target:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            target.write(chunk)
                finally:
                    response.close()
        manifest = load_backup_manifest(working)
        if not manifest["encrypted"]:
            raise BackupError("El respaldo OneDrive no esta cifrado.")
        _verify_backup_parts(working, manifest)
        working.rename(destination)
    except requests.RequestException as exc:
        shutil.rmtree(working, ignore_errors=True)
        raise OneDriveError(
            f"Se interrumpio la descarga del respaldo desde OneDrive: {exc}"
        ) from exc
    except Exception:
        shutil.rmtree(working, ignore_errors=True)
        raise
    return destination


def _verify_backup_parts(backup_dir, manifest):
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("parts"), list):
            raise BackupError("El manifiesto descargado contiene un archivo no valido.")
        for part in entry["parts"]:
            if not isinstance(part, dict):
                raise BackupError("El manifiesto descargado contiene una parte no valida.")
            part_path = _safe_backup_path(backup_dir, part.get("path"))
            if not part_path.is_file() or part_path.is_symlink():
                raise BackupError("Falta una parte descargada del respaldo.")
            payload = part_path.read_bytes()
            if (
                len(payload) != part.get("size_bytes")
                or hashlib.sha256(payload).hexdigest() != part.get("sha256")
            ):
                raise BackupError("Una parte descargada no supera la verificacion SHA-256.")
