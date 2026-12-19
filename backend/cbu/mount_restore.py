"""Isolated helper: restore validated tar data only into a newly created empty mount."""
import os
import subprocess
import sys
from pathlib import Path
from .restore_archive import validate_mount_tar
from .storage import ensure_space

TARGET=Path('/cbu-target')
ARCHIVE=Path('/cbu-input/data.tar')


def main():
    try:
        if len(sys.argv)!=2 or sys.argv[1] not in ('directory','file'):
            raise RuntimeError('Invalid restore mount kind')
        kind=sys.argv[1]
        if any(TARGET.iterdir()):
            raise RuntimeError('Restore destination is not empty')
        ensure_space(TARGET,ARCHIVE.stat().st_size)
        members=validate_mount_tar(ARCHIVE,kind)
        attributes={key for m in members.values() for key in m.pax_headers}
        args=['tar','--extract','--file',str(ARCHIVE),'--directory',str(TARGET),
              '--numeric-owner','--same-owner','--same-permissions','--delay-directory-restore']
        # GNU tar can emit an ACL warning on filesystems without POSIX ACLs even
        # for files with no archived ACL. Only request metadata actually present.
        if any(k.startswith('SCHILY.acl.') for k in attributes):args.append('--acls')
        if any(k.startswith('SCHILY.xattr.') for k in attributes):args.extend(['--xattrs','--xattrs-include=*'])
        if any('selinux' in k.lower() for k in attributes):args.append('--selinux')
        result=subprocess.run(args,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        if result.returncode or result.stderr.strip():
            raise RuntimeError('Failed to extract data or preserve filesystem metadata')
        return 0
    except Exception:
        return 1


if __name__=='__main__':
    sys.exit(main())
