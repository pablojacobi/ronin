"""Cifrado en reposo del texto crudo de los jobs."""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet


class MissingKeyError(RuntimeError):
    pass


class Crypto:
    def __init__(self, key_path: Path) -> None:
        self.key_path = key_path
        self._fernet = Fernet(self._load_key())

    def _load_key(self) -> bytes:
        if not self.key_path.exists():
            raise MissingKeyError(
                "falta data.key; corre `python -m ronin init-key` una vez en el host"
            )
        return self.key_path.read_bytes().strip()

    @classmethod
    def create_key(cls, key_path: Path) -> Path:
        if key_path.exists():
            raise FileExistsError(f"{key_path} ya existe; no lo sobrescribo")
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, key + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(key_path, 0o600)
        return key_path

    def encrypt(self, text: str) -> bytes:
        return self._fernet.encrypt(text.encode("utf-8"))

    def decrypt(self, blob: bytes) -> bytes:
        return self._fernet.decrypt(blob).decode("utf-8")
