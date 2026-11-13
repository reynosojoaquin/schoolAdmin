from django.core.management.base import BaseCommand, CommandError

from apps.core.backups import BackupError, restore_local_backup
from apps.core.onedrive import OneDriveError, download_onedrive_backup


class Command(BaseCommand):
    help = (
        "Restaura un respaldo local. Detenga primero la aplicacion y sus workers "
        "y confirme escribiendo exactamente el nombre del respaldo."
    )

    def add_arguments(self, parser):
        parser.add_argument("backup_name")
        parser.add_argument(
            "--confirm",
            required=True,
            help="Escriba nuevamente el nombre exacto del respaldo.",
        )
        parser.add_argument(
            "--onedrive",
            action="store_true",
            help="Descargue primero el respaldo desde la carpeta OneDrive configurada.",
        )

    def handle(self, *args, **options):
        backup_name = options["backup_name"]
        if options["confirm"] != backup_name:
            raise CommandError("--confirm debe coincidir exactamente con backup_name.")

        if options["onedrive"]:
            try:
                download_onedrive_backup(backup_name)
            except (BackupError, OneDriveError, OSError) as exc:
                raise CommandError(f"No se pudo descargar el respaldo: {exc}") from exc

        try:
            result = restore_local_backup(backup_name)
        except (BackupError, OSError) as exc:
            raise CommandError(f"No se pudo restaurar el respaldo: {exc}") from exc

        self.stdout.write(self.style.SUCCESS(f"Respaldo restaurado: {result['backup_name']}"))
        if result["previous_database"]:
            self.stdout.write(
                f"Base de datos anterior conservada como: {result['previous_database']}"
            )
        if result["safety_backup"]:
            self.stdout.write(
                f"Copia previa cifrada conservada: {result['safety_backup']}"
            )
