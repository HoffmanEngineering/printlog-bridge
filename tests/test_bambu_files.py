"""A Bambu job's 3MF: finding it over FTPS (against `tests/fake_bambu.py`) and reading it."""

from __future__ import annotations

import asyncio
import io
import threading
import time

import pytest
from fake_bambu import ACCESS_CODE, HISTORY, PNG, FakeFtps, FakeTunnel, certificate, make_3mf

from printlog_bridge.adapters.bambu.files import BambuFiles
from printlog_bridge.adapters.bambu.ftps import (
    BambuFtps,
    FetchCanceled,
    FilesRefused,
    FileTooLarge,
    candidates,
)
from printlog_bridge.adapters.bambu.threemf import Filament, ThreeMF, plate_of
from printlog_bridge.adapters.bambu.tls import CertificateChanged
from printlog_bridge.adapters.bambu.tunnel import BambuTunnel
from printlog_bridge.core.status import NullReport


@pytest.fixture
def ftps(tmp_path_factory):
    server = FakeFtps(*certificate(tmp_path_factory.mktemp("tls")))
    server.start()
    yield server
    server.close()


@pytest.fixture
def tunnel(tmp_path_factory):
    server = FakeTunnel(*certificate(tmp_path_factory.mktemp("tls")))
    server.start()
    yield server
    server.close()


def client(server: FakeFtps, password: str = ACCESS_CODE, **options) -> BambuFtps:
    return BambuFtps("127.0.0.1", password, port=server.port, timeout=5, **options)


def files_for(ftps: FakeFtps, tunnel: FakeTunnel) -> BambuFiles:
    return BambuFiles(
        "p3c",
        client(ftps),
        NullReport(),
        tunnel=BambuTunnel("127.0.0.1", ACCESS_CODE, port=tunnel.port, timeout=5),
    )


class TestCandidates:
    def test_a_lan_print_of_a_sliced_file(self):
        assert candidates("36mm", "36mm.gcode.3mf") == [
            "/cache/36mm.gcode.3mf",
            "/36mm.gcode.3mf",
            "/cache/36mm.3mf",
            "/36mm.3mf",
        ]

    def test_a_cloud_print_names_a_plate_on_the_ram_disk_which_is_skipped(self):
        assert candidates("Shadowbox", "/data/Metadata/plate_3.gcode") == [
            "/cache/Shadowbox.gcode.3mf",
            "/Shadowbox.gcode.3mf",
            "/cache/Shadowbox.3mf",
            "/Shadowbox.3mf",
        ]

    def test_a_full_path_is_tried_first(self):
        assert candidates("", "/sdcard/parts/Box.gcode.3mf")[:2] == [
            "/sdcard/parts/Box.gcode.3mf",
            "/cache/Box.gcode.3mf",
        ]


class TestFetch:
    def test_finds_the_file_in_the_cache_and_reads_it(self, ftps):
        ftps.files["/cache/Benchy.3mf"] = make_3mf()

        path, file = client(ftps).fetch(candidates("Benchy", "/data/Metadata/plate_1.gcode"))

        with file:
            assert path == "/cache/Benchy.3mf"
            assert file.read() == ftps.files["/cache/Benchy.3mf"]

    def test_the_fetched_file_opens_as_a_3mf(self, ftps):
        ftps.files["/Box.gcode.3mf"] = make_3mf()

        _, file = client(ftps).fetch(["/Box.gcode.3mf"])

        three = ThreeMF(file)
        assert three.plate(None) is not None
        three.close()

    def test_nothing_found_is_none(self, ftps):
        assert client(ftps).fetch(["/cache/missing.3mf"]) is None

    def test_a_wrong_access_code_is_refused(self, ftps):
        with pytest.raises(FilesRefused):
            client(ftps, password="00000000").fetch(["/a.3mf"])

    def test_a_file_over_the_limit_isnt_fetched(self, ftps):
        ftps.files["/big.3mf"] = b"x" * 2000

        with pytest.raises(FileTooLarge):
            client(ftps).fetch(["/big.3mf"], max_bytes=1000)
        assert ftps.retrieved == []

    def test_the_certificate_is_checked_before_logging_in(self, ftps):
        def refuse(der: bytes) -> None:
            assert der
            raise CertificateChanged("no")

        with pytest.raises(CertificateChanged):
            client(ftps, verify=refuse).probe()
        assert ftps.logins == 0

    def test_probe_logs_in(self, ftps):
        client(ftps).probe()
        assert ftps.logins == 1


class TestThreeMF:
    def test_reads_each_plates_filaments(self):
        three = ThreeMF(
            io.BytesIO(
                make_3mf({1: [(1, "PLA", 4.0, 12.0)], 2: [(1, "PLA", 1, 3), (3, "PETG", 2, 6)]})
            )
        )

        plate = three.plate(2)
        assert plate is not None
        assert plate.filaments == (
            Filament(1, "PLA", "#FF0000", 3.0, 1.0),
            Filament(3, "PETG", "#FF0000", 6.0, 2.0),
        )
        assert plate.prediction_s == 3600
        assert plate.weight_g == 9.0

    def test_with_one_plate_the_plate_needs_no_number(self):
        three = ThreeMF(io.BytesIO(make_3mf()))

        assert three.plate(None) == three.plate(1)
        assert three.thumbnail(None) == PNG

    def test_with_several_plates_an_unknown_plate_is_none(self):
        three = ThreeMF(io.BytesIO(make_3mf({1: [], 2: []})))

        assert three.plate(None) is None
        assert three.thumbnail(None) is None

    def test_reads_the_project_settings(self):
        three = ThreeMF(io.BytesIO(make_3mf(settings={"layer_height": "0.16"})))

        assert three.settings() == {"layer_height": "0.16"}

    def test_the_plate_comes_from_gcode_file_or_plate_idx(self):
        assert plate_of("/data/Metadata/plate_3.gcode") == 3
        assert plate_of("Box.gcode.3mf", 2) == 2
        assert plate_of("Box.gcode.3mf", "0") is None
        assert plate_of("", None) is None

    def test_a_canceled_fetch_stops_reading(self, ftps):
        ftps.files["/Box.gcode.3mf"] = make_3mf()
        cancel = threading.Event()
        cancel.set()

        with pytest.raises(FetchCanceled):
            client(ftps).fetch(["/Box.gcode.3mf"], cancel=cancel)


class SlowFtps:
    """A fetch that runs until it is canceled or let go, and then hands back a file anyway, as
    one finishing just as the bridge gave up on it would."""

    def __init__(self) -> None:
        self.calls = 0
        self.honors_cancel = True
        """False: stuck in a read that a cancel can't end."""
        self.canceled = False
        self.go = threading.Event()
        self.finished = threading.Event()
        self.file = io.BytesIO(b"late")

    def fetch(self, paths, cancel=None):
        self.calls += 1
        give_up = time.monotonic() + 3  # so a test that fails doesn't hang
        try:
            while not self.go.is_set() and time.monotonic() < give_up:
                if self.honors_cancel and cancel is not None and cancel.is_set():
                    self.canceled = True
                    break
                time.sleep(0.01)
            return paths[0], self.file
        finally:
            self.finished.set()


class TestBambuFiles:
    STATUS = {"subtask_name": "Box", "gcode_file": "Box.gcode.3mf", "gcode_start_time": "1"}

    def test_a_fetch_that_times_out_is_canceled_and_its_late_file_closed(self):
        slow = SlowFtps()

        async def scenario():
            files = BambuFiles("x1c", slow, NullReport(), timeout=0.1)  # type: ignore[arg-type]
            found = await files.open(self.STATUS)
            assert await asyncio.get_running_loop().run_in_executor(None, slow.finished.wait, 5)
            await asyncio.sleep(0.05)  # the late result's callback
            return found

        assert asyncio.run(scenario()) is None
        assert slow.canceled
        assert slow.file.closed

    def test_a_job_on_internal_storage_is_read_over_port_6000(self, ftps, tunnel):
        tunnel.models[HISTORY + "Box.gcode.3mf"] = make_3mf()
        status = {**self.STATUS, "url": "brtc://emmc/Box.gcode.3mf",
                  "gcode_file": "/data/Metadata/plate_1.gcode"}  # fmt: skip

        three = asyncio.run(files_for(ftps, tunnel).open(status))

        assert three is not None and three.plate(1) is not None
        assert three.thumbnail(1) == PNG
        assert ftps.retrieved == []

    def test_firmware_that_keeps_it_to_itself_falls_back_to_a_copy_on_the_card(self, ftps, tunnel):
        tunnel.models[HISTORY + "Box.gcode.3mf"] = make_3mf()
        tunnel.allow = False
        ftps.files["/cache/Box.gcode.3mf"] = make_3mf()

        three = asyncio.run(
            files_for(ftps, tunnel).open({**self.STATUS, "url": "brtc://emmc/Box.gcode.3mf"})
        )

        assert three is not None
        assert ftps.retrieved == ["/cache/Box.gcode.3mf"]

    def test_with_no_copy_either_the_reason_is_logged(self, ftps, tunnel, caplog):
        tunnel.models[HISTORY + "Box.gcode.3mf"] = make_3mf()
        tunnel.allow = False

        with caplog.at_level("INFO"):
            three = asyncio.run(
                files_for(ftps, tunnel).open({**self.STATUS, "url": "brtc://emmc/Box.gcode.3mf"})
            )

        assert three is None
        assert "internal storage" in caplog.text
        assert "external storage" in caplog.text

    def test_a_job_on_the_card_never_uses_port_6000(self, ftps, tunnel):
        ftps.files["/Box.gcode.3mf"] = make_3mf()

        three = asyncio.run(
            files_for(ftps, tunnel).open({**self.STATUS, "url": "ftp://Box.gcode.3mf"})
        )

        assert three is not None
        assert tunnel.requests == [] and tunnel.logins == 0

    def test_no_second_fetch_starts_while_one_runs(self):
        slow = SlowFtps()

        async def scenario():
            files = BambuFiles("x1c", slow, NullReport(), timeout=0.1)  # type: ignore[arg-type]
            slow.honors_cancel = False
            first = await files.open(self.STATUS)
            second = await files.open(self.STATUS)
            slow.go.set()
            await asyncio.get_running_loop().run_in_executor(None, slow.finished.wait, 5)
            return first, second, slow.calls

        assert asyncio.run(scenario()) == (None, None, 1)
