"""Portable image tag selection. Never substitute a registry/base image for a snapshot."""
import re
from .docker_api import DockerNotFound
from .restore_archive import RestoreError

_COMPONENT=r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*'
_REPO=re.compile(r'(?:(?:[a-z0-9][a-z0-9.-]*)(?::[0-9]+)?/)?'+_COMPONENT+r'(?:/'+_COMPONENT+r')*')
_TAG=re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')


def tag_ref(value):
    if not isinstance(value,str) or len(value)>384 or '@' in value:
        raise RestoreError('Enter a Docker image repository and tag (not an immutable digest).')
    repo,sep,tag=value.rpartition(':')
    if not sep or '/' in tag:repo,tag=value,'latest'
    if len(repo)>255 or not _REPO.fullmatch(repo) or not _TAG.fullmatch(tag):
        raise RestoreError('Invalid Docker image repository or tag.')
    if re.fullmatch(r'[a-f0-9]{64}',repo) or repo=='sha256':
        raise RestoreError('An image ID cannot be used as a tag.')
    return repo+':'+tag


def canonical(ref):
    repo,tag=tag_ref(ref).rsplit(':',1)
    parts=repo.split('/')
    if len(parts)==1 or not ('.' in parts[0] or ':' in parts[0] or parts[0]=='localhost'):
        parts.insert(0,'docker.io')
    if parts[0]=='index.docker.io':parts[0]='docker.io'
    if parts[0]=='docker.io' and len(parts)==2:parts.insert(1,'library')
    return '/'.join(parts)+':'+tag


def inspect_optional(engine,ref):
    try:return engine.inspect_image(ref)
    except DockerNotFound:return None


def plan_image(engine,original,image,requested,reserved,warnings,errors):
    # A committed image may differ from the registry image with the same name.
    # A tag is only a local alias, never a reason to pull an image.
    original=original if isinstance(original,str) else ''
    snapshot_id=image['tag'].rsplit(':',1)[-1][:12]
    try:
        default=tag_ref(original)
        if canonical(default).startswith('docker.io/library/cbu-snapshot:'):
            raise RestoreError('Internal snapshot name')
    except RestoreError:
        # Digest references cannot be reassigned. Keep repository where possible.
        try:repo=tag_ref(original.split('@',1)[0]).rsplit(':',1)[0] if '@' in original else 'cbu-restored'
        except RestoreError:repo='cbu-restored'
        default=repo+':restored-'+snapshot_id
    identities={image['id'],image.get('config_digest')}- {None}
    def blocked(ref):
        key=canonical(ref)
        if key.startswith('docker.io/library/cbu-snapshot:') or key in reserved:return True
        existing=inspect_optional(engine,ref)
        return existing is not None and existing.get('Id') not in identities
    if requested is not None:
        target=tag_ref(requested)
        if blocked(target):errors.append('Image tag already in use or reserved: '+target)
    else:
        target=default
        if blocked(target):
            repo,tag=default.rsplit(':',1)
            for i in range(1,10000):
                suffix='-restored-'+snapshot_id+('' if i==1 else '-'+str(i))
                target=repo+':'+tag[:128-len(suffix)]+suffix
                if not blocked(target):break
            else:raise RestoreError('No unused image tag found.')
    reserved.add(canonical(target))
    if target!=original:warnings.append('Image reference changed: '+original+' → '+target)
    warnings.append('The target image tag points to the restored local snapshot, not necessarily the original registry image. Do not pull or redeploy it before reviewing the configuration.')
    return target
