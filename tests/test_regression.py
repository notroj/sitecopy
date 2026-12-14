"""Regression tests for specific bugs.  Tests using the site fixture
are each run once against vsftpd in its default configuration (plus
any rcfile lines the test needs), rather than across every combination
of rcfile options; tests using the sitecopy_env fixture need no server.

Tests for bugs which are not fixed yet are strict xfails: fixing the
bug turns the test into a pass, which then must be recorded by
removing the xfail marker."""

import fcntl
import os
import pty
import re
import resource
import select
import signal
import struct
import subprocess
import termios
import time

import pytest

from common import *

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

def run_on_terminal(site, args, env, columns=100):
    """Run sitecopy with its standard output on a terminal of the
    given width, returning the exit status and the output."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ,
                struct.pack("HHHH", 24, columns, 0, 0))
    proc = subprocess.Popen(["./sitecopy", "--rcfile", str(site["rcfile"]),
                             "--storepath", str(site["store"])] + args,
                            stdin=subprocess.DEVNULL, stdout=slave,
                            stderr=slave, env=dict(os.environ, **env))
    os.close(slave)
    output = b""
    while True:
        try:
            data = os.read(master, 4096)
        except OSError:
            # EIO: the terminal has been closed.
            break
        if not data:
            break
        output += data
    os.close(master)
    return proc.wait(), output.decode("utf-8")

@pytest.mark.parametrize("lang, columns, bar", [
    ("C.UTF-8", 100, "\u25b1"),
    ("C", 100, "[\x1b[32m"),
    ("C.UTF-8", 40, None),
], ids=["utf8", "ascii", "narrow"])
def test_update_progress_bar(site, lang, columns, bar):
    # On a terminal, the progress of an upload is shown by a bar
    # redrawn in place, which is erased once the upload is complete;
    # the bar is left out if the terminal is too narrow for it.
    res = run_sitecopy(site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    (site["local"] / "big.bin").write_bytes(b"x" * 300000)
    status, output = run_on_terminal(
        site, ["--update", "testsite"],
        {"TERM": "xterm", "LC_ALL": lang, "NO_COLOR": ""}, columns)
    assert status == 0, output
    if bar:
        assert bar in output, repr(output)
        assert re.search(r" +\d+%\x1b\[K", output), repr(output)
    else:
        assert "\u25b1" not in output, repr(output)
        assert "%\x1b[K" in output, repr(output)
    assert "\r\x1b[KUploading big.bin: done.\r\n" in output, repr(output)
    assert "[." not in output, repr(output)
    # A line which is redrawn never reaches the last column of the
    # terminal.
    for line in output.split("\r"):
        if line.endswith("\x1b[K"):
            plain = re.sub(r"\x1b\[[0-9;]*[mK]", "", line)
            assert len(plain) < columns, repr(line)

    assert_no_update(site)

def test_update_progress_bar_long_name(site):
    # A name too long for the line is cut short at its start while
    # the bar is drawn, and shown in full once the upload is complete,
    # however long it is.
    res = run_sitecopy(site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    name = "/".join("dir%d-" % n + "x" * 200 for n in range(6)) \
        + "/the-end.bin"
    (site["local"] / name).parent.mkdir(parents=True)
    (site["local"] / name).write_bytes(b"x" * 300000)
    status, output = run_on_terminal(
        site, ["--update", "testsite"],
        {"TERM": "xterm", "LC_ALL": "C.UTF-8", "NO_COLOR": "1"}, 60)
    assert status == 0, output
    lines = [line for line in output.split("\r")
             if "\u25b0" in line or "\u25b1" in line]
    assert lines, repr(output)
    for line in lines:
        assert re.match(r"\.\.\.x+/the-end\.bin: [\u25b0\u25b1]", line), \
            repr(line)
        assert len(line.replace("\x1b[K", "")) < 60, repr(line)
    assert "\r\x1b[KUploading %s: done.\r\n" % name in output, repr(output)

def test_update_progress_dots_on_small_terminal(site):
    # A terminal under 20 columns wide is too small for the bar, so
    # progress is shown by a row of dots, as it is when the output is
    # not a terminal.
    res = run_sitecopy(site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    (site["local"] / "big.bin").write_bytes(b"x" * 300000)
    status, output = run_on_terminal(
        site, ["--update", "testsite"],
        {"TERM": "xterm", "LC_ALL": "C.UTF-8", "NO_COLOR": ""}, 19)
    assert status == 0, output
    assert re.search(r"^Uploading big\.bin: \[\.+\] done\.\r$", output,
                     re.M), repr(output)
    assert "\x1b" not in output, repr(output)

def test_update_progress_dots_when_not_terminal(site):
    # When the output is not a terminal, progress is shown by a row
    # of dots, and no escape sequences are used.
    res = run_sitecopy(site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    (site["local"] / "big.bin").write_bytes(b"x" * 300000)
    res = run_sitecopy(site, ["--update", "testsite"],
                       env=dict(os.environ, TERM="xterm"))
    assert res.returncode == 0, res.stdout + res.stderr
    assert re.search(r"^Uploading big\.bin: \[\.+\] done\.$", res.stdout,
                     re.M), res.stdout
    assert "\x1b" not in res.stdout and "\r" not in res.stdout, res.stdout
