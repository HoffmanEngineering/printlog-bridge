"""The running job's 3MF, fetched once per job and kept until the next one, so its thumbnail and
settings can be read when the sink asks for them.

A job on the printer's internal storage (a `brtc://` url, `tunnel.py`) is read over port 6000
first; anything else, and a job the tunnel can't read, over FTPS (`ftps.py`)."""

from __future__ import annotations

import asyncio
import contextlib
import ftplib
import logging
import ssl
import threading
from collections.abc import Mapping
from typing import IO, Any, Protocol

from printlog_bridge.core.status import PrinterReport

from .ftps import BambuFtps, FetchCanceled, FilesRefused, FileTooLarge, candidates
from .threemf import ThreeMF, plate_of
from .tls import CertificateChanged
from .tunnel import BambuTunnel, NotServed, TunnelRefused, internal_name

log = logging.getLogger(__name__)

FETCH_TIMEOUT_S = 30.0
WARNING = "files"
"""The `report.warn` topic for a printer that won't let the bridge read its files."""
REFUSED = (
    "the printer refused the access code for its files (FTPS), so usage is logged without "
    "the slicer's grams. Printers on firmware with Authorization Control serve files only with "
    "LAN Only Mode and Developer Mode on."
)
NOT_SERVED = (
    "the job's file is in the printer's internal storage, and this printer's firmware doesn't "
    "hand files out from there, so its usage is logged without the slicer's grams. Sending "
    "prints to external storage (an SD card or USB stick) works around it."
)
TUNNEL_REFUSED = (
    "the printer refused the access code for its internal storage (port 6000), so usage is "
    "logged without the slicer's grams."
)


class JobFiles(Protocol):
    async def open(self, status: Mapping[str, Any]) -> ThreeMF | None:
        """The 3MF of the job `status` describes, or None when it can't be had."""

    def close(self) -> None:
        """Lets go of the file kept."""


class BambuFiles:
    def __init__(
        self,
        printer: str,
        ftps: BambuFtps,
        report: PrinterReport,
        timeout: float = FETCH_TIMEOUT_S,
        tunnel: BambuTunnel | None = None,
    ) -> None:
        self.printer = printer
        self.ftps = ftps
        self.report = report
        self.timeout = timeout
        self.tunnel = tunnel
        self._key: tuple[str, ...] | None = None
        self._file: ThreeMF | None = None
        self._fetching: asyncio.Future | None = None
        """A fetch given up on that hasn't stopped yet: no other starts until it has."""

    async def open(self, status: Mapping[str, Any]) -> ThreeMF | None:
        """`status`'s `url` is the job's `project_file` url, when the tracker has it."""
        subtask = str(status.get("subtask_name") or "")
        gcode_file = str(status.get("gcode_file") or "")
        url = str(status.get("url") or "")
        key = (subtask, gcode_file, str(status.get("gcode_start_time") or ""), url)
        if key == self._key and self._file is not None:
            return self._file
        self.close()
        paths = candidates(subtask, gcode_file)
        internal = internal_name(url) if self.tunnel is not None else None
        if not paths and internal is None:
            return None
        plate = plate_of(gcode_file, status.get("plate_idx"))
        if self._fetching is not None and not self._fetching.done():
            log.info(
                "[printer %s] the job's file is still being fetched from an earlier try: not "
                "fetching it again", self.printer,
            )  # fmt: skip
            return None
        loop = asyncio.get_running_loop()
        cancel = threading.Event()
        fetching = loop.run_in_executor(None, lambda: self._fetch(internal, plate, paths, cancel))
        try:
            found, why = await asyncio.wait_for(asyncio.shield(fetching), self.timeout)
        except FilesRefused:
            log.warning("[printer %s] %s", self.printer, REFUSED)
            self.report.warn(WARNING, REFUSED)
            return None
        except CertificateChanged as e:
            log.warning("[printer %s] can't read the job's file: %s", self.printer, e)
            self.report.warn(WARNING, str(e))
            return None
        except asyncio.CancelledError:  # the adapter stopped
            _give_up(fetching, cancel)
            raise
        except asyncio.TimeoutError:
            _give_up(fetching, cancel)
            self._fetching = fetching
            log.warning(
                "[printer %s] the job's file didn't arrive within %gs, so its usage is logged "
                "without the slicer's grams", self.printer, self.timeout,
            )  # fmt: skip
            return None
        except (OSError, EOFError, ftplib.Error, ssl.SSLError, FileTooLarge, FetchCanceled) as e:
            log.warning(
                "[printer %s] can't read the job's file over FTPS (%s), so its usage is logged "
                "without the slicer's grams", self.printer, e,
            )  # fmt: skip
            return None
        self.report.warn(WARNING, None)
        if found is None:
            if why is not None:
                log.info("[printer %s] %s", self.printer, why)
            else:
                looked = [f"{internal} in internal storage"] if internal else []
                log.info(
                    "[printer %s] the job's file isn't on the printer's storage (looked for %s)",
                    self.printer, ", ".join(looked + paths),
                )  # fmt: skip
            return None
        path, file = found
        try:
            self._file = ThreeMF(file)
        except Exception as e:  # a broken ZIP, or not one
            file.close()
            log.warning("[printer %s] can't read %s as a 3MF: %s", self.printer, path, e)
            return None
        self._key = key
        return self._file

    def close(self) -> None:
        if self._file is not None:
            with contextlib.suppress(Exception):
                self._file.close()
        self._file = None
        self._key = None

    def _fetch(
        self, internal: str | None, plate: int | None, paths: list[str], cancel: threading.Event
    ) -> tuple[tuple[str, IO[bytes]] | None, str | None]:
        """Blocking. The job's file, from internal storage over port 6000 when `internal` names
        it, else (or when that fails) from the first of `paths` over FTPS; with why the tunnel
        couldn't read it, when it couldn't."""
        why = None
        if internal is not None and self.tunnel is not None:
            try:
                found = self.tunnel.fetch(internal, plate, cancel=cancel)
            except NotServed:
                why = NOT_SERVED
            except TunnelRefused:
                why = TUNNEL_REFUSED
            except (OSError, EOFError, ssl.SSLError, FileTooLarge) as e:
                why = (
                    f"can't read the job's file over port 6000 ({e}), so its usage is logged "
                    "without the slicer's grams"
                )
            else:
                if found is not None:
                    return found, None
        if cancel.is_set():
            raise FetchCanceled(internal or "the job's file")
        if not paths:
            return None, why
        return self.ftps.fetch(paths, cancel=cancel), why


def _give_up(fetching: asyncio.Future, cancel: threading.Event) -> None:
    """Stops a fetch nobody waits for: its thread stops at its next block, and a file it still
    returns is closed."""
    cancel.set()
    fetching.add_done_callback(_close_late_file)


def _close_late_file(fetching: asyncio.Future) -> None:
    """A fetch given up on that still returned a file: nobody will read it."""
    if fetching.cancelled() or fetching.exception() is not None:
        return
    found, _ = fetching.result()
    if found is not None:
        with contextlib.suppress(Exception):
            found[1].close()
