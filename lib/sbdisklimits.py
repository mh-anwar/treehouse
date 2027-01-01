"""Temporary cgroup limits owned by the check queue. The journal lives in /run, just like the limits."""

import json
import os
from pathlib import Path
import re
import stat

from sbcommon import write_json


class DiskLimits:
    def __init__(self, root, directory):
        self.root = Path(root)
        self.directory = Path(directory)
        self.owned = {}
        self.pending = set()

    def _prepare(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = self.directory.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise PermissionError("Expected a private queue directory")

    @staticmethod
    def _current(fd, dev, field):
        with open(f"/proc/self/fd/{fd}/io.max") as f:
            for line in f:
                device, *limits = line.split()
                if device == dev:
                    return dict(item.split("=", 1) for item in limits).get(field, "max")
        return "max"

    @staticmethod
    def _write(fd, dev, field, rate):
        with open(f"/proc/self/fd/{fd}/io.max", "w") as f:
            f.write(f"{dev} {field}={rate}\n")

    def _undo(self, record):
        # The cgroup must be the original object, not a later job at the same
        # path. Pin it for both reads and writes. Respect operator changes.
        try:
            ino, dev, field = record.name.split("-")
            relative, rates = json.loads(record.read_text())
            path = self.root / relative
            if (not path.is_relative_to(self.root) or path.resolve() != path or ".." in path.parts
                    or not re.fullmatch(r"[0-9]+:[0-9]+", dev) or field not in ("wbps", "rbps", "riops")
                    or not isinstance(rates, list) or not all(type(n) is int and n > 0 for n in rates)):
                return
            try:
                fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    if os.fstat(fd).st_ino == int(ino) and self._current(fd, dev, field) in map(str, rates):
                        self._write(fd, dev, field, "max")
                finally:
                    os.close(fd)
            except FileNotFoundError:
                pass
            record.unlink(missing_ok=True)
            self.pending.discard(record)
        except FileNotFoundError:
            self.pending.discard(record)
        except OSError:
            self.pending.add(record)
        except (ValueError, TypeError, RuntimeError):
            return  # Never infer ownership from a broken record.

    def recover(self):
        try:
            self._prepare()
            for record in self.directory.iterdir():
                if not record.name.startswith("."):
                    self._undo(record)
        except OSError:
            return False
        return True

    def retry(self):
        for record in list(self.pending):
            self._undo(record)

    def change(self, path, dev, expected, target, field):
        if not re.fullmatch(r"[0-9]+:[0-9]+", dev) or field not in ("wbps", "rbps", "riops"):
            return False
        key = path, dev, field
        previous = self.owned.pop(key, None)
        if previous:
            self.pending.add(previous)
        try:
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                record = self.directory / f"{os.fstat(fd).st_ino}-{dev}-{field}"
                if expected != "max" and previous != record:
                    return False
                if self._current(fd, dev, field) != str(expected):
                    if previous == record:
                        self.pending.discard(record)
                        record.unlink(missing_ok=True)
                    return False
                if target != "max":
                    # Record both sides of a split before changing the rate.
                    # A kill on either side of the write must be recoverable.
                    relative = str(Path(path).relative_to(self.root))
                    rates = [target] if expected == "max" else [expected, target]
                    write_json(record, [relative, rates], mode=0o600)
                    self.pending.add(record)
                self._write(fd, dev, field, target)
                if target == "max":
                    record.unlink(missing_ok=True)
                else:
                    if expected != "max":
                        write_json(record, [relative, [target]], mode=0o600)
                    self.owned[key] = record
                self.pending.discard(record)
                return True
            finally:
                os.close(fd)
        except (OSError, ValueError):
            return False
