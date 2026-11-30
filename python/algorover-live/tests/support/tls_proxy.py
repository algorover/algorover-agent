"""A local forward proxy for proxy tests: answers CONNECT over plain TCP or TLS, and a TLS HTTPS target behind it.

The key below only ever signs ``localhost`` for these loopback fixtures.
"""

from __future__ import annotations

import base64
from pathlib import Path
import select
import socket
import ssl
import tempfile
import threading


CERTIFICATE = """\
-----BEGIN CERTIFICATE-----
MIIDJzCCAg+gAwIBAgIUUyKWK9YgxE57LuKq+ajg4x5NbDowDQYJKoZIhvcNAQEL
BQAwFDESMBAGA1UEAwwJbG9jYWxob3N0MCAXDTI2MTAzMTE2MDczN1oYDzIxMjYx
MDA3MTYwNzM3WjAUMRIwEAYDVQQDDAlsb2NhbGhvc3QwggEiMA0GCSqGSIb3DQEB
AQUAA4IBDwAwggEKAoIBAQDKXLj1jDCMfcHGQ7093rWPrymL357BA8m19STUSgrv
z7Opupf719cyuWCxSd1Sshn6haitrd6sPBho/f89xWtZRe30t34ou57DP7OCy0+k
itNy0AVPilcpS9yXT/G6pLuPmtmpyU+UXPWrsrNC/Nc3+KeRfzfCWurowuYrsvY7
MLN9EHUGQLxaJ9aCu4oSZKWTpzCCcXjildFfKkb1MjnmzkeAPKkMnqNOt3JfKi0w
h2a00ORfX+zf+bwxVnH8SffBfx4bl5+GSZiC0VYWHo3cBDk33BJ+iQLZcbntsIor
nM1EwJp3AnUIgdR5+UoLs1R95ZJzhqahJ0gSSWP6ENaFAgMBAAGjbzBtMB0GA1Ud
DgQWBBQb4TCzBs482+GtwwRvQMBvsBfu3DAfBgNVHSMEGDAWgBQb4TCzBs482+Gt
wwRvQMBvsBfu3DAPBgNVHRMBAf8EBTADAQH/MBoGA1UdEQQTMBGCCWxvY2FsaG9z
dIcEfwAAATANBgkqhkiG9w0BAQsFAAOCAQEAtlAbIQz2jc89cQcZ+xml+yChS1N3
Ejk2O4ivklMcsWQjnXkBgum7EV2f4V20woCSkITbm103CzYs3l4QXY7NhjBu6vn2
vdwVvAFOcF8HqUKEdaPIsURKKwsqo9km4C4gIBMwvRoEGz2+oaTTfk8n/CqfClmD
NPnGQrvD+6f/nepIkfqKi8Qk6X/Y2BZ8FMC8I4AY3rsXjJ3/JcSpm6HcQun7StSc
QaaXXY2pj1K2GKuvD9IcDJmXXl+88bNjN5g8kdQiTH2ZUE9YInPyXzccFIakl/4a
PG8H9wesK+suGgLBq5sHrO4fPX5f8nT+zVR4CXoOba89efq+Nij46Fxn3Q==
-----END CERTIFICATE-----
"""
PRIVATE_KEY = """\
-----BEGIN PRIVATE KEY-----
MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQDKXLj1jDCMfcHG
Q7093rWPrymL357BA8m19STUSgrvz7Opupf719cyuWCxSd1Sshn6haitrd6sPBho
/f89xWtZRe30t34ou57DP7OCy0+kitNy0AVPilcpS9yXT/G6pLuPmtmpyU+UXPWr
srNC/Nc3+KeRfzfCWurowuYrsvY7MLN9EHUGQLxaJ9aCu4oSZKWTpzCCcXjildFf
Kkb1MjnmzkeAPKkMnqNOt3JfKi0wh2a00ORfX+zf+bwxVnH8SffBfx4bl5+GSZiC
0VYWHo3cBDk33BJ+iQLZcbntsIornM1EwJp3AnUIgdR5+UoLs1R95ZJzhqahJ0gS
SWP6ENaFAgMBAAECggEANXQjuVz0MBBCANzA3th27kLvPw7tUP/upt1gAqGiXPFo
/HMZFYHQywnTxFEGIQOBwD7RLTuJ38YqDoXVh9wfvJ+vuR5FOX5B9EJd6TVKTuUK
8L+JP5cD6hkrZl7MNCiykL7vMx3FoyOhE18rYg0GzrakkNbhhDne5mghQ7bMuxpr
7KQ8pjQZ3gSrpxXHxs6fvscSDET51szyd/wCKb8JrhBMfLIUr1qaJmjnoGJx3vmH
DdkZqsO1vc3p7QKZ6S58LcUyu7k9X36pzbmEvfWWxg3z3JiMcBznXN7DZQMGFHq0
PbCm5L9X1IYQqwzowfONnbLjOa75hg0kOIOLv9ZvywKBgQD6Vx346s9Cew+h9Xmv
4I1Lby+ihlSn6C7aFbn441jzXu7ydDJgd5+Cly4HccKscrLmqKE41k4/wKJXHcJd
CDG1JTx0CSDi6UOVi0SjUErPQAKgjvRVP261arxlw2ZYga84QgSrIErC3b0ywhzW
/NYAN3KbHSk6Qfr8wLpEEwUxxwKBgQDO7+y+KHXUfVxtMWGamSStU1rJlQ49xLBA
J7Fxe52slIvAIEERIOZ4D63TKaYj9rSnc6HkKP6A820yNRZbTXOyEfGp7svAMEXl
6vuIqELk4NU9y4orJ6Tm60HWzfDb9AxJKlKjAVvJzM6+Z6pZ3JLohvI/EnxXd//Y
ZHgDw1C1UwKBgQCdxT+ve5SpqlL82G8bh+Kkkusre4to0qyMZzrwf5+0qbTf+pkx
MNLHg63PpUNyWUskkUwiPPXNugLV8nxnE134cwI5gvNF7orYeZAFePncydOeCtoz
y6ljDmSzocUjrH+YbgrxKoXTb9noXmu8llXshwVkeqlb/O9IUdJSSsZwSwKBgBH5
DJrHcNRvvuNM8qk2u9TB9JSleYMr3hL0X5j3n44pqKmbI4uVS+8JjZNVfrSI7M/O
XzUtykzw138Q1UxAwdepb0/PCas7hhad/hK0anrufBbN4sY0v0G/FQzO/ihcXeTM
5Dh8GbjBLQOkhUsguTGw5sFLnbkLFxF4SGQrRos5AoGBAOXotTfmrne5OrpHpiFQ
UAy10GA5nwsQZWm7CglBikCXCtan1kuMm2pYQdCl9Nl4jg3aozq83cdNtu11YB+P
2IYIWjfP4GdPmWGzPHVBRINLcFJzgs3nUSJhB2JcfrGrDO0RI/WtBDaIzfZLqlFx
zbmwjduQw2SJjKApmMs483ko
-----END PRIVATE KEY-----
"""


def trusting_context() -> ssl.SSLContext:
    """A client context that trusts only the fixture certificate."""
    context = ssl.create_default_context(cadata=CERTIFICATE)
    return context


def server_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as directory:
        certificate, key = Path(directory) / "certificate.pem", Path(directory) / "key.pem"
        certificate.write_text(CERTIFICATE, encoding="ascii")
        key.write_text(PRIVATE_KEY, encoding="ascii")
        context.load_cert_chain(certificate, key)
    return context


class _Listener:
    def __init__(self, *, tls: bool) -> None:
        self._context = server_context() if tls else None
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._socket.accept()
            except OSError:
                return
            threading.Thread(target=self._accepted, args=(connection,), daemon=True).start()

    def _accepted(self, connection: socket.socket) -> None:
        try:
            if self._context is not None:
                connection = self._context.wrap_socket(connection, server_side=True)
            self.handle(connection)
        except OSError:
            pass
        finally:
            connection.close()

    def handle(self, connection: socket.socket) -> None:
        raise NotImplementedError

    def close(self) -> None:
        self._socket.close()


def _read_head(connection: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


class HttpsTarget(_Listener):
    """Answers every request with ``status`` and ``body`` over TLS, and remembers what it was asked."""

    def __init__(self, *, status: int = 200, body: bytes = b'{"ok": true}') -> None:
        self.status, self.body = status, body
        self.requests: list[bytes] = []
        super().__init__(tls=True)

    def handle(self, connection: socket.socket) -> None:
        self.requests.append(_read_head(connection))
        connection.sendall(b"HTTP/1.1 %d Status\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                           b"Connection: close\r\n\r\n%s" % (self.status, len(self.body), self.body))


class ForwardProxy(_Listener):
    """CONNECT proxy. ``target_port`` replaces the requested port so any host name reaches the fixture."""

    def __init__(self, *, tls: bool, target_port: int | None = None, connect_status: int = 200) -> None:
        self.target_port, self.connect_status = target_port, connect_status
        self.connects: list[str] = []
        self.authorizations: list[str] = []
        super().__init__(tls=tls)

    def handle(self, connection: socket.socket) -> None:
        head = _read_head(connection).decode("latin-1")
        self.connects.append(head.split(" ")[1] if " " in head else head)
        for line in head.split("\r\n"):
            if line.lower().startswith("proxy-authorization: basic "):
                self.authorizations.append(base64.b64decode(line.split(" ")[2]).decode())
        connection.sendall(b"HTTP/1.1 %d Tunnel\r\n\r\n" % self.connect_status)
        if self.connect_status != 200 or self.target_port is None:
            return
        with socket.create_connection(("127.0.0.1", self.target_port), timeout=5) as upstream:
            self._relay(connection, upstream)

    @staticmethod
    def _relay(left: socket.socket, right: socket.socket) -> None:
        while True:
            pending = [left] if isinstance(left, ssl.SSLSocket) and left.pending() else []
            readable = pending or select.select([left, right], [], [], 5)[0]
            if not readable:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                (right if source is left else left).sendall(data)
