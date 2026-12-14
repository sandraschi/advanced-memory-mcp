"""Backup import must keep tar members inside the extract dir (CVE-2007-4559)."""

import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from advanced_memory.mcp.tools.import_from_archive import _unpack_backup


def _tar(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


@pytest.mark.unit
def test_tar_traversal_member_is_refused(tmp_path):
    archive = _tar(tmp_path / "evil.tar.gz", [("basic-memory-backup/ok.txt", b"ok"), ("../escaped.txt", b"x")])
    dest = tmp_path / "extracted"
    dest.mkdir()
    with pytest.raises(tarfile.FilterError):
        _unpack_backup(archive, dest)
    assert not (tmp_path / "escaped.txt").exists()


@pytest.mark.unit
def test_tar_normal_backup_unpacks(tmp_path):
    archive = _tar(tmp_path / "ok.tar.gz", [("basic-memory-backup/ok.txt", b"ok")])
    dest = tmp_path / "extracted"
    dest.mkdir()
    _unpack_backup(archive, dest)
    assert (dest / "basic-memory-backup" / "ok.txt").read_bytes() == b"ok"


@pytest.mark.unit
def test_zip_backup_unpacks(tmp_path):
    archive = tmp_path / "ok.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("basic-memory-backup/ok.txt", "ok")
    dest = tmp_path / "extracted"
    dest.mkdir()
    _unpack_backup(archive, dest)
    assert (dest / "basic-memory-backup" / "ok.txt").read_text() == "ok"
