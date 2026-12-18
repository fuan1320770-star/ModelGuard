from __future__ import annotations

import secrets
import string


def new_id(prefix: str) -> str:
    """Short, readable identifiers such as trc_9f2c41a7b3d04e18."""
    return f"{prefix}_{secrets.token_hex(8)}"


def new_api_key() -> str:
    alphabet = string.ascii_letters + string.digits
    body = "".join(secrets.choice(alphabet) for _ in range(32))
    return f"mg_{body}"
