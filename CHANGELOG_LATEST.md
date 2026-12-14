# advanced-memory-mcp v1.11.1

Security patch release.

### Security

- **Path traversal in backup import (CVE-2007-4559 class).** `import_from_archive` unpacked tar backups with `shutil.unpack_archive()` and no member filter, so a crafted backup could write outside the temporary extract directory. Unpacking moved to `_unpack_backup()`, which uses PEP 706 `filter="data"` for tar. Regression tests in `tests/mcp/test_import_archive_containment.py`.

Upgrade recommended for anyone who unpacks archives from untrusted sources through this server.
