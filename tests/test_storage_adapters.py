"""Tests for dashboard/backend/storage_adapters.py."""
from __future__ import annotations

import importlib
import json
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


def test_configured_adapter_is_rebuilt_when_aws_credential_files_change(tmp_path, sa, monkeypatch):
    creds = tmp_path / "credentials"
    creds.write_text("[default]\naws_access_key_id = old\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "missing-config"))
    assert sa.configure_storage({"type": "local", "path": str(tmp_path)})["success"]
    first = sa.get_storage_adapter(sa.get_current_storage_config())
    assert sa.get_storage_adapter(sa.get_current_storage_config()) is first

    creds.write_text("[default]\naws_access_key_id = rotated-and-longer\n")
    rebuilt = sa.get_storage_adapter(sa.get_current_storage_config())
    assert rebuilt is not first
    assert sa.get_storage_adapter(sa.get_current_storage_config()) is rebuilt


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


def test_refresh_does_not_cache_an_s3_client_without_credentials(sa, monkeypatch):
    credentials = ["initial"]

    class FakeSession:
        def get_credentials(self):
            return credentials[0]

    class FakeS3Adapter:
        def __init__(self, **kwargs):
            self.session = FakeSession()

        def test_connection(self):
            return {"success": True, "message": "ok"}

    monkeypatch.setattr(sa, "S3StorageAdapter", FakeS3Adapter)
    assert sa.configure_storage({"type": "s3", "bucket": "logs"})["success"]
    configured = sa._reusable_adapter
    monkeypatch.setattr(sa, "ADAPTER_REUSE_SECONDS", 0)
    credentials[0] = None
    sa.get_storage_adapter(sa.get_current_storage_config())
    assert sa._reusable_adapter is configured
    credentials[0] = "recovered"
    refreshed = sa.get_storage_adapter(sa.get_current_storage_config())
    assert sa._reusable_adapter[1] is refreshed
