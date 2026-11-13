import logging

from celery import Task, shared_task
from django.db import DatabaseError
from django.utils import timezone

from .backups import BackupError, create_local_backup
from .models import LocalBackupJob
from .onedrive import OneDriveError, get_connection, upload_local_backup


logger = logging.getLogger(__name__)


class LocalBackupTask(Task):
    abstract = True

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        if args:
            LocalBackupJob.objects.filter(
                pk=args[0],
                status__in=[LocalBackupJob.QUEUED, LocalBackupJob.RUNNING],
            ).update(
                status=LocalBackupJob.FAILED,
                message=str(exc),
                updated_at=timezone.now(),
            )
        logger.error("Fallo la tarea de respaldo local %s: %s", task_id, exc)
        return super().on_failure(exc, task_id, args, kwargs, einfo)


@shared_task(base=LocalBackupTask)
def create_local_backup_task(job_id):
    job = LocalBackupJob.objects.get(pk=job_id)
    job.status = LocalBackupJob.RUNNING
    job.message = "Creando respaldo local..."
    job.save(update_fields=["status", "message", "updated_at"])

    try:
        backup_dir = create_local_backup()
    except (BackupError, DatabaseError, OSError) as exc:
        job.status = LocalBackupJob.FAILED
        job.message = str(exc)
        job.save(update_fields=["status", "message", "updated_at"])
        raise

    job.backup_name = backup_dir.name
    job.save(update_fields=["backup_name", "updated_at"])

    connection = get_connection()
    if connection is None:
        job.status = LocalBackupJob.COMPLETED
        job.message = "Respaldo local completado; OneDrive no esta conectado."
    else:
        try:
            file_count = upload_local_backup(backup_dir, connection=connection)
        except (BackupError, OneDriveError, OSError) as exc:
            job.status = LocalBackupJob.FAILED
            job.message = (
                f"El respaldo local {backup_dir.name} esta guardado, "
                f"pero la subida a OneDrive fallo: {exc}"
            )
            job.save(update_fields=["status", "message", "backup_name", "updated_at"])
            raise
        job.status = LocalBackupJob.COMPLETED
        job.onedrive_uploaded = True
        job.message = f"Respaldo local y OneDrive completados ({file_count} archivos)."

    job.save(
        update_fields=[
            "status",
            "message",
            "backup_name",
            "onedrive_uploaded",
            "updated_at",
        ]
    )
    return {
        "job_id": job.pk,
        "backup_name": backup_dir.name,
        "onedrive_uploaded": job.onedrive_uploaded,
    }
