import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from dotenv import dotenv_values

import graph_auth
from graph_auth import MicrosoftAuth, configuration


def response(**body):
    return Mock(status_code=400 if "error" in body else 200, json=Mock(return_value=body))


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "secrets.env"
        self.path.write_text("MS_CLIENT_ID=demo\nMS_TENANT_ID=common\nMS_REFRESH_TOKEN=\n# keep\n")
        self.enterContext(patch.object(graph_auth, "ENV_PATH", self.path))
        self.enterContext(patch.dict(os.environ, {"PATH": "/bin", "HOME": "/tmp"}, clear=True))
        self.post = self.enterContext(patch("graph_auth.requests.post"))
        self.output = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))

    def test_device_authorization_writes_only_refresh_token(self):
        self.post.side_effect = [
            response(verification_uri="https://microsoft.com/devicelogin", device_code="test-device",
                     user_code="test-code", expires_in=900, interval=5),
            response(error="authorization_pending"), response(error="slow_down"),
            response(refresh_token="new-private", access_token="private-access"),
        ]
        with patch("graph_auth.time.sleep") as sleep:
            MicrosoftAuth(configuration(login=True)).login()
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 5, 10])
        self.assertEqual(self.post.call_args_list[0].kwargs["data"]["scope"],
                         "https://graph.microsoft.com/Files.ReadWrite offline_access")
        self.assertIn("test-code", self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())
        self.assertNotIn("private-access", self.path.read_text())
        self.assertIn("# keep", self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(configuration(check=True)["MS_REFRESH_TOKEN"], "new-private")

    def test_local_rotation_and_cached_access_token(self):
        self.path.write_text(self.path.read_text().replace("TOKEN=", "TOKEN=old"))
        self.post.return_value = response(refresh_token="new", access_token="access", expires_in=3600)
        auth = MicrosoftAuth(configuration(check=True))
        for _ in range(2):
            self.assertEqual(auth.bearer(), "Bearer access")
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.kwargs["data"]["refresh_token"], "old")
        self.assertEqual(dotenv_values(self.path)["MS_REFRESH_TOKEN"], "new")

    def test_actions_uses_environment_and_rotates_via_stdin(self):
        os.environ.update(GITHUB_ACTIONS="true", GITHUB_REPOSITORY="test/project",
                          MS_CLIENT_ID="ci", MS_TENANT_ID="consumers", MS_REFRESH_TOKEN="old",
                          GH_SECRETS_TOKEN="test-pat")
        self.post.return_value = response(refresh_token="new-private", access_token="access", expires_in=3600)
        with patch("graph_auth.subprocess.run") as run:
            MicrosoftAuth(configuration(check=True)).bearer()
        self.assertIn("/consumers/", self.post.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["input"], "new-private")
        self.assertNotIn("new-private", str(run.call_args.args))
        self.assertNotIn("new-private", self.path.read_text())
        self.assertNotIn("test-pat", self.output.getvalue())

    def test_not_authorized_does_not_print_or_store_response(self):
        os.environ["MS_REFRESH_TOKEN"] = "secret"
        self.post.return_value = response(error="invalid_grant", error_description="private")
        with self.assertRaisesRegex(RuntimeError, "--login") as error:
            MicrosoftAuth(configuration(check=True)).bearer()
        self.assertNotIn("private", str(error.exception))
        self.assertNotIn("private", self.output.getvalue())

    def test_unknown_consumer_app_reports_account_type_and_keeps_token(self):
        os.environ["MS_TENANT_ID"] = "consumers"
        before = self.path.read_bytes()
        self.post.return_value = response(error="unauthorized_client", error_codes=[700016],
                                          error_description="private tenant and client ID")
        with self.assertRaisesRegex(RuntimeError, "AADSTS700016.*个人.*MS_CLIENT_ID.*--login") as ctx:
            MicrosoftAuth(configuration(login=True)).login()
        self.assertIn("/consumers/oauth2/v2.0/devicecode", self.post.call_args.args[0])
        self.assertNotIn("private", str(ctx.exception))
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_settings_before_network(self):
        with self.assertRaisesRegex(RuntimeError, "MS_REFRESH_TOKEN.*NOTION_TOKEN.*DATABASE_ID"):
            configuration()
        self.post.assert_not_called()
