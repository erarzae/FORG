"""Encrypts the GitHub credentials that FORG has to keep."""

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

_VERSION = b"\x01"
_NONCE_BYTES = 12


class CredentialKeyError(ValueError):
    """The key in the settings cannot be used. The message never contains it."""


class CredentialError(ValueError):
    """A stored credential cannot be read, for example because the key was replaced."""


class CredentialCipher:
    def __init__(self, key: SecretStr) -> None:
        try:
            raw = base64.b64decode(
                key.get_secret_value().replace("-", "+").replace("_", "/"), validate=True
            )
        except (binascii.Error, ValueError):
            raw = b""
        if len(raw) != 32:
            raise CredentialKeyError("FORG_CREDENTIAL_KEY must be 32 bytes in base64.")
        self._aead = AESGCM(raw)

    def encrypt(self, value: str, purpose: str) -> bytes:
        """``purpose`` names the owner and use, so a copied value works nowhere else."""
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._aead.encrypt(nonce, value.encode("utf-8"), purpose.encode("utf-8"))
        return _VERSION + nonce + sealed

    def decrypt(self, value: bytes, purpose: str) -> str:
        nonce, sealed = value[1 : 1 + _NONCE_BYTES], value[1 + _NONCE_BYTES :]
        if value[:1] != _VERSION or len(nonce) != _NONCE_BYTES:
            raise CredentialError("A stored credential is damaged.")
        try:
            return self._aead.decrypt(nonce, sealed, purpose.encode("utf-8")).decode("utf-8")
        except InvalidTag as error:
            raise CredentialError("A stored credential cannot be decrypted.") from error
