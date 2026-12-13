"""CryptoJS AES(passphrase) request encoding used verbatim by the site's UI.

This is request formatting, not an access-control workaround. Every request still
requires the current user's server-validated session and course permissions.
"""
import base64
import hashlib
import os
from urllib.parse import quote

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding


def encode_course_id(value, salt=None):
    salt = os.urandom(8) if salt is None else salt
    if len(salt) != 8:
        raise ValueError("CryptoJS salt must have 8 bytes")
    previous = b""
    material = b""
    while len(material) < 48:
        previous = hashlib.md5(previous + b"ivs3.0" + salt).digest()
        material += previous
    pad = padding.PKCS7(128).padder()
    data = pad.update(str(value).encode()) + pad.finalize()
    encryptor = Cipher(algorithms.AES(material[:32]), modes.CBC(material[32:48])).encryptor()
    encrypted = encryptor.update(data) + encryptor.finalize()
    return quote(base64.b64encode(b"Salted__" + salt + encrypted).decode(), safe="~!*'()")
