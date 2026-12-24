from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from phai_eval.runners import uv_runtime


def test_cached_sync_invalidates_on_vendor_change(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    package = tmp_path / "package"
    vendor = package / "vendor"
    vendor.mkdir(parents=True)
    (package / "phai-harness.toml").write_text(
        'schema_version=1\nagent="example:Agent"\nversion="1"\n[runtime]\nkind="uv"'
    )
    (package / "pyproject.toml").touch()
    (package / "uv.lock").touch()
    archive = vendor / "common.tar.gz"
    archive.write_bytes(b"first")
    harness = {"path": str(package)}

    def install(command, env, **kwargs):
        assert command[:3] == ["uv", "sync", "--frozen"]
        assert "--no-editable" in command
        python = Path(env["UV_PROJECT_ENVIRONMENT"]) / "bin/python"
        python.parent.mkdir(parents=True)
        python.touch()
        return uv_runtime.subprocess.CompletedProcess(command, 0)

    with patch.object(uv_runtime.subprocess, "run", side_effect=install) as sync:
        with ThreadPoolExecutor(2) as workers:
            first, second = workers.map(uv_runtime.harbor_python, [harness, harness])
        assert first == second and sync.call_count == 1
        archive.write_bytes(b"other")
        assert uv_runtime.harbor_python(harness) != first
        assert sync.call_count == 2


def test_sync_forwards_host_proxies_without_caller_secrets(tmp_path, monkeypatch):
    proxies = {
        "HTTPS_PROXY": "http://secure.example",
        "http_proxy": "http://plain.example",
        "ALL_PROXY": "socks5://fallback.example",
        "No_Proxy": "mixed.example",
        "NO_PROXY": "upper.example",
        "no_proxy": "lower.example",
    }
    excluded = {"OPENAI_API_KEY", "VIRTUAL_ENV", "PYTHONPATH", "CUSTOM_PROXY"}
    for key, value in proxies.items():
        monkeypatch.setenv(key, value)
    for key in excluded:
        monkeypatch.setenv(key, "private")

    with patch.object(uv_runtime.subprocess, "run") as sync:
        sync.return_value.returncode = 0
        uv_runtime.sync_environment(tmp_path, {}, tmp_path / "venv", frozen_package=True)

    env = sync.call_args.kwargs["env"]
    assert proxies.items() <= env.items()
    assert excluded.isdisjoint(env)


def test_sync_redacts_proxy_before_truncating_stderr(tmp_path, monkeypatch):
    credentials_and_host = "user:secret@proxy.example"
    proxy = f"http://{credentials_and_host}"
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    # The raw 1000-character tail drops the scheme and keeps the credentials.
    suffix = " connection failed".ljust(1000 - len(credentials_and_host), ".")
    with patch.object(uv_runtime.subprocess, "run") as sync:
        sync.return_value.returncode = 1
        sync.return_value.stderr = f"error: {proxy}{suffix}"
        with pytest.raises(RuntimeError, match="Harness uv sync failed") as error:
            uv_runtime.sync_environment(tmp_path, {}, tmp_path / "venv")

    message = str(error.value)
    assert "secret" not in message, message[:60]
    assert message.endswith(f"[PRIVATE_PROXY]{suffix}")
