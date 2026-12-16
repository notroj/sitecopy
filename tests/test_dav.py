import http.client
import re
import shutil
import signal
import subprocess
import time
import xml.etree.ElementTree as ET

import pytest

from server_tests import *

pytestmark = pytest.mark.protocol("dav")

# -- Locking the site during an update ("http lock", #87) ----------------

LOCKINFO = b"""<?xml version="1.0" encoding="utf-8"?>
<lockinfo xmlns="DAV:"><lockscope><exclusive/></lockscope>
<locktype><write/></locktype><owner>someone else</owner></lockinfo>
"""

def dav_request(method, path, headers={}, body=None):
    """Make a request to the WebDAV server, returning the response
    status and body."""
    conn = http.client.HTTPConnection("localhost", 8080, timeout=30)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()

def lockdiscovery(path="/dav/"):
    """Return the lockdiscovery property of the given collection."""
    status, body = dav_request(
        "PROPFIND", path, {"Depth": "0"},
        b'<?xml version="1.0"?><propfind xmlns="DAV:"><prop>'
        b'<lockdiscovery/></prop></propfind>')
    assert status == 207, body
    return ET.fromstring(body)

def server_locks(path="/dav/"):
    """Return the tokens of the active locks on the given collection."""
    return [href.text.strip() for href in
            lockdiscovery(path).iterfind(".//{DAV:}locktoken/{DAV:}href")]

def unlock(token, path="/dav/"):
    status, body = dav_request("UNLOCK", path,
                               {"Lock-Token": "<%s>" % token})
    assert status == 204, body

def start_update(site):
    """Start an update of the site with --prompting, so that it stops
    at the first prompt; returns the process."""
    cmd, _header = sitecopy_command(site, ["--prompting",
                                           "--update", "testsite"])
    return subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)

def wait_for_lock_token(site, proc):
    """Wait until the update in proc has locked the site, and return
    the lock token it recorded in its lock file."""
    lockfile = site["store"] / "testsite.lock"
    for _ in range(300):
        if lockfile.exists():
            m = re.search(r"^token (\S+)$", lockfile.read_text(), re.M)
            if m:
                return m.group(1)
        assert proc.poll() is None, proc.stdout.read()
        time.sleep(0.1)
    pytest.fail("sitecopy did not record a lock token")

@pytest.mark.default_config
@pytest.mark.site_lines("http lock")
def test_http_lock_held_during_update(site, tmp_path):
    # With "http lock", the site is locked while it is updated, so
    # that nobody else can change it, and the lock token is recorded in
    # the lock file.  --prompting stops the update with the lock held.
    setup_site(site, {"a.txt": "A\n"})
    (site["local"] / "a.txt").write_text("A, changed\n")
    write_tree(site["local"], {"b.txt": "B\n"})
    # Someone else, updating the same site from their own copy of its
    # stored state.
    other = dict(site, store=tmp_path / "other-store")
    shutil.copytree(site["store"], other["store"])

    first = start_update(site)
    try:
        token = wait_for_lock_token(site, first)
        assert server_locks() == [token]
        # The lock was requested for 24 hours; the server gives the
        # time remaining.
        timeout = lockdiscovery().find(".//{DAV:}activelock/{DAV:}timeout")
        m = re.fullmatch(r"Second-(\d+)", timeout.text.strip())
        assert m and 86000 < int(m.group(1)) <= 86400, timeout.text

        # A change made without the lock token is refused.
        status, body = dav_request("PUT", "/dav/a.txt", body=b"Other\n")
        assert status == 423, body
        # An update by someone else fails at once, changing nothing.
        res = run_sitecopy(other, ["--update", "testsite"])
        assert res.returncode != 0, res.stdout + res.stderr
        assert "Could not lock `/dav/'" in res.stdout, res.stdout
        assert remote_tree(site) == {"a.txt": md5(b"A\n")}
    finally:
        out, _err = first.communicate("y\n" * 10, timeout=30)
    assert first.returncode == 0, out

    # The update was made under the lock, which is now released.
    assert server_locks() == []
    assert not (site["store"] / "testsite.lock").exists()
    assert remote_tree(site) == {"a.txt": md5(b"A, changed\n"),
                                 "b.txt": md5(b"B\n")}
    assert_no_update(site)

@pytest.mark.default_config
@pytest.mark.site_lines("http lock")
def test_http_lock_refused(site):
    # If the site cannot be locked, the update fails before changing
    # anything.
    setup_site(site, {"a.txt": "A\n"})
    (site["local"] / "a.txt").write_text("A, changed\n")

    status, body = dav_request("LOCK", "/dav/",
                               {"Depth": "infinity",
                                "Content-Type": "application/xml"},
                               LOCKINFO)
    assert status == 200, body
    token = server_locks()[0]
    try:
        res = run_sitecopy(site, ["--update", "testsite"])
        assert res.returncode != 0, res.stdout + res.stderr
        assert "Could not lock `/dav/': 423" in res.stdout, res.stdout
        assert remote_tree(site) == {"a.txt": md5(b"A\n")}
    finally:
        unlock(token)

    # The site is still to be updated, and is updated once unlocked.
    assert not (site["store"] / "testsite.lock").exists()
    assert_update_success(site)
    assert remote_tree(site) == {"a.txt": md5(b"A, changed\n")}

@pytest.mark.default_config
@pytest.mark.site_lines("http lock")
def test_http_lock_left_by_killed_update(site):
    # An update killed outright leaves the site locked, and its lock
    # file behind, recording the lock token, with which the lock can
    # be released.
    setup_site(site, {"a.txt": "A\n"})
    (site["local"] / "a.txt").write_text("A, changed\n")

    first = start_update(site)
    try:
        token = wait_for_lock_token(site, first)
    finally:
        first.send_signal(signal.SIGKILL)
        first.communicate(timeout=30)
    try:
        assert server_locks() == [token]
        res = run_sitecopy(site, ["--update", "testsite"])
        assert res.returncode != 0, res.stdout + res.stderr
        assert "Locked by process %d" % first.pid in res.stdout, res.stdout
        lockfile = (site["store"] / "testsite.lock").read_text()
        assert "token %s\n" % token in lockfile, lockfile
    finally:
        unlock(token)

@pytest.mark.default_config
@pytest.mark.site_lines("http lock")
def test_http_lock_released_on_interrupt(site):
    # An interrupted update releases the lock on the site.
    setup_site(site, {"a.txt": "A\n"})
    (site["local"] / "a.txt").write_text("A, changed\n")

    first = start_update(site)
    try:
        wait_for_lock_token(site, first)
    finally:
        first.send_signal(signal.SIGINT)
        out, _err = first.communicate(timeout=30)
    assert "Interrupted while updating" in out, out
    assert server_locks() == []
    assert not (site["store"] / "testsite.lock").exists()
