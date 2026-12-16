"""Regression tests for specific bugs.  Tests using the site fixture
are each run once against vsftpd in its default configuration (plus
any rcfile lines the test needs), rather than across every combination
of rcfile options; tests using the sitecopy_env fixture need no server.

Tests for bugs which are not fixed yet are strict xfails: fixing the
bug turns the test into a pass, which then must be recorded by
removing the xfail marker."""

import http.server
import os
import re
import resource
import select
import signal
import subprocess
import threading
import time

import pytest

from common import *
from conftest import make_sitecopy_env

pytestmark = [pytest.mark.protocol("ftp"), pytest.mark.default_config]

def stored_items(site):
    """Return the filenames recorded in the site's stored state."""
    state = (site["store"] / "testsite").read_text()
    return re.findall(r"<filename>([^<]*)</filename>", state)

# -- Storage file locking -------------------------------------------------

def test_lock_excludes_concurrent_update(site):
    # While one update is in progress, a second update of the same
    # site fails rather than racing it.  --prompting stops the first
    # update with the lock held, waiting for an answer.
    setup_site(site, {"a.txt": "A\n"})
    (site["local"] / "a.txt").write_text("A, changed\n")

    cmd = ["./sitecopy", "--rcfile", str(site["rcfile"]),
           "--storepath", str(site["store"]), "--prompting",
           "--update", "testsite"]
    first = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    lock = site["store"] / "testsite.lock"
    try:
        # Wait for the first process to take the lock; it then stops
        # at the prompt, holding it.  (The prompt itself cannot be
        # waited for: it is not flushed when stdout is a pipe.)
        for _ in range(300):
            if lock.exists():
                break
            time.sleep(0.1)
        assert lock.exists(), "first sitecopy did not take the lock"

        res = run_sitecopy(site, ["--update", "testsite"])
        assert res.returncode != 0, res.stdout + res.stderr
        assert "Locked by process %d" % first.pid in res.stdout, res.stdout
        assert "Skipping site `testsite'" in res.stdout, res.stdout
        # The second process left the first one's upload alone.
        assert remote_tree(site)["a.txt"] == md5(b"A\n")
    finally:
        first.stdin.write("y\n")
        first.stdin.close()
        assert first.wait(timeout=30) == 0
        first.stdout.close()

    # The first update finished, so the site is unlocked and updated.
    assert not lock.exists()
    assert remote_tree(site)["a.txt"] == md5(b"A, changed\n")
    assert_no_update(site)

def test_prompt_flushed_to_pipe(site):
    # The prompt must reach a pipe before the answer is given, or a
    # caller which is not a terminal sees nothing and appears to hang.
    setup_site(site, {})
    write_tree(site["local"], {"a.txt": "A\n"})

    cmd = ["./sitecopy", "--rcfile", str(site["rcfile"]),
           "--storepath", str(site["store"]), "--prompting",
           "--update", "testsite"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE)
    try:
        # Read the raw pipe, since anything buffered by Python would
        # not be seen by select.
        fd = proc.stdout.fileno()
        output = b""
        deadline = time.time() + 30
        while b"(y/n)" not in output and time.time() < deadline:
            ready, _w, _x = select.select([fd], [], [], 1)
            if ready:
                output += os.read(fd, 4096)
        assert b"Upload a.txt" in output, output
        assert b"(y/n)" in output, output
    finally:
        proc.stdin.write(b"y\n")
        proc.stdin.close()
        assert proc.wait(timeout=30) == 0
        proc.stdout.close()

    assert remote_tree(site)["a.txt"] == md5(b"A\n")

def test_interrupt_records_progress(site):
    # An interrupted update stops, records what it did, and releases
    # the lock; the next update finishes the job.  --prompting, with
    # one "y" on standard input, stops the update after the first file
    # has been uploaded.
    setup_site(site, {})
    write_tree(site["local"], {"a.txt": "A\n", "b.txt": "B\n",
                               "c.txt": "C\n"})

    cmd = ["./sitecopy", "--rcfile", str(site["rcfile"]),
           "--storepath", str(site["store"]), "--prompting",
           "--update", "testsite"]
    first = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    first.stdin.write("y\n")
    first.stdin.flush()

    # Wait for the first upload, then interrupt.
    for _ in range(300):
        uploaded = set(remote_tree(site))
        if uploaded:
            break
        time.sleep(0.1)
    assert uploaded, "no file was uploaded"
    first.send_signal(signal.SIGINT)
    out, _err = first.communicate(timeout=30)

    assert first.returncode != 0, out
    assert "Interrupted while updating" in out, out
    # Only the first file was uploaded, and the lock is gone.
    assert set(remote_tree(site)) == uploaded, out
    assert not (site["store"] / "testsite.lock").exists()
    # The upload which did happen was recorded, so the next update
    # only has the rest to do.
    assert stored_items(site) == sorted(uploaded)

    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert set(remote_tree(site)) == {"a.txt", "b.txt", "c.txt"}
    assert_no_update(site)

# -- Stored state ----------------------------------------------------------

def _limit_file_size(limit):
    """Return a function for run_sitecopy's preexec_fn which limits the
    size of files the child can write to 'limit' bytes; writes beyond
    that fail with EFBIG, rather than raising SIGXFSZ."""
    def preexec():
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    return preexec

# The stored state written by --initialize, which is smaller than the
# stdio buffer, so a failure to write it only shows up at fclose();
# and by --catchup of many files, which is larger, so it fails part
# way through.
@pytest.mark.parametrize("nfiles", [0, 200])
def test_storage_file_short_write(sitecopy_env, nfiles):
    # If the stored state cannot be written in full, the run fails,
    # and the previous stored state is left as it was rather than
    # replaced by a truncated one.
    store = sitecopy_env["store"]
    res = run_sitecopy(sitecopy_env, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    before = (store / "testsite").read_bytes()
    limit = len(before) // 2

    for n in range(nfiles):
        (sitecopy_env["local"] / f"file-{n:04d}.txt").write_text("x\n")
    args = ["--catchup" if nfiles else "--initialize", "testsite"]
    res = run_sitecopy(sitecopy_env, args,
                       preexec_fn=_limit_file_size(limit))
    assert res.returncode != 0, res.stdout + res.stderr
    assert "Could not write storage file `" in res.stdout, res.stdout
    assert "testsite.new'" in res.stdout, res.stdout
    assert "have not been recorded" in res.stdout, res.stdout
    assert (store / "testsite").read_bytes() == before
    assert not (store / "testsite.new").exists()
    assert not (store / "testsite.lock").exists()

# -- exclude and ignore patterns -----------------------------------------

@pytest.mark.site_lines("exclude stats/*")
def test_exclude_directory_contents(site):
    # A pattern embedding a slash matches the site-relative filename,
    # so the contents of the directory are excluded, but not the
    # directory itself (Debian bug #167277).
    setup_site(site, {"index.html": "Root\n", "stats/": None,
                      "stats/ctry.html": "Ctry\n",
                      "stats/deep/": None, "stats/deep/usage.html": "Usage\n"},
               expected={"index.html", "stats/"})

@pytest.mark.site_lines("exclude stats/index.html")
def test_exclude_file_within_directory(site):
    # A file can be excluded without excluding the file of the same
    # base name in the site root (Debian bug #167277).
    setup_site(site, {"index.html": "Root\n", "stats/": None,
                      "stats/index.html": "Stats\n",
                      "stats/ctry.html": "Ctry\n"},
               expected={"index.html", "stats/", "stats/ctry.html"})

@pytest.mark.site_lines("ignore sub/local.ini")
def test_ignore_within_directory(site):
    # An ignore pattern embedding a slash matches the site-relative
    # filename too.
    setup_site(site, {"local.ini": "A\n", "sub/": None,
                      "sub/local.ini": "B\n"})
    (site["local"] / "local.ini").write_text("A, changed\n")
    (site["local"] / "sub" / "local.ini").write_text("B, changed\n")
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    remote = remote_tree(site)
    assert remote["local.ini"] == md5(b"A, changed\n"), remote
    assert remote["sub/local.ini"] == md5(b"B\n"), remote

# -- --verify -------------------------------------------------------------

def test_verify_subdirectories(site):
    setup_site(site, {"top.txt": "Top\n", "dir/": None,
                      "dir/sub.txt": "Sub\n", "dir/deeper/": None,
                      "dir/deeper/d.txt": "Deeper\n"})
    res = run_sitecopy(site, ["--verify", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Verify completed successfully" in res.stdout, res.stdout
    assert "on server" not in res.stdout, res.stdout

    # A file changed on the server in a subdirectory is found.
    change_remote(site, "dir/deeper/d.txt", "Changed, longer\n", 0)
    res = run_sitecopy(site, ["--verify", "testsite"])
    assert "Changed on server: dir/deeper/d.txt" in res.stdout, res.stdout

@pytest.mark.site_lines("state checksum")
def test_verify_checksum(site):
    setup_site(site, {"a.txt": "A\n", "b.txt": "B\n"})
    res = run_sitecopy(site, ["--verify", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Changed on server" not in res.stdout, res.stdout

    # A change on the server which keeps the file's size is found.
    change_remote(site, "b.txt", "C\n", 0)
    res = run_sitecopy(site, ["--verify", "testsite"])
    assert "Changed on server: b.txt" in res.stdout, res.stdout
    assert "Changed on server: a.txt" not in res.stdout, res.stdout

def test_verify_changed_status(site):
    setup_site(site, {"a.txt": "A\n", "b.txt": "B\n"})
    change_remote(site, "b.txt", "Changed, longer\n", 0)
    res = run_sitecopy(site, ["--verify", "testsite"])
    assert "Changed on server: b.txt" in res.stdout, res.stdout
    assert res.returncode != 0, res.stdout + res.stderr

def test_verify_added_status(site):
    setup_site(site, {"a.txt": "A\n"})
    create_remote(site, "new.txt", "New\n")
    res = run_sitecopy(site, ["--verify", "testsite"])
    assert "Added on server: new.txt" in res.stdout, res.stdout
    assert res.returncode != 0, res.stdout + res.stderr

def test_verify_excluded(site):
    # A file uploaded before it came to be excluded is still on the
    # server until the next update, and isn't missing.
    setup_site(site, {"a.txt": "A\n", "b.log": "Log\n"})
    add_site_lines(site, "exclude *.log")
    res = run_sitecopy(site, ["--verify", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "missing from server" not in res.stdout, res.stdout

def test_verify_file_became_directory(site):
    setup_site(site, {"a.txt": "A\n", "x": "X\n"})
    server_exec(site, "cd '%s' && rm x && mkdir x && chown --reference=. x"
                % site["root"])
    res = run_sitecopy(site, ["--verify", "testsite"])
    assert "Changed on server: x" in res.stdout, res.stdout
    assert res.returncode != 0, res.stdout + res.stderr

# -- --fetch --------------------------------------------------------------

@pytest.mark.site_lines("state checksum")
def test_fetch_checksum_download_failure(site):
    setup_site(site, {"a.txt": "A\n", "unreadable.txt": "U\n"})
    # The server can't read the file, so can't send it.
    server_exec(site, "chmod 000 '%s/unreadable.txt'" % site["root"])
    try:
        (site["store"] / "testsite").unlink()
        res = run_sitecopy(site, ["--fetch", "testsite"])
        assert res.returncode != 0, res.stdout + res.stderr
        assert "Failed to fetch" in res.stdout, res.stdout
        # The stored state isn't written.
        assert not (site["store"] / "testsite").exists()
    finally:
        server_exec(site, "chmod 644 '%s/unreadable.txt'" % site["root"])

def test_fetch_many_directories(site):
    # A directory on the server holding more subdirectories, each with
    # a file, than the fetch's directory stack initially holds (it
    # used to be a fixed size, silently skipping the rest).
    count = 1030
    res = run_sitecopy(site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    server_exec(site, "cd '%s' && for i in $(seq %d); do mkdir d$i "
                "&& echo x > d$i/f; done && chown -R --reference=. ."
                % (site["root"], count))

    res = run_sitecopy(site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert len(stored_items(site)) == 2 * count

# -- Updates ---------------------------------------------------------------

@pytest.mark.site_lines("nooverwrite")
def test_nooverwrite_failed_upload(site):
    setup_site(site, {"a.txt": "A\n"})
    path = site["local"] / "a.txt"
    path.write_text("A, changed\n")
    # The upload fails, since sitecopy can't read the local file,
    # after the remote file has been deleted.
    path.chmod(0)
    try:
        res = run_sitecopy(site, ["--update", "testsite"])
        assert res.returncode != 0, res.stdout + res.stderr
        assert "a.txt" not in remote_tree(site)
    finally:
        path.chmod(0o644)

    # Once the file can be read, the next update uploads it.
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert remote_tree(site)["a.txt"] == md5(b"A, changed\n")

@pytest.mark.site_lines("tempupload")
def test_tempupload_name_clash(site):
    setup_site(site, {".in.page.txt": "A real file\n"})
    write_tree(site["local"], {"page.txt": "Page\n"})
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    remote = remote_tree(site)
    assert remote.get(".in.page.txt") == md5(b"A real file\n"), remote
    assert remote.get("page.txt") == md5(b"Page\n"), remote


# -- Update progress ------------------------------------------------------

PERCENT = re.compile(r"\((\d+)% finished\)")

@pytest.mark.site_lines("checkmoved", "nooverwrite")
def test_update_progress_never_exceeds_100(site):
    # Debian bug #932161: a moved file and the pre-upload delete of
    # nooverwrite mode advance the update progress without being
    # counted in upload_total, which covers only changed and new
    # files, so the reported percentage exceeded 100%.
    res = run_sitecopy(site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    # Three equal-sized new files: 33%, 67%, 100%.
    for name, fill in (("a.bin", b"a"), ("b.bin", b"b"), ("c.bin", b"c")):
        (site["local"] / name).write_bytes(fill * 30000)
    res = run_sitecopy(site, ["--update", "-o", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert [int(p) for p in PERCENT.findall(res.stdout)] == [33, 67, 100], \
        res.stdout

    # A cross-directory move of a.bin and a changed b.bin: the move and
    # the nooverwrite pre-upload delete must not push the percentage
    # above 100%.
    (site["local"] / "sub").mkdir()
    (site["local"] / "a.bin").rename(site["local"] / "sub" / "a.bin")
    (site["local"] / "b.bin").write_bytes(b"B" * 31000)
    res = run_sitecopy(site, ["--update", "-o", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Moving a.bin->sub/a.bin: done." in res.stdout, res.stdout
    assert "Deleting b.bin: done." in res.stdout, res.stdout
    assert "Uploading b.bin:" in res.stdout, res.stdout
    assert [int(p) for p in PERCENT.findall(res.stdout)] == [100], res.stdout

    assert_no_update(site)

# -- FTP control connection broken during a transfer command --------------

def data_commands(commands):
    """Return the commands which set up or use a data connection."""
    return [cmd.split()[0] for cmd in commands
            if cmd.split()[0] in ("PASV", "EPSV", "PORT", "STOR", "LIST")]

@pytest.mark.parametrize("lines, setup", [
    ((), "PASV"),
    (("ftp nopasv",), "PORT"),
    (("ftp usecwd",), "PASV"),
], ids=["passive", "active", "usecwd"])
def test_ftp_upload_retry_reopens_data_connection(ftp_site, lines, setup):
    # The control connection is lost (here closed by the server; a
    # timeout is handled the same way) before the reply to STOR.
    # sitecopy reconnected, logged in and sent STOR again, without
    # first sending a passive or PORT command and opening a new data
    # connection, so the server refused it: "425 No data connection".
    # With "ftp usecwd" the working directory was not restored either,
    # so the file name in the repeated STOR named the wrong file.
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write("".join("  %s\n" % line for line in lines))
    res = run_sitecopy(ftp_site, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    (ftp_site["local"] / "sub").mkdir()
    (ftp_site["local"] / "sub" / "a.txt").write_text("Some content\n")

    server = ftp_site["server"]
    server.dropping.append("STOR")
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert server.uploads == {"/sub/a.txt": b"Some content\n"}
    assert server.commands.count("USER test") == 2, server.commands
    assert data_commands(server.commands) == [setup, "STOR"] * 2, \
        server.commands

def test_ftp_fetch_retry_reopens_data_connection(ftp_site):
    # As above, for the LIST of a fetch.
    server = ftp_site["server"]
    server.dropping.append("LIST")
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "File: index.html - size 15360" in res.stdout, res.stdout
    assert server.commands.count("USER test") == 2, server.commands
    assert data_commands(server.commands) == ["PASV", "LIST"] * 2, \
        server.commands

# -- Progress of an ASCII-mode FTP upload ---------------------------------

def upload_ascii(ftp_site, content):
    """Upload a file "file.txt" of the given content in ASCII mode to
    the scripted FTP server, and return the number of progress dots
    printed and the data the server received."""
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write('  ascii "*.txt"\n')
    res = run_sitecopy(ftp_site, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    (ftp_site["local"] / "file.txt").write_bytes(content)
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    # Progress is shown as "Uploading file.txt: [....] done."
    m = re.search(r"Uploading file\.txt: \[(\.*)\]", res.stdout)
    assert m, res.stdout
    return len(m.group(1)), ftp_site["server"].uploads.get("/file.txt")

# Progress is reported each time the count passes another 4096 bytes,
# so counting bytes read from the file there are at most size / 4096
# reports.
@pytest.mark.parametrize("content", [
    pytest.param(b"\n" * 40000, id="empty-lines"),
    pytest.param(b"a\n" * 20000, id="short-lines"),
    pytest.param(b"ab\r\n" * 10000, id="crlf-lines"),
])
def test_ascii_upload_progress_count(ftp_site, content):
    # The progress of an ASCII-mode upload counted each line ending in
    # a bare LF as three bytes more than it occupies in the file, so
    # the progress reached the size of the file long before it had
    # been sent (#77).
    dots, sent = upload_ascii(ftp_site, content)
    assert sent == content.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    assert 1 <= dots <= len(content) // 4096, dots

def test_ascii_upload_progress_no_newline(ftp_site):
    # A line with no newline, one longer than the buffer or the last
    # line of a file which doesn't end in one, was counted using a NULL
    # pointer, making the count negative so that no further progress
    # was reported for the file (#77).
    content = b"x" * 100000
    dots, sent = upload_ascii(ftp_site, content)
    assert sent == content
    assert len(content) // (4096 + 8192) <= dots <= len(content) // 4096, dots

# -- Authentication prompts -----------------------------------------------

class _Unauthorized(http.server.BaseHTTPRequestHandler):
    """Refuse every request with 401, recording the Authorization
    header (or None) of each."""
    def _refuse(self):
        self.server.auths.append(self.headers.get("Authorization"))
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="test"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_PROPFIND = do_OPTIONS = do_HEAD = _refuse

    def log_message(self, *args):
        pass

@pytest.fixture
def unauthorized_dav(tmp_path):
    """A WebDAV site with no password configured, on an HTTP server
    which refuses every request with 401."""
    server = http.server.HTTPServer(("127.0.0.1", 0), _Unauthorized)
    server.auths = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    senv = make_sitecopy_env(tmp_path, f"""\
  port {server.server_address[1]}
  remote /dav/
  protocol dav
""")
    senv["rcfile"].write_text(senv["rcfile"].read_text().replace(
        "server localhost", "server 127.0.0.1"))
    senv["server"] = server
    yield senv
    server.shutdown()
    server.server_close()

def run_prompting(senv, args, input):
    """Run sitecopy with no controlling terminal, so that getpass()
    reads the password from standard input, failing the test if it
    does not exit within 30 seconds."""
    proc = subprocess.Popen(
        ["./sitecopy", "--rcfile", str(senv["rcfile"]),
         "--storepath", str(senv["store"])] + args,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(input, timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        pytest.fail("sitecopy kept prompting:\n" + out[-2000:])
    return proc.returncode, out + err

def test_auth_prompt_gives_up(unauthorized_dav):
    # Wrong credentials were prompted for again forever, and after the
    # first attempt only the password was asked for, so a mistyped
    # username could not be corrected.
    res = run_sitecopy(unauthorized_dav, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    status, output = run_prompting(unauthorized_dav,
                                   ["--fetch", "testsite"],
                                   "user\npass\n" * 10)
    assert status != 0, output
    assert output.count("Username:") == 3, output
    auths = [a for a in unauthorized_dav["server"].auths if a]
    assert len(auths) == 3, unauthorized_dav["server"].auths

def test_auth_prompt_eof(unauthorized_dav):
    # End of input at the password prompt gave an empty password,
    # which was sent, and the prompt repeated forever.
    res = run_sitecopy(unauthorized_dav, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    status, output = run_prompting(unauthorized_dav,
                                   ["--fetch", "testsite"], "user\n")
    assert status != 0, output
    assert "Authentication aborted!" in output, output
    assert not any(unauthorized_dav["server"].auths), \
        unauthorized_dav["server"].auths

def test_auth_prompt_interrupt(unauthorized_dav):
    # Ctrl-C at the password prompt made getpass() return an empty
    # password, which was sent, and the prompt repeated forever.
    res = run_sitecopy(unauthorized_dav, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    proc = subprocess.Popen(
        ["./sitecopy", "--rcfile", str(unauthorized_dav["rcfile"]),
         "--storepath", str(unauthorized_dav["store"]),
         "--fetch", "testsite"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True)
    os.set_blocking(proc.stdout.fileno(), False)
    proc.stdin.write(b"user\n")
    proc.stdin.flush()
    output = b""
    deadline = time.monotonic() + 30
    while b"Password:" not in output and time.monotonic() < deadline:
        select.select([proc.stdout], [], [], 1)
        output += proc.stdout.read() or b""
    assert b"Password:" in output, output
    # The prompt is printed before getpass() starts to read, so a
    # signal may arrive before the read and not interrupt it; send it
    # again until sitecopy exits.
    for _ in range(30):
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=1)
            break
        except subprocess.TimeoutExpired:
            pass
    else:
        proc.kill()
        pytest.fail("sitecopy kept prompting after SIGINT")
    os.set_blocking(proc.stdout.fileno(), True)
    output += proc.stdout.read()
    proc.stdin.close()
    assert proc.returncode != 0, output
    assert output.count(b"Password:") == 1, output
    assert not any(unauthorized_dav["server"].auths), \
        unauthorized_dav["server"].auths
