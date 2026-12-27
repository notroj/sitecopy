"""Regression tests for specific bugs.  Tests using the site fixture
are each run once against vsftpd in its default configuration (plus
any rcfile lines the test needs), rather than across every combination
of rcfile options; tests using the sitecopy_env fixture need no server.

Tests for bugs which are not fixed yet are strict xfails: fixing the
bug turns the test into a pass, which then must be recorded by
removing the xfail marker."""

import base64
import fcntl
import http.server
import locale
import os
import pty
import re
import resource
import select
import signal
import struct
import subprocess
import termios
import threading
import time
import unicodedata

import pytest

from common import *
from conftest import make_sitecopy_env
from ftpserver import REMOTE_FILES

pytestmark = [pytest.mark.protocol("ftp"), pytest.mark.default_config]

def planned_update(env, tree, change):
    """Mark the given tree as updated for the site, with no server
    needed, call change(local) to change the local files, and return
    the operations which an update would then make, in order, as
    shown by --dry-run: e.g. "Deleting a.txt"."""
    write_tree(env["local"], tree)
    res = run_sitecopy(env, ["--catchup", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    change(env["local"])
    res = run_sitecopy(env, ["--dry-run", "--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    return [line.split(": ")[0] for line in res.stdout.splitlines()
            if re.match("(Creating|Deleting|Moving|Uploading) ", line)]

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


# -- Order of the operations of an update ---------------------------------

# A temporary name, as shown for a file moved by way of one.
TEMP = r"\.in\.%s\.[0-9a-f]{8}"

ORDER_TREE = {
    "keep.txt": "Kept\n",
    "foo/": None,
    "foo/a.txt": "File a in foo\n",
    "foo/sub/": None,
    "foo/sub/b.txt": "File b in foo/sub, longer\n",
    "bar": "The file bar, longer still\n",
    "zzz": "The file zzz\n",
}

def test_update_order(sitecopy_env):
    # Where no operation needs another, files are deleted, then
    # directories created, files moved, files uploaded, and directories
    # removed.
    def change(local):
        (local / "bar").unlink()
        shutil.rmtree(local / "foo/sub")
        write_tree(local, {"new/": None, "new/n.txt": "New\n"})
        (local / "foo/a.txt").rename(local / "new/a.txt")
        (local / "keep.txt").write_text("Kept, and changed\n")

    add_site_lines(sitecopy_env, "checkmoved")
    assert planned_update(sitecopy_env, ORDER_TREE, change) == [
        "Deleting foo/sub/b.txt", "Deleting bar", "Creating new/",
        "Moving foo/a.txt->new/a.txt", "Uploading new/n.txt",
        "Uploading keep.txt", "Deleting foo/sub/"]

def test_update_order_file_replaces_directory(sitecopy_env):
    # A directory replaced by a file is removed before the file is
    # uploaded, rather than after every upload (#46).
    def change(local):
        shutil.rmtree(local / "foo")
        (local / "foo").write_text("Now a file\n")
        (local / "new.txt").write_text("New\n")

    ops = planned_update(sitecopy_env, ORDER_TREE, change)
    assert sorted(ops[:2]) == ["Deleting foo/a.txt", "Deleting foo/sub/b.txt"]
    assert ops[2:] == ["Uploading new.txt", "Deleting foo/sub/",
                       "Deleting foo/", "Uploading foo"]

def test_update_order_directory_replaces_file(sitecopy_env):
    # A file replaced by a directory is deleted before the directory
    # is created (#46).
    def change(local):
        (local / "bar").unlink()
        write_tree(local, {"bar/": None, "bar/c.txt": "File c\n"})

    assert planned_update(sitecopy_env, ORDER_TREE, change) == [
        "Deleting bar", "Creating bar/", "Uploading bar/c.txt"]

def test_update_order_swapped_names(sitecopy_env):
    # Two files which swap names are moved by way of a temporary name,
    # rather than one being moved over the other (#66).
    def change(local):
        (local / "bar").rename(local / "tmp")
        (local / "zzz").rename(local / "bar")
        (local / "tmp").rename(local / "zzz")

    add_site_lines(sitecopy_env, "state checksum", "checkmoved renames")
    ops = planned_update(sitecopy_env, ORDER_TREE, change)
    assert len(ops) == 3, ops
    first, last = (("bar", "zzz") if ops[0].startswith("Moving bar")
                   else ("zzz", "bar"))
    temp = TEMP % first
    assert re.fullmatch("Moving %s->%s" % (first, temp), ops[0]), ops
    assert ops[1] == "Moving %s->%s" % (last, first), ops
    assert re.fullmatch("Moving %s->%s" % (temp, last), ops[2]), ops

def test_update_order_file_moved_into_its_directory(sitecopy_env):
    # The file bar becomes bar/bar: it is moved out of the way of the
    # directory, to a temporary name, then into the directory.
    def change(local):
        (local / "bar").rename(local / "tmp")
        (local / "bar").mkdir()
        (local / "tmp").rename(local / "bar/bar")

    add_site_lines(sitecopy_env, "checkmoved")
    ops = planned_update(sitecopy_env, ORDER_TREE, change)
    temp = TEMP % "bar"
    assert len(ops) == 3, ops
    assert re.fullmatch("Moving bar->" + temp, ops[0]), ops
    assert ops[1] == "Creating bar/", ops
    assert re.fullmatch("Moving %s->bar/bar" % temp, ops[2]), ops

def test_update_order_file_replaces_its_directory(sitecopy_env):
    # The file foo/sub/b.txt becomes foo: its temporary name is in the
    # nearest directory which is not removed, here the site's root.
    def change(local):
        (local / "foo/sub/b.txt").rename(local / "tmp")
        shutil.rmtree(local / "foo")
        (local / "tmp").rename(local / "foo")

    add_site_lines(sitecopy_env, "state checksum", "checkmoved renames")
    ops = planned_update(sitecopy_env, ORDER_TREE, change)
    temp = TEMP % re.escape("b.txt")
    assert len(ops) == 5, ops
    assert ops[0] == "Deleting foo/a.txt", ops
    assert re.fullmatch("Moving foo/sub/b.txt->" + temp, ops[1]), ops
    assert ops[2:4] == ["Deleting foo/sub/", "Deleting foo/"], ops
    assert re.fullmatch("Moving %s->foo" % temp, ops[4]), ops

def test_update_swap_interrupted(ftp_site):
    # If an update stops after a file was moved to its temporary name,
    # the stored state records the file under that name, so that the
    # next update completes the move rather than losing track of the
    # file (#66).
    server = ftp_site["server"]
    local = ftp_site["local"]
    add_site_lines(ftp_site, "state checksum", "checkmoved renames")
    write_tree(local, {"aaa.txt": "aaa\n", "zzz.txt": "zzz, longer\n"})
    res = run_sitecopy(ftp_site, ["--catchup", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    (local / "aaa.txt").rename(local / "tmp")
    (local / "zzz.txt").rename(local / "aaa.txt")
    (local / "tmp").rename(local / "zzz.txt")

    # Only the move to the temporary name succeeds; the move which
    # needs the other, failed move is not attempted.
    server.failing.update({"RNTO /AAA.TXT": "550 Rename failed.",
                           "RNTO /ZZZ.TXT": "550 Rename failed."})
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 1, res.stdout + res.stderr
    renames = [cmd for cmd in server.commands if cmd.startswith("RNTO ")]
    assert len(renames) == 2, server.commands
    assert re.fullmatch("RNTO /" + TEMP % r"(aaa|zzz)\.txt", renames[0])
    temp = renames[0][len("RNTO /"):]
    assert temp in stored_items(ftp_site)

    server.failing.clear()
    server.commands.clear()
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "RNFR /" + temp in server.commands, server.commands
    assert {cmd for cmd in server.commands if cmd.startswith("RNTO ")} \
        == {"RNTO /aaa.txt", "RNTO /zzz.txt"}, server.commands
    assert not any(cmd.startswith(("STOR", "DELE"))
                   for cmd in server.commands), server.commands
    assert_no_update(ftp_site)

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

def test_password_command_rejected(unauthorized_dav, tmp_path):
    # A password from password-command which the server rejects is not
    # tried again, and only the missing username is prompted for (#8).
    log = tmp_path / "runs"
    with open(unauthorized_dav["rcfile"], "a") as fp:
        fp.write(f'  password-command "echo run >> {log}; echo secret"\n')
    res = run_sitecopy(unauthorized_dav, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    status, output = run_prompting(unauthorized_dav,
                                   ["--fetch", "testsite"], "user\n" * 10)
    assert status != 0, output
    assert output.count("Username:") == 1, output
    assert "Password:" not in output, output
    assert log.read_text() == "run\n"
    auths = [a for a in unauthorized_dav["server"].auths if a]
    assert auths == ["Basic " + base64.b64encode(b"user:secret").decode()]

def test_password_command_dav_username(unauthorized_dav):
    # A username given in the rcfile without a password was ignored
    # for WebDAV, and prompted for; with password-command, nothing is
    # prompted for (#8).
    with open(unauthorized_dav["rcfile"], "a") as fp:
        fp.write('  username user\n  password-command "echo secret"\n')
    res = run_sitecopy(unauthorized_dav, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    status, output = run_prompting(unauthorized_dav,
                                   ["--fetch", "testsite"], "other\n")
    assert status != 0, output
    assert "Authentication required" not in output, output
    assert "Username:" not in output, output
    auths = [a for a in unauthorized_dav["server"].auths if a]
    assert auths == ["Basic " + base64.b64encode(b"user:secret").decode()]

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

def run_on_terminal(site, args, env, columns=100, answers=()):
    """Run sitecopy with its standard input and output on a terminal
    of the given width, returning the exit status and the output.  If
    answers are given, the terminal is made the controlling terminal
    (from which passwords are read), and for each (prompt, reply) pair
    in turn, reply is typed once the output ends with prompt."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ,
                struct.pack("HHHH", 24, columns, 0, 0))

    def controlling_terminal():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    answers = list(answers)
    cmd, header = sitecopy_command(site, args)
    proc = subprocess.Popen(cmd, stdin=slave if answers else subprocess.DEVNULL,
                            stdout=slave, stderr=slave,
                            preexec_fn=controlling_terminal if answers
                            else None,
                            env=dict(os.environ, **env))
    os.close(slave)
    output = b""
    while select.select([master], [], [], 60)[0]:
        try:
            data = os.read(master, 4096)
        except OSError:
            # EIO: the terminal has been closed.
            break
        if not data:
            break
        output += data
        if answers and output.rstrip().endswith(answers[0][0].encode()):
            os.write(master, answers.pop(0)[1].encode())
    os.close(master)
    status = proc.wait(timeout=60)
    output = output.decode("utf-8")
    log_sitecopy_result(header, "---- exit status %d\n---- terminal:\n%s\n"
                        % (status, output))
    assert not answers, "not prompted for %r: %r" % (answers, output)
    return status, output

def utf8_supported():
    """Return whether sitecopy can draw a bar in UTF-8: the C.UTF-8
    locale must exist, and sitecopy be built with nl_langinfo."""
    try:
        locale.setlocale(locale.LC_CTYPE, "C.UTF-8")
    except locale.Error:
        return False
    finally:
        locale.setlocale(locale.LC_CTYPE, "")
    with open("config.h") as fp:
        return "#define HAVE_NL_LANGINFO 1" in fp.read()

needs_utf8 = pytest.mark.skipif(not utf8_supported(),
                                reason="no UTF-8 support for the bar")

@pytest.mark.parametrize("lang, columns, bar", [
    pytest.param("C.UTF-8", 100, "\u25b1", marks=needs_utf8),
    ("C", 100, "[\x1b[32m"),
    ("C", 40, None),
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
        assert "\u25b1" not in output and "[\x1b" not in output, \
            repr(output)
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

@needs_utf8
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

# -- Debian #655527, #474929: other output lands mid-line -----------------

class AuthOnPutHandler(http.server.BaseHTTPRequestHandler):
    """A WebDAV server, just enough for an update, which asks for
    authentication for each PUT without credentials."""

    def log_message(self, *args):
        pass

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self.command == "PUT" and not self.headers.get("Authorization"):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="test"')
        else:
            self.send_response(201 if self.command in ("PUT", "MKCOL")
                               else 200)
        self.send_header("DAV", "1")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_OPTIONS = do_PUT = do_MKCOL = do_DELETE = _reply

@pytest.mark.parametrize("term", ["dumb", "xterm"])
def test_update_prompt_not_mid_line(tmp_path, term):
    # A prompt for credentials during an upload was printed after the
    # start of the line for the file ("Uploading a.txt: [..]Authentic
    # ation required..."), and the result after the prompt ("Retrying:
    # [..] done.").  With a bar, the bar was left above the prompt.
    # The prompt now goes on lines of its own, and the line for the
    # file is printed again before the result.
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                             AuthOnPutHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        senv = make_sitecopy_env(tmp_path, f"""\
  port {server.server_port}
  remote /site/
  protocol webdav
""")
        senv["rcfile"].write_text(senv["rcfile"].read_text().replace(
            "server localhost", "server 127.0.0.1"))
        res = run_sitecopy(senv, ["--initialize", "testsite"])
        assert res.returncode == 0, res.stdout + res.stderr
        (senv["local"] / "a.txt").write_text("Some content\n")

        status, output = run_on_terminal(
            senv, ["--update", "testsite"],
            {"TERM": term, "LC_ALL": "C.UTF-8", "NO_COLOR": "1"}, 80,
            answers=[("Username:", "test\n"), ("Password:", "secret\n")])
    finally:
        server.shutdown()

    assert status == 0, output
    # What is left on the terminal of the line with the prompt, after
    # any carriage return and erasure, is the prompt alone.
    lines = output.replace("\x1b[K", "").split("\r\n")
    prompt = [line for line in lines if "Authentication required" in line]
    assert len(prompt) == 1, repr(output)
    assert prompt[0].split("\r")[-1].startswith("Authentication required"), \
        repr(output)
    assert "Retrying" not in output, repr(output)
    if term == "dumb":
        assert "\x1b" not in output, repr(output)
        assert re.search(r"\r\nUploading a\.txt: \[\.*\r\nAuthentication",
                         output), repr(output)
        assert re.search(r"\r\nUploading a\.txt: \[\.*\] done\.\r\n",
                         output), repr(output)
    else:
        # The bar is erased before the prompt.
        assert re.search(r"\x1b\[K\r\x1b\[KAuthentication", output), \
            repr(output)
        assert "\r\x1b[KUploading a.txt: done.\r\n" in output, repr(output)

# -- Drawing the label of the bar -----------------------------------------

def bar_lines(output):
    """Return the lines of the bar as drawn, without escape sequences."""
    return [re.sub(r"\x1b\[[0-9;]*[mK]", "", line)
            for line in output.split("\r") if line.endswith("\x1b[K")]

def display_width(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in text)

@needs_utf8
def test_update_progress_bar_wide_name(ftp_site):
    # The width of the label was counted using the width of the
    # character before each one, the first counted with an
    # uninitialised width, so a label with wide characters was cut
    # shorter than it needed to be.
    res = run_sitecopy(ftp_site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    name = "ab" * 10 + "\u6f22" * 30 + "b.bin"
    (ftp_site["local"] / name).write_bytes(b"x" * 100000)
    status, output = run_on_terminal(
        ftp_site, ["--update", "testsite"],
        {"TERM": "xterm", "LC_ALL": "C.UTF-8", "NO_COLOR": "1"}, 50)
    assert status == 0, output
    lines = [line for line in bar_lines(output) if "\u25b1" in line]
    assert lines, repr(output)
    for line in lines:
        assert line.startswith("..."), repr(line)
        assert display_width(line) < 50, repr(line)
        # Of the 49 columns used, 26 are for the bar and 5 for the
        # percentage, leaving 18 for the label, or 17 if the next
        # character is a wide one.
        label = re.split("[\u25b0\u25b1]", line)[0]
        assert display_width(label) in (17, 18), repr(line)
    assert "\r\x1b[KUploading %s: done.\r\n" % name in output, repr(output)

def test_update_progress_bar_control_characters(ftp_site):
    # A newline or tab in the name of a file was written as it is in
    # the bar's label, so that the label spread over two lines, and
    # was not erased when redrawn.
    res = run_sitecopy(ftp_site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    name = "two\nlines\tand tab.bin"
    (ftp_site["local"] / name).write_bytes(b"x" * 100000)
    status, output = run_on_terminal(
        ftp_site, ["--update", "testsite"],
        {"TERM": "xterm", "LC_ALL": "C", "NO_COLOR": "1"}, 80)
    assert status == 0, output
    lines = bar_lines(output)
    assert lines, repr(output)
    for line in lines:
        assert "\n" not in line and "\t" not in line, repr(line)
    assert any("Uploading two?lines?and tab.bin: [" in line
               for line in lines), repr(output)

@pytest.mark.parametrize("value, bar", [
    ("12x", True),
    ("99999999999999999999", True),
    ("12", False),
])
def test_update_progress_columns_variable(ftp_site, value, bar):
    # If the terminal does not give its width, $COLUMNS is used, but
    # "12x" was taken as 12 columns and an out-of-range value was
    # undefined; anything but a number is now ignored, in favour of
    # 80 columns.  Below 20 columns dots are used rather than a bar.
    res = run_sitecopy(ftp_site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    (ftp_site["local"] / "big.bin").write_bytes(b"x" * 100000)
    status, output = run_on_terminal(
        ftp_site, ["--update", "testsite"],
        {"TERM": "xterm", "LC_ALL": "C", "NO_COLOR": "1",
         "COLUMNS": value}, 0)
    assert status == 0, output
    if bar:
        assert "\r\x1b[KUploading big.bin: done.\r\n" in output, repr(output)
    else:
        assert re.search(r"Uploading big\.bin: \[\.*\] done\.", output), \
            repr(output)
        assert "\x1b" not in output, repr(output)

# -- Site given as a URL ----------------------------------------------------

def test_url_site_relative_root(ftp_site):
    # For a site named by a URL whose path begins "/~/", relative to
    # the login directory, the first two characters of the directory
    # were dropped: ftp://host/~/foobar/ used "obar/".
    port = ftp_site["port"]
    ftp_site["rcfile"].write_text(f"""
site ftp://127.0.0.1:{port}/~/foobar/
  local {ftp_site["local"]}
  username test
  password test
""")
    res = run_sitecopy(ftp_site, ["--fetch", "127.0.0.1"])
    assert "LIST foobar/" in ftp_site["server"].commands, \
        res.stdout + res.stderr


def test_safe_mode_delete_changed_remote(ftp_site):
    # In safe mode, a file deleted locally used to be deleted on the
    # server even if someone else had changed it there since, which
    # safe mode refuses for an upload (#57).
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write("  safe\n")
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    # Both files are missing locally, and index.html has changed on
    # the server since the fetch.  The update would stop at index.html
    # without --keep-going.
    saved = REMOTE_FILES["index.html"]["mtime"]
    REMOTE_FILES["index.html"]["mtime"] = "20261219120000"
    try:
        server = ftp_site["server"]
        for _ in range(2):
            server.commands.clear()
            res = run_sitecopy(ftp_site, ["--keep-going", "--update",
                                          "testsite"])
            assert res.returncode == 1, res.stdout + res.stderr
            assert ("Remote file has been modified - not deleting"
                    in res.stdout), res.stdout
            assert "MDTM /index.html" in server.commands, server.commands
            assert "DELE /index.html" not in server.commands, server.commands
        # The unchanged file was deleted by the first update.
        res = run_sitecopy(ftp_site, ["--list", "testsite"])
        assert "2003.doc" not in res.stdout, res.stdout
    finally:
        REMOTE_FILES["index.html"]["mtime"] = saved

# -- Deleting WebDAV collections ------------------------------------------

class CollectionHandler(http.server.BaseHTTPRequestHandler):
    """Accept every request, recording the method and path of each, and
    answer PROPFIND with the server's `propfind', a status and body."""

    def log_message(self, *args):
        pass

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.server.requests.append((self.command, self.path))
        status, body = 200, b""
        if self.command in ("PUT", "MKCOL"):
            status = 201
        elif self.command == "PROPFIND":
            status, body = self.server.propfind
        self.send_response(status)
        self.send_header("DAV", "1")
        if body:
            self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_OPTIONS = do_PUT = do_MKCOL = do_DELETE = do_PROPFIND = _reply

def multistatus(*responses):
    """Return a 207 response to PROPFIND, listing the given hrefs, each
    with a resourcetype property, or with only an error if given as
    (href, status)."""
    body = '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:">'
    for resp in responses:
        if isinstance(resp, tuple):
            body += ("<D:response><D:href>%s</D:href><D:status>HTTP/1.1 %s"
                     "</D:status></D:response>" % resp)
        else:
            body += ("<D:response><D:href>%s</D:href><D:propstat><D:prop>"
                     "<D:resourcetype/></D:prop><D:status>HTTP/1.1 200 OK"
                     "</D:status></D:propstat></D:response>" % resp)
    return 207, (body + "</D:multistatus>").encode()

NOT_EMPTY = "Directory is not empty on the server"

@pytest.mark.parametrize("propfind, error", [
    pytest.param(multistatus("/site/a%20dir/"), None, id="empty"),
    # The server may escape the path differently, or leave out the
    # trailing slash.
    pytest.param(multistatus("/site/%61%20dir"), None, id="empty-escaped"),
    pytest.param(multistatus("/site/a%20dir/", "/site/a%20dir/x.txt"),
                 NOT_EMPTY, id="member"),
    pytest.param(multistatus("/site/a%20dir/",
                             ("/site/a%20dir/x.txt", "403 Forbidden")),
                 NOT_EMPTY, id="forbidden-member"),
    pytest.param(multistatus(), "Could not check that the directory is empty",
                 id="nothing-listed"),
    pytest.param((200, b""), "Could not check that the directory is empty",
                 id="not-multistatus"),
    pytest.param((403, b""), "403 Forbidden", id="forbidden"),
])
def test_dav_delete_directory_checks_empty(tmp_path, propfind, error):
    # DELETE on a WebDAV collection removes everything below it, so
    # deleting a directory removed any files on the server which
    # sitecopy didn't know about (#48).  It must only be sent if the
    # server lists the collection, and nothing in it.
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                             CollectionHandler)
    server.requests = []
    server.propfind = propfind
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        senv = make_sitecopy_env(tmp_path, f"""\
  port {server.server_port}
  remote /site/
  protocol webdav
""")
        senv["rcfile"].write_text(senv["rcfile"].read_text().replace(
            "server localhost", "server 127.0.0.1"))
        res = run_sitecopy(senv, ["--initialize", "testsite"])
        assert res.returncode == 0, res.stdout + res.stderr
        (senv["local"] / "a dir").mkdir()
        assert_update_success(senv)

        (senv["local"] / "a dir").rmdir()
        server.requests.clear()
        res = run_sitecopy(senv, ["--update", "testsite"])
    finally:
        server.shutdown()
        server.server_close()

    if error is None:
        assert res.returncode == 0, res.stdout + res.stderr
        assert ("DELETE", "/site/a%20dir/") in server.requests
        assert_no_update(senv)
    else:
        assert res.returncode == 1, res.stdout + res.stderr
        assert error in res.stdout, res.stdout
        assert "DELETE" not in [method for method, _ in server.requests]
