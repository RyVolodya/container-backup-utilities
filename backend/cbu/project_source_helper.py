"""One-shot isolated Compose source reader. Never exposes source bytes in logs.

Only the confirmed parent source root and this invocation's private output
directory are mounted. The request contains relative paths, not Docker config.
"""
import json
import os
import signal
import sys
from pathlib import Path
from . import project_files as files
from .backup import write_json
from .restore_archive import read_json,RestoreError

OUTPUT=Path('/cbu-output')


def run(output=OUTPUT):
    request=read_json(output/'request.json')
    mode=request.get('mode')
    parts=request.get('parts')
    required=request.get('required')
    if mode not in ('preview','capture') or not isinstance(parts,list) or not parts or not all(isinstance(p,str) for p in parts) or not isinstance(required,list) or not required:
        raise RestoreError('Invalid source capture request.')
    if list(files.relative('/'.join(parts)))!=parts:
        raise RestoreError('Invalid source directory.')
    for path in required:files.relative(path)
    loc=(tuple(parts),set(required))
    if mode=='preview':
        result=files.preview_at(request.get('directory'),loc)
    else:
        entry,warnings=files.capture_at(loc,output)
        result={'entry':entry,'warnings':warnings}
    write_json(output/'result.json',result)


def main():
    os.umask(0o077)
    # Bound stuck preview/capture (including a remote host filesystem).
    signal.alarm(300)
    try:
        run()
        return 0
    except Exception:
        # Never expose contents, seccomp errors or arbitrary file names.
        return 1
    finally:
        signal.alarm(0)


if __name__=='__main__':
    sys.exit(main())
