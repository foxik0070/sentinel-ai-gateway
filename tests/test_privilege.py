"""The gateway reports the rights it measured on itself."""
from unittest import mock

from sentinel_ai_gateway import app as gateway


def level(tmp_path, euid, caps):
    f = tmp_path / "status"
    f.write_text("CapEff:\t%s\n" % caps)
    with mock.patch.object(gateway.os, "geteuid", return_value=euid):
        return gateway.privilege(str(f))


def test_levels(tmp_path):
    assert level(tmp_path, 0, "0") == "root"
    assert level(tmp_path, 61000, "0000000000000400") == "limited"
    assert level(tmp_path, 61000, "0000000000000000") == "none"
