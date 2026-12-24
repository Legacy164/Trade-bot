import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import alpaca_keys as ak  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for v in ["ALPACA_API_KEY", "ALPACA_SECRET_KEY", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY"]:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(ak, "FALLBACK", str(tmp_path / ".sweepbot" / "alpaca_keys.json"))
    monkeypatch.setattr(ak, "_keyring", lambda: None)          # no OS store in this test box


def test_environment_variables_win(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "PKENV")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    assert ak.get_keys() == ("PKENV", "s")


def test_asks_once_then_remembers():
    answers = iter(['"PKABC123"'])                             # quotes from copy-paste are stripped
    k, s = ak.ask(input_fn=lambda _: next(answers), secret_fn=lambda _: " sec ", verify_fn=lambda k, s: "PA1")
    assert (k, s) == ("PKABC123", "sec")
    assert ak.get_keys(interactive=False) == ("PKABC123", "sec")  # second run: no prompt


def test_rejected_keys_are_not_saved():
    def bad(k, s):
        raise ValueError("nope")
    with pytest.raises(SystemExit):
        ak.ask(input_fn=lambda _: "PKX", secret_fn=lambda _: "y", verify_fn=bad, tries=2)
    assert not os.path.exists(ak.FALLBACK)


def test_live_keys_refused():
    with pytest.raises(ValueError, match="LIVE"):
        ak.verify("AKLIVE", "s")


def test_forget():
    ak.save("PK1", "s1")
    ak.forget()
    assert ak._from_store() is None


def test_keyring_used_when_available(monkeypatch):
    store = {}

    class KR:
        def set_password(self, svc, name, v): store[(svc, name)] = v
        def get_password(self, svc, name): return store.get((svc, name))
        def delete_password(self, svc, name): store.pop((svc, name), None)
    monkeypatch.setattr(ak, "_keyring", lambda: KR())
    assert ak.save("PK2", "s2") == "Windows Credential Manager"
    assert not os.path.exists(ak.FALLBACK) and ak._from_store() == ("PK2", "s2")
