"""Unit tests for firmware 10.03 whole-message encryption (``rpc1``).

The telescope side here is written straight from the seestar-spec
description (``spec/control/secure-communication.md`` R13-R16, R29-R41),
byte by byte, and independently of :class:`auth.SecureSession`, so a
mistake in one doesn't silently cancel out in the other.  Nothing here has
been checked against a real 10.03 device yet.
"""

import base64
import json
import os

import pytest

from seestarpy import auth, connection

crypto = pytest.importorskip("cryptography")

from cryptography.exceptions import InvalidSignature  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402
from cryptography.hazmat.primitives.kdf.hkdf import HKDF  # noqa: E402

# Methods firmware 10.03 still takes as plain JSON once a socket is verified.
PLAIN_OK = {"get_verify_str", "verify_client", "test_connection",
            "pi_set_ap", "pi_get_ap", "pi_station_set"}


# ---------------------------------------------------------------------------
# A fake 10.03 telescope
# ---------------------------------------------------------------------------

def _context():
    out = b""
    for s in (b"json", b"", b"", b""):
        out += len(s).to_bytes(2, "big") + s
    return out


class FakeScope:
    """Device side of port 4700 on firmware 10.03, as the spec describes it.

    Acts as a socket: ``sendall`` takes client lines, ``recv`` hands back
    the replies.  A plain request outside :data:`PLAIN_OK` after
    verification closes the connection (R35), as does a bad record.
    """

    def __init__(self, private_key, msg_fmt="rpc1", wrap_key=None,
                 event_before_reply=False):
        self.public_key = private_key.public_key()
        self.wrap_key = (wrap_key or private_key).public_key()
        self.msg_fmt = msg_fmt
        self.event_before_reply = event_before_reply
        self.challenge = base64.b64encode(os.urandom(24)).decode()
        self.secret = None
        self.verified = False
        self.closed = False
        self.out = b""
        self.log = []           # (method, was_encrypted)
        self.send_seq = 0
        self.recv_seq = 0
        self._timeout = None

    # -- socket API used by auth / connection --------------------------------
    def settimeout(self, t):
        self._timeout = t

    def gettimeout(self):
        return self._timeout

    def connect(self, addr):
        pass

    def close(self):
        self.closed = True

    def recv(self, _n):
        if not self.out:
            return b""
        chunk, self.out = self.out, b""
        return chunk

    def sendall(self, data):
        for line in data.decode().split("\r\n"):
            if line and not self.closed:
                self._handle(line)

    # -- crypto, per the spec -------------------------------------------------
    def _keys(self, direction):
        okm = HKDF(algorithm=hashes.SHA256(), length=20,
                   salt=self.secret[:16],
                   info=b"seestar-rpc-v1/json/" + direction).derive(self.secret[16:])
        return okm[:16], okm[16:]

    def seal(self, text):
        key, prefix = self._keys(b"s2c")
        self.send_seq += 1
        seq = self.send_seq.to_bytes(8, "big")
        header = self.secret[:16] + seq + prefix + seq
        aad = b"seestar-field-v1" + b"\x01" + header + _context()
        ct = AESGCM(key).encrypt(prefix + seq, text.encode(), aad)
        return "rpc1:" + base64.b64encode(header + ct).decode()

    def open(self, line):
        raw = base64.b64decode(line[len("rpc1:"):], validate=True)
        header, ct = raw[:36], raw[36:]
        assert header[:16] == self.secret[:16], "wrong session id"
        assert header[16:24] == header[28:36], "sequence copies differ"
        seq = int.from_bytes(header[16:24], "big")
        assert seq > self.recv_seq, "replayed sequence"
        key, prefix = self._keys(b"c2s")
        assert header[24:28] == prefix, "wrong nonce prefix"
        aad = b"seestar-field-v1" + b"\x00" + header + _context()
        text = AESGCM(key).decrypt(header[24:36], ct, aad)
        self.recv_seq = seq
        return text.decode()

    # -- request handling -----------------------------------------------------
    def _handle(self, line):
        encrypted = line.startswith("rpc1:")
        try:
            msg = json.loads(self.open(line) if encrypted else line)
        except Exception:
            self.closed = True
            return
        method = msg.get("method")
        self.log.append((method, encrypted))
        gated = self.verified and self.msg_fmt == "rpc1"
        if gated and not encrypted and method not in PLAIN_OK:
            self.closed = True          # R35: close, no error reply
            return

        if method == "get_verify_str":
            reply = {"id": msg["id"], "code": 0,
                     "result": {"str": self.challenge}}
        elif method == "verify_client":
            sig = base64.b64decode(msg["params"]["sign"])
            try:
                self.public_key.verify(sig, self.challenge.encode(),
                                       padding.PKCS1v15(), hashes.SHA1())
            except InvalidSignature:
                self._reply(encrypted, {"id": msg["id"], "code": 207})
                return
            self.secret = os.urandom(48)
            data = self.wrap_key.encrypt(self.secret, padding.OAEP(
                mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                label=b"seestar-rpc-envelope-v1:" + self.challenge.encode()))
            envelope = {"version": 1, "wrap": "RSA-OAEP-SHA256",
                        "kdf": "HKDF-SHA256", "cipher": "AES-128-GCM",
                        "data": base64.b64encode(data).decode()}
            if self.msg_fmt is not None:
                envelope["msg_fmt"] = self.msg_fmt
            self.verified = True
            reply = {"id": msg["id"], "code": 0,
                     "result": {"key_envelope": envelope}}
        elif method == "pi_is_verified":
            reply = {"id": msg["id"], "code": 0, "result": True}
        else:
            reply = {"id": msg["id"], "code": 0, "method": method,
                     "result": {"echo": method}}

        if self.event_before_reply and gated:
            self.out += (self.seal(json.dumps(
                {"Event": "PiStatus", "temp": 40.1})) + "\r\n").encode()
        self._reply(encrypted, reply)

    def _reply(self, encrypted, reply):
        text = json.dumps(reply)
        if encrypted:               # R39: a reply keeps its request's format
            text = self.seal(text)
        self.out += (text + "\r\n").encode()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=1024)


@pytest.fixture
def key_file(tmp_path, private_key):
    path = tmp_path / "seestar.pem"
    path.write_bytes(private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    return str(path)


def _session_with(scope, key_file):
    session = auth.authenticate(scope, key_path=key_file)
    assert isinstance(session, auth.SecureSession)
    return session


# ---------------------------------------------------------------------------
# Handshake
# ---------------------------------------------------------------------------

class TestHandshake10:
    def test_returns_session_and_encrypts_pi_is_verified(self, private_key,
                                                         key_file):
        """The bug in issue #8: a plain pi_is_verified got the socket closed."""
        scope = FakeScope(private_key)
        _session_with(scope, key_file)
        assert not scope.closed
        assert scope.log == [("get_verify_str", False),
                             ("verify_client", False),
                             ("pi_is_verified", True)]

    def test_skips_encrypted_events_during_handshake(self, private_key,
                                                     key_file):
        scope = FakeScope(private_key, event_before_reply=True)
        _session_with(scope, key_file)
        assert not scope.closed

    def test_firmware_975_envelope_stays_plain(self, private_key, key_file):
        """9.75 sends a key envelope with no msg_fmt: Wi-Fi fields only."""
        scope = FakeScope(private_key, msg_fmt=None)
        assert auth.authenticate(scope, key_path=key_file) is True
        assert scope.log[-1] == ("pi_is_verified", False)

    def test_enc1_stays_plain(self, private_key, key_file):
        scope = FakeScope(private_key, msg_fmt="enc1")
        assert auth.authenticate(scope, key_path=key_file) is True

    def test_unknown_msg_fmt_is_an_error(self, private_key, key_file):
        scope = FakeScope(private_key, msg_fmt="rpc2")
        with pytest.raises(auth.AuthenticationError, match="rpc2"):
            auth.authenticate(scope, key_path=key_file)

    def test_envelope_for_another_key_is_an_error(self, private_key, key_file):
        other = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        scope = FakeScope(private_key, wrap_key=other)
        with pytest.raises(auth.AuthenticationError, match="unwrap"):
            auth.authenticate(scope, key_path=key_file)

    def test_bad_envelope_field_is_an_error(self, key_file):
        with pytest.raises(auth.AuthenticationError, match="cipher"):
            auth._open_key_envelope(key_file, {
                "version": 1, "wrap": "RSA-OAEP-SHA256", "kdf": "HKDF-SHA256",
                "cipher": "AES-256-GCM", "data": ""}, "x" * 32)

    def test_async_handshake(self, private_key, key_file):
        import asyncio

        scope = FakeScope(private_key)

        class Writer:
            def write(self, data):
                scope.sendall(data)

            async def drain(self):
                pass

        class Reader:
            async def readuntil(self, separator=b"\r\n"):
                line, sep, rest = scope.out.partition(separator)
                if not sep:
                    raise asyncio.IncompleteReadError(scope.out, None)
                scope.out = rest
                return line + sep

        result = asyncio.run(
            auth.authenticate_async(Reader(), Writer(), key_path=key_file))
        assert isinstance(result, auth.SecureSession)
        assert scope.log[-1] == ("pi_is_verified", True)


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

class TestRecords:
    def test_round_trip_both_directions(self, private_key, key_file):
        scope = FakeScope(private_key)
        session = _session_with(scope, key_file)
        line = session.wrap('{"id": 7, "method": "get_device_state"}')
        assert line.startswith("rpc1:")
        assert json.loads(scope.open(line))["method"] == "get_device_state"
        reply = scope.seal('{"id": 7, "result": {"a": 1}}')
        assert json.loads(session.unwrap(reply))["result"] == {"a": 1}

    def test_sequence_starts_at_one_and_increases(self):
        session = auth.SecureSession(bytes(range(48)))
        seqs = []
        for _ in range(3):
            raw = base64.b64decode(session.wrap("{}")[len("rpc1:"):])
            seqs.append(int.from_bytes(raw[16:24], "big"))
            assert raw[16:24] == raw[28:36]
            assert raw[:16] == bytes(range(16))
        assert seqs == [1, 2, 3]

    def test_plain_lines_pass_through(self):
        session = auth.SecureSession(bytes(48))
        assert session.unwrap('{"id": 1, "result": 0}') == '{"id": 1, "result": 0}'

    def test_replay_is_rejected(self, private_key, key_file):
        scope = FakeScope(private_key)
        session = _session_with(scope, key_file)
        line = scope.seal('{"Event": "PiStatus"}')
        session.unwrap(line)
        with pytest.raises(auth.SecureChannelError, match="replayed"):
            session.unwrap(line)

    def test_tampered_record_is_rejected(self, private_key, key_file):
        scope = FakeScope(private_key)
        session = _session_with(scope, key_file)
        raw = bytearray(base64.b64decode(scope.seal('{"x": 1}')[5:]))
        raw[-1] ^= 1
        with pytest.raises(auth.SecureChannelError, match="authentication"):
            session.unwrap("rpc1:" + base64.b64encode(bytes(raw)).decode())

    def test_secure_channel_error_triggers_reconnect(self):
        assert issubclass(auth.SecureChannelError, ConnectionError)


# ---------------------------------------------------------------------------
# The pooled connection
# ---------------------------------------------------------------------------

class TestPooledConnection:
    def test_commands_go_encrypted(self, private_key, key_file, monkeypatch):
        scope = FakeScope(private_key, event_before_reply=True)
        monkeypatch.setattr(auth, "KEY_PATH", key_file)
        monkeypatch.setattr(connection, "PERSIST_CONNECTIONS", True)
        monkeypatch.setattr(connection.socket, "socket",
                            lambda *a, **k: scope)
        conn = connection._Connection("10.0.0.9")
        try:
            reply = conn.send({"method": "get_device_state"}, quiet=True)
            assert reply["result"] == {"echo": "get_device_state"}
            # A second command on the same socket keeps the sequence going.
            conn.send({"method": "scope_get_equ_coord"}, quiet=True)
        finally:
            conn.close()
        assert ("get_device_state", True) in scope.log
        assert ("scope_get_equ_coord", True) in scope.log
        assert scope.recv_seq == 3      # pi_is_verified + two commands


class TestDashboardMonitor:
    def test_heartbeats_go_encrypted(self, private_key, key_file):
        from seestarpy.dashboard import monitor as mon

        scope = FakeScope(private_key)
        session = _session_with(scope, key_file)
        m = mon.ScopeMonitor(sn="x", ip="127.0.0.1")
        with pytest.raises(ConnectionError):
            m._read_events(scope, session)   # replies, then the fake runs dry
        assert scope.log[-1] == ("get_device_state", True)
        assert m._rpc["get_device_state"] == {"echo": "get_device_state"}
