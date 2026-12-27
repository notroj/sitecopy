import subprocess
import os

import pytest

from common import *
from conftest import make_sitecopy_env, sitecopy_features

def test_options(sitecopy_env):
    res = run_sitecopy(sitecopy_env, ["--version"])
    assert res.returncode == 0
    assert "Unix platform" in res.stdout

    res = run_sitecopy(sitecopy_env, ["--help"])
    assert res.returncode == 0
    assert "Usage: sitecopy" in res.stdout

def test_initialization(sitecopy_env):
    # Initialize the site storage
    local = sitecopy_env["local"]
    res = run_sitecopy(sitecopy_env, ["--initialize", "testsite"])
    assert res.returncode == 0

    res = run_sitecopy(sitecopy_env, ["--catchup", "testsite"])
    assert res.returncode == 0

    assert_no_update(sitecopy_env)

    alpha_dir = local / "alpha"
    assert alpha_dir.mkdir() == None

    res = run_sitecopy(sitecopy_env, ["--list", "testsite"])
    assert res.returncode == 1
    assert "The remote site needs updating (1 item to update)" in res.stdout

    res = run_sitecopy(sitecopy_env, ["--dry-run", "--update", "testsite"])
    assert res.returncode == 0
    assert "Update completed successfully" in res.stdout

    res = run_sitecopy(sitecopy_env, ["--catchup", "testsite"])
    assert res.returncode == 0

    assert_no_update(sitecopy_env)

def _write_rcfile_url(senv, url):
    rc = senv["rcfile"]
    rc.write_text(f"""
site {url}
    local {senv["local"]}
""")

def test_site_urls(sitecopy_env):
    # Initialize the site storage
    local = sitecopy_env["local"]
    res = run_sitecopy(sitecopy_env, ["--initialize", "testsite"])
    assert res.returncode == 0

    _write_rcfile_url(sitecopy_env, "http://localhost/dav/")
    res = run_sitecopy(sitecopy_env, ["--view", "localhost"])
    assert res.returncode == 0
    assert "Protocol: WebDAV" in res.stdout
    assert "Remote directory: /dav/" in res.stdout
    assert "Port: 80" in res.stdout
    assert "Server: localhost" in res.stdout

    _write_rcfile_url(sitecopy_env, "https://localhost/dav/")
    res = run_sitecopy(sitecopy_env, ["--view", "localhost"])
    assert res.returncode == 0
    assert "Protocol: WebDAV" in res.stdout
    assert "Remote directory: /dav/" in res.stdout
    assert "Port: 443" in res.stdout
    assert "Server: localhost" in res.stdout

    _write_rcfile_url(sitecopy_env, "http://example.com:8081/")
    res = run_sitecopy(sitecopy_env, ["--view", "example.com"])
    assert res.returncode == 0
    assert "Protocol: WebDAV" in res.stdout
    assert "Remote directory: /" in res.stdout
    assert "Port: 8081" in res.stdout
    assert "Server: example.com" in res.stdout

    _write_rcfile_url(sitecopy_env, "ftp://example.com/")
    res = run_sitecopy(sitecopy_env, ["--view", "example.com"])
    assert res.returncode == 0
    assert "Protocol: FTP" in res.stdout
    assert "Remote directory: /" in res.stdout
    assert "Port: 21" in res.stdout
    assert "Server: example.com" in res.stdout

    _write_rcfile_url(sitecopy_env, "ftps://example.com/site/")
    res = run_sitecopy(sitecopy_env, ["--view", "example.com"])
    if "FTPS" in sitecopy_features():
        assert res.returncode == 0, res.stdout + res.stderr
        assert "Protocol: FTP" in res.stdout
        assert "FTP over TLS will be used" in res.stdout
        assert "Remote directory: /site/" in res.stdout
        assert "Server: example.com" in res.stdout
    else:
        assert "FTP over TLS requires" in res.stdout

    _write_rcfile_url(sitecopy_env, "sftp://example.com/~/foo/bar")
    res = run_sitecopy(sitecopy_env, ["--view", "example.com"])
    assert res.returncode == 0
    assert "Protocol: sftp" in res.stdout
    assert "Remote directory: ~/foo/bar\n" in res.stdout
    assert "Port: (default)" in res.stdout
    assert "Server: example.com" in res.stdout

    _write_rcfile_url(sitecopy_env, "ftp://example.com/~/foobar")
    res = run_sitecopy(sitecopy_env, ["--view", "example.com"])
    assert res.returncode == 0
    assert "Protocol: FTP" in res.stdout
    assert "Remote directory: ~/foobar\n" in res.stdout
    assert "Port: 21" in res.stdout
    assert "Server: example.com" in res.stdout

BANNER_CONFIGS = [
    ("protocol dav\n  remote /dav/", "(http://localhost/dav/)"),
    ("protocol dav\n  http secure\n  port 8443\n  remote \"/a b/\"",
     "(https://localhost:8443/a%20b/)"),
    ("protocol ftp\n  port 21\n  remote /site/", "(ftp://localhost/site/)"),
    ("protocol ftp\n  remote ~/site/", "(ftp://localhost/~/site/)"),
    ("protocol sftp\n  port 2222\n  remote ~/",
     "(sftp://localhost:2222/~/)"),
    # No URL scheme for rsh: show the server and directory instead.
    ("protocol rsh\n  remote /site/", "(on localhost in /site/)"),
]

@pytest.mark.parametrize("config,expected", BANNER_CONFIGS)
def test_banner_url(tmp_path, config, expected):
    """The line introducing each site gives the site's URL if it has
    one."""
    senv = make_sitecopy_env(tmp_path, "  " + config + "\n")
    res = run_sitecopy(senv, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    res = run_sitecopy(senv, ["--list", "testsite"])
    assert res.stdout.splitlines()[0] == \
        "sitecopy: Showing changes to site `testsite' " + expected

REJECTED_CONFIGS = [
    ("dav", ["safe", "nooverwrite"],
     "Safe mode cannot be used in conjunction with nooverwrite"),
    ("ftp", ["safe", "tempupload"],
     "Safe mode cannot be used in conjunction with tempupload"),
    ("dav", ["permissions all"], "File permissions are not supported in WebDAV"),
    ("dav", ["checkmoved renames"], None),
    # WebDAV has no login directory for a directory to be relative to.
    ("dav", ["remote ~/site/"],
     "Cannot use a relative remote directory in WebDAV"),
]

@pytest.mark.parametrize("protocol, lines, message", REJECTED_CONFIGS,
                         ids=["-".join([p] + l).replace(" ", "_")
                              for p, l, _ in REJECTED_CONFIGS])
def test_rejected_config(tmp_path, protocol, lines, message):
    # Invalid combinations of options are rejected before connecting
    # to the server.
    senv = make_sitecopy_env(tmp_path, "  remote /site/\n  protocol %s\n%s"
                             % (protocol,
                                "".join("  %s\n" % l for l in lines)))
    res = run_sitecopy(senv, ["--update", "testsite"])
    output = res.stdout + res.stderr
    assert res.returncode == 255, output
    if message:
        assert message in output
    assert "Skipping site `testsite'" in output

def test_long_rcfile_lines(sitecopy_env):
    # rcfile lines were read into a 128-byte buffer, so a longer line
    # was split, and the remainder parsed as a separate line.
    remote = "/" + "d" * 300 + "/"
    exclude = "x" * 300
    with open(sitecopy_env["rcfile"], "a") as fp:
        fp.write(f"  remote {remote}\n  exclude \"{exclude}\"\n")
    res = run_sitecopy(sitecopy_env, ["--view", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Remote directory: " + remote in res.stdout

def test_relative_remote(tmp_path):
    # A remote directory relative to the login directory, for FTP,
    # starts with "~/".
    senv = make_sitecopy_env(tmp_path, "  protocol ftp\n  remote ~/site\n")
    res = run_sitecopy(senv, ["--view", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Remote directory: ~/site/\n" in res.stdout

    senv["rcfile"].write_text(senv["rcfile"].read_text()
                              .replace("remote ~/site", "remote ~site"))
    res = run_sitecopy(senv, ["--view", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "rcfile corrupt" in res.stdout + res.stderr

def test_symlinks_maintain_rejected(sitecopy_env):
    # The mode to maintain symbolic links, which no protocol
    # supported, is no longer a value of the symlinks option.
    add_site_lines(sitecopy_env, "symlinks maintain")
    res = run_sitecopy(sitecopy_env, ["--view", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "rcfile corrupt" in res.stdout + res.stderr

def test_stored_link_dropped(sitecopy_env):
    # A link recorded in the stored state, by a version which had a
    # mode to maintain symbolic links, is dropped when the state is
    # read.
    write_tree(sitecopy_env["local"], {"a.txt": "A\n"})
    res = run_sitecopy(sitecopy_env, ["--catchup", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    state = sitecopy_env["store"] / "testsite"
    state.write_text(state.read_text().replace(
        "<items>\n", "<items>\n<item><type><type-link/></type>"
        "<filename>link.txt</filename>\n<linktarget>a.txt</linktarget>"
        "</item>\n"))
    assert "link.txt" in state.read_text()

    assert_no_update(sitecopy_env)
    res = run_sitecopy(sitecopy_env, ["--catchup", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "link.txt" not in state.read_text()
    assert "a.txt" in state.read_text()

# -- Storage file locking ---------------------------------------------------

def test_lock_held_by_another_process(sitecopy_env):
    # A site whose lock file exists is left alone: another sitecopy
    # could be part way through updating it.
    lock = sitecopy_env["store"] / "testsite.lock"
    lock.write_text("pid 4242\n")
    for args in (["--initialize", "testsite"], ["--catchup", "testsite"]):
        res = run_sitecopy(sitecopy_env, args)
        assert res.returncode != 0, res.stdout + res.stderr
        assert "Locked by process 4242" in res.stdout, res.stdout
        assert "Skipping site `testsite'" in res.stdout, res.stdout
    # The storage file was not written, and the lock file is left for
    # the process which holds it.
    assert not (sitecopy_env["store"] / "testsite").exists()
    assert lock.read_text() == "pid 4242\n"

def test_lock_without_pid(sitecopy_env):
    # A lock file with no pid key still locks the site; keys which
    # sitecopy does not recognize are ignored.
    (sitecopy_env["store"] / "testsite.lock").write_text(
        "token opaquelocktoken:ac7f1a\n")
    res = run_sitecopy(sitecopy_env, ["--initialize", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "testsite.lock" in res.stdout, res.stdout

def test_lock_released(sitecopy_env):
    # The lock is released once the stored state has been written, so
    # the next run can take it.
    store = sitecopy_env["store"]
    res = run_sitecopy(sitecopy_env, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (store / "testsite.lock").exists()
    assert (store / "testsite").exists()

    res = run_sitecopy(sitecopy_env, ["--catchup", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (store / "testsite.lock").exists()

def test_lock_released_for_skipped_site(sitecopy_env):
    # A site whose action fails once the lock has been taken, here
    # because there is no server, does not leave the lock behind.
    res = run_sitecopy(sitecopy_env, ["--fetch", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert not (sitecopy_env["store"] / "testsite.lock").exists()

def test_no_lock_for_read_only_actions(sitecopy_env):
    # --list does not write the stored state, so is not locked out.
    res = run_sitecopy(sitecopy_env, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    (sitecopy_env["store"] / "testsite.lock").write_text("pid 4242\n")
    res = run_sitecopy(sitecopy_env, ["--list", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr

def test_storage_file_write_failure(sitecopy_env):
    # If the stored state cannot be written, the run fails and says
    # so, rather than reporting success with the changes unrecorded.
    # The temporary file sitecopy writes is a directory here, so the
    # lock file can still be created.
    store = sitecopy_env["store"]
    (store / "testsite.new").mkdir()
    res = run_sitecopy(sitecopy_env, ["--initialize", "testsite"])
    assert res.returncode != 0, res.stdout + res.stderr
    assert "Could not write storage file" in res.stdout, res.stdout
    assert "have not been recorded" in res.stdout, res.stdout
    assert "marked as NOT updated remotely" not in res.stdout, res.stdout
    assert not (store / "testsite").exists()
    # The lock is not left behind.
    assert not (store / "testsite.lock").exists()


# -- Command-line path options --------------------------------------------

def test_rcfile_tilde(sitecopy_env, tmp_path):
    # A leading ~/ in --rcfile is expanded to the user's home
    # directory.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".sitecopyrc").write_text(sitecopy_env["rcfile"].read_text())
    os.chmod(home / ".sitecopyrc", 0o600)
    env = dict(os.environ, HOME=str(home))
    res = run_sitecopy(sitecopy_env,
                       ["--rcfile=~/.sitecopyrc", "--view", "testsite"],
                       env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Protocol: WebDAV" in res.stdout, res.stdout

def test_storepath_tilde(sitecopy_env, tmp_path):
    # A leading ~/ in --storepath is expanded to the user's home
    # directory.
    home = tmp_path / "home"
    home.mkdir()
    store = home / "storage"
    store.mkdir()
    os.chmod(store, 0o700)
    env = dict(os.environ, HOME=str(home))
    res = run_sitecopy(sitecopy_env,
                       ["--storepath=~/storage", "--initialize", "testsite"],
                       env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert (store / "testsite").exists()

def test_rcfile_tilde_user_left_alone(sitecopy_env, tmp_path):
    # Only a leading ~/ is expanded; ~user is left alone.
    env = dict(os.environ, HOME=str(tmp_path))
    res = run_sitecopy(sitecopy_env,
                       ["--rcfile=~user/.sitecopyrc", "--view", "testsite"],
                       env=env)
    assert res.returncode != 0, res.stdout + res.stderr
    assert "~user/.sitecopyrc" in res.stdout + res.stderr

def test_rcfile_tilde_without_home(sitecopy_env):
    # Without $HOME, the value is left untouched.
    env = {k: v for k, v in os.environ.items() if k != "HOME"}
    res = run_sitecopy(sitecopy_env,
                       ["--rcfile=~/.sitecopyrc", "--view", "testsite"],
                       env=env)
    assert res.returncode != 0, res.stdout + res.stderr
