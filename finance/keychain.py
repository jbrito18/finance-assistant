"""Shared macOS login Keychain secret storage for SimpleFIN and Telegram."""

from __future__ import annotations

import subprocess
from typing import Callable, Protocol


class KeychainError(Exception):
    """Raised when reading or writing secrets in macOS Keychain fails."""


class SecretStore(Protocol):
    """Multi-account key/value secret store interface."""

    def get(self, account: str) -> str | None: ...
    def set(self, account: str, secret: str) -> None: ...
    def delete(self, account: str) -> None: ...


class SingleSecretStore(Protocol):
    """Single-account secret store interface (used by SimpleFIN Access URL)."""

    def get(self) -> str | None: ...
    def set(self, secret: str) -> None: ...
    def delete(self) -> None: ...


class MacOSKeychainStore:
    """Stores generic-password secrets in the macOS login Keychain without leaking them in ``ps``."""

    def __init__(
        self,
        service: str,
        *,
        error_cls: type[Exception] = KeychainError,
        validator: Callable[[str], str] | None = None,
    ) -> None:
        self.service = service
        self.error_cls = error_cls
        self.validator = validator

    def get(self, account: str) -> str | None:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", self.service, "-a", account, "-w"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 44:  # errSecItemNotFound
            return None
        if result.returncode != 0:
            raise self.error_cls(f"Could not read '{account}' from Keychain: {result.stderr.strip()}")
        value = result.stdout.strip()
        return value or None

    def set(self, account: str, secret: str) -> None:
        cleaned = self.validator(secret) if self.validator else secret
        if any(ch in cleaned for ch in ('"', "\\", "\n", "\r")):
            raise self.error_cls("Secret contains disallowed characters.")
        # Use `security -i` via stdin so secrets never appear in process arguments (`ps`).
        command = f'add-generic-password -U -s {self.service} -a "{account}" -w "{cleaned}"\n'
        proc = subprocess.run(["security", "-i"], input=command, capture_output=True, text=True)
        if proc.returncode != 0:
            raise self.error_cls(f"Could not save '{account}' to Keychain: {proc.stderr.strip()}")
        if self.get(account) != cleaned:
            raise self.error_cls(f"Saved '{account}' could not be verified in Keychain.")

    def delete(self, account: str) -> None:
        subprocess.run(
            ["security", "delete-generic-password", "-s", self.service, "-a", account],
            capture_output=True,
            text=True,
        )


class SingleAccountKeychainStore:
    """Convenience adapter binding a ``MacOSKeychainStore`` to one fixed account key."""

    def __init__(
        self,
        service: str,
        account: str,
        *,
        error_cls: type[Exception] = KeychainError,
        validator: Callable[[str], str] | None = None,
    ) -> None:
        self.service = service
        self.account = account
        self._store = MacOSKeychainStore(service, error_cls=error_cls, validator=validator)

    def get(self) -> str | None:
        return self._store.get(self.account)

    def set(self, secret: str) -> None:
        self._store.set(self.account, secret)

    def delete(self) -> None:
        self._store.delete(self.account)
