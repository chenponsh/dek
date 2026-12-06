"""Immutable Git snapshot loading for the reviewer service."""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from pathlib import Path

from .review_records import ReviewError


class IsolatedReviewClone:
    """Refresh a reviewer-owned clone from an ingestion-produced Git bundle."""

    def __init__(self, bundle: Path, clones: Path, retain: int = 3, bundle_archive: Path | None = None):
        self.bundle = Path(bundle)
        self.clones = Path(clones)
        self.retain = retain
        self._digest = ""
        self._current: Path | None = None
        self.bundle_archive = Path(bundle_archive) if bundle_archive else None

    @staticmethod
    def _valid_clone(target: Path) -> bool:
        if not target.is_dir() or target.is_symlink() or not (target / ".git").is_dir():
            return False
        environment = {
            "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ATTR_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false", "SSH_ASKPASS": "/bin/false",
        }
        try:
            completed = subprocess.run(
                [
                    "/usr/bin/git", "--no-pager", "-c", "core.hooksPath=/dev/null",
                    "-c", "credential.helper=", "-c", "credential.interactive=never",
                    "-c", "core.fsmonitor=false", "-c", "protocol.allow=never",
                    "rev-parse", "--verify", "HEAD^{commit}",
                ],
                cwd=target, env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return completed.returncode == 0

    @staticmethod
    def _remove_invalid_target(target: Path) -> None:
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            target.unlink()
        elif target.exists():
            import shutil
            shutil.rmtree(target)

    def current(self) -> Path:
        descriptor = os.open(self.bundle, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            details = os.fstat(descriptor)
            if not stat.S_ISREG(details.st_mode) or details.st_size > 2 * 1024 * 1024 * 1024:
                raise ReviewError("review bundle invalid", "503 Service Unavailable")
            chunks = []
            total = 0
            while True:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > 2 * 1024 * 1024 * 1024:
                    raise ReviewError("review bundle too large", "503 Service Unavailable")
            raw = b"".join(chunks)
        finally:
            os.close(descriptor)
        digest = hashlib.sha256(raw).hexdigest()
        if self.bundle_archive is not None:
            archive = self.bundle_archive / (digest + ".bundle")
            if not archive.exists():
                self.bundle_archive.mkdir(parents=True, exist_ok=True)
                temporary = self.bundle_archive / (".bundle-" + digest)
                temporary.unlink(missing_ok=True)
                with temporary.open("xb") as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary, 0o440)
                os.replace(temporary, archive)
        if digest == self._digest and self._current is not None and self._valid_clone(self._current):
            return self._current
        self.clones.mkdir(parents=True, exist_ok=True)
        target = self.clones / digest
        if target.exists() and not self._valid_clone(target):
            self._remove_invalid_target(target)
        if not target.exists():
            temporary = self.clones / (".clone-" + digest)
            pinned = self.clones / (".bundle-" + digest)
            if temporary.exists():
                import shutil
                shutil.rmtree(temporary)
            pinned.unlink(missing_ok=True)
            with pinned.open("xb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(pinned, 0o400)
            command = [
                "/usr/bin/git", "--no-pager", "-c", "core.hooksPath=/dev/null",
                "-c", "credential.helper=", "-c", "credential.interactive=never",
                "-c", "core.fsmonitor=false", "-c", "core.sshCommand=", "-c", "diff.external=",
                "-c", "protocol.allow=never", "-c", "protocol.file.allow=always", "clone",
                "--branch", "main", "--no-local", "--no-hardlinks", "--", str(pinned), str(temporary),
            ]
            environment = {
                "HOME": "/var/empty/dek-review", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                "GIT_ASKPASS": "/bin/false", "SSH_ASKPASS": "/bin/false",
            }
            completed = subprocess.run(
                command, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=60, check=False,
            )
            if completed.returncode:
                raise ReviewError("review clone failed", "503 Service Unavailable")
            os.replace(temporary, target)
            pinned.unlink()
        if not self._valid_clone(target):
            self._remove_invalid_target(target)
            raise ReviewError("review clone invalid", "503 Service Unavailable")
        self._digest, self._current = digest, target
        old_clones = sorted(
            (path for path in self.clones.iterdir() if path.is_dir() and not path.name.startswith(".")),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        for old in old_clones[self.retain:]:
            import shutil
            shutil.rmtree(old)
        return target
