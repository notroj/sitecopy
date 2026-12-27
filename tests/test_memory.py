"""Tests that the memory used by an update does not grow with the
number of operations it makes, beyond the list of the operations
themselves.  sitecopy is run under valgrind's DHAT tool, which counts
the bytes allocated exactly; the tests are skipped if valgrind isn't
installed.

Each test measures two updates which finish with the same local tree
and the same stored state, the first making OPERATIONS operations and
the second only one, so that the memory used for the list of files
cancels out."""

import re
import shutil
import subprocess

import pytest

from common import assert_update_success, run_sitecopy, sitecopy_command

pytestmark = pytest.mark.skipif(shutil.which("valgrind") is None,
                                reason="valgrind is not installed")

# Number of operations made by the larger update.
OPERATIONS = 200

# Size of each file: larger than MAX_PEAK_GROWTH, so that keeping the
# content of each file in memory is noticed.
FILE_SIZE = 4096

# Limit on the growth in peak memory use for each operation, in bytes:
# enough for the entry for an operation in the list of those to make,
# and that for a file to delete, but not for anything larger.
MAX_PEAK_GROWTH = 512

# Limit on the growth for each operation of the memory in use when
# sitecopy exits, in bytes: any allocation leaked by each operation is
# larger.
MAX_END_GROWTH = 1


class Operation:
    """A kind of operation, made by an update after a change to item n
    of the local tree by apply(local, n); revert(local, n) undoes the
    change, or creates the item to begin with.  verb is printed by
    sitecopy for each operation, and lines are the rcfile lines
    needed."""

    def __init__(self, verb, apply, revert, lines=()):
        self.verb = verb
        self.apply = apply
        self.revert = revert
        self.lines = lines


def _file(local, n):
    return local / ("file%04d.txt" % n)


def _dir(local, n):
    return local / ("dir%04d" % n)


def _write(local, n):
    _file(local, n).write_bytes(b"x" * FILE_SIZE)


def _write_longer(local, n):
    _file(local, n).write_bytes(b"y" * (FILE_SIZE + 1))


def _write_plain(local, n):
    _write(local, n)
    _file(local, n).chmod(0o644)


def _move(source, target):
    def move(local, n):
        for name in (source, target):
            (local / name).mkdir(exist_ok=True)
        path = _file(local / source, n)
        if not path.exists():
            _write(local / source, n)
        path.rename(_file(local / target, n))
    return move


OPERATION_KINDS = {
    "upload-new": Operation("Uploading", _write,
                            lambda local, n:
                            _file(local, n).unlink(missing_ok=True)),
    "upload-changed": Operation("Uploading", _write_longer, _write),
    "delete": Operation("Deleting",
                        lambda local, n: _file(local, n).unlink(), _write),
    "move": Operation("Moving", _move("old", "new"), _move("new", "old"),
                      lines=("checkmoved",)),
    "chmod": Operation("Setting permissions",
                       lambda local, n: _file(local, n).chmod(0o755),
                       _write_plain, lines=("permissions exec",)),
    "mkdir": Operation("Creating",
                       lambda local, n: _dir(local, n).mkdir(),
                       lambda local, n:
                       _dir(local, n).exists() and _dir(local, n).rmdir()),
    "rmdir": Operation("Deleting",
                       lambda local, n: _dir(local, n).rmdir(),
                       lambda local, n: _dir(local, n).mkdir()),
}


def measure_update(senv, verb, count):
    """Update the site under DHAT, checking that count operations
    whose output starts with verb are made, and return the bytes
    allocated at the peak and at exit."""
    cmd, _ = sitecopy_command(senv, ["--update", "testsite"])
    res = subprocess.run(["valgrind", "--tool=dhat",
                          "--dhat-out-file=/dev/null"] + cmd,
                         capture_output=True, text=True)
    output = res.stdout + res.stderr
    assert res.returncode == 0, output
    operations = res.stdout.count(verb + " ")
    assert operations == count, output

    def total(when):
        match = re.search(r"At %s: +([\d,]+) bytes" % when, res.stderr)
        assert match, output
        return int(match.group(1).replace(",", ""))

    return total("t-gmax"), total("t-end")


def check_update_memory(senv, operation):
    local = senv["local"]
    with open(senv["rcfile"], "a") as fp:
        fp.writelines("  %s\n" % line for line in operation.lines)

    for n in range(OPERATIONS):
        operation.revert(local, n)
    # So that there is something to upload whatever the operation.
    (local / "index.html").write_text("<html>Home</html>\n")
    res = run_sitecopy(senv, ["--initialize", "testsite"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert_update_success(senv)

    for n in range(OPERATIONS):
        operation.apply(local, n)
    many_peak, many_end = measure_update(senv, operation.verb, OPERATIONS)

    # Undo one of the changes, then make it again alone.
    operation.revert(local, 0)
    assert_update_success(senv)
    operation.apply(local, 0)
    one_peak, one_end = measure_update(senv, operation.verb, 1)

    end_growth = (many_end - one_end) / (OPERATIONS - 1)
    peak_growth = (many_peak - one_peak) / (OPERATIONS - 1)
    print("Growth for each operation: %.1f bytes at exit, %.1f at peak"
          % (end_growth, peak_growth))
    assert end_growth < MAX_END_GROWTH
    assert peak_growth < MAX_PEAK_GROWTH


@pytest.mark.parametrize("kind", OPERATION_KINDS)
def test_ftp_update_memory(ftp_site, kind):
    check_update_memory(ftp_site, OPERATION_KINDS[kind])


@pytest.mark.protocol("dav")
@pytest.mark.default_config
@pytest.mark.parametrize("kind", OPERATION_KINDS)
def test_dav_update_memory(site, kind):
    check_update_memory(site, OPERATION_KINDS[kind])
