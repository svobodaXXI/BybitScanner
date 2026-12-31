"""Non-secret identity of an authenticated Telegram polling owner."""
import hashlib
import re

HEX64 = re.compile(r"[0-9a-f]{64}\Z")


def digest(value: str, domain: str) -> str:
    return hashlib.sha256((domain + "\x00" + value).encode("utf-8")).hexdigest()


def bot_identity(token) -> str:
    """Only numeric, public bot ID, never a credential fingerprint."""
    if not isinstance(token, str):
        return ""
    match = re.fullmatch(r"([1-9][0-9]{0,15}):[^\s:]{1,256}", token)
    return digest(match.group(1), "BybitScanner-Telegram-Bot-v1") if match else ""


