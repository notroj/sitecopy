# AGENTS.md

Notes for AI coding agents working on sitecopy.

sitecopy is a C program which keeps remote web sites in sync with a
local copy, over FTP, WebDAV (via the neon library, bundled as a git
submodule in `neon/`) and SFTP.  Sources live in `src/`, helper code
in `lib/`, the man page in `doc/sitecopy.1`, and tests in `tests/`.

## Building

    ./autogen.sh
    ./configure --with-included-neon --with-ssl=openssl --enable-warnings
    make EXTRA_CFLAGS=-Werror

Use `--with-neon=/usr` instead of `--with-included-neon` to build
against a system neon.  Code must build cleanly with `--enable-warnings`
and `-Werror`, as CI enforces this.

## Code style

New and modified C code in `src/` and `lib/` follows the style of
recent neon code (e.g. `ne_getmodtime` in `neon/src/ne_basic.c`, or
`neon/src/ne_request.c`), not the older sitecopy style with tabs and
inconsistent bracing.

- Function definitions put the return type and name on one line, and
  the opening `{` on a line of its own.
- Indent by 4 spaces; never use tab characters.
- `if`, `for`, `while` and `switch` keep `{` on the same line as the
  condition.  `else` and `else if` start a new line after the closing
  `}`, never `} else {`.  Single-statement bodies may omit braces.
- `case` labels align with their `switch`; the statements under them
  are indented by 4 spaces.
- A space after keywords (`if (`, `while (`) but not after function
  names in calls; spaces around binary and assignment operators;
  pointer declarations as `char *p`.
- Don't use unnecessary parentheses in conditions: write
  `if (a == b && c != d)`, not `if ((a == b) && (c != d))`.  (Keep
  those GCC's `-Wparentheses` asks for, around `&&` within `||`, and
  those around bitwise operations.)
- Comments use `/* ... */`, not `//`.
- Keep lines within about 80 columns.  Wrap long argument lists with
  continuation lines aligned after the opening parenthesis, and split
  long strings by concatenation.  When wrapping an expression, put the
  operator (`&&`, `||`, `+`, `?`, ...) at the start of the
  continuation line, never at the end of the wrapped line:

      if (file->type == file_dir
          || (file->diff != file_changed && file->diff != file_new)) {

Example:

    static int check_file(struct site *site, const char *name,
                          int flags)
    {
        int ret;

        if (name == NULL) {
            ret = SITE_ERRORS;
        }
        else if (flags & CHECK_REMOTE) {
            ret = check_remote(site, name);
        }
        else
            ret = SITE_OK;

        return ret;
    }

When modifying an existing function, bring the whole function into
this style, including using `ne_free()` rather than `free()`; don't
reformat untouched functions or whole files as part of an unrelated
change.

Every new function has a comment saying what it does, its parameters
and its return value, in the style of the function comments in
`neon/src/*.h`.  A function declared in a header (an internal API used
by other files) is described only there, by its declaration, not
again before its definition in the `.c` file; a `static` function is
described by a comment before its definition.

Keep a change to what it needs: don't add new error messages, special
cases or branches which the change doesn't require, e.g. a more
detailed variant of an existing error message for a case it already
covers.

Messages printed to the user must not include lock tokens,
credentials or other internal identifiers; give the resource (path or
URL) and the server's error instead.

## Using neon

- sitecopy supports neon 0.29 and later (`NE_MINIMUM_VERSION(0, 29)`
  in `configure.ac`), so only use APIs present in 0.29; e.g.
  `ne_strhash()` and `ne_strparam()` need 0.32 (see `neon/NEWS`).
- Prefer neon's string and memory helpers (`ne_malloc`, `ne_strdup`,
  `ne_concat`, `ne_buffer_*`, `ne_snprintf`, `ne_strnzcpy`) over
  manual length arithmetic and fixed-size buffers.
- Free memory with `ne_free()`, not `free()`.
- To append a string literal to an `ne_buffer`, use
  `ne_buffer_czappend(buf, "/")`, which takes the length at compile
  time, rather than `ne_buffer_zappend()`.  Use `ne_buffer_zappend()`
  for other strings, and `ne_buffer_append()` when the length is
  already known.

## Testing

The test suite is written in Python using pytest and runs the built
`./sitecopy` binary from the top of the tree:

    make check

`make check` builds `sitecopy`, builds the podman container images
used by the WebDAV and FTP tests (`tests/httpd-Containerfile` and
`tests/vsftpd-Containerfile`, stamped by `tests/*-container-stamp`),
then runs `pytest-3 -v tests/`.  If an image has been removed but its
stamp file remains, delete the stamp to force a rebuild.

`make check` runs each server test across a minimal set of
combinations of rcfile options: for each test and server, the
configuration with the default value of each axis, plus as few others
as needed for every value of every axis to appear at least once
(`minimal_configs()` in `tests/siteconfig.py`).  `make check-full`
(`pytest-3 --full`) runs every valid combination.

To run a subset directly (after `make`), from the top-level directory:

    pytest-3 -v tests/test_basic.py
    pytest-3 -v tests/test_ftp.py -k leading_space

`tests/README.md` describes running the tests in detail: selecting
single tests and configurations, the containers and ports used,
xfails, server logs, and capturing a sitecopy debug log for a test
(`SITECOPY_DEBUG`, `SITECOPY_TEST_LOG`).

Test layout:

- `tests/conftest.py` — shared fixtures: `sitecopy_env` (a temporary
  rcfile, local directory and storage directory for a WebDAV site named
  `testsite`, with no server), and `site` (the same, configured for a
  server running in a container, whose site directory is emptied
  before each test).  `SERVERS` describes the servers, each run from
  a Fedora image built from `tests/*-Containerfile`:
  - `dav`: Apache httpd with mod_dav, on port 8080;
  - `ftp`: vsftpd, on port 2121 with passive ports 21100-21109;
  - `ftps`: the vsftpd image requiring FTP over TLS, on port 2122
    with passive ports 21110-21119;
  - `pureftpd`: pure-ftpd, on port 2123 with passive ports
    21200-21209.  pure-ftpd needs capabilities which podman doesn't
    grant by default (`PURE_FTPD_RUN_ARGS`);
  - `pureftpds`: the pure-ftpd image requiring FTP over TLS, on port
    2124 with passive ports 21210-21219.

  Each container is started once per session.  For the TLS servers
  the server's self-signed certificate is saved as the site's
  certificate so that it is trusted; their tests are skipped if
  `sitecopy --version` doesn't list "FTPS", i.e. if sitecopy was
  built without FTP over TLS support (which needs neon 0.37 or later
  with SSL support).  A server's `logfile` is searched by
  `server_log_lines()` and included in failing test reports.
- `tests/siteconfig.py` — rcfile option axes (`AXES`) for the server
  tests, e.g. `state`, `moves`, `delete`, `overwrite`, `safe`,
  `tempupload`, `lowercase`, `symlinks` and `permissions`, plus the
  rules for valid combinations: `REQUIRES` (options only valid with
  another), `CONFLICTS` (options rejected together) and
  `PROTOCOL_ONLY`.  A test marked `@pytest.mark.axes("state",
  "moves")` runs once per valid combination of those axes; axes
  marked `always`, such as `ftp` (with and without `ftp usecwd`) and
  `lock` (with and without `http lock`, for WebDAV), apply to every
  test for their protocol.  `@pytest.mark.site_lines(
  "nodelete")` adds rcfile lines to every configuration of a test.
  Add new rcfile variations as axes or axis values here, and
  combinations sitecopy rejects to the tables (and to
  `REJECTED_CONFIGS` in `test_basic.py`).  The FTP over TLS servers
  (`REDUCED_PROTOCOLS`) are only tested across `PROTOCOL_AXES`, the
  options which change how sitecopy uses the FTP protocol (e.g.
  `ftp usecwd`, `tempupload`, `safe`); other axes take their default
  value, and tests adding other rcfile lines are skipped.  When adding
  an axis, include it in `PROTOCOL_AXES` only if it changes the
  commands sent or the data connections used.  An axis which changes
  protocol use only for a particular test can be named for that test
  with `@pytest.mark.axes(..., protocol_axes=(...))`, as `test_fetch`
  does for `state` (with checksum state, fetch downloads every file).
  A configuration giving its own `remote` line (e.g. `RELATIVE_ROOT`,
  `remote ~/site/`, relative to the FTP servers' login directory)
  replaces the server's absolute one.
- `tests/common.py` — helpers such as `run_sitecopy()`,
  `update_and_check()` (update, then compare the tree on the server,
  listed from inside the container, with `expected_remote()`, a model
  of what should be there given the configuration, e.g. `nodelete`
  keeps deleted files and `lowercase` lowercases names),
  `move_and_check()`, `change_remote_later()` (change a file on the
  server as if someone else did) and `check_update_cycle()`.  When a
  server test fails, its report includes the recent server logs.
- `tests/server_tests.py` — the tests run against each server.  It is
  not collected directly: `test_dav.py`, `test_vsftpd.py`,
  `test_vsftpd_ssl.py`, `test_pureftpd.py` and `test_pureftpd_ssl.py`
  import it and select their server with `pytestmark =
  pytest.mark.protocol(...)`, so the servers can be tested
  separately, e.g. `pytest-3 tests/test_dav.py`.  Test IDs name the
  protocol and configuration, e.g. `[ftp-usecwd-checksum-renames]`,
  so `-k` can select configurations.  Likewise `tests/ftps_tests.py`
  holds the tests run against each server requiring FTP over TLS.
- `test_basic.py` — option handling and local state, no server needed.
- `test_regression.py` — regression tests for specific bugs.  All new
  regression tests go here, not in the other test files.  Tests using
  the `site` fixture run once against vsftpd in its default
  configuration (the `default_config` marker) rather than across every
  combination of rcfile options; tests which need no server use the
  `sitecopy_env` fixture instead, and run without a container.
  Unfixed bugs are strict xfails.
- `test_ftp.py` — FTP against a scripted in-process FTP server
  (`ScriptedFTPServer` in `tests/ftpserver.py`), using the `ftp_site`
  fixture of `conftest.py`, which regression tests can use too.
- `test_memory.py` — checks, using valgrind's DHAT tool, that the
  memory used by an update doesn't grow with the number of operations
  it makes, for each kind of operation, over FTP (the scripted server)
  and WebDAV.  Skipped if valgrind isn't installed; CI runs it in the
  `memory` job.  A new kind of operation is added to
  `OPERATION_KINDS`.
- `test_rsh.py` — the rsh driver, using a wrapper script in place of
  rsh which prints a canned directory listing.
- `test_false_success.py` — SFTP failure handling, using a wrapper
  script in place of ssh/sftp; no network access needed.

Guidelines:

- Known bugs which aren't fixed yet get a regression test marked
  `@pytest.mark.xfail(strict=True, reason=...)` describing the bug,
  so that the fix turns it into a passing test.  A bug affecting only
  some configurations of a server test goes in `KNOWN_BUGS` in
  `tests/siteconfig.py` instead.  Check the xfail fails for the stated
  reason (`pytest-3 --runxfail`).
- Server tests must not depend on timing: e.g. a test which relies on
  a later modification time must wait for a later second (see
  `change_remote_later()`), rather than passing only because it runs
  fast.

- Every bug fix should come with a regression test where practical,
  in `tests/test_regression.py`.  Prefer tests which run entirely
  locally (`sitecopy_env`, scripted servers, wrapper scripts) over ones
  which need containers or network access.
- Reference the upstream or distribution bug in the test's docstring
  (e.g. "Debian bug #496988").
- Confirm a new regression test fails without the fix and passes with
  it.
- Before considering a change done, run the tests relevant to it (or
  `make check`), and report any failures faithfully; rely on CI for
  the rest.  CI (`.github/workflows/ci.yml`) runs the build and `make
  check` on Ubuntu with bundled and system neon, with and without
  `-Werror`, and `make check-full` in one cell per OS.

## Changelog: GNU-style commit messages

The change log is kept in the git commit messages, which follow the
GNU ChangeLog style.  User-visible changes should additionally be
summarized in `NEWS`.

`NEWS` entries go under the section for the next, unreleased version,
at the top of the file, headed `Changes in release X.Y:`.  Before
adding one, check whether the top section's version has already been
released: each release is tagged with its bare version number (e.g.
`0.17`), so if `git tag -l X.Y` lists the top section's version, it
is released, and its section must not be changed.  In that case,
start a new section above it for the next version (e.g.
`Changes in release 0.18:` after 0.17), and add the entry there.
Never add entries to the section of a released version.

Each `NEWS` entry is a single short line saying what changed for the
user; the details belong in the commit message.  Group related entries
as sub-items under a heading, as earlier releases do, e.g.:

    * FTP:
     - Fix progress shown for ASCII-mode uploads (#77).

Format:

    Short summary sentence.

    Fixes #N.

    * src/file.c (function_name): Describe what changed.
      (other_function): Describe what changed here.

    * src/file.h (struct foo): Add bar field.

Rules:

- One `* file (symbol): Description.` entry per file; list each
  changed function, macro, struct or variable in parentheses.
  Several symbols with the same description may share parentheses,
  e.g. `(foo, bar):`.  Several files with the same description may
  share one entry, e.g. `* src/a.c, src/b.c: ...`.
- Continuation lines are indented by two spaces; separate entries for
  different files with a blank line.
- Write complete sentences in the imperative/present tense, starting
  with a capital letter and ending with a full stop.
- The message is only the summary line, the issue references (see
  "Referencing issues"), if any, and the entries.  Don't add
  explanatory paragraphs describing the bug, the old behaviour or the
  design: the summary line says what the change does, the entries say
  what changed where, and the code and its comments explain the rest.
  Background and discussion belong in the issue or pull request.
- Use the conventional phrasings: `New function.`, `New file.`,
  `Removed.`, `Removed; replaced by foo.`, `Use foo.`, `Declare and
  document the above.`, `Update.`
- Quote in the GNU style with a backtick and apostrophe: `` `foo' ``.
- For a small, single-file change the summary line may itself be the
  entry, e.g. `* NEWS: Update.` or
  `* src/lsparser.c (ls_init): Initialize curdir to empty string.`
- For a change with no functional effect (a simplification, or
  converting code to the code style), describe it in the entry and
  end it with `(no functional
  change).`, e.g.
  `* src/sites.c (update_create_directories): Simplify (no functional change).`
- Reference bugs as described in "Referencing issues" below.
- Commits written with an AI coding agent end with a single
  `Co-Authored-By:` trailer naming the model.  Never add any other
  trailer or link, such as a `Claude-Session:` line or a session URL,
  to commit messages; nor add session URLs to pull request
  descriptions.

Example:

    Factor out the sorted file list used when writing stored state.

    * src/sites.c (site_file_cmp_stored, site_sorted_files_list): New
      functions, moved and generalized from sitestore.c.

    * src/sites.h (file_cmp_fn, site_file_cmp_stored,
      site_sorted_files_list): Declare and document the above.

    * src/sitestore.c (site_file_cmp): Removed; replaced by
      site_file_cmp_stored.
      (site_write_stored_state): Use site_sorted_files_list.

## Describing changes to others

Commit messages, `NEWS` entries and pull request descriptions describe
the change and why it was made, for a reader of the history who knows
nothing of how it was written.  Keep the circumstances of writing it
out of them: which tools or machine were used, what could not be
tried locally, what a later CI run might reveal, and anything else
which will read as noise once the change is merged.  Say what was
tested and what the result was, not what could not be attempted; if a
limitation matters to the reader, describe it as a property of the
change, not of the session.  Notes to the person reviewing the work
belong in the chat, or in a local file which is not committed.

## Referencing issues

GitHub issues and pull requests of notroj/sitecopy are referenced as
`#N`; bugs in other trackers as `Debian bug #NNNNNN` (in `NEWS`, the
shorter `Debian #NNNNNN`), or by full URL for any other tracker.

- In the commit message, put the references on a line of their own
  after the summary line.  If the commit fully resolves a GitHub
  issue, write `Fixes #N.`: GitHub closes
  the issue when the commit reaches master.  If it only partially
  addresses the issue, or is merely related, write `See #N.`
  instead, never a closing keyword (`Fixes`, `Closes`, `Resolves`),
  so the issue stays open.  List several issues as `Fixes #12, fixes
  #15.` (GitHub needs the keyword before each number).
- In a pull request description, use the same keywords: `Fixes #N`
  for each issue which merging the PR fully resolves, so that merging
  closes it, and `See #N` for partial fixes.
- For a user-visible change, the `NEWS` entry names the issue in
  parentheses, alongside any credit, e.g. `(Jane Doe, #13)` or
  `(Debian #496988)`.
- Regression tests reference the bug in their docstring or comment,
  as in "Guidelines" above.

Example:

    Fix fetch of a file with a leading space in its name.

    Fixes #13, see Debian bug #496988.

    * src/lsparser.c (ls_parse): Skip exactly one space before the
      file name.

    * tests/test_regression.py (test_fetch_leading_space_filename): New
      test.
