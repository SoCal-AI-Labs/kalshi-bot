import base64
import itertools

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from pydantic import ValidationError

from kalshi_bot.auth import Signer
from kalshi_bot.config import DEMO, PROD, Settings, local_path
from kalshi_bot.execution import scope_for


def test_rsa_signature_full_path_query_removed_uppercase_method(key_file):
    key, path = key_file
    signer = Signer("test-key", path)
    headers = signer.headers("get", "/trade-api/v2/portfolio/orders?limit=5", 1700000000123)
    signature = base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"], validate=True)
    pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)
    key.public_key().verify(signature, b"1700000000123GET/trade-api/v2/portfolio/orders", pss, hashes.SHA256())
    with pytest.raises(InvalidSignature):
        key.public_key().verify(signature, b"1700000000123POST/trade-api/v2/portfolio/orders", pss, hashes.SHA256())
    assert headers["KALSHI-ACCESS-TIMESTAMP"] == "1700000000123"
    assert headers["KALSHI-ACCESS-KEY"] == "test-key"


def test_key_error_does_not_echo_material(tmp_path):
    path = tmp_path / "invalid.pem"
    path.write_text("secret-marker")
    with pytest.raises(ValueError) as error:
        Signer("test", path)
    assert "secret-marker" not in str(error.value)


@pytest.mark.parametrize("live,env,enabled", list(itertools.product([False, True], ["demo", "prod"], ["0", "1"])))
def test_three_way_live_gate(live, env, enabled):
    assert Settings(kalshi_env=env, trading_enabled=enabled).live_allowed(live) == (live and env == "prod" and enabled == "1")


def test_default_hosts_and_secrets_hidden():
    assert Settings().base_url == DEMO
    assert Settings(kalshi_env="prod").base_url == PROD
    assert "private-marker" not in repr(Settings(kalshi_api_key_id="private-marker"))


@pytest.mark.parametrize("url", [PROD, "https://external-api.demo.kalshi.co.evil.invalid", "http://external-api.demo.kalshi.co"])
def test_demo_cannot_point_at_prod_or_untrusted_host(url):
    with pytest.raises(ValidationError):
        Settings(kalshi_base_url=url)


def test_private_path_cannot_escape_workspace():
    with pytest.raises(ValueError):
        local_path("../outside.pem")


def test_key_rotation_does_not_reset_risk_scope():
    assert scope_for(Settings(kalshi_api_key_id="old"), False) == scope_for(Settings(kalshi_api_key_id="new"), False)


def test_env_is_explicit_and_overrides_dotenv(monkeypatch, tmp_path):
    import kalshi_bot.config as config
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("BANKROLL_USD=60\nMAX_ORDER_USD=4\nTRADING_ENABLED=0\n")
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    monkeypatch.setenv("MAX_ORDER_USD", "3")
    settings = Settings.load()
    assert settings.bankroll_usd == 60 and settings.max_order_usd == 3


@pytest.mark.parametrize("live,env,enabled", list(itertools.product([False, True], ["demo", "prod"], ["0", "1"])))
def test_write_gate_and_scope(live, env, enabled):
    settings = Settings(kalshi_env=env, trading_enabled=enabled)
    assert settings.write_allowed(live) == (live and enabled == "1")
    assert scope_for(settings, live) == f"{env}-{'live' if live and enabled == '1' else 'dry'}"


@pytest.mark.parametrize("names", ["", "unknown", "crypto,", "crypto,crypto"])
def test_invalid_strategy_selection(names):
    with pytest.raises(ValidationError):
        Settings(strategies=names)
