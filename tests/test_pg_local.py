"""scripts/pg_local.py start/stop, against a throwaway PostgreSQL 18 cluster on a free port
(never the shared one on 5434, which the other tests are using)."""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import pg_local  # noqa: E402  (scripts/ is not a package)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def cluster(tmp_path: Path):
    data = tmp_path / "data"
    subprocess.run([pg_local.tool("initdb"), "-D", str(data), "-U", "postgres", "-A", "trust",
                    "--no-sync", "--no-instructions"], check=True, capture_output=True)
    (data / "postgresql.conf").open("a").write("\nlisten_addresses = '127.0.0.1'\n")
    yield data
    subprocess.run([pg_local.tool("pg_ctl"), "-D", str(data), "-m", "immediate", "stop"],
                   capture_output=True, check=False)


def test_start_returns_even_when_the_caller_captures_its_output(cluster: Path):
    # pg_ctl hands its std handles to the server it spawns. If those are the caller's
    # pipe, a caller that captures output (a script, CI) waits until PostgreSQL stops.
    code = (f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r}); import pg_local; "
            f"from pathlib import Path; d = Path({str(cluster)!r}); "
            f"raise SystemExit(pg_local.start(d, d / 'log.txt', {_free_port()}))")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    output: list[bytes] = []
    reader = threading.Thread(target=lambda: output.append(proc.stdout.read()), daemon=True)
    reader.start()
    reader.join(timeout=60)
    assert not reader.is_alive(), "the caller's pipe stayed open: the server inherited it"
    assert proc.wait(timeout=10) == 0, output
    assert pg_local.stop(cluster) == 0
