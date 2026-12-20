import pytest

from screend import daemon as dmod
from screend.config import Config


def test_hang_restarts_in_place_then_gives_up(monkeypatch):
    d = dmod.Daemon(Config(source="test", preview=False))
    calls = []
    monkeypatch.setattr(dmod.os, "execv", lambda exe, argv: calls.append((exe, argv)))
    monkeypatch.setattr(dmod.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
    monkeypatch.setattr(dmod.sys, "argv", ["/x/.venv/bin/screend", "run", "--no-preview"])
    monkeypatch.delenv("SCREEND_HANG_RESTARTS", raising=False)
    for n in range(1, dmod.MAX_HANG_RESTARTS + 1):
        d._on_hang("stuck")
        assert dmod.os.environ["SCREEND_HANG_RESTARTS"] == str(n)
    assert len(calls) == dmod.MAX_HANG_RESTARTS
    exe, argv = calls[0]
    assert argv[1:] == ["-m", "screend", "run", "--no-preview"]
    with pytest.raises(SystemExit) as e:
        d._on_hang("stuck again")
    assert e.value.code == 3
