from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import OneDriveAppSettings, OneDriveConnection
from .onedrive import _client_configuration, _token_cipher


@override_settings(ONEDRIVE_TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"))
class OneDriveSettingsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            "onedrive-admin",
            "admin@example.com",
            "test-password",
        )
        self.client.force_login(self.admin)
        self.url = reverse("core:onedrive_settings")
        self.credentials = {
            "client_id": "12345678-1234-1234-1234-123456789012",
            "tenant_id": "87654321-4321-4321-4321-210987654321",
            "client_secret": "microsoft-app-secret",
            "redirect_uri": (
                "https://school.example.org/sistema/respaldos/onedrive/callback/"
            ),
            "backup_folder": "SchoolAdmin/Backups",
        }

    def test_saves_encrypted_credentials_without_returning_the_secret(self):
        response = self.client.post(self.url, self.credentials)

        self.assertRedirects(response, reverse("core:local_backups"))
        stored = OneDriveAppSettings.objects.get(pk=1)
        self.assertNotEqual(
            stored.client_secret_encrypted,
            self.credentials["client_secret"],
        )
        self.assertEqual(
            _token_cipher().decrypt(
                stored.client_secret_encrypted.encode("ascii")
            ).decode("utf-8"),
            self.credentials["client_secret"],
        )
        self.assertEqual(
            _client_configuration(),
            {
                "client_id": self.credentials["client_id"],
                "client_credential": self.credentials["client_secret"],
                "authority": f"https://login.microsoftonline.com/{self.credentials['tenant_id']}",
            },
        )

        response = self.client.get(self.url)
        self.assertNotContains(response, self.credentials["client_secret"])
        self.assertContains(response, "Secreto de cliente configurado")

    def test_blank_secret_preserves_saved_value(self):
        self.client.post(self.url, self.credentials)
        stored = OneDriveAppSettings.objects.get(pk=1)
        encrypted_secret = stored.client_secret_encrypted
        connection = OneDriveConnection.objects.create(
            token_cache_encrypted="encrypted-token-cache",
            account_username="admin@example.com",
        )
        updated = {**self.credentials, "backup_folder": "AnotherFolder"}
        updated["client_secret"] = ""

        response = self.client.post(self.url, updated)

        self.assertRedirects(response, reverse("core:local_backups"))
        stored.refresh_from_db()
        self.assertEqual(stored.client_secret_encrypted, encrypted_secret)
        self.assertEqual(stored.backup_folder, "AnotherFolder")
        self.assertTrue(OneDriveConnection.objects.filter(pk=connection.pk).exists())

    def test_changing_application_identity_requires_reauthorization(self):
        self.client.post(self.url, self.credentials)
        OneDriveConnection.objects.create(
            token_cache_encrypted="encrypted-token-cache",
            account_username="admin@example.com",
        )
        updated = {
            **self.credentials,
            "client_id": "22345678-1234-1234-1234-123456789012",
            "client_secret": "replacement-app-secret",
        }

        response = self.client.post(self.url, updated)

        self.assertRedirects(response, reverse("core:local_backups"))
        self.assertFalse(OneDriveConnection.objects.exists())

    def test_only_administrators_can_manage_credentials(self):
        regular_user = User.objects.create_user(
            "regular-user",
            password="test-password",
        )
        self.client.force_login(regular_user)

        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(
            self.client.post(self.url, self.credentials).status_code,
            403,
        )
        self.assertFalse(OneDriveAppSettings.objects.exists())
