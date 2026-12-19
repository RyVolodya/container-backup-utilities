"""Runs inside an isolated, short-lived helper container (not the web server)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
from .storage import GuardedWriter, ensure_space
from pathlib import Path

SOURCE = Path('/cbu-source')
OUTPUT = Path('/cbu-output')


def reject_special(path):
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode) or stat.S_ISREG(mode):
        return
    if stat.S_ISDIR(mode):
        with os.scandir(path) as children:
            for child in children:
                reject_special(Path(child.path))
        return
    # Socket/device/FIFO semantics cannot be migrated as ordinary persistent data.
    raise RuntimeError('Unsupported special file in mounted data (socket, device or FIFO).')


def main():
    os.umask(0o077)
    try:
        mode=SOURCE.lstat().st_mode
        if stat.S_ISSOCK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode) or stat.S_ISFIFO(mode):
            (OUTPUT/'kind.json').write_text(json.dumps({'kind':'external'}),encoding='utf-8')
            return 0
        reject_special(SOURCE)
        kind = 'directory' if SOURCE.is_dir() else 'file'
        if SOURCE.is_symlink():
            raise RuntimeError('Symbolic link mount roots are unsupported.')
        args = ['tar', '--format=pax', '--numeric-owner', '--sparse', '--acls',
                '--xattrs', '--xattrs-include=*', '--selinux', '-cf', '-']
        args += ['-C', str(SOURCE), '--', '.'] if kind == 'directory' else ['-C', str(SOURCE.parent), '--', SOURCE.name]
        ensure_space(OUTPUT)
        with tempfile.TemporaryFile(dir=OUTPUT) as stderr, (OUTPUT/'data.tar').open('xb') as f:
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=stderr)
            try:
                writer = GuardedWriter(f, OUTPUT)
                while chunk := proc.stdout.read(1024*1024):
                    writer.write(chunk)
                f.flush()
                status = proc.wait()
                if status or stderr.tell():
                    raise RuntimeError('GNU tar reported a read, metadata or consistency error.')
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
        (OUTPUT/'kind.json').write_text(json.dumps({'kind':kind}), encoding='utf-8')
    except Exception as exc:
        # Avoid disclosing arbitrary source filenames and data into Docker logs.
        (OUTPUT/'error.txt').write_text(str(exc) if isinstance(exc, RuntimeError) else 'Cannot read mount or write backup storage.', encoding='utf-8')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
