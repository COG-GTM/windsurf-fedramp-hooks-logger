"""Tests for dashboard/backend/storage_adapters.py."""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "dashboard" / "backend"


@pytest.fixture()
def sa(monkeypatch):
    """Fresh import of storage_adapters for each test."""
    monkeypatch.syspath_prepend(str(BACKEND_DIR))
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    for name in ("storage_adapters", "config", "windsurf_paths"):
        sys.modules.pop(name, None)
    return importlib.import_module("storage_adapters")


def test_local_adapter_list_files_returns_jsonl(tmp_path, sa):
    (tmp_path / "a.jsonl").write_text('{"ok": 1}\n')
    (tmp_path / "b.log").write_text("plain text\n")
    (tmp_path / "ignore.txt").write_text("nope")
    adapter = sa.LocalStorageAdapter(str(tmp_path))
    names = sorted(f["name"] for f in adapter.list_files())
    assert names == ["a.jsonl", "b.log"]


def test_local_adapter_filters_by_extension(tmp_path, sa):
    (tmp_path / "a.jsonl").write_text("{}\n")
    (tmp_path / "b.log").write_text("text")
    adapter = sa.LocalStorageAdapter(str(tmp_path))
    only_jsonl = adapter.list_files(extension_filter=[".jsonl"])
    assert [f["name"] for f in only_jsonl] == ["a.jsonl"]


def test_local_adapter_read_file(tmp_path, sa):
    target = tmp_path / "x.jsonl"
    target.write_text('{"k":1}\n')
    adapter = sa.LocalStorageAdapter(str(tmp_path))
    assert adapter.read_file(str(target)) == '{"k":1}\n'


def test_local_adapter_file_exists(tmp_path, sa):
    adapter = sa.LocalStorageAdapter(str(tmp_path))
    assert not adapter.file_exists(str(tmp_path / "nope"))
    (tmp_path / "yep").write_text("")
    assert adapter.file_exists(str(tmp_path / "yep"))


def test_local_adapter_test_connection(tmp_path, sa):
    adapter = sa.LocalStorageAdapter(str(tmp_path))
    assert adapter.test_connection()["success"] is True
    missing = sa.LocalStorageAdapter(str(tmp_path / "missing"))
    assert missing.test_connection()["success"] is False


def test_get_default_log_dir_proxies_to_config(monkeypatch, tmp_path, sa):
    monkeypatch.setenv("WINDSURF_LOG_DIR", str(tmp_path))
    # Force config to re-evaluate by re-importing.
    sys.modules.pop("config", None)
    sys.modules.pop("windsurf_paths", None)
    sa = importlib.reload(sa)
    assert sa._get_default_log_dir() == str(tmp_path)


def test_get_storage_adapter_defaults_to_local(monkeypatch, tmp_path, sa):
    monkeypatch.setenv("WINDSURF_LOG_DIR", str(tmp_path))
    sys.modules.pop("config", None)
    sa = importlib.reload(sa)
    sa.reset_storage()
    adapter = sa.get_storage_adapter()
    assert isinstance(adapter, sa.LocalStorageAdapter)


def test_s3_adapter_raises_without_boto3(sa):
    if sa.HAS_BOTO3:
        pytest.skip("boto3 installed; gracefully-missing test does not apply")
    with pytest.raises(ImportError, match="boto3"):
        sa.S3StorageAdapter(bucket="x")


def test_azure_adapter_raises_without_sdk(sa):
    if sa.HAS_AZURE:
        pytest.skip("azure-storage-blob installed; gracefully-missing test does not apply")
    with pytest.raises(ImportError, match="azure"):
        sa.AzureStorageAdapter(account_name="x", container="y")


def test_get_storage_adapter_unknown_type_raises(sa):
    with pytest.raises(ValueError, match="Unknown storage type"):
        sa.get_storage_adapter({"type": "ftp"})


def test_get_storage_adapter_reuses_configured_adapter(tmp_path, sa):
    config = {"type": "local", "path": str(tmp_path)}
    assert sa.configure_storage(config)["success"]
    configured = sa.get_storage_adapter(sa.get_current_storage_config())
    assert configured is sa.get_storage_adapter(sa.get_current_storage_config())

    # An equal but distinct config (e.g. a new configure request) still builds and tests a fresh adapter.
    assert sa.get_storage_adapter(dict(config)) is not configured

    sa.reset_storage()
    assert sa.get_storage_adapter(config) is not configured


def test_configured_s3_adapter_builds_one_client(sa, monkeypatch):
    built = []

    class FakeS3Adapter:
        reusable = True

        def __init__(self, **kwargs):
            built.append(kwargs)

        def test_connection(self):
            return {"success": True, "message": "ok"}

    monkeypatch.setattr(sa, "S3StorageAdapter", FakeS3Adapter)
    assert sa.configure_storage({"type": "s3", "bucket": "logs"})["success"]
    for _ in range(3):
        sa.get_storage_adapter(sa.get_current_storage_config())
    assert len(built) == 1


def test_configured_adapter_is_rebuilt_after_reuse_window(tmp_path, sa, monkeypatch):
    assert sa.configure_storage({"type": "local", "path": str(tmp_path)})["success"]
    first = sa.get_storage_adapter(sa.get_current_storage_config())
    now = sa.time.monotonic()
    monkeypatch.setattr(sa.time, "monotonic", lambda: now + sa.ADAPTER_REUSE_SECONDS + 1)
    refreshed = sa.get_storage_adapter(sa.get_current_storage_config())
    assert refreshed is not first
    assert sa.get_storage_adapter(sa.get_current_storage_config()) is refreshed


def test_config_published_before_its_adapter_is_not_paired_with_old_adapter(tmp_path, sa):
    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    old_dir.mkdir()
    new_dir.mkdir()
    assert sa.configure_storage({"type": "local", "path": str(old_dir)})["success"]
    old_adapter = sa.get_storage_adapter(sa.get_current_storage_config())
    # Simulate a reader landing between the two publishes of a concurrent configure.
    sa._current_storage_config = {"type": "local", "path": str(new_dir)}
    adapter = sa.get_storage_adapter(sa.get_current_storage_config())
    assert adapter is not old_adapter
    assert adapter.base_path == new_dir


def test_refresh_does_not_overwrite_a_concurrent_reconfigure(tmp_path, sa, monkeypatch):
    old_config = {"type": "local", "path": str(tmp_path)}
    new_config = {"type": "local", "path": str(tmp_path)}
    assert sa.configure_storage(old_config)["success"]
    build = sa._build_storage_adapter

    def build_while_reconfiguring(config):
        monkeypatch.setattr(sa, "_build_storage_adapter", build)
        assert sa.configure_storage(new_config)["success"]
        return build(config)

    monkeypatch.setattr(sa, "ADAPTER_REUSE_SECONDS", 0)
    monkeypatch.setattr(sa, "_build_storage_adapter", build_while_reconfiguring)
    sa.get_storage_adapter(old_config)
    assert sa._reusable_adapter[0] is new_config



@pytest.fixture
def aws_env(tmp_path, monkeypatch):
    pytest.importorskip("boto3")
    for name in list(os.environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "missing-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "missing-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    return tmp_path


def _configure_s3_without_connecting(sa, monkeypatch, config):
    monkeypatch.setattr(sa.S3StorageAdapter, "test_connection", lambda self: {"success": True, "message": "ok"})
    assert sa.configure_storage(config)["success"]
    return sa.get_current_storage_config()


@pytest.mark.parametrize("source", ["config", "env"])
def test_s3_adapter_with_fixed_keys_is_reused(sa, monkeypatch, aws_env, source):
    config = {"type": "s3", "bucket": "logs"}
    if source == "config":
        config.update(access_key_id="AKIAEXAMPLE", secret_access_key="example")
    else:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example")
    current = _configure_s3_without_connecting(sa, monkeypatch, config)
    assert sa.get_storage_adapter(current) is sa.get_storage_adapter(current)


def test_s3_adapter_with_shared_file_keys_is_rebuilt_per_request(sa, monkeypatch, aws_env):
    creds = aws_env / "credentials"
    creds.write_text("[default]\naws_access_key_id = old\naws_secret_access_key = old\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    current = _configure_s3_without_connecting(sa, monkeypatch, {"type": "s3", "bucket": "logs"})
    assert sa.get_storage_adapter(current) is not sa.get_storage_adapter(current)

    creds.write_text("[default]\naws_access_key_id = narrowed\naws_secret_access_key = narrowed\n")
    assert sa.get_storage_adapter(current).session.get_credentials().access_key == "narrowed"


def test_s3_adapter_without_credentials_is_not_reused(sa, monkeypatch, aws_env):
    current = _configure_s3_without_connecting(sa, monkeypatch, {"type": "s3", "bucket": "logs"})
    assert sa.get_storage_adapter(current) is not sa.get_storage_adapter(current)


def test_reuse_resumes_after_a_refresh_without_credentials(sa, monkeypatch):
    reusable = [True]

    class FakeS3Adapter:
        def __init__(self, **kwargs):
            self.reusable = reusable[0]

        def test_connection(self):
            return {"success": True, "message": "ok"}

    monkeypatch.setattr(sa, "S3StorageAdapter", FakeS3Adapter)
    assert sa.configure_storage({"type": "s3", "bucket": "logs"})["success"]
    current = sa.get_current_storage_config()
    monkeypatch.setattr(sa, "ADAPTER_REUSE_SECONDS", 0)
    configured = sa._reusable_adapter
    reusable[0] = False
    sa.get_storage_adapter(current)
    assert sa._reusable_adapter is configured
    reusable[0] = True
    recovered = sa.get_storage_adapter(current)
    assert recovered is not configured[1]
    assert sa._reusable_adapter[1] is recovered


def test_reset_clears_config_adapter_and_reuse_together(tmp_path, sa):
    assert sa.configure_storage({"type": "local", "path": str(tmp_path)})["success"]
    sa.reset_storage()
    assert sa.get_current_storage_config() is None
    assert sa._current_adapter is None
    assert sa._reusable_adapter is None


@pytest.mark.parametrize("method", ["iam-role", "container-role", "shared-credentials-file", "custom-process", "sso"])
def test_s3_adapter_with_other_credential_sources_is_not_reused(sa, monkeypatch, aws_env, method):
    from botocore.credentials import Credentials
    from botocore.session import Session

    monkeypatch.setattr(Session, "get_credentials", lambda self: Credentials("AKIAEXAMPLE", "example", method=method))
    current = _configure_s3_without_connecting(sa, monkeypatch, {"type": "s3", "bucket": "logs"})
    assert sa.get_storage_adapter(current).reusable is False
    assert sa.get_storage_adapter(current) is not sa.get_storage_adapter(current)
