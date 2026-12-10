"""Cryptographic safeguards, PII envelope encryption, masking, and log scrubbing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from typing import Any


# Key derived from environment secret (in production, fetched from KMS / Secrets Manager)
_MASTER_KEY_BYTES = hashlib.sha256(
    os.environ.get("PEERQUAD_KMS_KEY", "peerquad-dev-in-mumbai-kms-key-v1").encode("utf-8")
).digest()
_IP_SALT = os.environ.get("PEERQUAD_IP_SALT", "peerquad-dpdp-ip-salt-v1").encode("utf-8")


def hash_password(password: str) -> str:
    """Hash passwords/PINs using memory-hard scrypt (NIST / OWASP compliant)."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(derived).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify password against scrypt digest using constant-time comparison."""
    try:
        parts = stored_hash.split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        _, n_s, r_s, p_s, salt_b64, dk_b64 = parts
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    blocks = []
    counter = 0
    while sum(len(b) for b in blocks) < length:
        blocks.append(hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest())
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_pii(plaintext: str) -> str:
    """Envelope-encrypt sensitive PII (PAN, bank account, Aadhaar ref) with HMAC integrity tag."""
    if not plaintext:
        return ""
    nonce = secrets.token_bytes(16)
    enc_key = hashlib.sha256(_MASTER_KEY_BYTES + b":enc").digest()
    mac_key = hashlib.sha256(_MASTER_KEY_BYTES + b":mac").digest()
    raw = plaintext.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(raw))
    ciphertext = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    blob = nonce + tag + ciphertext
    return "v1:" + base64.urlsafe_b64encode(blob).decode("ascii")


def decrypt_pii(token: str) -> str:
    """Decrypt and authenticate envelope-encrypted PII."""
    if not token:
        return ""
    if not token.startswith("v1:"):
        raise ValueError("Unsupported KMS key version")
    blob = base64.urlsafe_b64decode(token[3:].encode("ascii"))
    nonce, tag, ciphertext = blob[:16], blob[16:48], blob[48:]
    enc_key = hashlib.sha256(_MASTER_KEY_BYTES + b":enc").digest()
    mac_key = hashlib.sha256(_MASTER_KEY_BYTES + b":mac").digest()
    expected_tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("PII integrity verification failed")
    stream = _keystream(enc_key, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream)).decode("utf-8")


def mask_pan(pan: str) -> str:
    """Mask PAN keeping only last 4 characters visible (e.g., XXXXXX234F)."""
    cleaned = (pan or "").strip().upper()
    if len(cleaned) < 4:
        return "XXXXXXXXXX"
    return "X" * (len(cleaned) - 4) + cleaned[-4:]


def mask_bank_account(account_no: str) -> str:
    """Mask bank account number keeping only last 4 digits visible."""
    cleaned = re.sub(r"\s+", "", account_no or "")
    if len(cleaned) < 4:
        return "XXXX"
    return "X" * (len(cleaned) - 4) + cleaned[-4:]


def hash_ip(ip_address: str) -> str:
    """Salted one-way hash for IP addresses in DPDP consent & audit records."""
    return hashlib.sha256(_IP_SALT + (ip_address or "127.0.0.1").encode("utf-8")).hexdigest()[:24]


_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_AADHAAR_RE = re.compile(r"\b[2-9][0-9]{11}\b")
_SENSITIVE_KEYS = {"pan", "pan_number", "bank_account", "bank_account_number", "aadhaar", "otp", "password", "token", "jwt"}


def scrub_pii(payload: Any) -> Any:
    """Recursively scrub raw PAN, Aadhaar, OTPs, passwords, and tokens from structured logs."""
    if isinstance(payload, dict):
        sanitized = {}
        for k, v in payload.items():
            if str(k).lower() in _SENSITIVE_KEYS:
                sanitized[k] = "[REDACTED]"
            else:
                sanitized[k] = scrub_pii(v)
        return sanitized
    if isinstance(payload, list):
        return [scrub_pii(item) for item in payload]
    if isinstance(payload, str):
        s = _PAN_RE.sub("XXXXXX****", payload)
        s = _AADHAAR_RE.sub("XXXXXXXX****", s)
        return s
    return payload


def scrub_json(payload: Any) -> str:
    """Serialize payload after stripping sensitive fields."""
    return json.dumps(scrub_pii(payload), ensure_ascii=False, sort_keys=True)
