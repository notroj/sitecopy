"""Tests for the `timeout' and `connect-timeout' rcfile options (#2,
Debian bug #199827): a server which stops responding must make
sitecopy give up after the read timeout, rather than hang."""

import socket
import threading
import time

import pytest

from common import run_sitecopy
from conftest import make_sitecopy_env

# How long a run against a silent server may take with `timeout 1',
# allowing for reconnection attempts.
MAX_ELAPSED = 30


def run_timed(senv, args):
    start = time.monotonic()
    res = run_sitecopy(senv, args)
    return res, time.monotonic() - start


@pytest.mark.parametrize("line", ["timeout 0", "timeout -5", "timeout abc",
                                  "timeout 10s", "connect-timeout 0",
                                  "connect-timeout x"])
def test_invalid_timeout(sitecopy_env, line):
    # A timeout must be a positive number of seconds.
    with open(sitecopy_env["rcfile"], "a") as fp:
        fp.write("  %s\n" % line)
    res = run_sitecopy(sitecopy_env, ["--view", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "rcfile" in res.stdout + res.stderr


def test_valid_timeout(sitecopy_env):
    with open(sitecopy_env["rcfile"], "a") as fp:
        fp.write("  timeout 30\n  connect-timeout 15\n")
    res = run_sitecopy(sitecopy_env, ["--view", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr


def test_ftp_greeting_timeout(ftp_site):
    # The server accepts the connection but never sends its greeting.
    ftp_site["server"].greeting = False
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write("  timeout 1\n")
    res, elapsed = run_timed(ftp_site, ["--fetch", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "timed out" in res.stdout + res.stderr
    assert elapsed < MAX_ELAPSED


def test_ftp_data_timeout(ftp_site):
    # The server accepts a LIST command, but never sends the listing
    # over the passive mode data connection.
    ftp_site["server"].stall_data = True
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write("  timeout 1\n")
    res, elapsed = run_timed(ftp_site, ["--fetch", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "timed out" in res.stdout + res.stderr
    assert elapsed < MAX_ELAPSED


@pytest.fixture
def silent_server():
    """A TCP server which accepts connections and never responds."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    conns = []

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            conns.append(conn)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield listener.getsockname()[1]
    try:
        listener.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    listener.close()
    thread.join(timeout=5)
    for conn in conns:
        conn.close()


def test_dav_read_timeout(tmp_path, silent_server):
    senv = make_sitecopy_env(tmp_path, """\
  port %d
  remote /dav/
  protocol webdav
  timeout 1
""" % silent_server)
    res, elapsed = run_timed(senv, ["--fetch", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "timed out" in res.stdout + res.stderr
    assert elapsed < MAX_ELAPSED
