"""Avoid exhausting backup storage during streamed writes."""
import shutil
from pathlib import Path

RESERVE_BYTES = 256 * 1024 * 1024


class StorageFull(RuntimeError):
    pass


def ensure_space(path: Path, next_bytes: int = 0):
    if shutil.disk_usage(path).free < RESERVE_BYTES + next_bytes:
        raise StorageFull('Insufficient backup storage. CBU reserves 256 MiB of free space.')


class GuardedWriter:
    def __init__(self, file, path):
        self.file = file
        self.path = Path(path)

    def write(self, data):
        ensure_space(self.path, len(data))
        return self.file.write(data)

    def __getattr__(self, name):
        return getattr(self.file, name)
