"""Validate and stage portable archives without using tarfile.extract/extractall."""
import hashlib
import json
import os
import re
import shutil
import tarfile
from pathlib import Path, PurePosixPath
from .storage import ensure_space, GuardedWriter

META_LIMIT=16*1024*1024
HEX=re.compile(r'^[0-9a-f]{64}$')
ALLOWED=re.compile(r'^(container\.json|image-original\.json|image-snapshot\.json|networks\.json|volumes\.json|images/image\.tar|mounts/[0-9]{3,5}/(kind\.json|data\.tar))$')


class RestoreError(Exception):
    pass


def read_json(path):
    if path.stat().st_size>META_LIMIT:
        raise RestoreError('Archive metadata is too large.')
    return json.loads(path.read_text(encoding='utf-8'))


def safe_name(name):
    if not isinstance(name,str) or not name or '\x00' in name or '\\' in name or name.startswith('/'):
        raise RestoreError('Unsafe archive path.')
    parts=PurePosixPath(name).parts
    if '..' in parts:
        raise RestoreError('Unsafe archive path.')
    return '/'.join(parts) or '.'


def validate_mount_tar(path,kind):
    """Allow ordinary file trees and links, but never descendants of symlinks or devices."""
    entries={}
    links=[]
    with tarfile.open(path,'r:') as archive:
        for member in archive:
            name=safe_name(member.name)
            if name in entries:
                raise RestoreError('Duplicate member in mount data.')
            if kind=='file' and (name!='cbu-source' or not member.isreg()):
                raise RestoreError('Invalid single-file bind mount archive.')
            if not (member.isdir() or member.isreg() or member.issym() or member.islnk()):
                raise RestoreError('Unsupported special file in mount archive.')
            if name=='.' and not member.isdir():
                raise RestoreError('Invalid mount root.')
            entries[name]=member
            if member.islnk():
                links.append((name,safe_name(member.linkname)))
            if len(entries)>2_000_000:
                raise RestoreError('Mount archive contains too many entries.')
    if not entries:
        raise RestoreError('Empty mount archive.')
    for name in entries:
        for parent in PurePosixPath(name).parents:
            p=parent.as_posix()
            if p in entries and not entries[p].isdir():
                raise RestoreError('Mount archive traverses a non-directory member.')
    for _,target in links:
        if target not in entries or not entries[target].isreg():
            raise RestoreError('Unsafe hard link in mount archive.')
    return entries


def image_tag_matches(value,tag):
    return value in (tag,'docker.io/library/'+tag,'library/'+tag)


def validate_image(path,tag,image_id):
    # Docker's image loader is allowed to load only the one CBU snapshot tag.
    with tarfile.open(path,'r:') as image:
        seen=set()
        manifest=None
        for member in image:
            name=safe_name(member.name)
            if name in seen or not (member.isreg() or member.isdir()):
                raise RestoreError('Unsafe or duplicate member in Docker image archive.')
            seen.add(name)
            if name in ('manifest.json','repositories','index.json'):
                if not member.isreg() or member.size>META_LIMIT:
                    raise RestoreError('Invalid image metadata.')
                value=json.load(image.extractfile(member))
                if name=='manifest.json':
                    manifest=value
                elif name=='repositories':
                    for repo,tags in value.items():
                        for version in tags:
                            if not image_tag_matches(repo+':'+version,tag):
                                raise RestoreError('Image archive contains an unrelated tag.')
                else:
                    for item in value.get('manifests',[]):
                        for k,v in item.get('annotations',{}).items():
                            if k in ('org.opencontainers.image.ref.name','io.containerd.image.name') and not (image_tag_matches(v,tag) or v==tag.rsplit(':',1)[1]):
                                raise RestoreError('Image archive contains an unrelated OCI tag.')
        if not isinstance(manifest,list) or len(manifest)!=1:
            raise RestoreError('Expected one Docker image in the archive.')
        entry=manifest[0]
        tags=entry.get('RepoTags') or []
        if len(tags)!=1 or not image_tag_matches(tags[0],tag):
            raise RestoreError('Image archive tag does not match CBU manifest.')
        for name in [entry.get('Config'),*(entry.get('Layers') or [])]:
            if not isinstance(name,str) or safe_name(name) not in seen:
                raise RestoreError('Image archive references missing image data.')
        cfg=next((m for m in image.getmembers() if safe_name(m.name)==safe_name(entry['Config'])),None)
        if not cfg or not cfg.isreg() or cfg.size>META_LIMIT:
            raise RestoreError('Invalid image config.')
        if 'sha256:'+hashlib.file_digest(image.extractfile(cfg),'sha256').hexdigest()!=image_id:
            raise RestoreError('Image config digest does not match expected image ID.')


def stage_archive(path,root):
    root.mkdir(mode=0o700,parents=True)
    manifest=None
    seen=set()
    try:
        with tarfile.open(path,'r|gz') as archive:
            for member in archive:
                name=member.name
                if not member.isreg() or name in seen or (name!='manifest.json' and not ALLOWED.fullmatch(name)):
                    raise RestoreError('Invalid or unsafe CBU archive member.')
                seen.add(name)
                if manifest is None:
                    if name!='manifest.json' or member.size>META_LIMIT:
                        raise RestoreError('CBU manifest must be the first archive member.')
                    manifest=json.load(archive.extractfile(member))
                    if not isinstance(manifest,dict) or manifest.get('format')!='CBU' or manifest.get('format_version') not in (1,2):
                        raise RestoreError('Unsupported CBU archive format.')
                    files=manifest.get('files')
                    if not isinstance(files,dict) or len(files)>3000 or any(not ALLOWED.fullmatch(k) for k in files):
                        raise RestoreError('Invalid archive file manifest.')
                    from .backup import write_json
                    write_json(root/'manifest.json',manifest)
                    continue
                item=manifest['files'].get(name)
                if not isinstance(item,dict) or type(item.get('size')) is not int or item['size']!=member.size or not isinstance(item.get('sha256'),str) or not HEX.fullmatch(item['sha256']):
                    raise RestoreError('Archive member does not match manifest.')
                if name.endswith('.json') and member.size>META_LIMIT:
                    raise RestoreError('Archive metadata is too large.')
                ensure_space(root,member.size)
                target=root/name
                target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                digest=hashlib.sha256()
                with os.fdopen(os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as output:
                    f=archive.extractfile(member)
                    while chunk:=f.read(1024*1024):
                        digest.update(chunk)
                        GuardedWriter(output,root).write(chunk)
                if target.stat().st_size!=member.size or digest.hexdigest()!=item['sha256']:
                    raise RestoreError('Archive checksum mismatch.')
        if manifest is None or seen-{'manifest.json'} != set(manifest['files']):
            raise RestoreError('Archive is incomplete.')
        for name in ('container.json','image-snapshot.json','image-original.json','networks.json','volumes.json','images/image.tar'):
            if name not in seen:
                raise RestoreError('Required container metadata is missing.')
        source=read_json(root/'container.json')
        if not isinstance(source,dict) or not isinstance(source.get('Config'),dict) or not isinstance(source.get('HostConfig'),dict):
            raise RestoreError('Invalid Docker container inspection.')
        entries=manifest.get('mounts')
        if not isinstance(entries,list) or len(entries)>1000:
            raise RestoreError('Invalid mount mapping.')
        expected=source.get('Mounts') or []
        if [e.get('mount') for e in entries]!=expected:
            raise RestoreError('Mount archive mapping does not match container metadata.')
        used=set()
        for entry in entries:
            m=entry['mount']
            if not isinstance(m.get('Destination'),str) or not m['Destination'].startswith('/') or m['Destination']=='/':
                raise RestoreError('Invalid container mount destination.')
            if entry.get('kind')=='external':
                if manifest['format_version']<2 or entry.get('archive') is not None or m.get('Type') not in ('bind','tmpfs'):
                    raise RestoreError('Invalid external mount.')
                continue
            filename=entry.get('archive')
            if not isinstance(filename,str) or not re.fullmatch(r'mounts/[0-9]{3,5}/data\.tar',filename) or filename not in seen or filename in used:
                raise RestoreError('Missing or duplicate mount archive.')
            kind=entry.get('kind')
            if m.get('Type') not in ('volume','bind') or kind not in ('directory','file') or (m['Type']=='volume' and kind!='directory'):
                raise RestoreError('Unsupported mount data format.')
            used.add(filename)
            validate_mount_tar(root/filename,kind)
        if {n for n in seen if re.fullmatch(r'mounts/[0-9]{3,5}/data\.tar',n)}!=used:
            raise RestoreError('Unreferenced mount archive.')
        image=manifest.get('image') or {}
        tag=image.get('tag')
        if not isinstance(tag,str) or not re.fullmatch(r'cbu-snapshot:[0-9a-f]{32}',tag) or image.get('archive')!='images/image.tar' or not re.fullmatch(r'sha256:[0-9a-f]{64}',str(image.get('id'))):
            raise RestoreError('Invalid CBU image identity.')
        validate_image(root/'images/image.tar',tag,image['id'])
        return manifest
    except RestoreError:
        shutil.rmtree(root,ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(root,ignore_errors=True)
        from .storage import StorageFull
        if isinstance(exc,StorageFull):
            raise RestoreError(str(exc)) from exc
        raise RestoreError('Invalid, corrupt or unreadable CBU archive.') from exc
