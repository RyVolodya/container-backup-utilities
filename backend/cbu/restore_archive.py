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
ALLOWED=re.compile(r'^(container\.json|image-original\.json|image-snapshot\.json|networks\.json|volumes\.json|images/image\.tar|project-files\.tar|mounts/[0-9]{3,5}/(kind\.json|data\.tar))$')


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


def validate_image(path,tag,image_id,expected_config=None):
    """Validate a single tagged Docker image in classic or OCI archive layout.

    Classic Image IDs are config digests; containerd Image IDs may be the digest
    of an OCI manifest (or an index) that resolves to that same config. Accept
    only hashes of actual linked, validated content, never an arbitrary ID or
    unrelated blob. The config digest is the portable identity across stores.
    """
    digest_re=re.compile(r'^sha256:[0-9a-f]{64}$')
    if not isinstance(image_id,str) or not digest_re.fullmatch(image_id):
        raise RestoreError('Invalid Docker image ID.')
    if expected_config is not None and (not isinstance(expected_config,str) or not digest_re.fullmatch(expected_config)):
        raise RestoreError('Invalid expected image config digest.')
    index_types={'application/vnd.oci.image.index.v1+json','application/vnd.docker.distribution.manifest.list.v2+json'}
    manifest_types={'application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json'}
    with tarfile.open(path,'r:') as image:
        members={};manifest=None;index=None;hashes={}
        def read_metadata(member):
            if not member.isreg() or member.size>META_LIMIT:
                raise RestoreError('Invalid image metadata.')
            return json.load(image.extractfile(member))

        def file_hash(name):
            if name not in members or not members[name].isreg():
                raise RestoreError('Image archive references missing or invalid data.')
            if name not in hashes:
                hashes[name]='sha256:'+hashlib.file_digest(image.extractfile(members[name]),'sha256').hexdigest()
            return hashes[name]

        def check_annotations(item):
            annotations=item.get('annotations') or {}
            if not isinstance(annotations,dict):
                raise RestoreError('Invalid OCI annotations.')
            for k,v in annotations.items():
                if k in ('org.opencontainers.image.ref.name','io.containerd.image.name') and not (image_tag_matches(v,tag) or v==tag.rsplit(':',1)[1]):
                    raise RestoreError('Image archive contains an unrelated OCI tag.')

        for member in image:
            name=safe_name(member.name)
            if name in members or not (member.isreg() or member.isdir()):
                raise RestoreError('Unsafe or duplicate member in Docker image archive.')
            members[name]=member
            if name in ('manifest.json','repositories','index.json'):
                value=read_metadata(member)
                if name=='manifest.json':
                    manifest=value
                elif name=='repositories':
                    if not isinstance(value,dict):raise RestoreError('Invalid image repositories.')
                    for repo,tags in value.items():
                        if not isinstance(tags,dict):raise RestoreError('Invalid image repositories.')
                        for version in tags:
                            if not image_tag_matches(repo+':'+version,tag):
                                raise RestoreError('Image archive contains an unrelated tag.')
                else:index=value
        if not isinstance(manifest,list) or len(manifest)!=1 or not isinstance(manifest[0],dict):
            raise RestoreError('Expected one Docker image in the archive.')
        entry=manifest[0]
        tags=entry.get('RepoTags') or []
        if not isinstance(tags,list) or len(tags)!=1 or not image_tag_matches(tags[0],tag):
            raise RestoreError('Image archive tag does not match CBU manifest.')
        layers=entry.get('Layers')
        if not isinstance(layers,list) or not isinstance(entry.get('Config'),str) or any(not isinstance(n,str) for n in layers):
            raise RestoreError('Invalid Docker image manifest.')
        configname=safe_name(entry['Config'])
        layernames=[safe_name(n) for n in layers]
        for name in [configname,*layernames]:
            if name not in members or not members[name].isreg():
                raise RestoreError('Image archive references missing image data.')
        cfg=members[configname]
        if cfg.size>META_LIMIT:
            raise RestoreError('Invalid image config.')
        config_digest=file_hash(configname)
        if expected_config is not None and config_digest!=expected_config:
            raise RestoreError('Image config digest does not match the verified backup config.')
        identities={config_digest}

        def blob(desc):
            if not isinstance(desc,dict) or not isinstance(desc.get('digest'),str) or not digest_re.fullmatch(desc['digest']):
                raise RestoreError('Invalid OCI descriptor digest.')
            digest=desc['digest']
            name='blobs/sha256/'+digest[7:]
            if name not in members or not members[name].isreg() or type(desc.get('size')) is not int or members[name].size!=desc['size']:
                raise RestoreError('OCI descriptor references missing data or a wrong size.')
            if file_hash(name)!=digest:
                raise RestoreError('OCI blob digest mismatch.')
            return members[name],digest

        # Check the complete reachable single-image OCI graph. The outer
        # index.json can repeat a descriptor to record Docker and OCI tag names.
        # It is a transport wrapper, not itself an Engine image ID.
        visited={};visiting=set()
        def visit(desc,depth=0):
            if depth>12 or len(visited)>128:
                raise RestoreError('OCI image index is too complex.')
            check_annotations(desc)
            member,digest=blob(desc)
            if digest in visiting:
                raise RestoreError('Cyclic OCI image index.')
            if digest in visited:
                if visited[digest]!=desc.get('mediaType'):
                    raise RestoreError('Conflicting OCI descriptor types.')
                return
            visiting.add(digest)
            node=read_metadata(member)
            if not isinstance(node,dict) or node.get('schemaVersion')!=2:
                raise RestoreError('Invalid OCI image metadata.')
            media=desc.get('mediaType')
            if media in index_types:
                children=node.get('manifests')
                if not isinstance(children,list) or not children or len(children)>128:
                    raise RestoreError('Invalid OCI image index.')
                for child in children:visit(child,depth+1)
            elif media in manifest_types:
                _,node_config=blob(node.get('config'))
                if node_config!=config_digest:
                    raise RestoreError('OCI manifest refers to a different image config.')
                descriptors=node.get('layers')
                if not isinstance(descriptors,list) or len(descriptors)!=len(layernames):
                    raise RestoreError('OCI and Docker image layer lists differ.')
                for name,layer in zip(layernames,descriptors):
                    _,actual_digest=blob(layer)
                    if file_hash(name)!=actual_digest:
                        raise RestoreError('OCI and Docker image layer digests differ.')
            else:
                raise RestoreError('Unsupported OCI image descriptor type.')
            visiting.remove(digest)
            visited[digest]=media
            identities.add(digest)

        if index is not None:
            if not isinstance(index,dict) or index.get('schemaVersion')!=2 or not isinstance(index.get('manifests'),list) or not index['manifests'] or len(index['manifests'])>128:
                raise RestoreError('Invalid OCI image index.')
            for desc in index['manifests']:visit(desc)
        if image_id not in identities:
            raise RestoreError('Image ID does not match the verified config or linked OCI manifest/index digest.')
        return {'config_digest':config_digest,'identities':identities}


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
                    if not isinstance(manifest,dict) or manifest.get('format')!='CBU' or manifest.get('format_version') not in (1,2,3):
                        raise RestoreError('Unsupported CBU archive format.')
                    files=manifest.get('files')
                    if not isinstance(files,dict) or len(files)>3000 or any(not ALLOWED.fullmatch(k) for k in files):
                        raise RestoreError('Invalid archive file manifest.')
                    from .project_files import BUNDLE,validate_entry
                    if manifest['format_version']==3:
                        entry=manifest.get('source_files')
                        validate_entry(entry)
                        # No unbounded or unreferenced source bundle, and no
                        # disagreement between the two checksum manifests.
                        item=files.get(BUNDLE)
                        if not isinstance(item,dict) or any(item.get(k)!=entry[k] for k in ('size','sha256')):
                            raise RestoreError('Compose source archive does not match the file manifest.')
                        count=manifest.get('source_project_members')
                        if type(count) is not int or count<0:
                            raise RestoreError('Invalid source project member count.')
                    elif BUNDLE in files or 'source_files' in manifest or 'source_project_members' in manifest:
                        raise RestoreError('Unexpected Compose source archive metadata.')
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
        validate_image(root/'images/image.tar',tag,image['id'],image.get('config_digest'))
        if manifest['format_version']==3:
            from .project_files import BUNDLE,inspect_bundle
            inspect_bundle(root/BUNDLE,manifest['source_files'])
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
