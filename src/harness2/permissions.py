"""Operator-approved permissions for exact actions in a local checkout."""

import json
import os
import re
import stat
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path


def _digest(value):
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False)
    return sha256(encoded.encode()).hexdigest()


class PermissionPolicy:
    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve(strict=True)
        identity = self.workspace.stat()
        self._identity = (identity.st_dev, identity.st_ino)
        self._project = _digest([str(self.workspace), identity.st_dev, identity.st_ino])
        self._session = {}
        state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
        try:
            state = Path(os.path.abspath(state.expanduser()))
            self._root = (
                None if state.is_relative_to(self.workspace) else state.resolve()
            )
        except (OSError, RuntimeError, ValueError):
            self._root = None

    @property
    def project_available(self):
        return (
            os.name == "posix"
            and self._root is not None
            and not (self._root / "harness2" / "permissions").is_relative_to(
                self.workspace
            )
        )

    @contextmanager
    def _directory(self, *, create=False):
        if not self.project_available:
            raise PermissionError("Project grants require state outside the checkout.")
        if create:
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(self._root, flags)
        try:
            for name in ("harness2", "permissions", self._project):
                if create:
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = child
                mode = os.fstat(fd)
                if mode.st_uid != os.getuid() or mode.st_mode & 0o022:
                    raise PermissionError(
                        "Project grant directories must be owner-controlled."
                    )
                if name != "harness2" and mode.st_mode & 0o077:
                    raise PermissionError("Project grant directories must be private.")
            yield fd
        finally:
            os.close(fd)

    def _entry(self, directory, key):
        fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size > 1024
            ):
                return None
            record = json.loads(os.read(fd, 1024))
            if (
                isinstance(record, dict)
                and record.get("id") == key
                and record.get("scope") == "project"
                and isinstance(record.get("action"), str)
            ):
                return {"id": key, "scope": "project", "action": record["action"]}
            return None
        finally:
            os.close(fd)

    def _stored(self, key, action):
        try:
            with self._directory() as directory:
                entry = self._entry(directory, key)
                return entry is not None and entry["action"] == action
        except (OSError, ValueError):
            return False

    def _save(self, key, action):
        record = json.dumps({"id": key, "scope": "project", "action": action}).encode()
        temp = "." + os.urandom(16).hex()
        with self._directory(create=True) as directory:
            fd = os.open(
                temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
            )
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(record)
                os.replace(temp, key, src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                try:
                    os.unlink(temp, dir_fd=directory)
                except FileNotFoundError:
                    pass

    async def approve(self, name, args, prompt, *, rememberable=False):
        """Validate a remembered action or request a new operator decision."""
        key = None
        if rememberable:
            try:
                identity = self.workspace.stat()
            except OSError:
                pass
            else:
                if (identity.st_dev, identity.st_ino) == self._identity:
                    key = _digest([self._project, name, args])
        if key is not None and (key in self._session or self._stored(key, name)):
            return True
        choice = await prompt(name, args)
        if choice is True or choice == "once":
            return True
        if key is not None and choice == "session":
            self._session[key] = {"id": key, "scope": "session", "action": name}
            return True
        if key is not None and choice == "project":
            try:
                self._save(key, name)
            except OSError as error:
                raise ValueError(
                    "Could not save a private project approval."
                ) from error
            return True
        return False

    def entries(self):
        entries = [entry.copy() for entry in self._session.values()]
        try:
            with self._directory() as directory:
                for key in os.listdir(directory):
                    if re.fullmatch(r"[0-9a-f]{64}", key):
                        try:
                            if entry := self._entry(directory, key):
                                entries.append(entry)
                        except (OSError, ValueError):
                            continue
        except OSError:
            pass
        return sorted(entries, key=lambda entry: (entry["scope"], entry["id"]))

    def revoke(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            return False
        removed = self._session.pop(key, None) is not None
        try:
            with self._directory() as directory:
                os.unlink(key, dir_fd=directory)
                return True
        except OSError:
            return removed
