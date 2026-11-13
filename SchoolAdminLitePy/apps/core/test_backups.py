import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from kombu.exceptions import OperationalError
from cryptography.fernet import Fernet

from .backups import BackupError, _restore_sqlite, load_backup_manifest
from .models import LocalBackupJob


class LocalBackupViewTests(TransactionTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.backup_root = self.root / "backups"
        self.media_root = self.root / "media"
        self.media_root.mkdir()
        self.media_content = b"student-photo-" * 900
        (self.media_root / "photo.bin").write_bytes(self.media_content)
        self.settings_override = override_settings(
            BACKUP_ROOT=self.backup_root,
            BACKUP_CHUNK_SIZE_BYTES=4096,
            BACKUP_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
            MEDIA_ROOT=self.media_root,
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.url = reverse("core:local_backups")

    def test_only_system_administrators_can_view_or_start_backups(self):
        user = User.objects.create_user("regular-user", password="test-password")
        self.client.force_login(user)

        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url).status_code, 403)
        self.assertFalse(self.backup_root.exists())


    def test_administrator_creates_chunked_backup_with_manifest(self):
        admin = User.objects.create_superuser(
            "backup-admin",
            "backup@example.com",
            "test-password",
        )
        self.client.force_login(admin)

        with override_settings(
            CELERY_TASK_ALWAYS_EAGER=True,
            CELERY_TASK_EAGER_PROPAGATES=True,
        ):
            response = self.client.post(self.url)

        self.assertRedirects(response, self.url)
        job = LocalBackupJob.objects.get(requested_by=admin)
        self.assertEqual(job.status, LocalBackupJob.COMPLETED)
        backup_dir = next(self.backup_root.iterdir())
        manifest = load_backup_manifest(backup_dir)
        self.assertTrue(manifest["encrypted"])
        media_entry = next(
            item
            for item in manifest["files"]
            if item["section"] == "media" and item["source"] == "photo.bin"
        )
        with tempfile.TemporaryDirectory() as temporary:
            from .backups import _materialize_backup

            _materialize_backup(backup_dir, manifest, Path(temporary))
            restored_media = (
                Path(temporary) / "media" / "photo.bin"
            ).read_bytes()
        self.assertEqual(restored_media, self.media_content)
        self.assertGreater(len(media_entry["parts"]), 1)
        self.assertTrue(any(item["section"] == "database" for item in manifest["files"]))
        self.assertTrue(
            all(
                part["size_bytes"] <= manifest["chunk_size_bytes"]
                for item in manifest["files"]
                for part in item["parts"]
            )
        )
        self.assertTrue(
            all(
                hashlib.sha256((backup_dir / part["path"]).read_bytes()).hexdigest()
                == part["sha256"]
                for item in manifest["files"]
                for part in item["parts"]
            )
        )
        self.assertFalse(
            any(
                path.name.startswith(".incomplete-")
                for path in self.backup_root.iterdir()
            )
        )
        self.assertContains(self.client.get(self.url), backup_dir.name)

    def test_incomplete_or_tampered_backup_cannot_be_restored(self):
        admin = User.objects.create_superuser(
            "backup-admin",
            "backup@example.com",
            "test-password",
        )
        self.client.force_login(admin)
        with override_settings(
            CELERY_TASK_ALWAYS_EAGER=True,
            CELERY_TASK_EAGER_PROPAGATES=True,
        ):
            self.client.post(self.url)

        backup_dir = next(self.backup_root.iterdir())
        manifest = load_backup_manifest(backup_dir)
        part = backup_dir / manifest["files"][0]["parts"][0]["path"]
        part.write_bytes(b"tampered")

        from .backups import _materialize_backup

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(BackupError):
                _materialize_backup(backup_dir, manifest, Path(temporary))

    def test_queue_error_is_reported_and_recorded(self):
        admin = User.objects.create_superuser(
            "backup-admin",
            "backup@example.com",
            "test-password",
        )
        self.client.force_login(admin)

        with patch(
            "apps.core.tasks.create_local_backup_task.delay",
            side_effect=OperationalError("broker unavailable"),
        ):
            response = self.client.post(self.url, follow=True)

        job = LocalBackupJob.objects.get(requested_by=admin)
        self.assertEqual(job.status, LocalBackupJob.FAILED)
        self.assertContains(response, "No se pudo enviar la solicitud al trabajador")
        self.assertFalse(self.backup_root.exists())


class SQLiteRestoreTests(SimpleTestCase):
    def test_restore_replaces_database_and_keeps_previous_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "school.sqlite3"
            staged = root / "restored.sqlite3"
            database = sqlite3.connect(target)
            try:
                database.execute("CREATE TABLE current_data (value TEXT)")
                database.execute("INSERT INTO current_data VALUES ('current')")
                database.commit()
            finally:
                database.close()
            database = sqlite3.connect(staged)
            try:
                database.execute("CREATE TABLE restored_data (value TEXT)")
                database.execute("INSERT INTO restored_data VALUES ('restored')")
                database.commit()
            finally:
                database.close()

            wrapper = SimpleNamespace(
                settings_dict={"NAME": str(target)},
                close=lambda: None,
            )
            previous = _restore_sqlite(wrapper, staged)

            database = sqlite3.connect(target)
            try:
                self.assertEqual(
                    database.execute("SELECT value FROM restored_data").fetchone()[0],
                    "restored",
                )
            finally:
                database.close()
            self.assertIsNotNone(previous)
            database = sqlite3.connect(previous)
            try:
                self.assertEqual(
                    database.execute("SELECT value FROM current_data").fetchone()[0],
                    "current",
                )
            finally:
                database.close()

    def test_corrupt_sqlite_restore_keeps_current_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "school.sqlite3"
            staged = root / "restored.sqlite3"
            database = sqlite3.connect(target)
            try:
                database.execute("CREATE TABLE current_data (value TEXT)")
                database.execute("INSERT INTO current_data VALUES ('current')")
                database.commit()
            finally:
                database.close()
            staged.write_bytes(b"not-a-database")
            wrapper = SimpleNamespace(
                settings_dict={"NAME": str(target)},
                close=lambda: None,
            )

            with self.assertRaises(BackupError):
                _restore_sqlite(wrapper, staged)
            database = sqlite3.connect(target)
            try:
                self.assertEqual(
                    database.execute("SELECT value FROM current_data").fetchone()[0],
                    "current",
                )
            finally:
                database.close()
