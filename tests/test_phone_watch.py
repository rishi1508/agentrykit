"""tools/phone-watch.py: every post names the phone; each known phone has its own events."""
import importlib.util
import json
from pathlib import Path

import pytest

ANN, BOB = "TESTSERIAL0001", "TESTSERIAL0002"   # invented


@pytest.fixture
def pw(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("phone_watch", Path(__file__).parent.parent / "tools/phone-watch.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "STATE_DIR", tmp_path)
    monkeypatch.setattr(mod, "DEVICES", {ANN: "Ann's phone", BOB: "Bob's phone"})
    monkeypatch.setattr(mod, "PROJECTS", {ANN: ("shop", "blog")})
    return mod


def test_config_is_read_from_a_local_file(pw, tmp_path):
    f = tmp_path / "devices.json"
    f.write_text(json.dumps({"devices": {"X1": "Phone one"}, "projects": {"X1": ["shop"]}}))
    assert pw.load_config(f) == ({"X1": "Phone one"}, {"X1": ("shop",)})
    assert pw.load_config(tmp_path / "missing.json") == ({}, {})


def test_every_message_names_the_phone(pw):
    for serial, label in ((ANN, "Ann's phone"), (BOB, "Bob's phone")):
        for state in (pw.ON, pw.UNAUTH, pw.OFF):
            msgs = pw.messages(serial, state)
            assert msgs and all(label in text and serial in text for _, text in msgs)
    assert [t for t, _ in pw.messages(ANN, pw.OFF)] == ["home", "shop", "blog"]
    assert [t for t, _ in pw.messages(BOB, pw.ON)] == ["home"]      # those two projects use Ann's phone only
    assert [t for t, _ in pw.messages(BOB, pw.OFF)] == ["home"]


def test_one_phone_unplugged_while_the_other_stays(pw):
    """One phone left while the other stayed on USB: only the first is announced gone, by name."""
    debs = {s: pw.Debounce(a) for s, a in ((ANN, pw.ON), (BOB, None))}
    both = {ANN: "device", BOB: "device"}
    assert pw.step(debs, both, 0) == []
    assert pw.step(debs, None, 31) == [(BOB, pw.ON)]          # Bob's phone gets its own connect
    assert pw.step(debs, {BOB: "device"}, 100) == []          # Ann's unplug, still debouncing
    assert pw.step(debs, None, 131) == [(ANN, pw.OFF)]
    assert pw.step(debs, None, 500) == []
    text = pw.messages(ANN, pw.OFF)[0][1]
    assert text.startswith("Ann's phone") and "Bob" not in text
    assert pw.step(debs, {}, 600) == [] and pw.step(debs, None, 631) == [(BOB, pw.OFF)]


def test_unknown_serials_and_emulators_ignored(pw):
    debs = {s: pw.Debounce(None) for s in pw.DEVICES}
    devices = pw.parse("emulator-5554\tdevice\nXYZ\tdevice\n")
    assert devices == {"XYZ": "device"}
    pw.step(debs, devices, 0)
    assert sorted(pw.step(debs, None, 31)) == sorted((s, pw.OFF) for s in pw.DEVICES)


def test_flap_is_debounced_per_phone(pw):
    debs = {ANN: pw.Debounce(pw.ON), BOB: pw.Debounce(pw.ON)}
    pw.step(debs, {BOB: "device"}, 0)
    pw.step(debs, {ANN: "device", BOB: "device"}, 10)
    assert pw.step(debs, None, 100) == []


def test_state_file_per_phone_and_old_format(pw, tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"announced": "gone", "at": 1}))
    assert pw.load_announced() == {ANN: "gone"}                  # an old file names no phone: the first one
    debs = {ANN: pw.Debounce(pw.OFF), BOB: pw.Debounce(pw.ON)}
    pw.save_announced(debs)
    assert pw.load_announced() == {ANN: pw.OFF, BOB: pw.ON}
    (tmp_path / "state.json").write_text("not json")
    assert pw.load_announced() == {}


def test_announce_sends_named_posts(pw, monkeypatch):
    sent = []
    monkeypatch.setattr(pw, "send", lambda target, text: sent.append((target, text)))
    debs = {BOB: pw.Debounce(pw.ON)}
    pw.announce(BOB, pw.ON, debs)
    assert sent[0] == ("home", f"Bob's phone ({BOB}) connected: it is on USB")
    assert pw.load_announced() == {BOB: pw.ON}
