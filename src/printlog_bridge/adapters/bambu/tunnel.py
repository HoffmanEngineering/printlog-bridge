"""Reading a job's 3MF from a Bambu Lab printer's internal storage, over port 6000. Read only.

Newer printers (H2, P2S, X2D, P3C and H3C) keep a job sent with Bambu Studio's Print button on
their internal storage: the `project_file` report's `url` is `brtc://emmc/<name>.gcode.3mf`.
Their FTPS server shows only the SD card or USB stick, so that file isn't there. Bambu Studio's
file browser reads it over the printer's port 6000 service ("BambuTunnelLocal"), which is
described in ClusterM/open-bamboo-networking (`research/06.04-port-6000.md` and
`research/09.06-commands.md`); this follows that description (no code of that project is used):

- TLS from the first byte (the certificate is pinned like MQTT's and FTPS's), then frames of a
  16-byte little-endian header (payload length, magic, a sequence number, 0) and a payload.
- A login frame (`bblp` and the LAN access code, 8 bytes each, NUL-padded), answered with four
  zero bytes; a setup frame (JSON) answered with `result` 0; then JSON requests
  `{"mtype":12289,"cmdtype":N,"sequence":S,"req":{...}}`, each answered with JSON on the same
  `sequence`, followed by `\\n\\n` and binary data when there is some.
- `REQUEST_MEDIA_ABILITY` (7) says whether the firmware hands out files from internal storage
  (`allow_internal_model_download`: true on an X2D or P3C; an H2C, H2D or P2S answers every read
  with `2`). `LIST_INFO` (1) lists the models on a storage. `SUB_FILE` (2) with `zip: true`
  returns the members asked for (`<path>#<member>`), packed into one ZIP in fragments: `result`
  1 on each but the last, 0 on the last; 14 when a file or member is missing.

Only the three members the bridge reads are fetched (a few hundred KB at most), not the whole
3MF, and the ZIP they come in opens with `ThreeMF` as a whole 3MF would.
"""

from __future__ import annotations

import contextlib
import json
import posixpath
import random
import socket
import ssl
import struct
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from typing import IO, Any

from .ftps import FetchCanceled, FileTooLarge
from .threemf import PROJECT_SETTINGS, SLICE_INFO
from .tls import client_context

TUNNEL_PORT = 6000
USER = "bblp"
TIMEOUT_S = 15.0
MAX_ZIP_BYTES = 32 * 1024 * 1024
MAX_FRAME_BYTES = 4 * 1024 * 1024
"""Replies are at most 256 KiB; a header saying more is not one."""

LOGIN, LOGIN_ACK = 0x0101013F, 0x0001013F
CTRL, REPLY = 0x0102013F, 0x0002013F
SETUP_MTYPE, CTRL_MTYPE = 12291, 12289
LIST_INFO, SUB_FILE, MEDIA_ABILITY = 1, 2, 7
OK, CONTINUE, REFUSED, MISSING = 0, 1, 2, 14
STORAGES = ("emmc", "internal")
URL_SCHEME = "brtc://"


class TunnelError(OSError):
    """The printer answered in a way the bridge doesn't follow."""


class TunnelRefused(Exception):
    """The printer refused the access code at the login."""


class NotServed(Exception):
    """The printer's firmware doesn't hand out files from its internal storage."""


def internal_name(url: str | None) -> str | None:
    """The file a `brtc://<storage>/<name>` url names (a job on internal storage), else None."""
    if not url or not url.startswith(URL_SCHEME):
        return None
    name = posixpath.basename(url[len(URL_SCHEME) :])
    return name or None


class BambuTunnel:
    """Blocking: run it in a thread."""

    def __init__(
        self,
        host: str,
        password: str,
        *,
        port: int = TUNNEL_PORT,
        verify: Callable[[bytes], None] | None = None,
        timeout: float = TIMEOUT_S,
    ) -> None:
        self.host = host
        self.port = port
        self.password = password
        self.verify = verify
        self.timeout = timeout

    def fetch(
        self,
        name: str,
        plate: int | None,
        *,
        max_bytes: int = MAX_ZIP_BYTES,
        cancel: threading.Event | None = None,
    ) -> tuple[str, IO[bytes]] | None:
        """The job's metadata (`slice_info.config`, `project_settings.config` and the plate's
        picture) from the file `name` on internal storage, as a ZIP in a temporary file the
        caller closes, with the file's path on the printer. None when the printer has no such
        file. Raises `NotServed`, `TunnelRefused`, `FileTooLarge`, `FetchCanceled`,
        `CertificateChanged` (from `verify`), and OSError."""
        cancel = cancel or threading.Event()
        session = self._open()
        try:
            if cancel.is_set():
                raise FetchCanceled(name)
            ability = session.request(MEDIA_ABILITY, {"peer": "studio", "api_version": 2})
            if _reply(ability).get("allow_internal_model_download") is not True:
                raise NotServed(name)
            path = session.find(name)
            if path is None:
                return None
            members = [SLICE_INFO, PROJECT_SETTINGS, f"Metadata/plate_{plate or 1}.png"]
            file = session.members(path, members, max_bytes, cancel)
            if file is None:  # the picture isn't there: the rest without it
                file = session.members(path, members[:2], max_bytes, cancel)
            return (path, file) if file is not None else None
        finally:
            session.close()

    def _open(self) -> _Session:
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            tls = client_context().wrap_socket(raw, server_hostname=None)
        except BaseException:
            raw.close()
            raise
        session = _Session(tls)
        try:
            if self.verify is not None:
                self.verify(tls.getpeercert(binary_form=True) or b"")
            session.login(self.password)
            session.setup()
        except BaseException:
            session.close()
            raise
        return session


class _Session:
    def __init__(self, tls: ssl.SSLSocket) -> None:
        self.tls = tls
        self.frame_seq = random.randint(1, 0x7FFFFFFF)
        self.sequence = 0

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.tls.close()

    def login(self, password: str) -> None:
        user = USER.encode("ascii").ljust(8, b"\0")
        code = password.encode("ascii", errors="replace")[:8].ljust(8, b"\0")
        self._send(LOGIN, user + code)
        try:
            magic, payload = self._frame()
        except EOFError:
            raise TunnelRefused("the printer closed the connection at the login") from None
        if magic != LOGIN_ACK:
            raise TunnelError(f"no login answer (got a frame 0x{magic:08x})")
        if any(payload):
            raise TunnelRefused("the printer refused the access code")

    def setup(self) -> None:
        setup = {
            "sequence": 0,
            "mtype": SETUP_MTYPE,
            "req": {"t_av": 1, "mtype": CTRL_MTYPE, "peer_t": 3,
                    "pid": f"{self.frame_seq:08x}", "ver": "02.03.00.00"},
        }  # fmt: skip
        self._send(CTRL, _json(setup))
        answer, _ = self._message()
        if answer.get("result") != OK:
            raise TunnelError(f"the session setup was answered with {answer.get('result')!r}")

    def request(self, cmdtype: int, req: Mapping[str, Any]) -> dict[str, Any]:
        """The first answer to one request."""
        for answer, _ in self._ask(cmdtype, req):
            return answer
        raise TunnelError("no answer")  # pragma: no cover: _ask yields or raises

    def find(self, name: str) -> str | None:
        """The path of the model file `name` on internal storage, or None."""
        for storage in STORAGES:
            answer = self.request(
                LIST_INFO, {"type": "model", "storage": storage, "api_version": 2,
                            "notify": "DETAIL"},
            )  # fmt: skip
            if answer.get("result") not in (OK, CONTINUE):
                continue
            entries = _reply(answer).get("file_lists")
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, Mapping):
                    continue
                path = str(entry.get("path") or "")
                if entry.get("name") == name or path.endswith("/" + name):
                    return path or None
            return None
        return None

    def members(
        self, path: str, members: list[str], max_bytes: int, cancel: threading.Event
    ) -> IO[bytes] | None:
        """`members` of the file at `path`, as one ZIP in a temporary file; None when the file
        or one of the members isn't there."""
        # Returned to the caller, who closes it; closed here on any failure.
        out = tempfile.TemporaryFile()  # noqa: SIM115
        written = 0
        try:
            request = {"paths": [f"{path}#{member}" for member in members], "zip": True}
            for answer, data in self._ask(SUB_FILE, request):
                if cancel.is_set():
                    raise FetchCanceled(posixpath.basename(path))
                result = answer.get("result")
                if result == MISSING:
                    out.close()
                    return None
                if result == REFUSED:
                    raise NotServed(path)
                if result not in (OK, CONTINUE):
                    raise TunnelError(f"reading {posixpath.basename(path)} answered {result!r}")
                written += len(data)
                if written > max_bytes:
                    raise FileTooLarge(f"{posixpath.basename(path)} is over {max_bytes} bytes")
                out.write(data)
                if result == OK:
                    out.seek(0)
                    return out  # type: ignore[return-value]
            raise TunnelError("no answer")  # pragma: no cover: _ask yields or raises
        except BaseException:
            out.close()
            raise

    def _ask(self, cmdtype: int, req: Mapping[str, Any]) -> Iterator[tuple[dict[str, Any], bytes]]:
        """Sends one request and yields every answer to it, skipping anything else."""
        self.sequence += 1
        sequence = self.sequence
        self._send(
            CTRL,
            _json({"mtype": CTRL_MTYPE, "cmdtype": cmdtype, "sequence": sequence, "req": req}),
        )
        while True:
            answer, data = self._message()
            if answer.get("sequence") == sequence and answer.get("cmdtype") == cmdtype:
                yield answer, data

    def _message(self) -> tuple[dict[str, Any], bytes]:
        magic, payload = self._frame()
        if magic != REPLY:
            raise TunnelError(f"an unexpected frame 0x{magic:08x}")
        return _split(payload)

    def _send(self, magic: int, payload: bytes) -> None:
        header = struct.pack("<IIII", len(payload), magic, self.frame_seq, 0)
        self.frame_seq = (self.frame_seq + 1) & 0xFFFFFFFF
        self.tls.sendall(header + payload)

    def _frame(self) -> tuple[int, bytes]:
        length, magic = struct.unpack_from("<II", self._read(16))
        if length > MAX_FRAME_BYTES:
            raise TunnelError(f"a frame of {length} bytes")
        return magic, self._read(length)

    def _read(self, count: int) -> bytes:
        data = bytearray()
        while len(data) < count:
            chunk = self.tls.recv(count - len(data))
            if not chunk:
                raise EOFError("the printer closed the connection")
            data += chunk
        return bytes(data)


def _json(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def _split(payload: bytes) -> tuple[dict[str, Any], bytes]:
    """A payload's JSON and the binary data after it. The JSON's end is found in the payload
    read as Latin-1, which keeps byte offsets (JSON's own characters are ASCII); the JSON
    itself is then read as UTF-8."""
    try:
        _, end = json.JSONDecoder().raw_decode(payload.decode("latin-1"))
        answer = json.loads(payload[:end].decode("utf-8"))
    except ValueError:
        raise TunnelError("an answer that isn't JSON") from None
    if not isinstance(answer, dict):
        raise TunnelError("an answer that isn't a JSON object")
    data = payload[end:]
    if data.startswith(b"\n\n"):
        data = data[2:]
    elif data.startswith(b"\r\n\r\n"):
        data = data[4:]
    return answer, data


def _reply(answer: Mapping[str, Any]) -> Mapping[str, Any]:
    reply = answer.get("reply")
    return reply if isinstance(reply, Mapping) else {}
