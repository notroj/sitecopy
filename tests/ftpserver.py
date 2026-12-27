"""A minimal scripted FTP server, run in a thread of the test process:
just enough of the protocol for sitecopy to fetch and update a site
(greeting, USER/PASS, PASV, EPSV and PORT, LIST, STOR and RETR over a
data connection, CWD, MDTM, RNFR, RNTO and QUIT), with a canned
listing, and hooks to make commands fail or break the control
connection.  The ftp_site fixture of conftest.py sets up a site using
it."""

import os
import socket
import threading

HOST = "127.0.0.1"
PORT_RANGE = range(22070, 22080)

# Files which "exist" on the scripted server.  Note the leading space
# in " 2003.doc".
REMOTE_FILES = {
    "index.html": {"size": 15360, "mtime": "20030828220517"},
    " 2003.doc": {"size": 2048, "mtime": "20030828220517"},
}


def _listing():
    """Render the unix-style LIST response for the site root.

    A leading space in a filename shows up as a doubled column
    separator after the year field.
    """
    lines = [
        "total 4",
        "drwxr-xr-x   2 ftp  ftp    4096 Aug 28 22:05 .",
        "drwxr-xr-x   2 ftp  ftp    4096 Aug 28 22:05 ..",
    ]
    for name, info in REMOTE_FILES.items():
        lines.append("-rw-r--r--   1 ftp  ftp  %5d Aug 28  2003 %s"
                     % (info["size"], name))
    return "".join(line + "\r\n" for line in lines)


def _bind_port():
    for port in PORT_RANGE:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((HOST, port))
            return s, port
        except OSError:
            continue
    raise RuntimeError("no free port in range %s" % PORT_RANGE)


class ScriptedFTPServer:
    """Minimal FTP server with a canned listing, serving one connection
    at a time.  Commands starting with a key of the failing dict get
    its value as their reply.  The first command starting with each
    prefix in the dropping list gets no reply: the control connection
    is closed instead, and the prefix removed from the list.  Files
    uploaded are recorded in the uploads dict, by absolute name, and
    can be renamed and downloaded again.

    To test timeouts: if greeting is false, the server sends no
    greeting; if stall_data is true, a transfer command gets its
    preliminary reply but no data is sent.  Either way the
    server then says nothing more until the client closes the control
    connection."""

    def __init__(self):
        self.commands = []
        self.failing = {}
        self.dropping = []
        self.uploads = {}
        self.greeting = True
        self.stall_data = False
        self._data_listener = None
        self._data_address = None
        self.listener, self.port = _bind_port()
        self.listener.listen(1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            # Otherwise the second of two replies in a row waits for
            # the client's delayed acknowledgement of the first.
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with conn:
                self._session(conn)

    def _session(self, conn):
        f = conn.makefile("rwb", buffering=0)
        cwd = "/"
        rnfr = None
        # A data connection set up on an earlier control connection
        # is of no use to this one.
        self._close_data_listener()
        self._data_address = None
        if not self.greeting:
            self._stall(f)
            return
        self._reply(f, "220 scripted FTP server ready")
        while True:
            line = f.readline()
            if not line:
                break
            cmd = line.decode("utf-8", "replace").strip()
            self.commands.append(cmd)
            upper = cmd.upper()
            failure = [reply for prefix, reply in self.failing.items()
                       if upper.startswith(prefix)]
            dropped = [prefix for prefix in self.dropping
                       if upper.startswith(prefix)]
            if dropped:
                # Close the control connection, and any passive data
                # connection, without replying.
                self.dropping.remove(dropped[0])
                self._close_data_listener()
                break
            elif failure:
                self._reply(f, failure[0])
            elif upper.startswith("USER"):
                self._reply(f, "331 password required")
            elif upper.startswith("PASS"):
                self._reply(f, "230 logged in")
            elif upper.startswith("PASV"):
                self._pasv(f)
            elif upper.startswith("EPSV"):
                self._epsv(f)
            elif upper.startswith("PORT"):
                self._port(f, cmd)
            elif self.stall_data and upper.startswith(("LIST", "STOR")):
                self._reply(f, "150 Opening data connection")
                self._stall(f)
                break
            elif upper.startswith("LIST"):
                self._list(f)
            elif upper.startswith("CWD"):
                cwd = cmd[4:]
                self._reply(f, "250 OK")
            elif upper.startswith("STOR"):
                self._stor(f, os.path.join(cwd, cmd[5:]))
            elif upper.startswith("RETR"):
                self._retr(f, os.path.join(cwd, cmd[5:]))
            elif upper.startswith("MDTM"):
                self._mdtm(f, cmd, cwd)
            elif upper.startswith("RNFR"):
                rnfr = os.path.join(cwd, cmd[5:])
                self._reply(f, "350 Ready for RNTO")
            elif upper.startswith("RNTO"):
                if rnfr in self.uploads:
                    self.uploads[os.path.join(cwd, cmd[5:])] = \
                        self.uploads.pop(rnfr)
                self._reply(f, "250 Rename successful")
            elif upper.startswith("QUIT"):
                self._reply(f, "221 goodbye")
                break
            else:
                # SYST, TYPE, PWD, FEAT, NOOP, ...
                self._reply(f, "200 OK")

    @staticmethod
    def _reply(f, text):
        f.write((text + "\r\n").encode("ascii"))

    @staticmethod
    def _stall(f):
        """Ignore the client until it closes the control connection."""
        while f.readline():
            pass

    def _close_data_listener(self):
        if self._data_listener is not None:
            self._data_listener.close()
            self._data_listener = None

    def _pasv(self, f):
        self._close_data_listener()
        data_sock, data_port = _bind_port()
        data_sock.listen(1)
        self._reply(f, "227 Entering Passive Mode (%s,%d,%d)" %
                    (HOST.replace(".", ","), data_port >> 8, data_port & 0xff))
        self._data_listener = data_sock

    def _epsv(self, f):
        self._close_data_listener()
        data_sock, data_port = _bind_port()
        data_sock.listen(1)
        self._reply(f, "229 Entering Extended Passive Mode (|||%d|)" % data_port)
        self._data_listener = data_sock

    def _port(self, f, cmd):
        # Active mode: connect to the address given in the PORT
        # command once a transfer command is received.
        h1, h2, h3, h4, p1, p2 = cmd[5:].split(",")
        self._close_data_listener()
        self._data_address = ("%s.%s.%s.%s" % (h1, h2, h3, h4),
                              int(p1) * 256 + int(p2))
        self._reply(f, "200 PORT command successful")

    def _data_connection(self, f):
        """Return the data connection for a transfer command, having
        sent the preliminary reply; or None, having sent an error
        reply, if no passive or PORT command came before it on this
        control connection."""
        if self._data_listener is not None:
            self._reply(f, "150 Opening data connection")
            data_conn, _ = self._data_listener.accept()
            self._close_data_listener()
        elif self._data_address is not None:
            self._reply(f, "150 Opening data connection")
            data_conn = socket.create_connection(self._data_address)
            self._data_address = None
        else:
            self._reply(f, "425 No data connection")
            data_conn = None
        return data_conn

    def _list(self, f):
        data_conn = self._data_connection(f)
        if data_conn is None:
            return
        with data_conn:
            data_conn.sendall(_listing().encode("ascii"))
        self._reply(f, "226 Transfer complete")

    def _stor(self, f, name):
        data_conn = self._data_connection(f)
        if data_conn is None:
            return
        content = b""
        with data_conn:
            while True:
                data = data_conn.recv(8192)
                if not data:
                    break
                content += data
        self.uploads[name] = content
        self._reply(f, "226 Transfer complete")

    def _retr(self, f, name):
        if name not in self.uploads:
            self._reply(f, "550 File not found")
            return
        data_conn = self._data_connection(f)
        if data_conn is None:
            return
        with data_conn:
            data_conn.sendall(self.uploads[name])
        self._reply(f, "226 Transfer complete")

    def _mdtm(self, f, cmd, cwd):
        # cmd is like "MDTM / 2003.doc": the filename may have a
        # leading space, and may or may not be preceded by a path.
        # An uploaded file has a fixed modification time.
        if os.path.join(cwd, cmd[5:]) in self.uploads:
            self._reply(f, "213 20261216120000")
            return
        name = cmd[4:].strip().lstrip("/")
        if name in REMOTE_FILES:
            self._reply(f, "213 " + REMOTE_FILES[name]["mtime"])
        else:
            self._reply(f, "550 File not found")

    def stop(self):
        # Shutting down the listener wakes the thread from accept().
        try:
            self.listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.listener.close()
        self.thread.join(timeout=5)
