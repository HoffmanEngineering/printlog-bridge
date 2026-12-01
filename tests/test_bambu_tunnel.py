"""Reading a job's 3MF from a Bambu printer's internal storage over port 6000 (against
`FakeTunnel` in `tests/fake_bambu.py`)."""

from __future__ import annotations

import threading

import pytest
from fake_bambu import ACCESS_CODE, HISTORY, PNG, FakeTunnel, certificate, make_3mf

from printlog_bridge.adapters.bambu.ftps import FetchCanceled, FileTooLarge
from printlog_bridge.adapters.bambu.threemf import ThreeMF
from printlog_bridge.adapters.bambu.tls import CertificateChanged
from printlog_bridge.adapters.bambu.tunnel import (
    BambuTunnel,
    NotServed,
    TunnelRefused,
    internal_name,
)

NAME = "Poop_Chute.gcode.3mf"


@pytest.fixture
def tunnel(tmp_path_factory):
    server = FakeTunnel(*certificate(tmp_path_factory.mktemp("tls")))
    server.start()
    yield server
    server.close()


def client(server: FakeTunnel, password: str = ACCESS_CODE, **options) -> BambuTunnel:
    return BambuTunnel("127.0.0.1", password, port=server.port, timeout=5, **options)


def open_3mf(found) -> ThreeMF:
    assert found is not None
    _, file = found
    return ThreeMF(file)


class TestInternalName:
    def test_the_file_of_an_internal_storage_url(self):
        assert internal_name("brtc://emmc/P3C_Poop_Chute.gcode.3mf") == "P3C_Poop_Chute.gcode.3mf"

    @pytest.mark.parametrize(
        "url", ["ftp://Box.gcode.3mf", "file:///sdcard/Box.3mf", "", None, "brtc://emmc/"]
    )
    def test_anything_else_is_none(self, url):
        assert internal_name(url) is None


class TestFetch:
    def test_reads_the_jobs_metadata_as_a_3mf(self, tunnel):
        tunnel.models[HISTORY + NAME] = make_3mf(settings={"layer_height": "0.2"})

        found = client(tunnel).fetch(NAME, 1)

        assert found is not None and found[0] == HISTORY + NAME
        three = open_3mf(found)
        plate = three.plate(1)
        assert plate is not None and plate.weight_g == 12.34
        assert three.thumbnail(1) == PNG
        assert three.settings() == {"layer_height": "0.2"}
        three.close()
        [request] = tunnel.requests_of(2)
        assert request["req"]["zip"] is True
        assert sorted(request["req"]["paths"]) == sorted(
            f"{HISTORY}{NAME}#Metadata/{m}"
            for m in ("slice_info.config", "project_settings.config", "plate_1.png")
        )

    def test_a_zip_in_several_fragments_is_put_together(self, tunnel):
        tunnel.fragment = 100
        tunnel.models[HISTORY + NAME] = make_3mf(settings={"note": "x" * 5000})

        three = open_3mf(client(tunnel).fetch(NAME, 1))

        assert three.settings() == {"note": "x" * 5000}
        three.close()

    def test_the_plate_asked_for_is_the_one_printing(self, tunnel):
        tunnel.models[HISTORY + NAME] = make_3mf({2: [(1, "PLA", 1.0, 3.0)]})

        three = open_3mf(client(tunnel).fetch(NAME, 2))

        assert three.thumbnail(2) == PNG
        three.close()

    def test_a_missing_picture_is_asked_again_without_it(self, tunnel):
        tunnel.models[HISTORY + NAME] = make_3mf()

        three = open_3mf(client(tunnel).fetch(NAME, 3))  # the 3MF has no plate 3

        assert three.plate(1) is not None
        three.close()
        assert len(tunnel.requests_of(2)) == 2

    def test_a_file_not_in_storage_is_none(self, tunnel):
        tunnel.models[HISTORY + "Other.gcode.3mf"] = make_3mf()

        assert client(tunnel).fetch(NAME, 1) is None
        assert tunnel.requests_of(2) == []

    def test_firmware_that_doesnt_serve_internal_files_is_not_served(self, tunnel):
        tunnel.models[HISTORY + NAME] = make_3mf()
        tunnel.allow = False

        with pytest.raises(NotServed):
            client(tunnel).fetch(NAME, 1)
        assert tunnel.requests_of(2) == []

    def test_a_wrong_access_code_is_refused(self, tunnel):
        with pytest.raises(TunnelRefused):
            client(tunnel, password="00000000").fetch(NAME, 1)

    def test_the_certificate_is_checked_before_logging_in(self, tunnel):
        def refuse(der: bytes) -> None:
            assert der
            raise CertificateChanged("no")

        with pytest.raises(CertificateChanged):
            client(tunnel, verify=refuse).fetch(NAME, 1)
        assert tunnel.logins == 0

    def test_a_zip_over_the_limit_is_given_up(self, tunnel):
        tunnel.fragment = 100
        tunnel.models[HISTORY + NAME] = make_3mf(settings={"note": "y" * 5000})

        with pytest.raises(FileTooLarge):
            client(tunnel).fetch(NAME, 1, max_bytes=500)

    def test_a_canceled_fetch_stops(self, tunnel):
        tunnel.models[HISTORY + NAME] = make_3mf()
        cancel = threading.Event()
        cancel.set()

        with pytest.raises(FetchCanceled):
            client(tunnel).fetch(NAME, 1, cancel=cancel)
