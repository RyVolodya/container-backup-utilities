"""Portable Compose source tree, bounded to an administrator-mounted read-only root.

Never follow links, extract arbitrary tar paths or execute archived Compose files.
Restored files are exported independently of Docker runtime restore.
"""
import os
import re
import shutil
import stat
import tarfile
from pathlib import Path,PurePosixPath
from .backup import sha256
from .restore_archive import RestoreError,HEX
from .storage import GuardedWriter,ensure_space

SOURCE=Path('/project-source')
DEST=Path('/restored-projects')
MAX_FILES=8000
MAX_BYTES=512*1024*1024
MAX_EDIT=1024*1024
BUNDLE='project-files.tar'
DIR_FLAGS=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW
FILE_FLAGS=os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK

def relative(name):
    if not isinstance(name,str) or not name or len(name)>1024 or '\x00' in name or '\\' in name:
        raise RestoreError('Invalid project file path.')
    parts=PurePosixPath(name).parts
    if not parts or name.startswith('/') or any(p in ('.','..') for p in parts) or '/'.join(parts)!=name:
        raise RestoreError('Unsafe project file path.')
    return parts

def location(sources,configured=None,mounted_root=None):
    if configured is None:configured=os.getenv('CBU_PROJECTS_HOST_DIR','')
    if mounted_root is None:mounted_root=SOURCE
    if not configured or not mounted_root.is_dir():return None,'Compose source files unavailable: configure CBU_PROJECTS_HOST_DIR.'
    host=PurePosixPath(configured)
    if not host.is_absolute() or '..' in host.parts or host==PurePosixPath('/'):
        return None,'Compose source root must be a dedicated absolute host directory, not /.'
    labels=[(c.get('Config') or {}).get('Labels') or {} for c in sources]
    dirs={l.get('com.docker.compose.project.working_dir') for l in labels}
    if len(dirs)!=1 or not next(iter(dirs)):
        return None,'Compose source files unavailable: missing or inconsistent working directory labels.'
    work=PurePosixPath(next(iter(dirs)))
    if not work.is_absolute() or '..' in work.parts:return None,'Invalid Compose working directory.'
    try:rel=work.relative_to(host)
    except ValueError:return None,'Compose working directory is outside CBU_PROJECTS_HOST_DIR.'
    if not rel.parts:return None,'Use a parent directory containing individual Compose projects as CBU_PROJECTS_HOST_DIR.'
    files=set()
    for l in labels:
        for name in (l.get('com.docker.compose.project.config_files') or '').split(','):
            if not name:continue
            f=PurePosixPath(name)
            if not f.is_absolute():f=work/f
            try:
                r=f.relative_to(work).as_posix()
                relative(r);files.add(r)
            except (ValueError,RestoreError):
                return None,'Compose file lies outside the project working directory; original sources were not captured.'
    if not files:return None,'Compose source files unavailable: no Compose config file labels.'
    return (rel.parts,files),None

def open_dir(parts):
    fd=os.open(SOURCE,DIR_FLAGS)
    try:
        for part in parts:
            child=os.open(part,DIR_FLAGS,dir_fd=fd)
            os.close(fd);fd=child
        return fd
    except Exception:
        os.close(fd)
        raise

def preview(sources):
    """Metadata-only source inventory; no bytes from files reach the API."""
    dirs={((c.get('Config') or {}).get('Labels') or {}).get('com.docker.compose.project.working_dir') for c in sources}
    directory=next(iter(dirs)) if len(dirs)==1 else None
    loc,warning=location(sources)
    return preview_at(directory,loc,warning)

def preview_at(directory,loc,warning=None):
    result={'available':False,'directory':directory,'compose_files':[],'files':[],'total_bytes':0,'skipped':0,'warning':warning}
    if not loc:return result
    parts,required=loc;result['compose_files']=sorted(required)
    seen=set();count=0
    try:
        fd=open_dir(parts)
        try:
            root_dev=os.fstat(fd).st_dev
            def visit(directory_fd,prefix=''):
                nonlocal count
                with os.scandir(directory_fd) as entries:
                    for entry in entries:
                        count+=1
                        if count>MAX_FILES:raise RestoreError('Compose source tree exceeds the file limit.')
                        name=prefix+entry.name;relative(name)
                        info=entry.stat(follow_symlinks=False)
                        if info.st_dev!=root_dev or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                            result['skipped']+=1
                            result['files'].append({'path':name,'kind':'skipped','size':0})
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            child=os.open(entry.name,DIR_FLAGS,dir_fd=directory_fd)
                            try:
                                if os.fstat(child).st_dev!=root_dev:raise RestoreError('Compose source directory changed during preview.')
                                result['files'].append({'path':name,'kind':'directory','size':0});visit(child,name+'/')
                            finally:os.close(child)
                        else:
                            f=os.open(entry.name,FILE_FLAGS,dir_fd=directory_fd)
                            try:
                                actual=os.fstat(f)
                                if not stat.S_ISREG(actual.st_mode) or actual.st_dev!=root_dev or actual.st_ino!=info.st_ino:raise RestoreError('Compose source file changed during preview.')
                                result['total_bytes']+=actual.st_size
                                if result['total_bytes']>MAX_BYTES:raise RestoreError('Compose source tree exceeds the 512 MiB limit.')
                                result['files'].append({'path':name,'kind':'file','size':actual.st_size});seen.add(name)
                            finally:os.close(f)
            visit(fd)
        finally:os.close(fd)
        if not required.issubset(seen):raise RestoreError('One or more original Compose configuration files are missing or unreadable.')
        result['available']=True
        if result['skipped']:result['warning']=f"{result['skipped']} source links, special files or other-filesystem entries will be skipped."
    except (OSError,ValueError,RestoreError,RecursionError) as exc:
        result['warning']='Compose source files unavailable: '+(str(exc) if isinstance(exc,RestoreError) else 'cannot safely read the project directory.')
    result['files'].sort(key=lambda f:f['path'])
    return result


def capture(sources,root):
    loc,warning=location(sources)
    return capture_at(loc,root,warning)

def capture_at(loc,root,warning=None):
    if not loc:return None,[warning]
    parts,required=loc
    path=root/BUNDLE;seen=set();count=0;total=0;skips=0
    try:
        fd=open_dir(parts)
        try:
            root_dev=os.fstat(fd).st_dev
            with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as raw:
                with tarfile.open(fileobj=GuardedWriter(raw,root),mode='w|',format=tarfile.PAX_FORMAT) as tar:
                    def visit(directory,prefix=''):
                        nonlocal count,total,skips
                        with os.scandir(directory) as entries:
                            for entry in entries:
                                name=prefix+entry.name
                                relative(name)
                                info=entry.stat(follow_symlinks=False)
                                count+=1
                                if count>MAX_FILES:raise RestoreError('Compose source tree exceeds the file limit.')
                                if info.st_dev!=root_dev or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                                    skips+=1;continue
                                if stat.S_ISDIR(info.st_mode):
                                    child=os.open(entry.name,DIR_FLAGS,dir_fd=directory)
                                    try:
                                        if os.fstat(child).st_dev!=root_dev:raise RestoreError('Compose source directory changed during backup.')
                                        member=tarfile.TarInfo(name);member.type=tarfile.DIRTYPE;member.mode=0o700
                                        tar.addfile(member);visit(child,name+'/')
                                    finally:os.close(child)
                                else:
                                    f=os.open(entry.name,FILE_FLAGS,dir_fd=directory)
                                    with os.fdopen(f,'rb') as src:
                                        before=os.fstat(src.fileno())
                                        if not stat.S_ISREG(before.st_mode) or before.st_dev!=root_dev or before.st_ino!=info.st_ino:
                                            raise RestoreError('Compose source file changed during backup.')
                                        total+=before.st_size
                                        if total>MAX_BYTES:raise RestoreError('Compose source tree exceeds the 512 MiB limit.')
                                        member=tarfile.TarInfo(name);member.size=before.st_size;member.mode=0o700 if before.st_mode&0o111 else 0o600
                                        tar.addfile(member,src)
                                        after=os.fstat(src.fileno())
                                        if (after.st_size,after.st_mtime_ns,after.st_ctime_ns)!=(before.st_size,before.st_mtime_ns,before.st_ctime_ns):
                                            raise RestoreError('Compose source file changed during backup.')
                                        seen.add(name)
                    visit(fd)
        finally:os.close(fd)
        if not required.issubset(seen):raise RestoreError('One or more original Compose configuration files are missing or unreadable.')
        warning=['Source files are copied separately; original Compose runtime mappings must be reviewed before redeployment.']
        if skips:warning.append(f'{skips} source links, special files or other-filesystem entries were skipped.')
        return {'path':BUNDLE,'size':path.stat().st_size,'sha256':sha256(path),'file_count':len(seen),'compose_files':sorted(required)},warning
    except (OSError,ValueError,RestoreError,tarfile.TarError,RecursionError) as exc:
        path.unlink(missing_ok=True)
        return None,['Compose source tree was not captured: '+(str(exc) if isinstance(exc,RestoreError) else 'cannot safely read the project directory.')]

def validate_entry(value):
    if not isinstance(value,dict) or value.get('path')!=BUNDLE or type(value.get('size')) is not int or not 0<value['size']<=MAX_BYTES+MAX_FILES*4096 or not isinstance(value.get('sha256'),str) or not HEX.fullmatch(value['sha256']):
        raise RestoreError('Invalid Compose source archive manifest.')
    if type(value.get('file_count')) is not int or not 1<=value['file_count']<=MAX_FILES or not isinstance(value.get('compose_files'),list) or not value['compose_files']:
        raise RestoreError('Invalid Compose source archive metadata.')
    for file in value['compose_files']:relative(file)

def inspect_bundle(path,entry):
    validate_entry(entry);entries={};total=0
    with tarfile.open(path,'r:') as tar:
        for m in tar:
            relative(m.name)
            if m.name in entries or not (m.isreg() or m.isdir()) or len(entries)>=MAX_FILES:
                raise RestoreError('Unsafe or duplicate Compose source archive member.')
            if m.isdir() and m.size:raise RestoreError('Invalid Compose directory.')
            if m.isreg():
                total+=m.size
                if total>MAX_BYTES:raise RestoreError('Compose source archive exceeds the size limit.')
            entries[m.name]=m
    for name in entries:
        for parent in PurePosixPath(name).parents:
            if parent.as_posix()!='.' and (parent.as_posix() not in entries or not entries[parent.as_posix()].isdir()):
                raise RestoreError('Compose source archive has an invalid directory structure.')
    files={name:m for name,m in entries.items() if m.isreg()}
    if len(files)!=entry['file_count'] or not set(entry['compose_files']).issubset(files):
        raise RestoreError('Incomplete Compose source archive.')
    return entries

def read_text(path,entry,name):
    relative(name)
    m=inspect_bundle(path,entry).get(name)
    if m is None or not m.isreg() or m.size>MAX_EDIT:raise RestoreError('Select a text file no larger than 1 MiB.')
    with tarfile.open(path,'r:') as tar:
        data=tar.extractfile(m).read()
    try:
        if b'\x00' in data:raise UnicodeError()
        return data.decode('utf-8')
    except UnicodeError:raise RestoreError('This source file is binary; export the original file instead.') from None

def export_target(name):
    if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',name):
        raise RestoreError('Choose a new folder name using letters, numbers, dots, underscores or dashes.')
    if not DEST.is_dir():raise RestoreError('Configure the restored project directory in Docker Compose.')
    if os.path.lexists(DEST/name):raise RestoreError('Destination folder already exists. Choose a new folder.')
    return str(Path(os.getenv('CBU_RESTORED_PROJECTS_HOST_DIR',str(DEST)))/name)


def export(path,entry,name,edits,*,managed=False):
    host_target=export_target(name)
    entries=inspect_bundle(path,entry)
    for k,v in edits.items():
        m=entries.get(k)
        if not m or not m.isreg() or m.size>MAX_EDIT or not isinstance(v,str) or len(v.encode('utf-8'))>MAX_EDIT:
            raise RestoreError('Invalid Compose source edit.')
        read_text(path,entry,k)
    if not DEST.is_dir():raise RestoreError('Configure the restored project directory in Docker Compose.')
    target=DEST/name
    try:target.mkdir(mode=0o700)
    except FileExistsError:raise RestoreError('Destination folder already exists. Choose a new folder.') from None
    try:
        # Keep archived names, relative paths and contents intact, but separate
        # them from active Compose discovery (including .env/override files).
        original=target/'original-source' if managed else target
        if managed:original.mkdir(mode=0o700)
        with tarfile.open(path,'r:') as tar:
            for m in sorted(entries.values(),key=lambda m:(len(relative(m.name)),m.name)):
                dest=original.joinpath(*relative(m.name))
                if m.isdir():dest.mkdir(mode=0o700)
                else:
                    with os.fdopen(os.open(dest,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o700 if m.mode&0o111 else 0o600),'wb') as out:
                        writer=GuardedWriter(out,target)
                        if m.name in edits:writer.write(edits[m.name].encode('utf-8'))
                        else:shutil.copyfileobj(tar.extractfile(m),writer,length=1024*1024)
        result={'folder':host_target,'files':entry['file_count']}
        if managed:result['original_directory']=str(Path(host_target)/'original-source')
        return result
    except Exception:
        shutil.rmtree(target,ignore_errors=True)
        raise
