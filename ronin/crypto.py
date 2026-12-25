"""Cifrado en reposo del texto crudo de los jobs."""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet

from .errors import BilingualError
from .i18n import command
from .private_files import private_dir
from .reading import reading


class MissingKeyError(BilingualError):
    pass


class Crypto:
    def __init__(self, key_path: Path) -> None:
        self.key_path = key_path
        self._fernet = Fernet(self._load_key())

    def _load_key(self) -> bytes:
        try:
            with reading(self.key_path):
                return self.key_path.read_bytes().strip()
        except FileNotFoundError:
            raise MissingKeyError(
                f"falta data.key; corre `{command('init-key')}` una vez en el host",
                f"data.key is missing; run `{command('init-key')}` once on the host",
            ) from None

    @classmethod
    def create_key(cls, key_path: Path) -> Path:
        if os.path.lexists(key_path):
            raise FileExistsError(f"{key_path} ya existe; no lo sobrescribo")
        private_dir(key_path.parent)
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
