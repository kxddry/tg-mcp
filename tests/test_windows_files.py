"""Windows path policy and native handle checks for the audit log and transfers."""

import json
import os
from pathlib import PureWindowsPath

import pytest

from gramgrep.audit import AuditLogger
from gramgrep.models import GramgrepError
from gramgrep.security import PathSandbox
from gramgrep.tools.media_tools import _commit_download_safely
from gramgrep.windows_files import valid_path


@pytest.mark.parametrize(
    "name",
    [r"\\server\share\file", r"\\?\C:\file", r"\\.\pipe\name", "C:file", "file:stream", "NUL.txt", "log."],
)
def test_windows_path_policy_rejects_special_names(name):
    assert not valid_path(PureWindowsPath(name))
    assert valid_path(PureWindowsPath(r"C:\Documents\Письмо.txt"))


windows = pytest.mark.skipif(os.name != "nt", reason="requires native Windows file handles")


@windows
def test_windows_transfer_handles_and_audit(tmp_path):
    import win32security

    log = tmp_path / "private" / "audit.jsonl"
    audit = AuditLogger(log)
    for status in (None, True):
        audit.log(tool="send", account="personal", action="upload", ok=status)
    assert [json.loads(line)["ok"] for line in log.read_text(encoding="utf-8").splitlines()] == [None, True]

    sandbox = PathSandbox([tmp_path], protected=[log])
    target = sandbox.resolve_download_dir("files/nested")
    source = tmp_path / "original"
    source.write_bytes(b"before\n\x1a\r\nafter")
    saved, size = _commit_download_safely(source, target, "Снимок.bin", sandbox)
    assert size == source.stat().st_size
    with sandbox.open_upload(saved) as stream:
        assert stream.read() == source.read_bytes()
    for file in (log, saved):
        descriptor = win32security.GetFileSecurity(str(file), win32security.DACL_SECURITY_INFORMATION)
        assert descriptor.GetSecurityDescriptorDacl().GetAceCount() == 1


@windows
def test_windows_rejects_streams_and_protected_hardlinks(tmp_path):
    log = tmp_path / "audit.jsonl"
    log.write_bytes(b"private")
    alias = tmp_path / "upload.txt"
    alias.hardlink_to(log)
    sandbox = PathSandbox([tmp_path], protected=[log])
    with pytest.raises(GramgrepError, match="Server state"):
        sandbox.open_upload(alias)
    with pytest.raises(OSError):
        AuditLogger(log).log(tool="send", account="personal", action="test")
    assert log.read_bytes() == b"private"

    with pytest.raises(GramgrepError):
        sandbox.open_upload(str(log) + ":stream")
    with pytest.raises(GramgrepError):
        sandbox.resolve_download_dir("NUL")
    with pytest.raises(GramgrepError):
        _commit_download_safely(log, tmp_path, "upload.txt:stream", sandbox)


@windows
def test_windows_refuses_directory_junction_after_validation(tmp_path, monkeypatch):
    import _winapi

    root = tmp_path / "allowed"
    root.mkdir()
    source = root / "file.txt"
    source.write_bytes(b"public")
    sandbox = PathSandbox([root])
    checked = sandbox.validate_read_path(source)
    monkeypatch.setattr(sandbox, "validate_read_path", lambda _: checked)
    root.rename(tmp_path / "old")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / source.name).write_bytes(b"private")
    _winapi.CreateJunction(str(outside), str(root))
    with pytest.raises(GramgrepError, match="safely open"):
        sandbox.open_upload(source)
