"""Pure unit tests (no DB)."""

from __future__ import annotations

import base64
import time
import uuid
from decimal import Decimal

import pytest

from app.adapters.pos_mock_csv import MockCsvPosAdapter
from app.core.crypto import DecryptionError, FieldCipher, Hasher
from app.core.errors import AppError
from app.core.logging import scrub
from app.core.phone import mask_phone, normalize_phone
from app.core.security import hash_password, totp_now, verify_password, verify_totp
from app.modules.catalogue.service import escape_like, stock_status

K1 = "k1:" + base64.b64encode(b"\x01" * 32).decode()
K2 = "k2:" + base64.b64encode(b"\x02" * 32).decode()
R1, R2 = uuid.uuid4(), uuid.uuid4()


def test_cipher_roundtrip_and_aad_binding() -> None:
    c = FieldCipher(K1)
    blob = c.encrypt("+8801711000001", retailer_id=R1, purpose="shopper.phone")
    assert b"8801711000001" not in blob
    assert c.decrypt(blob, retailer_id=R1, purpose="shopper.phone") == "+8801711000001"
    with pytest.raises(DecryptionError):  # copied to another tenant
        c.decrypt(blob, retailer_id=R2, purpose="shopper.phone")
    with pytest.raises(DecryptionError):  # copied to another column
        c.decrypt(blob, retailer_id=R1, purpose="shopper.name")
    tampered = blob[:-1] + bytes([blob[-1] ^ 1])
    with pytest.raises(DecryptionError):
        c.decrypt(tampered, retailer_id=R1, purpose="shopper.phone")


def test_cipher_key_rotation() -> None:
    old = FieldCipher(K1).encrypt("secret", retailer_id=R1, purpose="x")
    rotated = FieldCipher(f"{K2},{K1}")  # new key first, old key still decrypts
    assert rotated.decrypt(old, retailer_id=R1, purpose="x") == "secret"
    assert rotated.encrypt("secret", retailer_id=R1, purpose="x").startswith(b"k2:")


def test_hasher_scopes_phone_by_retailer() -> None:
    h = Hasher("p" * 40)
    assert h.phone(R1, "+8801711000001") == h.phone(R1, "+8801711000001")
    assert h.phone(R1, "+8801711000001") != h.phone(R2, "+8801711000001")


@pytest.mark.parametrize("raw", ["01711000001", "+8801711000001", "8801711000001", "01711-000001"])
def test_normalize_phone_bd_formats(raw: str) -> None:
    assert normalize_phone(raw) == "+8801711000001"


@pytest.mark.parametrize("raw", ["12345", "abc", "+880211223344x", ""])
def test_normalize_phone_rejects_invalid(raw: str) -> None:
    with pytest.raises(AppError):
        normalize_phone(raw)


def test_mask_phone() -> None:
    assert mask_phone("1234") == "*******1234"


def test_stock_status_thresholds() -> None:
    assert stock_status(None, Decimal(5)) == "out"
    assert stock_status(Decimal(0), Decimal(5)) == "out"
    assert stock_status(Decimal(-1), Decimal(5)) == "out"
    assert stock_status(Decimal(5), Decimal(5)) == "low"
    assert stock_status(Decimal(6), Decimal(5)) == "in"


def test_escape_like() -> None:
    assert escape_like("50%_off\\") == "50\\%\\_off\\\\"


def test_password_hashing() -> None:
    h = hash_password("correct horse battery")
    assert verify_password(h, "correct horse battery")
    assert not verify_password(h, "wrong")
    assert not verify_password(None, "anything")


def test_totp() -> None:
    secret = "JBSWY3DPEHPK3PXP"
    assert verify_totp(secret, totp_now(secret))
    assert not verify_totp(secret, totp_now(secret, time.time() + 600))


def test_log_scrubbing() -> None:
    out = scrub("otp sent to +8801711000001 for a@b.com Bearer abc.def.ghi")
    assert "8801711000001" not in out and "a@b.com" not in out and "abc.def" not in out


def test_mock_csv_parser() -> None:
    csv = (b"sku,branch_code,qty_on_hand,list_price,aisle\n"
           b"A-1,GUL,10,99.5,G1\n"
           b"A-2,GUL,-3,,\n"
           b"A-3,GUL,abc,,\n"
           b",GUL,1,,\n")
    rows, errors = MockCsvPosAdapter().parse_inventory(csv)
    assert [r.sku for r in rows] == ["A-1"]
    assert rows[0].qty_on_hand == Decimal(10) and rows[0].list_price == Decimal("99.5")
    assert {e.line for e in errors} == {3, 4, 5}


def test_mock_csv_rejects_unknown_columns() -> None:
    rows, errors = MockCsvPosAdapter().parse_inventory(b"sku,branch_code,evil\nA,B,C\n")
    assert rows == [] and "unknown columns" in errors[0].error
