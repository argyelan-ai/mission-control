"""The local speech service (scripts/stt-server): silence is not sent to the
model, and the language is chosen among those spoken here."""
import importlib.util
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
SERVER = Path(__file__).resolve().parents[2] / "scripts" / "stt-server" / "server.py"


@pytest.fixture(scope="module")
def server():
    if not SERVER.exists():
        pytest.skip("scripts/ is not part of this checkout")
    spec = importlib.util.spec_from_file_location("stt_server_under_test", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _noise(level: float, seconds: float = 3) -> "np.ndarray":
    return np.random.default_rng(1).normal(0, level, int(16000 * seconds))


def test_silence_and_steady_noise_are_nobody_speaking(server):
    assert server.nobody_speaks(np.zeros(48000))
    assert server.nobody_speaks(_noise(0.02))
    assert server.nobody_speaks(np.zeros(100))


def test_bursts_over_noise_are_somebody_speaking(server):
    sound = _noise(0.002)
    for start in range(4000, 44000, 8000):
        sound[start : start + 4000] += _noise(0.05, 0.25)
    assert not server.nobody_speaks(sound)


def test_the_language_is_one_of_those_spoken_here(server):
    seen = {"ru": 0.8, "de": 0.05, "en": 0.07}
    assert server.choose_language(seen, ["de", "en"]) == "de"  # close: the first one
    assert server.choose_language({"ru": 0.8, "de": 0.004, "en": 0.19}, ["de", "en"]) == "en"
    assert server.choose_language(seen, []) is None  # not limited: the model guesses
    assert server.choose_language(seen, ["xx"]) is None
