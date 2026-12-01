"""Firmware 7.18+ challenge-response authentication.

Seestar firmware 7.18 introduced a mandatory RSA challenge-response
handshake on port 4700.  The telescope sends a random challenge string;
the client must sign it with a private RSA key (SHA-1, PKCS#1 v1.5) and
return the base64-encoded signature.

The private key is the same for all devices — it is embedded inside ZWO's
Android APK (``libopenssllib.so``) and can be extracted with the
``extract_pem.py`` script from the ``seestar-api-research`` repository.

Key discovery order:

1. ``SEESTAR_KEY_PATH`` environment variable
2. ``seestar.pem`` in the current working directory
3. ``~/.seestarpy/seestar.pem``

If no key is found, authentication is silently skipped (backward-compatible
with older firmware that does not require it).

Firmware 10.03 adds whole-message encryption on port 4700.  A successful
``verify_client`` now returns a ``key_envelope`` with ``msg_fmt: "rpc1"``:
a 48-byte secret wrapped (RSA-OAEP-SHA256) under the public half of the
same key.  From then on every request other than ``get_verify_str``,
``verify_client``, ``test_connection`` and the three Wi-Fi methods must be
sent as an AES-128-GCM ``rpc1:`` record, and the firmware closes the socket
on the first plain one.  :func:`authenticate` unwraps the envelope and
returns a :class:`SecureSession` that seals outgoing and opens incoming
lines.  The format follows the clean-room seestar-spec description
(``spec/control/secure-communication.md``, R29-R44).

Signing and encryption use the ``cryptography`` library, a standard
seestarpy dependency.

Example::

    # Option A — set env var and let seestarpy find it automatically:
    #   export SEESTAR_KEY_PATH=/path/to/seestar.pem

    # Option B — place the key where auto-discovery finds it:
    #   cp seestar.pem ~/.seestarpy/seestar.pem

    # Option C — set at runtime:
    from seestarpy import auth
    auth.set_key_path("/path/to/seestar.pem")
"""

import base64
import json
import os
from pathlib import Path


class AuthenticationError(Exception):
    """Raised when telescope authentication fails."""


class SecureChannelError(ConnectionError):
    """Raised when an ``rpc1:`` record from the telescope can't be opened.

    A :class:`ConnectionError`, so the connection pool drops the socket and
    re-authenticates, which is the only way to get a fresh session.
    """


# ── Key discovery ────────────────────────────────────────────────────────────

def _discover_key_path():
    """Return the first key path that exists, or ``None``."""
    env = os.environ.get("SEESTAR_KEY_PATH")
    if env and Path(env).is_file():
        return env

    cwd = Path.cwd() / "seestar.pem"
    if cwd.is_file():
        return str(cwd)

    home = Path.home() / ".seestarpy" / "seestar.pem"
    if home.is_file():
        return str(home)

    return None


KEY_PATH = _discover_key_path()


def set_key_path(path):
    """Override the RSA key path at runtime.

    Parameters
    ----------
    path : str or Path
        Absolute or relative path to the PEM private key file.

    Raises
    ------
    FileNotFoundError
        If *path* does not point to an existing file.
    """
    global KEY_PATH
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Key file not found: {p}")
    KEY_PATH = str(p)


# ── RSA-SHA1 signing ─────────────────────────────────────────────────────────

def _load_private_key(key_path):
    from cryptography.hazmat.primitives import serialization

    with open(key_path, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def _sign_with_cryptography(key_path, challenge):
    """Sign *challenge* using the ``cryptography`` library."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    private_key = _load_private_key(key_path)

    signature = private_key.sign(
        challenge.encode("utf-8"),
        padding.PKCS1v15(),
        hashes.SHA1(),
    )
    return base64.b64encode(signature).decode("ascii")


def sign_challenge(key_path, challenge):
    """Sign a challenge string with RSA-SHA1 and return a base64 signature.

    Parameters
    ----------
    key_path : str
        Path to the PEM private key file.
    challenge : str
        The challenge string received from the telescope.

    Returns
    -------
    str
        Base64-encoded RSA-SHA1 signature.

    Raises
    ------
    ImportError
        If ``cryptography`` is not installed.  It is a standard seestarpy
        dependency, so this means a broken install rather than a missing
        optional extra.
    """
    try:
        return _sign_with_cryptography(key_path, challenge)
    except ImportError:
        raise ImportError(
            "RSA signing requires the 'cryptography' package, a standard "
            "seestarpy dependency.  Try 'pip install -U seestarpy'."
        )


# ── Firmware 10.03+ message encryption ("rpc1") ─────────────────────────────

_RECORD_PREFIX = "rpc1:"
_ENVELOPE_LABEL = b"seestar-rpc-envelope-v1:"   # + the signed challenge
_AAD_PREFIX = b"seestar-field-v1"
# Cipher context "json" plus three empty strings, each as 2-byte length + bytes.
_AAD_CONTEXT = b"".join(len(s).to_bytes(2, "big") + s
                        for s in (b"json", b"", b"", b""))
_HEADER_LEN = 36     # session id (16) + seq (8) + nonce prefix (4) + seq (8)
_TAG_LEN = 16
_TO_DEVICE, _FROM_DEVICE = 0, 1
_ENVELOPE_FIELDS = {"version": 1, "wrap": "RSA-OAEP-SHA256",
                    "kdf": "HKDF-SHA256", "cipher": "AES-128-GCM"}


def _derive_direction(salt, ikm, direction):
    """HKDF-SHA256 → (16-byte AES key, 4-byte nonce prefix) for one direction."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    okm = HKDF(algorithm=hashes.SHA256(), length=20, salt=salt,
               info=f"seestar-rpc-v1/json/{direction}".encode()).derive(ikm)
    return okm[:16], okm[16:]


class SecureSession:
    """Whole-message encryption on one authenticated socket (firmware 10.03+).

    Built from the 48-byte secret in the ``verify_client`` key envelope:
    bytes 0-15 are the session id and HKDF salt, bytes 16-47 the key
    material.  Each direction has its own AES-128-GCM key and nonce prefix.

    A record is ``rpc1:`` + base64(session id, 8-byte big-endian sequence,
    nonce prefix, the sequence again, ciphertext, tag).  Sequences start at
    1 and must strictly increase, so sends on one session have to be
    serialised by the caller (the connection pool already holds a lock).

    The session belongs to its TCP connection; a reconnect must run the
    handshake again.
    """

    def __init__(self, secret):
        if len(secret) != 48:
            raise ValueError(f"session secret must be 48 bytes, got {len(secret)}")
        salt, ikm = secret[:16], secret[16:]
        self.session_id = salt
        self._send_key, self._send_prefix = _derive_direction(salt, ikm, "c2s")
        self._recv_key, _ = _derive_direction(salt, ikm, "s2c")
        self._send_seq = 0
        self._recv_seq = 0

    @staticmethod
    def _aad(direction, header):
        return _AAD_PREFIX + bytes([direction]) + header + _AAD_CONTEXT

    def wrap(self, text):
        """Seal one JSON message (no line ending) as an ``rpc1:`` record."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self._send_seq += 1
        seq = self._send_seq.to_bytes(8, "big")
        header = self.session_id + seq + self._send_prefix + seq
        sealed = AESGCM(self._send_key).encrypt(
            header[24:], text.encode("utf-8"), self._aad(_TO_DEVICE, header))
        return _RECORD_PREFIX + base64.b64encode(header + sealed).decode("ascii")

    def unwrap(self, line):
        """Open an ``rpc1:`` record; any other line is returned unchanged.

        The firmware answers a plain request (``test_connection``, say) in
        plain JSON even on an encrypted socket, so both kinds of line are
        normal here.
        """
        if not line.startswith(_RECORD_PREFIX):
            return line
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        try:
            raw = base64.b64decode(line[len(_RECORD_PREFIX):], validate=True)
        except ValueError as exc:
            raise SecureChannelError(f"rpc1 record is not valid base64: {exc}")
        if len(raw) < _HEADER_LEN + _TAG_LEN:
            raise SecureChannelError("rpc1 record is too short")
        header, sealed = raw[:_HEADER_LEN], raw[_HEADER_LEN:]
        if header[:16] != self.session_id:
            raise SecureChannelError("rpc1 record belongs to another session")
        seq = int.from_bytes(header[16:24], "big")
        if seq <= self._recv_seq:
            raise SecureChannelError(
                f"rpc1 record replayed or out of order (seq {seq})")
        try:
            text = AESGCM(self._recv_key).decrypt(
                header[24:], sealed, self._aad(_FROM_DEVICE, header))
        except InvalidTag:
            raise SecureChannelError("rpc1 record failed authentication")
        self._recv_seq = seq
        return text.decode("utf-8")


def _open_key_envelope(key_path, envelope, challenge):
    """Unwrap ``key_envelope.data`` with the private key → 48-byte secret."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    for field, want in _ENVELOPE_FIELDS.items():
        if envelope.get(field) != want:
            raise AuthenticationError(
                f"Unsupported key envelope: {field}={envelope.get(field)!r}, "
                f"expected {want!r}")
    try:
        secret = _load_private_key(key_path).decrypt(
            base64.b64decode(envelope.get("data") or ""),
            padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()),
                         algorithm=hashes.SHA256(),
                         label=_ENVELOPE_LABEL + challenge.encode("utf-8")),
        )
    except ValueError as exc:
        raise AuthenticationError(
            f"Could not unwrap the firmware's key envelope ({exc}). "
            f"The telescope accepted the signature, so this is unexpected — "
            f"please report it with your firmware version.")
    if len(secret) != 48:
        raise AuthenticationError(
            f"Key envelope held {len(secret)} bytes, expected 48")
    return secret


def _session_from_verify(resp, key_path, challenge):
    """Return a :class:`SecureSession` if ``verify_client`` negotiated rpc1.

    Firmware up to 9.31 replies ``result: 0``; 9.75 adds a ``key_envelope``
    used only for Wi-Fi password fields (no ``msg_fmt``, or ``"enc1"``);
    10.03 sets ``msg_fmt: "rpc1"``.  The app reads the mode from the
    envelope, so do the same.
    """
    result = resp.get("result")
    envelope = result.get("key_envelope") if isinstance(result, dict) else None
    if not isinstance(envelope, dict):
        return None
    fmt = envelope.get("msg_fmt", "none")
    if fmt in ("none", "enc1"):
        return None
    if fmt != "rpc1":
        raise AuthenticationError(
            f"Telescope asked for message format {fmt!r}, which seestarpy "
            f"does not support yet")
    return SecureSession(_open_key_envelope(key_path, envelope, challenge))


def encode_message(msg, session=None):
    """Serialise *msg* for port 4700: JSON + ``\\r\\n``, sealed if *session*."""
    text = json.dumps(msg)
    if session is not None:
        text = session.wrap(text)
    return (text + "\r\n").encode()


# ── JSON-RPC helpers ─────────────────────────────────────────────────────────

_ID_GET_VERIFY = 1001
_ID_VERIFY = 1002
_ID_PI_VERIFIED = 1003


def _send_recv(sock, msg, session=None):
    """Send a JSON-RPC message and read the reply whose ``id`` matches.

    The Seestar interleaves unsolicited events (``PiStatus``, ``temp``, …)
    onto the same socket, so the first ``\\r\\n``-terminated frame after a
    command is not necessarily its reply.  This is especially common while
    a batch stack is running and the device emits a steady stream of status
    events.  We therefore read frames until one carries the same ``id`` we
    sent, skipping events and any stale frames in between.  Without this,
    the handshake intermittently parses an event as the ``verify_client``
    reply and fails with ``code=None`` (observed live on firmware v7.75).

    With a *session* (firmware 10.03+) the message is sent as an ``rpc1:``
    record and encrypted replies are opened before parsing.
    """
    want = msg.get("id")
    sock.sendall(encode_message(msg, session))
    buf = ""
    while True:
        while "\r\n" not in buf:
            chunk = sock.recv(4096).decode("utf-8")
            if not chunk:
                raise ConnectionError("Connection closed during auth handshake")
            buf += chunk
        line, buf = buf.split("\r\n", 1)
        if not line:
            continue
        if session is not None:
            line = session.unwrap(line)
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            continue
        if want is None or (isinstance(frame, dict) and frame.get("id") == want):
            return frame
        # else: interleaved event or unrelated frame — keep reading


async def _async_send_recv(reader, writer, msg, session=None):
    """Async version of :func:`_send_recv` that also matches on ``id``."""
    want = msg.get("id")
    writer.write(encode_message(msg, session))
    await writer.drain()
    while True:
        line = await reader.readuntil(separator=b"\r\n")
        text = line.decode().strip()
        if not text:
            continue
        if session is not None:
            text = session.unwrap(text)
        try:
            frame = json.loads(text)
        except json.JSONDecodeError:
            continue
        if want is None or (isinstance(frame, dict) and frame.get("id") == want):
            return frame


# ── Authentication handshake ─────────────────────────────────────────────────

def _run_handshake(send_recv, key_path):
    """Core handshake logic shared by sync and async paths.

    Parameters
    ----------
    send_recv : callable
        A function ``(msg_dict, session=None) -> response_dict``.
    key_path : str
        Path to the PEM private key.

    Returns
    -------
    bool or SecureSession
        ``True`` if authentication succeeded or was not required, or the
        :class:`SecureSession` when the firmware negotiated whole-message
        encryption (10.03+).

    Raises
    ------
    AuthenticationError
        If the telescope rejects the signature.
    """
    # Step 1 — request challenge
    resp = send_recv({
        "id": _ID_GET_VERIFY,
        "method": "get_verify_str",
        "params": "verify",
    })

    code = resp.get("code")
    if code == 103:
        # Method not found — old firmware, no auth needed.
        return True

    result = resp.get("result")
    challenge = result.get("str") if isinstance(result, dict) else result
    if not isinstance(challenge, str) or challenge == "":
        # No valid challenge — treat as old firmware.
        return True

    # Step 2 — sign and send
    sig = sign_challenge(key_path, challenge)

    resp = send_recv({
        "id": _ID_VERIFY,
        "method": "verify_client",
        "params": {"sign": sig, "data": challenge},
    })

    if resp.get("code") != 0:
        raise AuthenticationError(
            f"Telescope rejected verify_client (code={resp.get('code')}). "
            f"The challenge was signed but the signature was not accepted, so "
            f"the signing key does not match this firmware — re-extract the "
            f"key from the matching APK with: "
            f"python -m seestarpy.extract_pem <path_to_apk>"
        )

    session = _session_from_verify(resp, key_path, challenge)

    # Step 3 — confirm.  Firmware 10.03 closes the socket on any plain
    # request outside its short allow-list, and pi_is_verified isn't on it,
    # so on an rpc1 connection this one has to be encrypted already.
    resp = send_recv({
        "id": _ID_PI_VERIFIED,
        "method": "pi_is_verified",
        "params": "verify",
    }, session)
    if resp.get("code") != 0:
        # Non-fatal — matches behaviour of the official app.
        print(f"[auth] WARNING: pi_is_verified returned code={resp.get('code')} — proceeding")

    return session or True


def authenticate(sock, key_path=None):
    """Perform the 3-step auth handshake on a synchronous socket.

    Parameters
    ----------
    sock : socket.socket
        A connected TCP socket to the Seestar (port 4700).
    key_path : str, optional
        Path to the PEM key file.  Defaults to :data:`KEY_PATH`.

    Returns
    -------
    bool or SecureSession
        ``True`` if authentication succeeded or was not required.  On
        firmware 10.03+ the :class:`SecureSession` for this socket instead:
        every later message on it must go through
        :func:`encode_message` / :meth:`SecureSession.unwrap`.

    Raises
    ------
    AuthenticationError
        If the telescope rejects the client signature.
    """
    key_path = key_path or KEY_PATH
    if key_path is None:
        return True  # no key configured — skip auth

    # Guard against a never-arriving reply (the id-matching loop in
    # _send_recv would otherwise block forever on a quiet socket).
    prev_timeout = sock.gettimeout()
    if prev_timeout is None:
        sock.settimeout(15)

    def send_recv(msg, session=None):
        return _send_recv(sock, msg, session)

    try:
        return _run_handshake(send_recv, key_path)
    finally:
        sock.settimeout(prev_timeout)


async def authenticate_async(reader, writer, key_path=None):
    """Perform the 3-step auth handshake on an async connection.

    Parameters
    ----------
    reader : asyncio.StreamReader
    writer : asyncio.StreamWriter
    key_path : str, optional
        Path to the PEM key file.  Defaults to :data:`KEY_PATH`.

    Returns
    -------
    bool or SecureSession
        ``True`` if authentication succeeded or was not required.  On
        firmware 10.03+ the :class:`SecureSession` for this socket instead:
        every later message on it must go through
        :func:`encode_message` / :meth:`SecureSession.unwrap`.

    Raises
    ------
    AuthenticationError
        If the telescope rejects the client signature.
    """
    key_path = key_path or KEY_PATH
    if key_path is None:
        return True

    async def send_recv(msg, session=None):
        return await _async_send_recv(reader, writer, msg, session)

    # _run_handshake expects a plain callable, but send_recv is async.
    # Inline the steps here to keep things straightforward.

    # Step 1 — request challenge
    resp = await send_recv({
        "id": _ID_GET_VERIFY,
        "method": "get_verify_str",
        "params": "verify",
    })

    code = resp.get("code")
    if code == 103:
        return True

    result = resp.get("result")
    challenge = result.get("str") if isinstance(result, dict) else result
    if not isinstance(challenge, str) or challenge == "":
        return True

    # Step 2 — sign and send
    sig = sign_challenge(key_path, challenge)

    resp = await send_recv({
        "id": _ID_VERIFY,
        "method": "verify_client",
        "params": {"sign": sig, "data": challenge},
    })

    if resp.get("code") != 0:
        raise AuthenticationError(
            f"Telescope rejected verify_client (code={resp.get('code')}). "
            f"The challenge was signed but the signature was not accepted, so "
            f"the signing key does not match this firmware — re-extract the "
            f"key from the matching APK with: "
            f"python -m seestarpy.extract_pem <path_to_apk>"
        )

    session = _session_from_verify(resp, key_path, challenge)

    # Step 3 — confirm (encrypted on firmware 10.03+, see _run_handshake)
    resp = await send_recv({
        "id": _ID_PI_VERIFIED,
        "method": "pi_is_verified",
        "params": "verify",
    }, session)
    if resp.get("code") != 0:
        print(f"[auth] WARNING: pi_is_verified returned code={resp.get('code')} — proceeding")

    return session or True
