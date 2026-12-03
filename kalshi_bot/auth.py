"""RSA-PSS request signing. Private key and headers are never logged."""

import base64
import time
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


class Signer:
    def __init__(self, key_id: str, path: Path):
        try:
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
            if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
                raise ValueError()
        except (OSError, ValueError, TypeError):
            raise ValueError("Unable to load an RSA private key (2048+ bits required)") from None
        self._key_id = key_id
        self._key = key

    def headers(self, method: str, path: str, timestamp_ms: int | None = None) -> dict:
        timestamp = str(timestamp_ms if timestamp_ms is not None else time.time_ns() // 1_000_000)
        message = (timestamp + method.upper() + urlsplit(path).path).encode("ascii")
        signature = self._key.sign(message, padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()), salt_length=32), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self._key_id,
                "KALSHI-ACCESS-TIMESTAMP": timestamp,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii")}
