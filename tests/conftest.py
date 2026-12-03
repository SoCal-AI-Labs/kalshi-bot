import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from kalshi_bot.config import Settings
from kalshi_bot.journal import Journal
from kalshi_bot.models import OrderIntent, Snapshot, usd, utcnow
from kalshi_bot.risk import RiskManager


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Tests must use httpx.MockTransport")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)


@pytest.fixture
def key_file(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "test.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    return key, path


@pytest.fixture
def journal(tmp_path):
    value = Journal(tmp_path / "data", "test")
    yield value
    value.close()


@pytest.fixture
def risk(journal, tmp_path):
    return RiskManager(Settings(), journal, tmp_path / "STOP")


@pytest.fixture
def intent():
    return OrderIntent(ticker="TEST-MARKET", side="yes", price=usd("0.47"), qty=10, reason="test forecast")


@pytest.fixture
def snapshot():
    return Snapshot(cash=usd(50), equity=usd(50), exposure=usd(0), observed_at=utcnow())
