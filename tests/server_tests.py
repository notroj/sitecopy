"""Tests run against each server, imported into test_dav.py and
test_vsftpd.py, which select the server with a protocol marker.  Each
test takes the site fixture and is run once per valid combination of
the rcfile option axes named by its axes marker (see siteconfig.py).
"""

import shutil
import time

import pytest

from common import *
from siteconfig import RELATIVE_ROOT

@pytest.mark.axes("delete", "overwrite", "safe", "tempupload", "lowercase")
def test_update_cycle(site):
    check_update_cycle(site)

# -- Moves --------------------------------------------------------------
#
# Each test is run with no move handling, with `checkmoved' and with
# `checkmoved renames', with and without `nodelete'.  A file moved to a different directory under
# the same name is moved on the server with either form of checkmoved,
# a file moved and renamed only with `checkmoved renames'; otherwise
# the file is deleted and uploaded again.  In every case the remote
# tree must end up matching the local tree.

MOVE_TREE = {
    "a.txt": "File a\n",
    "b.txt": "File b, which is longer\n",
    "old/": None,
    "old/c.txt": "File c, in a directory\n",
    "keep/": None,
    "keep/d.txt": "File d, staying put\n",
}

@pytest.mark.axes("state", "moves", "delete")
def test_move_into_new_dir(site):
    # A directory is created, then an existing file is moved into it:
    # the directory must be created on the server before the move.
    setup_site(site, MOVE_TREE)
    local = site["local"]
    (local / "new").mkdir()
    (local / "a.txt").rename(local / "new/a.txt")
    move_and_check(site, "a.txt", "new/a.txt", moves_detected(site))

@pytest.mark.axes("state", "moves", "delete")
def test_move_into_nested_new_dirs(site):
    setup_site(site, MOVE_TREE)
    local = site["local"]
    (local / "x/y/z").mkdir(parents=True)
    (local / "a.txt").rename(local / "x/y/z/a.txt")
    move_and_check(site, "a.txt", "x/y/z/a.txt", moves_detected(site))

@pytest.mark.axes("state", "moves", "delete")
def test_move_into_existing_dir(site):
    setup_site(site, MOVE_TREE)
    local = site["local"]
    (local / "b.txt").rename(local / "keep/b.txt")
    move_and_check(site, "b.txt", "keep/b.txt", moves_detected(site))

@pytest.mark.axes("state", "moves", "delete")
def test_move_and_rename_into_new_dir(site):
    setup_site(site, MOVE_TREE)
    local = site["local"]
    (local / "new").mkdir()
    (local / "a.txt").rename(local / "new/renamed.txt")
    move_and_check(site, "a.txt", "new/renamed.txt", renames_detected(site))

@pytest.mark.axes("state", "moves", "delete")
def test_move_out_of_removed_dir(site):
    # The only file in a directory is moved out of it and the
    # directory is removed: the move must happen before the directory
    # is deleted on the server.
    setup_site(site, MOVE_TREE)
    local = site["local"]
    (local / "old/c.txt").rename(local / "c.txt")
    (local / "old").rmdir()
    move_and_check(site, "old/c.txt", "c.txt", moves_detected(site))

# -- Deleting directories -------------------------------------------------

@pytest.mark.axes("delete")
def test_delete_directory_not_empty(site):
    # A directory deleted locally is not deleted from the server while
    # it has files there which sitecopy doesn't know about.  A DELETE
    # of a WebDAV collection used to remove those too (#48).
    setup_site(site, {"index.html": "Home\n", "dir/a.txt": "A\n",
                      "dir/sub dir/b.txt": "B\n", "other/c.txt": "C\n"})
    create_remote(site, "dir/sub dir/theirs.txt", "Theirs\n")
    shutil.rmtree(site["local"] / "dir")
    shutil.rmtree(site["local"] / "other")

    if "nodelete" in site["config"]:
        site["expected"]["dir/sub dir/theirs.txt"] = md5(b"Theirs\n")
        update_and_check(site)
        return

    for _ in range(2):
        res = run_sitecopy(site, ["--update", "testsite"])
        assert res.returncode == 1, res.stdout + res.stderr
        # The files sitecopy uploaded, and the directory with nothing
        # else in it, are deleted.
        assert remote_tree(site) == {
            "index.html": md5(b"Home\n"),
            "dir/": None,
            "dir/sub dir/": None,
            "dir/sub dir/theirs.txt": md5(b"Theirs\n"),
        }
        # The directories are not marked as deleted, so a later update
        # tries again.

    # Once the directory is empty, it is deleted.
    server_exec(site, "rm '%s/dir/sub dir/theirs.txt'" % site["root"])
# -- Name conflicts ---------------------------------------------------------
#
# Updates in which a name on the server is reused: by an item of
# another type, or by another file, when files are moved.  The
# operations must be done in an order in which each name is free
# before it is used again, whatever move handling is configured.

CONFLICT_TREE = {
    "keep.txt": "Kept\n",
    "foo/": None,
    "foo/a.txt": "File a in foo\n",
    "foo/sub/": None,
    "foo/sub/b.txt": "File b in foo/sub, longer\n",
    "bar": "The file bar, longer still\n",
}

def test_file_replaces_directory(site):
    # A directory is replaced by a file of the same name: the
    # directory must be removed before the file is uploaded (#46).
    setup_site(site, CONFLICT_TREE)
    local = site["local"]
    shutil.rmtree(local / "foo")
    (local / "foo").write_text("Now a file\n")
    update_and_check(site)

def test_directory_replaces_file(site):
    # A file is replaced by a directory of the same name: the file
    # must be deleted before the directory is created (#46).
    setup_site(site, CONFLICT_TREE)
    local = site["local"]
    (local / "bar").unlink()
    write_tree(local, {"bar/": None, "bar/c.txt": "File c\n",
                       "bar/deep/": None, "bar/deep/d.txt": "File d\n"})
    update_and_check(site)

@pytest.mark.axes("state", "moves")
def test_file_and_directory_exchange_names(site):
    # A file takes the name of a directory, and a directory that of
    # the file, with a file moved from the one directory to the other.
    setup_site(site, CONFLICT_TREE)
    local = site["local"]
    (local / "bar").rename(local / "tmp")
    (local / "bar").mkdir()
    (local / "foo/a.txt").rename(local / "bar/a.txt")
    shutil.rmtree(local / "foo")
    (local / "tmp").rename(local / "foo")
    update_and_check(site)

@pytest.mark.axes("state", "moves")
def test_file_moved_into_directory_of_its_name(site):
    # The file bar becomes bar/bar: the directory can't be created
    # until the file has gone, nor the file moved until it is.
    setup_site(site, CONFLICT_TREE)
    local = site["local"]
    (local / "bar").rename(local / "tmp")
    (local / "bar").mkdir()
    (local / "tmp").rename(local / "bar/bar")
    update_and_check(site)

@pytest.mark.axes("state", "moves")
def test_file_replaces_its_directory(site):
    # The file foo/sub/b.txt becomes foo: the directory can't be
    # removed until the file has left it, nor the file moved until
    # the directory has gone.
    setup_site(site, CONFLICT_TREE)
    local = site["local"]
    (local / "foo/sub/b.txt").rename(local / "tmp")
    shutil.rmtree(local / "foo")
    (local / "tmp").rename(local / "foo")
    update_and_check(site)

SWAP_TREE = {
    "aaa.txt": "aaa\n",
    "mmm.txt": "mmm, longer\n",
    "zzz.txt": "zzz, longer still\n",
    "d1/": None,
    "d1/f.txt": "f in d1\n",
    "d2/": None,
    "d2/f.txt": "f in d2, longer\n",
}

def assert_only_moves(site, res):
    """Check that an update of files renamed locally only moved files
    on the server, if the site detects renames."""
    if renames_detected(site):
        assert "Moving" in res.stdout, res.stdout
        assert "Uploading" not in res.stdout, res.stdout
        assert "Deleting" not in res.stdout, res.stdout

@pytest.mark.axes("state", "moves")
def test_swapped_names(site):
    # Two files swap names: whichever is moved first would overwrite
    # the other (#66).
    setup_site(site, SWAP_TREE)
    local = site["local"]
    (local / "aaa.txt").rename(local / "tmp")
    (local / "zzz.txt").rename(local / "aaa.txt")
    (local / "tmp").rename(local / "zzz.txt")
    assert_only_moves(site, update_and_check(site))

@pytest.mark.axes("state", "moves")
def test_rotated_names(site):
    # Three files rotate names (#66).
    setup_site(site, SWAP_TREE)
    local = site["local"]
    (local / "aaa.txt").rename(local / "tmp")
    (local / "mmm.txt").rename(local / "aaa.txt")
    (local / "zzz.txt").rename(local / "mmm.txt")
    (local / "tmp").rename(local / "zzz.txt")
    assert_only_moves(site, update_and_check(site))

@pytest.mark.axes("state", "moves")
def test_swapped_between_directories(site):
    # Two files of the same name swap directories, which `checkmoved'
    # detects without `renames'.
    setup_site(site, SWAP_TREE)
    local = site["local"]
    (local / "d1/f.txt").rename(local / "tmp")
    (local / "d2/f.txt").rename(local / "d1/f.txt")
    (local / "tmp").rename(local / "d2/f.txt")
    res = update_and_check(site)
    if moves_detected(site):
        assert "Moving" in res.stdout, res.stdout
        assert "Uploading" not in res.stdout, res.stdout

@pytest.mark.axes("state", "moves")
def test_renamed_in_sequence(site):
    # zzz.txt is deleted, mmm.txt takes its name, and aaa.txt the name
    # of mmm.txt: each move must wait for its new name to be free.
    for first, second, third in (("aaa.txt", "mmm.txt", "zzz.txt"),
                                 ("zzz.txt", "mmm.txt", "aaa.txt")):
        setup_site(site, SWAP_TREE)
        local = site["local"]
        (local / second).rename(local / third)
        (local / first).rename(local / second)
        res = update_and_check(site)
        if renames_detected(site):
            assert "Uploading" not in res.stdout, res.stdout
        # Start again from an empty site.
        for path in local.iterdir():
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        update_and_check(site)

@pytest.mark.axes("state", "moves")
def test_new_file_at_old_name(site):
    # A file is renamed, and a new file created under its old name.
    setup_site(site, SWAP_TREE)
    local = site["local"]
    (local / "aaa.txt").rename(local / "renamed.txt")
    (local / "aaa.txt").write_text("A new file, of another size\n")
    update_and_check(site)

@pytest.mark.site_lines("nodelete")
def test_nodelete_directory_replaces_file(site):
    # With nodelete, a file is still deleted if a directory replaces
    # it, as it is when a changed file replaces it.
    setup_site(site, CONFLICT_TREE)
    local = site["local"]
    (local / "bar").unlink()
    (local / "keep.txt").unlink()
    write_tree(local, {"bar/": None, "bar/c.txt": "File c\n"})
    update_and_check(site, gone=["bar"])
    assert "keep.txt" in remote_tree(site)

@pytest.mark.site_lines("nodelete")
def test_nodelete_file_replaces_directory(site):
    # With nodelete, a directory is kept on the server, so a file
    # can't replace it: the update fails, saying so, without changing
    # the directory, and with --keep-going makes the other changes.
    setup_site(site, CONFLICT_TREE)
    local = site["local"]
    before = remote_tree(site)
    shutil.rmtree(local / "foo")
    (local / "foo").write_text("Now a file\n")
    (local / "new.txt").write_text("New\n")
    for _ in range(2):
        res = run_sitecopy(site, ["--keep-going", "--update", "testsite"])
        assert res.returncode == 1, res.stdout + res.stderr
        assert "Uploading foo: " in res.stdout, res.stdout
        assert "kept on the server by nodelete" in res.stdout, res.stdout
        assert remote_tree(site) == dict(before, **{"new.txt": md5(b"New\n")})

def test_update_after_failed_operation(site):
    # A directory which already exists on the server can't be created.
    # The update stops there; with --keep-going it carries on, but
    # without the operations which need the directory.
    setup_site(site, {"keep.txt": "Kept\n"})
    create_remote(site, "there/other.txt", "Not in the site\n")
    local = site["local"]
    write_tree(local, {"there/": None, "there/in.txt": "In\n",
                       "there/sub/": None, "there/sub/s.txt": "Sub\n",
                       "new.txt": "New\n"})
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 1, res.stdout + res.stderr
    assert "Creating there/: failed" in res.stdout, res.stdout
    assert "new.txt" not in res.stdout, res.stdout
    assert "there/in.txt" not in res.stdout, res.stdout
    assert "there/sub" not in res.stdout, res.stdout
    assert set(remote_tree(site)) == {"keep.txt", "there/",
                                      "there/other.txt"}

    for _ in range(2):
        res = run_sitecopy(site, ["--keep-going", "--update", "testsite"])
        assert res.returncode == 1, res.stdout + res.stderr
        assert "Creating there/: failed" in res.stdout, res.stdout
        assert "there/in.txt" not in res.stdout, res.stdout
        assert "there/sub" not in res.stdout, res.stdout
        assert set(remote_tree(site)) == {"keep.txt", "new.txt", "there/",
                                          "there/other.txt"}

@pytest.mark.site_lines("lowercase", "state checksum", "checkmoved renames")
def test_lowercase_rename_changing_case(site):
    # A file renamed only in the case of its name has the same name
    # on the server with lowercase, so nothing is moved there.
    setup_site(site, {"File.TXT": "Mixed\n"})
    local = site["local"]
    (local / "File.TXT").rename(local / "FILE.txt")
    update_and_check(site)

# -- Safe mode ------------------------------------------------------------

@pytest.mark.axes("safe")
def test_remote_change(site):
    # A file changed on the server by someone else since it was
    # uploaded is not overwritten in safe mode, and is otherwise.
    setup_site(site, {"page.txt": "Original\n"})
    remote_before = remote_tree(site)["page.txt"]
    change_remote_later(site, "page.txt", "Changed on the server\n")
    changed = remote_tree(site)["page.txt"]
    assert changed != remote_before
    (site["local"] / "page.txt").write_text("Changed locally, again\n")

    res = run_sitecopy(site, ["--update", "testsite"])
    if "safe" in site["config"]:
        for _ in range(2):
            assert res.returncode == 1, res.stdout + res.stderr
            assert ("Remote file has been modified - not overwriting"
                    in res.stdout), res.stdout
            assert remote_tree(site)["page.txt"] == changed
            # The file is not marked as updated, so a later update
            # fails in the same way.
            res = run_sitecopy(site, ["--update", "testsite"])
    else:
        assert res.returncode == 0, res.stdout + res.stderr
        assert_trees_match(site)

@pytest.mark.axes("safe")
def test_remote_change_deleted(site):
    # A file changed on the server by someone else since it was
    # uploaded is not deleted in safe mode when deleted locally, and
    # is otherwise (#57).
    setup_site(site, {"page.txt": "Original\n", "other.txt": "Other\n"})
    change_remote_later(site, "page.txt", "Changed on the server\n")
    changed = remote_tree(site)["page.txt"]
    (site["local"] / "page.txt").unlink()
    (site["local"] / "other.txt").unlink()

    # The update would stop at a file which is not deleted without
    # --keep-going, whichever of the files comes first.
    update = ["--keep-going", "--update", "testsite"]
    res = run_sitecopy(site, update)
    if "safe" in site["config"]:
        for _ in range(2):
            assert res.returncode == 1, res.stdout + res.stderr
            assert ("Remote file has been modified - not deleting"
                    in res.stdout), res.stdout
            remote = remote_tree(site)
            assert remote["page.txt"] == changed
            # A file unchanged on the server is still deleted.
            assert "other.txt" not in remote
            # The file is not marked as deleted, so a later update
            # fails in the same way.
            res = run_sitecopy(site, update)
    else:
        assert res.returncode == 0, res.stdout + res.stderr
        assert_trees_match(site)

@pytest.mark.site_lines("safe")
def test_safe_unchanged_remote(site):
    # A file changed only locally is uploaded in safe mode, however
    # long after the last update.
    setup_site(site, {"page.txt": "Original\n"})
    time.sleep(2)
    (site["local"] / "page.txt").write_text("Changed locally\n")
    update_and_check(site)

def test_safe_enabled_later(site):
    # Files uploaded before safe mode was enabled have no recorded
    # server modification time, so are uploaded unconditionally.
    setup_site(site, {"a.txt": "A\n", "b.txt": "B\n"})
    add_site_lines(site, "safe")
    # Records the server time of a.txt, but not b.txt.
    (site["local"] / "a.txt").write_text("A, changed\n")
    update_and_check(site)

    # Make b.txt's time on the server later than a.txt's.
    change_remote_later(site, "b.txt", "B\n")
    (site["local"] / "b.txt").write_text("B, changed\n")
    update_and_check(site)

# -- Fetch --------------------------------------------------------------

FETCH_TREE = {
    "index.html": "<html>Home</html>\n",
    "name with spaces.txt": "Spaces\n",
    "image.bin": bytes(range(256)) * 4,
    "grow.txt": "Grows\n",
    "same.txt": "Same size\n",
    "gone.txt": "Deleted locally\n",
    "docs/": None,
    "docs/a.txt": "A\n",
    "docs/sub/": None,
    "docs/sub/deep.txt": "Deep\n",
    "empty/": None,
}

@pytest.mark.axes("state", "safe", "delete", protocol_axes=("state",))
def test_fetch(site):
    # The stored state is fetched from the server: with checksum
    # state, each file is downloaded to checksum it; with timesize
    # state, the stored times are those of the local files.
    local = site["local"]
    config = site["config"]
    setup_site(site, FETCH_TREE)

    # With the site in sync, fetching into an empty state leaves
    # nothing to update.
    (site["store"] / "testsite").unlink()
    res = run_sitecopy(site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert_no_update(site)

    # Changes on the server by someone else: a new file and directory,
    # a file grown, and a file changed without changing its size.
    create_remote(site, "remote-only.txt", "Only on the server\n")
    create_remote(site, "remote-dir/r.txt", "In a directory\n")
    if "safe" in config:
        # A later modification time is needed for safe mode.
        change_remote_later(site, "grow.txt", "Grows, on the server\n")
    else:
        change_remote(site, "grow.txt", "Grows, on the server\n",
                      int(time.time()))
    change_remote(site, "same.txt", "Same SIZE\n", int(time.time()))
    # Local changes: a new file, and a file deleted.
    write_tree(local, {"local-only.txt": "Only local\n"})
    (local / "gone.txt").unlink()

    res = run_sitecopy(site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    if "safe" in config:
        # Let time pass before the conditional uploads.
        time.sleep(2)
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Update completed successfully" in res.stdout, res.stdout

    # The server has the local files, except that the file changed
    # without changing its size is only detected with checksum state,
    # or in safe mode, since its modification time on the server has
    # changed since the last fetch: otherwise the server's version is
    # kept.
    expected = local_tree(local)
    if "state checksum" not in config and "safe" not in config:
        expected["same.txt"] = md5(b"Same SIZE\n")
    # Files not present locally are deleted, unless nodelete.
    if "nodelete" in config:
        expected.update({"remote-only.txt": md5(b"Only on the server\n"),
                         "remote-dir/": None,
                         "remote-dir/r.txt": md5(b"In a directory\n"),
                         "gone.txt": md5(b"Deleted locally\n")})
    assert remote_tree(site) == expected
    assert_no_update(site)

# -- Relative remote directory ------------------------------------------

# FTP commands with a path argument, which must be relative for a site
# with a relative directory.
PATH_COMMANDS = {"STOR", "RETR", "DELE", "MKD", "RMD", "RNFR", "RNTO",
                 "MDTM", "LIST", "SITE"}

def logged_ftp_commands(lines):
    """Return (verb, argument) for each FTP command in the given vsftpd
    log lines, which record commands as: ... "FTP command: Client
    "ADDRESS", "VERB ARGUMENT"."""
    commands = []
    for line in lines:
        if "FTP command:" not in line:
            continue
        command = line.rsplit(', "', 1)[1].rstrip('"')
        verb, _, arg = command.partition(" ")
        commands.append((verb.upper(), arg))
    return commands

@pytest.mark.site_lines(RELATIVE_ROOT)
def test_relative_root(site):
    # With the site's directory given relative to the directory the
    # user logs in to, FTP commands use relative paths, and `ftp
    # usecwd' has no effect.  Upload, change and delete files in
    # nested directories (the changes using temporary uploads, and
    # setting permissions), move a file between directories, then
    # fetch the site into an empty state, with timesize and checksum
    # state (which downloads each file).
    local = site["local"]
    vsftpd = site["logfile"] == "/var/log/vsftpd.log"
    if vsftpd:
        mark = server_log_mark(site)
    setup_site(site, FETCH_TREE)

    add_site_lines(site, "tempupload", "permissions all")
    (local / "docs/a.txt").write_text("A, changed\n")
    write_tree(local, {"new/": None, "new/dir/": None,
                       "new/dir/n.txt": "New\n"})
    shutil.rmtree(local / "docs/sub")
    (local / "gone.txt").unlink()
    update_and_check(site)

    # A move between directories, with RNFR and RNTO.
    add_site_lines(site, "checkmoved")
    (local / "new/dir/n.txt").rename(local / "docs/n.txt")
    move_and_check(site, "new/dir/n.txt", "docs/n.txt", True)

    for state in ("timesize", "checksum"):
        add_site_lines(site, "state " + state)
        (site["store"] / "testsite").unlink()
        res = run_sitecopy(site, ["--fetch", "testsite"])
        assert res.returncode == 0, res.stdout + res.stderr
        assert_no_update(site)

    if vsftpd:
        # vsftpd logs each command: check the paths are relative.
        commands = logged_ftp_commands(server_log_since(site, mark))
        sent = {verb for verb, _ in commands}
        assert PATH_COMMANDS <= sent, sorted(PATH_COMMANDS - sent)
        assert "CWD" not in sent
        assert ("RNFR", "site/new/dir/n.txt") in commands
        assert ("RNTO", "site/docs/n.txt") in commands
        for verb, arg in commands:
            if verb == "SITE":
                # SITE CHMOD MODE PATH
                arg = arg.split(" ", 2)[2]
            if verb in PATH_COMMANDS:
                assert arg.startswith("site/"), (verb, arg)

# -- Temporary uploads ----------------------------------------------------

@pytest.mark.axes("tempupload")
def test_tempupload(site):
    # With tempupload, files are uploaded under a temporary ".in."
    # name and then moved into place.  The names are unique to each
    # test, since the server log is shared by every test.
    token = site["config"].id
    setup_site(site, {"top-%s.txt" % token: "Top\n",
                      "dir/": None,
                      "dir/nested-%s.txt" % token: "Nested\n"})
    for name in ("top-%s.txt" % token, "nested-%s.txt" % token):
        lines = server_log_lines(site, name)
        assert lines
        temp = any(".in." + name in line for line in lines)
        assert temp == ("tempupload" in site["config"]), lines

# -- Deletes and overwrites ----------------------------------------------

@pytest.mark.site_lines("nodelete")
def test_nodelete(site):
    setup_site(site, {"a.txt": "A\n", "dir/": None, "dir/b.txt": "B\n",
                      "c.txt": "C\n"})
    local = site["local"]
    (local / "a.txt").unlink()
    shutil.rmtree(local / "dir")

    res = run_sitecopy(site, ["--list", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert ("These items have been deleted, but will be left on the server"
            in res.stdout), res.stdout

    res = update_and_check(site)
    assert "Nothing to do - no changes found" in res.stdout
    assert "a.txt" in remote_tree(site)
    assert "dir/b.txt" in remote_tree(site)

    # Other changes are made, and the deleted items still kept.
    (local / "c.txt").write_text("C, changed\n")
    res = update_and_check(site)
    assert "Uploading c.txt" in res.stdout
    assert "Deleting" not in res.stdout
    assert "a.txt" in remote_tree(site)

@pytest.mark.site_lines("nodelete")
def test_nodelete_list_count(site):
    setup_site(site, {"a.txt": "A\n", "b.txt": "B\n"})
    (site["local"] / "a.txt").unlink()
    (site["local"] / "b.txt").write_text("B, changed\n")
    res = run_sitecopy(site, ["--list", "testsite"])
    assert "(1 item to update)" in res.stdout, res.stdout

@pytest.mark.site_lines("nooverwrite")
def test_nooverwrite(site):
    # With nooverwrite, a changed file is deleted from the server
    # before the new version is uploaded.
    setup_site(site, {"a.txt": "A\n"})
    (site["local"] / "a.txt").write_text("A, changed\n")
    res = update_and_check(site)
    deleting = res.stdout.find("Deleting a.txt")
    uploading = res.stdout.find("Uploading a.txt")
    assert 0 <= deleting < uploading, res.stdout

# -- Lowercase ----------------------------------------------------------------

@pytest.mark.site_lines("lowercase")
def test_lowercase(site):
    setup_site(site, {"Dir/": None, "Dir/File.TXT": "Mixed\n",
                      "UPPER.HTML": "Upper\n"})
    remote = remote_tree(site)
    assert set(remote) == {"dir/", "dir/file.txt", "upper.html"}

    # The output uses the local names.
    (site["local"] / "Dir/File.TXT").write_text("Mixed, changed\n")
    res = update_and_check(site)
    assert "Uploading Dir/File.TXT" in res.stdout

@pytest.mark.site_lines("lowercase")
def test_lowercase_after_fetch(site):
    setup_site(site, {"Dir/": None, "Dir/File.TXT": "Mixed\n"})
    res = run_sitecopy(site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    write_tree(site["local"], {"Dir/New.txt": "New\n"})
    update_and_check(site)

# -- Excluded and ignored files -------------------------------------------

@pytest.mark.site_lines("exclude *.bak", "exclude /private")
def test_exclude(site):
    setup_site(site, {"a.txt": "A\n", "a.txt.bak": "Backup\n",
                      "dir/": None, "dir/b.bak": "Backup\n",
                      "private/": None, "private/secret.txt": "Secret\n",
                      "dir/private/": None, "dir/private/c.txt": "C\n"},
               expected={"a.txt", "dir/", "dir/private/",
                         "dir/private/c.txt"})

@pytest.mark.site_lines("ignore *.cfg")
def test_ignore(site):
    # Local changes to ignored files are not uploaded.
    setup_site(site, {"a.txt": "A\n", "site.cfg": "Config\n"})
    uploaded = remote_tree(site)["site.cfg"]
    (site["local"] / "site.cfg").write_text("Config, changed locally\n")
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert remote_tree(site)["site.cfg"] == uploaded

@pytest.mark.full_only
@pytest.mark.site_lines("exclude *.tmp", "exclude cache", "exclude /docs/*.m4")
def test_exclude_patterns(site):
    # A pattern without a slash matches the base name of files and
    # directories at any depth, and an excluded directory's contents
    # are excluded too; a pattern with a leading slash matches the
    # path from the site's root.
    setup_site(site, {"a.txt": "A\n", "b.tmp": "Temp\n",
                      "sub/": None, "sub/c.tmp": "Temp\n",
                      "sub/d.txt": "D\n",
                      "cache/": None, "cache/x.txt": "Cached\n",
                      "sub/cache/": None, "sub/cache/y.txt": "Cached\n",
                      "docs/": None, "docs/g.m4": "M4\n",
                      "docs/h.txt": "H\n",
                      "other/": None, "other/g.m4": "M4\n"},
               expected={"a.txt", "sub/", "sub/d.txt", "docs/",
                         "docs/h.txt", "other/", "other/g.m4"})

@pytest.mark.full_only
@pytest.mark.site_lines("exclude /only-root.txt", "exclude anywhere.txt")
def test_exclude_leading_slash(site):
    # With a leading slash, a pattern matches the path from the site's
    # root; without, the base name at any depth.
    setup_site(site, {"only-root.txt": "R\n", "anywhere.txt": "A\n",
                      "sub/": None, "sub/only-root.txt": "R\n",
                      "sub/anywhere.txt": "A\n"},
               expected={"sub/", "sub/only-root.txt"})

@pytest.mark.full_only
def test_exclude_added_later(site):
    # A file already uploaded which comes to match an exclude pattern
    # is deleted from the server.
    setup_site(site, {"a.txt": "A\n", "b.log": "Log\n"})
    add_site_lines(site, "exclude *.log")
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Deleting b.log" in res.stdout, res.stdout
    assert set(remote_tree(site)) == {"a.txt"}
    assert_no_update(site)

@pytest.mark.full_only
@pytest.mark.site_lines("exclude *.bak")
def test_exclude_fetch(site):
    # Excluded files on the server are ignored by --fetch, so aren't
    # deleted by a later update.
    setup_site(site, {"a.txt": "A\n"})
    create_remote(site, "b.bak", "Backup\n")
    (site["store"] / "testsite").unlink()
    res = run_sitecopy(site, ["--fetch", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "b.bak" not in res.stdout, res.stdout
    assert_no_update(site)
    write_tree(site["local"], {"c.txt": "C\n"})
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert set(remote_tree(site)) == {"a.txt", "b.bak", "c.txt"}

@pytest.mark.full_only
@pytest.mark.site_lines("ignore *.cfg")
def test_ignore_updates(site):
    # Changes to ignored files are not uploaded, but ignored files are
    # created and deleted as normal.
    local = site["local"]
    setup_site(site, {"a.cfg": "A\n", "sub/": None, "sub/b.cfg": "B\n",
                      "c.txt": "C\n"})
    uploaded = remote_tree(site)["a.cfg"]

    (local / "a.cfg").write_text("A, changed locally\n")
    res = run_sitecopy(site, ["--list", "testsite"])
    assert "[a.cfg]" in res.stdout, res.stdout
    assert "are ignored during updates" in res.stdout, res.stdout
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert remote_tree(site)["a.cfg"] == uploaded

    # A new ignored file is uploaded, and a deleted one deleted.
    write_tree(local, {"n.cfg": "New\n"})
    (local / "sub/b.cfg").unlink()
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    remote = remote_tree(site)
    assert remote["n.cfg"] == md5(b"New\n")
    assert "sub/b.cfg" not in remote
    assert remote["a.cfg"] == uploaded

@pytest.mark.full_only
@pytest.mark.site_lines("ignore /conf/*.cfg", "ignore local.ini")
def test_ignore_leading_slash(site):
    # With a leading slash, a pattern matches the path from the site's
    # root; without, the base name at any depth.
    local = site["local"]
    tree = {"conf/": None, "conf/a.cfg": "A\n", "other/": None,
            "other/a.cfg": "A\n", "local.ini": "L\n",
            "sub/": None, "sub/local.ini": "L\n"}
    setup_site(site, tree)
    uploaded = remote_tree(site)
    for name in ("conf/a.cfg", "other/a.cfg", "local.ini", "sub/local.ini"):
        (local / name).write_text("Changed locally\n")
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    remote = remote_tree(site)
    assert remote["other/a.cfg"] == md5(b"Changed locally\n")
    for name in ("conf/a.cfg", "local.ini", "sub/local.ini"):
        assert remote[name] == uploaded[name], name

@pytest.mark.full_only
@pytest.mark.site_lines("ignore *.cfg")
def test_ignore_synchronize(site):
    # Synchronize mode overwrites local changes to ignored files with
    # the files on the server.
    local = site["local"]
    setup_site(site, {"a.cfg": "A\n", "c.txt": "C\n"})
    (local / "a.cfg").write_text("A, changed locally\n")
    res = run_sitecopy(site, ["--synchronize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert (local / "a.cfg").read_text() == "A\n"

# -- Symbolic links ---------------------------------------------------------

@pytest.mark.axes("symlinks")
def test_symlinks(site):
    # By default the target of a link is uploaded; with `symlinks
    # ignore' links are skipped.
    local = site["local"]
    res = run_sitecopy(site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    write_tree(local, {"target.txt": "Target\n"})
    (local / "link.txt").symlink_to("target.txt")
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    remote = remote_tree(site)
    if "symlinks ignore" in site["config"]:
        assert set(remote) == {"target.txt"}
    else:
        assert remote["link.txt"] == remote["target.txt"]

# -- Permissions --------------------------------------------------------------

@pytest.mark.axes("permissions")
def test_permissions(site):
    local = site["local"]
    res = run_sitecopy(site, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    write_tree(local, {"plain.txt": "Plain\n", "script.sh": "#!/bin/sh\n",
                       "private.txt": "Private\n", "dir/": None,
                       "dir/f.txt": "F\n"})
    (local / "script.sh").chmod(0o755)
    (local / "private.txt").chmod(0o600)
    (local / "dir").chmod(0o711)
    res = run_sitecopy(site, ["--update", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

    modes = remote_modes(site)
    config = site["config"]
    if "permissions all" in config:
        assert modes["plain.txt"] == "644"
        assert modes["script.sh"] == "755"
        assert modes["private.txt"] == "600"
    elif "permissions exec" in config:
        # With WebDAV, only the executable live property can be set,
        # which mod_dav_fs maps to the owner's execute bit.
        expected = "744" if config.protocol == "dav" else "755"
        assert modes["script.sh"] == expected
        assert modes["private.txt"] == "644"
    else:
        assert modes["script.sh"] == "644"
    if "permissions dir" in config:
        assert modes["dir"] == "711"
