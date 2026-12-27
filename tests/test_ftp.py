"""Tests for sitecopy's FTP driver against a scripted FTP server.

Debian bug #496988: the initial `--fetch' of a site fails when any
file has a leading space in its name (e.g. " 2003.doc"), since the
unix-style LIST parser mishandles such lines.

These tests use the minimal scripted FTP server of ftpserver.py, by
way of the ftp_site fixture, so the whole fetch path is exercised
locally.
"""

import os

import pytest

from common import run_sitecopy
from ftpserver import HOST, REMOTE_FILES

def test_fetch_leading_space_filename(ftp_site):
    # The initial fetch of a site containing a file with a leading
    # space in its name (" 2003.doc") must succeed, and the file must
    # be recorded under its real name.  (#496988)
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "File: index.html - size 15360" in res.stdout
    assert "File:  2003.doc - size 2048" in res.stdout


def test_fetch_normal_filename(ftp_site):
    REMOTE_FILES.pop(" 2003.doc")
    try:
        res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
        assert res.returncode == 0, res.stdout + res.stderr
        assert "File: index.html - size 15360" in res.stdout
    finally:
        REMOTE_FILES[" 2003.doc"] = {"size": 2048, "mtime": "20030828220517"}


def test_long_netrc_password(ftp_site, tmp_path):
    # A password from ~/.netrc longer than the FE_LBUFSIZ (256 byte)
    # buffer used to be strcpy'd into it, overflowing the buffer and
    # corrupting the password sent.
    rcfile = ftp_site["rcfile"]
    rcfile.write_text(rcfile.read_text().replace("  password test\n", ""))
    password = "p" * 300
    netrc = tmp_path / ".netrc"
    netrc.write_text(f"machine {HOST} login test password {password}\n")
    os.chmod(netrc, 0o600)
    env = dict(os.environ, HOME=str(tmp_path))
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"], env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASS " + password in ftp_site["server"].commands


def set_password_command(site, command, extra=""):
    """Replace the password in the rcfile with the given shell command,
    plus any extra rcfile lines."""
    rcfile = site["rcfile"]
    rcfile.write_text(rcfile.read_text().replace(
        "  password test\n", f'  password-command "{command}"\n{extra}'))


@pytest.mark.parametrize("command", [
    "echo secret word",
    # Only the first line is used, however much follows it.
    "echo secret word; seq 100000",
], ids=["one-line", "many-lines"])
def test_password_command(ftp_site, tmp_path, command):
    # The password is that printed by the command, not that found in
    # ~/.netrc, and nothing is prompted for.  (#8)
    set_password_command(ftp_site, command)
    netrc = tmp_path / ".netrc"
    netrc.write_text(f"machine {HOST} login test password wrong\n")
    os.chmod(netrc, 0o600)
    env = dict(os.environ, HOME=str(tmp_path))
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"], env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASS secret word" in ftp_site["server"].commands
    assert "Authentication required" not in res.stdout
    assert "secret" not in res.stdout + res.stderr


def test_password_command_run_once(ftp_site, tmp_path):
    # The password is kept for logging in again after the connection
    # is dropped.
    log = tmp_path / "runs"
    set_password_command(ftp_site, f"echo run >> {log}; echo secret")
    server = ftp_site["server"]
    server.dropping = ["LIST"]
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert server.commands.count("PASS secret") == 2, server.commands
    assert log.read_text() == "run\n"


def test_password_overrides_command(ftp_site, tmp_path):
    log = tmp_path / "runs"
    set_password_command(ftp_site, f"echo run >> {log}; echo secret",
                         "  password test\n")
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASS test" in ftp_site["server"].commands
    assert not log.exists()


@pytest.mark.parametrize("command", ["echo secret; exit 1", "true"],
                         ids=["failure", "no-output"])
def test_password_command_fails(ftp_site, command):
    # Without a password from the command, no login is attempted.
    set_password_command(ftp_site, command)
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "Authentication aborted!" in res.stdout
    assert not any(cmd.startswith(("USER", "PASS"))
                   for cmd in ftp_site["server"].commands)


def test_fetch_active_mode(ftp_site):
    # A fetch using an active mode (PORT) data connection.
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write("  ftp nopasv\n")
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "File: index.html - size 15360" in res.stdout
    assert any(cmd.startswith("PORT 127,0,0,1,")
               for cmd in ftp_site["server"].commands)


def test_fetch_long_filename(ftp_site):
    # FTP commands were formatted into a 1024-byte buffer, so a
    # command for a long filename was silently truncated, naming a
    # different file.
    name = "long" * 300
    REMOTE_FILES[name] = {"size": 42, "mtime": "20030828220517"}
    try:
        res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
        assert res.returncode == 0, res.stdout + res.stderr
        assert "File: %s - size 42" % name in res.stdout
        assert "MDTM /" + name in ftp_site["server"].commands
    finally:
        del REMOTE_FILES[name]


def test_dirperms_failure(ftp_site):
    # A directory is created, but setting its permissions fails.  The
    # next update sets its permissions, and doesn't create it again.
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write("  permissions dir\n")
    (ftp_site["local"] / "dir").mkdir()
    res = run_sitecopy(ftp_site, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    server = ftp_site["server"]
    server.failing["SITE CHMOD"] = "550 Permission denied"
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "MKD /dir" in server.commands

    del server.failing["SITE CHMOD"]
    server.commands.clear()
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert not any(cmd.startswith("MKD") for cmd in server.commands)
    assert any(cmd.startswith("SITE CHMOD") for cmd in server.commands)


def test_fetch_large_file(ftp_site):
    # A file larger than 4GB must keep its size through the listing
    # parser and the stored state, rather than being truncated to a
    # 32-bit size.
    size = 5 * 1024 * 1024 * 1024 + 42
    REMOTE_FILES["big.iso"] = {"size": size, "mtime": "20030828220517"}
    try:
        res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
        assert res.returncode == 0, res.stdout + res.stderr
        assert "File: big.iso - size %d" % size in res.stdout, res.stdout
        state = (ftp_site["store"] / "testsite").read_text()
        assert "<size>%d</size>" % size in state, state
    finally:
        del REMOTE_FILES["big.iso"]


def test_fetch_skips_modtime_of_excluded(ftp_site):
    # MDTM must not be issued for a file which an exclude pattern
    # matches: the modification time is fetched for each file, so on a
    # large site that is thousands of needless round trips (#58).
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write('  exclude "*.doc"\n')
    res = run_sitecopy(ftp_site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "File: index.html - size 15360" in res.stdout, res.stdout
    assert "2003.doc" not in res.stdout, res.stdout

    commands = ftp_site["server"].commands
    assert any(cmd.startswith("MDTM") and "index.html" in cmd
               for cmd in commands), commands
    assert not any(cmd.startswith("MDTM") and "2003.doc" in cmd
                   for cmd in commands), commands


def test_safe_mode_unverified_upload_fails(ftp_site):
    # In safe mode the modification time of a file is retrieved after
    # it is uploaded.  If that fails, the file may not be on the
    # server under the name uploaded to (as with a server which
    # truncates long names, Debian bug #761056), so the update fails
    # rather than only giving a warning, and the file is uploaded
    # again by the next update.
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write("  safe\n")
    res = run_sitecopy(ftp_site, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    (ftp_site["local"] / "a.txt").write_text("A\n")

    server = ftp_site["server"]
    server.failing["MDTM"] = "550 No such file"
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "could not retrieve modification time" in res.stdout, res.stdout
    assert "550 No such file" in res.stdout, res.stdout
    assert server.uploads == {"/a.txt": b"A\n"}

    del server.failing["MDTM"]
    server.commands.clear()
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "STOR /a.txt" in server.commands, server.commands
    assert "MDTM /a.txt" in server.commands, server.commands

    server.commands.clear()
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert not any(cmd.startswith("STOR") for cmd in server.commands)


def test_usecwd_relative_names(ftp_site):
    # With "ftp usecwd", every command naming a file changes to its
    # directory and gives the name relative to it, not only STOR, MKD,
    # LIST and MDTM (#40, Debian bug #761056).  A file moved to
    # another directory is named by its absolute path in RNTO.  For a
    # file in the root directory, "CWD" was sent with no directory.
    with open(ftp_site["rcfile"], "a") as fp:
        fp.write("  ftp usecwd\n  permissions all\n"
                 "  state checksum\n  checkmoved renames\n")
    res = run_sitecopy(ftp_site, ["--init", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    local = ftp_site["local"]
    for name in ("sub", "sub/dir", "other"):
        (local / name).mkdir()
    for name in ("a", "b", "d"):
        (local / "sub" / (name + ".txt")).write_text(name.upper() + "\n")
    (local / "top.txt").write_text("Top\n")
    server = ftp_site["server"]
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    (local / "sub/a.txt").rename(local / "sub/c.txt")
    (local / "sub/b.txt").rename(local / "other/b.txt")
    (local / "sub/d.txt").unlink()
    (local / "sub/dir").rmdir()
    (local / "top.txt").unlink()
    server.commands.clear()
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    commands = server.commands
    for cmd in ("RNFR a.txt", "RNTO c.txt", "RNFR b.txt",
                "RNTO /other/b.txt", "DELE d.txt", "RMD dir"):
        assert cmd in commands, (cmd, commands)
        assert "CWD /sub" in commands[:commands.index(cmd)], commands
    # A file in the root directory is in "/".
    assert commands[commands.index("DELE top.txt") - 1] == "CWD /", commands

    # SITE CHMOD, after a change of permissions only.
    os.chmod(local / "sub/c.txt", 0o600)
    server.commands.clear()
    res = run_sitecopy(ftp_site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "SITE CHMOD 600 c.txt" in server.commands, server.commands

    # RETR, in synchronizing a file deleted locally.
    (local / "sub/c.txt").unlink()
    server.commands.clear()
    res = run_sitecopy(ftp_site, ["--synchronize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "RETR c.txt" in server.commands, server.commands
    assert (local / "sub/c.txt").read_text() == "A\n"
