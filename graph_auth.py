"""Delegated OAuth for the signed-in user's OneDrive. No client secret."""

import os
from pathlib import Path
import re
import subprocess
import time

from dotenv import dotenv_values, set_key
import requests


ENV_PATH = Path(__file__).resolve().with_name("secrets.env")
SCOPES = "https://graph.microsoft.com/Files.ReadWrite offline_access"


def configuration(login=False, check=False):
    env = {} if os.getenv("GITHUB_ACTIONS") else dotenv_values(ENV_PATH, interpolate=False)
    env.update(os.environ)
    required = ["MS_CLIENT_ID", "MS_TENANT_ID"]
    if not login:
        required.append("MS_REFRESH_TOKEN")
        if not check:
            required += ["NOTION_TOKEN", "DATABASE_ID"]
    missing = [key for key in required if not (env.get(key) or "").strip()]
    if missing:
        hint = " Run python3 sync.py --login first." if "MS_REFRESH_TOKEN" in missing else ""
        raise RuntimeError("Missing settings: " + ", ".join(missing) + "." + hint)
    if not re.fullmatch(r"[A-Za-z0-9.-]+", env["MS_TENANT_ID"]):
        raise RuntimeError("Invalid MS_TENANT_ID")
    return env


def store_refresh_token(token):
    if not token or any(char.isspace() for char in token):
        raise RuntimeError("Invalid refresh token returned by Microsoft")
    if os.getenv("GITHUB_ACTIONS"):
        # The workflow only provides this optional credential for real runs.
        pat = os.getenv("GH_SECRETS_TOKEN")
        if not pat:
            return
        try:
            subprocess.run(
                ["gh", "secret", "set", "MS_REFRESH_TOKEN", "--repo", os.environ["GITHUB_REPOSITORY"]],
                input=token, text=True, timeout=45, check=True, capture_output=True,
                env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "GH_TOKEN": pat},
            )
        except (OSError, subprocess.SubprocessError):
            print("::warning::Could not rotate MS_REFRESH_TOKEN. Check GH_SECRETS_TOKEN.", flush=True)
    else:
        if ENV_PATH.is_symlink():
            raise RuntimeError("Refusing to write a symlinked secrets.env")
        if ENV_PATH.exists():
            ENV_PATH.chmod(0o600)
        set_key(ENV_PATH, "MS_REFRESH_TOKEN", token, quote_mode="never")
        ENV_PATH.chmod(0o600)


class MicrosoftAuth:
    def __init__(self, env):
        self.base = f"https://login.microsoftonline.com/{env['MS_TENANT_ID']}/oauth2/v2.0"
        self.personal = env["MS_TENANT_ID"].lower() == "consumers"
        self.client_id = env["MS_CLIENT_ID"]
        self.refresh_token = env.get("MS_REFRESH_TOKEN")
        self.access_token = None
        self.expires_at = 0

    def _post(self, endpoint, **data):
        response = requests.post(
            f"{self.base}/{endpoint}", data={"client_id": self.client_id, **data},
            timeout=30, allow_redirects=False,
        )
        result = response.json()
        code = result.get("error")
        if response.status_code != 200 or code:
            if data.get("device_code") and code in ("authorization_pending", "slow_down"):
                return result
            hint = {
                "invalid_grant": "Authorization expired or revoked. Repeat --login and update MS_REFRESH_TOKEN.",
                "authorization_declined": "Microsoft login declined.",
                "expired_token": "Device code expired. Repeat --login.",
                "invalid_client": "Check MS_CLIENT_ID and enable public client flows.",
                "unauthorized_client": "Check tenant, app account types and public client flows.",
                "invalid_scope": "Check delegated Files.ReadWrite and offline_access permissions.",
            }.get(code, "Check the app registration and tenant consent policy.")
            numbers = [f"AADSTS{x}" for x in result.get("error_codes", []) if type(x) is int]
            if "AADSTS700016" in numbers:
                if self.personal:
                    hint = ("微软个人账号入口找不到此应用。请核对 MS_CLIENT_ID，"
                            "在 Entra 应用注册中启用个人 Microsoft 账号，再执行 --login。")
                else:
                    hint = ("当前租户找不到此应用。请核对 MS_CLIENT_ID、MS_TENANT_ID "
                            "和应用支持的账号类型，再执行 --login。")
            details = " ".join([f"HTTP {response.status_code}", *numbers])
            raise RuntimeError(f"Microsoft OAuth {details}. {hint}")
        return result

    def login(self):
        if os.getenv("GITHUB_ACTIONS"):
            raise RuntimeError("Run --login locally, never in Actions")
        flow = self._post("devicecode", scope=SCOPES)
        print(f"请在 {flow['verification_uri']} 输入一次性代码 {flow['user_code']}，用目标 OneDrive 账号登录。",
              flush=True)
        deadline = time.monotonic() + flow["expires_in"]
        interval = max(1, flow.get("interval", 5))
        while time.monotonic() + interval < deadline:
            time.sleep(interval)
            grant = self._post("token", grant_type="urn:ietf:params:oauth:grant-type:device_code",
                               device_code=flow["device_code"])
            if "error" not in grant:
                if not grant.get("refresh_token"):
                    raise RuntimeError("Microsoft did not issue a refresh token. Check offline_access.")
                store_refresh_token(grant["refresh_token"])
                print("已把 MS_REFRESH_TOKEN 写入本地 secrets.env。")
                return
            if grant["error"] == "slow_down":
                interval += 5
        raise RuntimeError("Device code expired. Repeat --login.")

    def bearer(self, force=False):
        if force or time.monotonic() >= self.expires_at:
            grant = self._post("token", grant_type="refresh_token", scope=SCOPES,
                               refresh_token=self.refresh_token)
            self.access_token = grant["access_token"]
            self.expires_at = time.monotonic() + int(grant["expires_in"]) - 60
            new = grant.get("refresh_token")
            if new and new != self.refresh_token:
                if os.getenv("GITHUB_ACTIONS") or "MS_REFRESH_TOKEN" not in os.environ:
                    store_refresh_token(new)
                self.refresh_token = new
        return f"Bearer {self.access_token}"
