"""
Regression tests for Issue #915 test-isolation guards:
- Session guard covers both data/ and docs/, including SQLite and newly created files.
- Autouse socket blocker fails loudly on outbound network attempts even inside `except Exception:`.
"""

import socket
import pytest
from _pytest.outcomes import Failed

from tests.conftest import _snapshot_tree


def test_socket_create_connection_blocked_loudly():
    """Outbound socket.create_connection must fail the test, even if caught by `except Exception:`."""
    with pytest.raises(Failed, match="Real outbound network"):
        try:
            socket.create_connection(("example.com", 80), timeout=1)
        except Exception:
            pass


def test_raw_socket_connect_blocked_loudly():
    """Outbound socket.socket.connect must fail the test, even if caught by `except Exception:`."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(Failed, match="Real outbound network"):
            try:
                sock.connect(("93.184.216.34", 80))
            except Exception:
                pass
    finally:
        sock.close()


def test_snapshot_tree_detects_modified_deleted_created_and_sqlite(tmp_path):
    """_snapshot_tree must track data/ and docs/ files including .sqlite and new files."""
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    data_dir.mkdir(exist_ok=True)
    docs_dir.mkdir(exist_ok=True)

    db_file = data_dir / "lookup_cache.sqlite"
    db_file.write_bytes(b"v1")
    html_file = docs_dir / "index.html"
    html_file.write_text("<html>v1</html>", encoding="utf-8")

    before = _snapshot_tree([data_dir, docs_dir])
    assert db_file.as_posix() in before
    assert html_file.as_posix() in before

    # Modify sqlite, delete html, create new run file
    db_file.write_bytes(b"v2")
    html_file.unlink()
    run_file = docs_dir / "runs" / "2026-12-29_00-00-00.json"
    run_file.parent.mkdir(parents=True, exist_ok=True)
    run_file.write_text("{}", encoding="utf-8")

    after = _snapshot_tree([data_dir, docs_dir])
    assert after[db_file.as_posix()] != before[db_file.as_posix()]
    assert html_file.as_posix() not in after
    assert run_file.as_posix() in after and run_file.as_posix() not in before
