"""Authenticated encryption and cross-plan duplicate detection for delivery units."""

import base64
import binascii
import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables


@sensitive_variables()
def _stock_keys():
    try:
        master = base64.b64decode(settings.STOCK_MASTER_KEY, altchars=b"-_", validate=True)
        if len(master) != 32:
            raise ValueError
    except (ValueError, binascii.Error):
        raise ValidationError("کلید رمزنگاری موجودی تنظیم نشده یا معتبر نیست.") from None
    material = HKDF(
        algorithm=hashes.SHA256(), length=64, salt=None, info=b"digital-shop/stock/v1",
    ).derive(master)
    return Fernet(base64.urlsafe_b64encode(material[:32])), material[32:]


@sensitive_variables()
def stock_key_identity() -> str:
    _, fingerprint_key = _stock_keys()
    # This domain marker cannot occur in a UTF-8 delivery payload.
    return hmac.new(fingerprint_key, b"\xffstock-key/v1", hashlib.sha256).hexdigest()


@sensitive_variables()
def seal_payload(payload: str) -> tuple[str, str]:
    cipher, fingerprint_key = _stock_keys()
    data = payload.encode("utf-8")
    fingerprint = hmac.new(fingerprint_key, data, hashlib.sha256).hexdigest()
    return cipher.encrypt(data).decode("ascii"), fingerprint


@sensitive_variables()
def open_payload(ciphertext: str) -> str:
    cipher, _ = _stock_keys()
    try:
        return cipher.decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError):
        raise ValidationError("بازخوانی محتوای واحد موجودی ممکن نیست.") from None
