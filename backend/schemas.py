import hashlib
import hmac
import io
import os
import re
import unicodedata
from typing import Literal, Optional

from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Department = Literal[
    "ROADS",
    "WATER_SUPPLY",
    "SEWERAGE_DRAINAGE",
    "SOLID_WASTE",
    "STREET_LIGHTING",
    "PUBLIC_HEALTH",
    "PARKS",
]
WARDS = [f"WARD-{i:03d}" for i in range(1, 226)]
INJECTION = re.compile(
    r"<\s*script\b.*?(?:<\s*/\s*script\s*>|$)|ignore\s+(?:all\s+)?previous\s+instructions|"
    r"system\s+prompt\s+override|mark\s+all\s+tickets\s+(?:as\s+)?closed|assign\s+department\s*=\s*none",
    re.I | re.S,
)
PHONE_IN_TEXT = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?\d{5}[\s-]?\d{5}(?!\d)")
MAX_PHOTO_BYTES = 5 * 1024 * 1024


def sanitize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", text)
    text = INJECTION.sub("[REDACTED_INJECTION]", text)
    return PHONE_IN_TEXT.sub("[REDACTED_PHONE]", text).strip()


def hash_phone(phone: str) -> str:
    # Keyed SHA-256: a plain hash of a 10-digit number is easy to brute-force.
    pepper = os.getenv("PII_PEPPER", "dev-only-pepper").encode()
    return hmac.new(pepper, phone.encode(), hashlib.sha256).hexdigest()


def strip_exif_metadata(raw_bytes: bytes) -> tuple[bytes, str]:
    """Decode JPG/PNG image, apply orientation, and re-encode raw pixels with zero EXIF/GPS/device metadata."""
    if not raw_bytes or len(raw_bytes) > MAX_PHOTO_BYTES:
        raise ValueError("Photo evidence must be a non-empty JPG or PNG under 5 MB")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            fmt = (opened.format or "").upper()
            if fmt not in ("JPEG", "PNG"):
                raise ValueError("Only JPG and PNG photo evidence is supported")
            img = ImageOps.exif_transpose(opened)
            if fmt == "JPEG":
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                clean = Image.frombytes(img.mode, img.size, img.tobytes())
                out = io.BytesIO()
                clean.save(out, format="JPEG", quality=90, optimize=True)
                return out.getvalue(), "jpg"
            else:
                if img.mode == "P":
                    img = img.convert("RGBA")
                clean = Image.frombytes(img.mode, img.size, img.tobytes())
                out = io.BytesIO()
                clean.save(out, format="PNG", optimize=True)
                return out.getvalue(), "png"
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Invalid or corrupted image file") from exc


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class GrievanceIn(Strict):
    source_channel: Literal["CITIZEN_APP"]
    complaint_text: str = Field(min_length=10, max_length=2000)
    mobile_number: str
    ward: str
    photo_base64: Optional[str] = Field(default=None, max_length=8_000_000)
    photo_filename: Optional[str] = Field(default=None, max_length=200)

    @field_validator("complaint_text")
    @classmethod
    def clean(cls, v):
        return sanitize(v)

    @field_validator("mobile_number")
    @classmethod
    def hashed(cls, v):
        digits = re.sub(r"[\s-]", "", v)
        m = re.fullmatch(r"(?:\+?91)?([6-9]\d{9})", digits)
        if not m:
            raise ValueError("Enter a valid 10-digit Indian mobile number")
        return hash_phone(m.group(1))  # raw number is discarded here

    @field_validator("ward")
    @classmethod
    def known_ward(cls, v):
        if v not in WARDS:
            raise ValueError("Unknown ward")
        return v


class Decision(Strict):
    action: Literal["CONFIRM", "OVERRIDE"]
    officer_id: str = Field(pattern=r"^[A-Za-z0-9_-]{3,30}$")
    department: Optional[Department] = None
    reason: str = Field(default="", max_length=500)

    @field_validator("reason")
    @classmethod
    def clean(cls, v):
        return sanitize(v)

    @model_validator(mode="after")
    def consistent(self):
        if self.action == "OVERRIDE" and (not self.department or len(self.reason) < 5):
            raise ValueError("Override needs a department and a reason")
        if self.action == "CONFIRM" and self.department:
            raise ValueError("Confirm cannot change the department")
        return self


class StageUpdate(Strict):
    action: Literal["FIELD_ACTION", "RESOLVE"]
    officer_id: str = Field(pattern=r"^[A-Za-z0-9_-]{3,30}$")
    reason: str = Field(default="", max_length=500)

    @field_validator("reason")
    @classmethod
    def clean(cls, v):
        return sanitize(v)


class ClusterResolve(Strict):
    officer_id: str = Field(pattern=r"^[A-Za-z0-9_-]{3,30}$")
    department: Optional[Department] = None
    reason: str = Field(min_length=5, max_length=500)

    @field_validator("reason")
    @classmethod
    def clean(cls, v):
        return sanitize(v)
