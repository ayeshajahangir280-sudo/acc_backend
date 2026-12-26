"""Credentials are stored encrypted (Fernet). The key comes from EINVOICE_ENCRYPTION_KEY, else it is derived from SECRET_KEY."""
import base64
import hashlib
import json

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

from apps.core.errors import DomainError


def _fernet():
    key = getattr(settings, "EINVOICE_ENCRYPTION_KEY", "") or ""
    raw = key.encode() if key else base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())
    return Fernet(raw)


def encrypt(data: dict) -> str:
    return _fernet().encrypt(json.dumps(data).encode()).decode() if data else ""


def decrypt(token: str) -> dict:
    if not token:
        return {}
    try:
        return json.loads(_fernet().decrypt(token.encode()))
    except InvalidToken:
        raise DomainError("The stored credentials cannot be decrypted (the encryption key changed). Enter them again.", "credentials_unreadable")
