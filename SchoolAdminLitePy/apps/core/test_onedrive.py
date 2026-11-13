import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from django.test import SimpleTestCase

from .onedrive import OneDriveError, download_onedrive_backup


class OneDriveDownloadTests(SimpleTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.backup_root = Path(self.temporary.name)

    def _mock_folder_listing(self):
        return (
            patch("apps.core.onedrive._ensure_path_folder", return_value="root-id"),
            patch("apps.core.onedrive._find_child", return_value="backup-id"),
            patch(
                "apps.core.onedrive._list_children",
                return_value=[{"id": "file-id", "name": "part.enc", "file": {}}],
            ),
        )

    def test_graph_error_removes_incomplete_download(self):
        patches = self._mock_folder_listing()
        with patches[0], patches[1], patches[2], patch(
            "apps.core.onedrive._application_settings",
            return_value={
                "client_id": "",
                "client_secret": "",
                "tenant_id": "",
                "redirect_uri": "",
                "backup_folder": "SchoolAdmin/Backups",
            },
        ), patch(
            "apps.core.onedrive._graph_request",
            side_effect=OneDriveError("Graph unavailable"),
        ):
            with self.assertRaisesMessage(OneDriveError, "Graph unavailable"):
                download_onedrive_backup(
                    "20261102T141500Z-a1b2c3d4",
                    backup_root=self.backup_root,
                    connection=object(),
                )

        self.assertEqual(list(self.backup_root.iterdir()), [])

    def test_stream_error_is_reported_and_removes_incomplete_download(self):
        def failed_stream(*args, **kwargs):
            raise requests.ConnectionError("connection lost")
            yield b""

        response = SimpleNamespace(iter_content=failed_stream, close=lambda: None)
        patches = self._mock_folder_listing()
        with patches[0], patches[1], patches[2], patch(
            "apps.core.onedrive._application_settings",
            return_value={
                "client_id": "",
                "client_secret": "",
                "tenant_id": "",
                "redirect_uri": "",
                "backup_folder": "SchoolAdmin/Backups",
            },
        ), patch(
            "apps.core.onedrive._graph_request",
            return_value=response,
        ):
            with self.assertRaisesMessage(
                OneDriveError,
                "Se interrumpio la descarga del respaldo desde OneDrive",
            ):
                download_onedrive_backup(
                    "20261102T141500Z-a1b2c3d4",
                    backup_root=self.backup_root,
                    connection=object(),
                )

        self.assertEqual(list(self.backup_root.iterdir()), [])
