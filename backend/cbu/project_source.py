"""Privately stage original Compose files through a short-lived source reader."""
import logging
import os
import posixpath
import re
import shutil
import threading
import uuid
from pathlib import PurePosixPath
from . import project_files as files
from .backup import BackupError,overlap,write_json,sha256
from .docker_api import DockerError,DockerNotFound,create_cbu_helper
from .restore_archive import RestoreError,read_json
from .storage import StorageFull,ensure_space

LOG=logging.getLogger(__name__)
PREVIEW=re.compile(r'^preview-([0-9a-f]{32})$')


def source_context(sources,me,dm):
    """The privileged reader can only browse the administrator's RO bind.

    Never use a Docker label or client-supplied path as a host bind mount.
    Reject CBU's own configuration/storage as a project source.
    """
    # A linked restored project may live outside the normal source root.
    # Only these two explicitly configured, actually mounted roots are
    # eligible. The helper always gets a nonrecursive read-only bind.
    candidates=[(os.getenv('CBU_PROJECTS_HOST_DIR',''),files.SOURCE,False),
                (os.getenv('CBU_RESTORED_PROJECTS_HOST_DIR',''),files.DEST,True)]
    loc=None;warning='Compose source files unavailable: configure CBU_PROJECTS_HOST_DIR.'
    for root,destination,writable in candidates:
        candidate,reason=files.location(sources,root,destination)
        if not candidate:
            if destination==files.SOURCE:warning=reason
            continue
        configured=posixpath.normpath(root)
        mount=next((m for m in me.get('Mounts') or [] if m.get('Destination')==str(destination)),None)
        if not mount or mount.get('Type')!='bind' or mount.get('RW') is not writable or posixpath.normpath(mount.get('Source') or '')!=configured:
            warning='Compose source files unavailable: verify the configured project source or restored-project bind mount and recreate CBU.'
            continue
        loc=candidate
        break
    if not loc:return None,warning
    parts,required=loc
    directory=str(PurePosixPath(configured).joinpath(*parts))
    own_labels=(me.get('Config') or {}).get('Labels') or {}
    own_dir=own_labels.get('com.docker.compose.project.working_dir')
    blocked=[dm.get('Source'),own_dir]
    blocked.extend(m.get('Source') for m in me.get('Mounts') or []
                   if m.get('Destination') not in (str(files.SOURCE),str(files.DEST)))
    if any(overlap(directory,path) for path in blocked if path):
        return None,'Compose source directory overlaps private CBU configuration, runtime or backup storage; source capture is prohibited.'
    return (mount,parts,required,directory),None


def helper_config(manager,me,dm,context,output,owner,preview=False):
    mount,parts,required,directory=context
    rel=output.relative_to(manager.root.parent).as_posix()
    ensure_space(output)
    write_json(output/'request.json',{'mode':'preview' if preview else 'capture',
                                       'parts':list(parts),'required':sorted(required),'directory':directory})
    labels={'cbu.internal.helper':owner}
    if preview:labels['cbu.internal.project-preview']=owner
    return {'Image':me['Image'],'User':'0:0','Entrypoint':['python','-m','cbu.project_source_helper'],'Cmd':[],
            'WorkingDir':'/app','Labels':labels,
            'HostConfig':{'NetworkMode':'none','ReadonlyRootfs':True,'SecurityOpt':['no-new-privileges:true'],
                          'CapDrop':['ALL'],'CapAdd':['DAC_OVERRIDE'],'RestartPolicy':{'Name':'no'},
                          'LogConfig':{'Type':'none'},'PidsLimit':32,
                          'Mounts':[{'Type':'bind','Source':mount['Source'],'Target':'/project-source','ReadOnly':True,
                                     'BindOptions':{'NonRecursive':True}},
                                    {'Type':'bind','Source':posixpath.join(dm['Source'],rel),'Target':'/cbu-output','ReadOnly':False}]}}


def invoke(manager,me,name,config,output):
    cid=create_cbu_helper(manager.engine,name,config,me)
    manager.engine.start_container(cid)
    status=manager.engine.wait_container(cid)
    if status.get('StatusCode')!=0 or status.get('Error'):
        raise BackupError('Isolated Compose source reader failed. Check source mount permissions and Docker configuration.')
    return read_json(output/'result.json')


def cleanup_preview(manager,output):
    match=PREVIEW.fullmatch(output.name)
    if not match or output.is_symlink():return
    owner=match[1]
    name='cbu-project-preview-'+owner
    try:
        current=manager.engine.inspect_container(name)
        labels=(current.get('Config') or {}).get('Labels') or {}
        if labels.get('cbu.internal.helper')!=owner or labels.get('cbu.internal.project-preview')!=owner:
            raise BackupError('Compose preview helper ownership could not be verified.')
        manager.engine.remove_helper(current['Id'])
    except DockerNotFound:
        pass
    shutil.rmtree(output)


def cleanup_previews(manager):
    for output in manager.project_work.glob('preview-*'):
        if not PREVIEW.fullmatch(output.name) or not output.is_dir() or output.is_symlink():continue
        try:cleanup_preview(manager,output)
        except Exception:LOG.warning('Unable to remove interrupted Compose preview helper; retry on restart.')


def unavailable(sources,warning,context=None):
    dirs={((c.get('Config') or {}).get('Labels') or {}).get('com.docker.compose.project.working_dir') for c in sources}
    directory=next(iter(dirs)) if len(dirs)==1 else None
    return {'available':False,'directory':directory,'compose_files':sorted(context[2]) if context else [],
            'files':[],'total_bytes':0,'skipped':0,'warning':warning}


def preview(manager,sources,raw):
    if not raw:return files.preview(sources) if not sources else unavailable(sources,'No supported project members.')
    me,dm=raw[0][1:3]
    context,warning=source_context(sources,me,dm)
    if not context:
        return unavailable(sources,warning)
    # Do not compete with an unrelated backup for temporary helper resources.
    with manager.lock:
        if manager.worker and manager.worker.is_alive() and manager.worker is not threading.current_thread():
            return unavailable(sources,'Compose source preview is unavailable while a backup is running.',context)
        owner=uuid.uuid4().hex;output=manager.project_work/('preview-'+owner)
        output.mkdir(mode=0o700)
        # Persist the preview directory (its name is the recovery journal)
        # before creating any helper on the daemon.
        fd=os.open(manager.project_work,os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
        try:
            config=helper_config(manager,me,dm,context,output,owner,preview=True)
            data=invoke(manager,me,'cbu-project-preview-'+owner,config,output)
            # Metadata allowlist; no source contents or helper result extras
            # are ever forwarded to the management API.
            if not isinstance(data,dict) or not isinstance(data.get('files'),list) or len(data['files'])>files.MAX_FILES:
                raise RestoreError('Invalid Compose source preview.')
            entries=[]
            for row in data['files']:
                files.relative(row['path'])
                if row['kind'] not in ('file','directory','skipped') or type(row['size']) is not int or row['size']<0:
                    raise RestoreError('Invalid Compose source preview entry.')
                entries.append({k:row[k] for k in ('path','kind','size')})
            result=unavailable(sources,data.get('warning'),context)
            result.update(available=data.get('available') is True,files=entries,
                          total_bytes=sum(r['size'] for r in entries if r['kind']=='file'),
                          skipped=sum(r['kind']=='skipped' for r in entries),method='isolated-helper')
            return result
        except (BackupError,DockerError,RestoreError,StorageFull,OSError,ValueError,TypeError,KeyError):
            return unavailable(sources,'Compose source files unavailable: isolated source reader failed. Check the read-only source mount and available space.',context)
        finally:
            try:cleanup_preview(manager,output)
            except Exception:LOG.warning('Compose preview helper cleanup failed; private preview staging retained for restart recovery.')


def capture(manager,job,sources,raw,work):
    me,dm=raw[0][1:3]
    context,warning=source_context(sources,me,dm)
    if not context:return None,[warning]
    output=work/'source';output.mkdir(mode=0o700)
    name='cbu-project-source-'+job['id']
    job['helper']=name
    manager._write(job)
    try:
        config=helper_config(manager,me,dm,context,output,job['id'])
        result=invoke(manager,me,name,config,output)
        entry=result.get('entry')
        warnings=result.get('warnings') or []
        if not entry:return None,warnings or ['Compose source files were not captured.']
        files.validate_entry(entry)
        path=output/files.BUNDLE
        if entry['size']!=path.stat().st_size or entry['sha256']!=sha256(path) or set(entry['compose_files'])!=context[2]:
            raise RestoreError('Compose source reader returned inconsistent metadata.')
        files.inspect_bundle(path,entry)
        os.replace(path,work/files.BUNDLE)
        return entry,warnings
    except (BackupError,DockerError,RestoreError,StorageFull,OSError,ValueError,TypeError,KeyError):
        return None,['Compose source tree was not captured: isolated source reader failed.']
    finally:
        # If cleanup fails, propagate the error: the job journal guarantees
        # retry after restart instead of silently publishing an unsafe backup.
        manager._cleanup_helper(job)
        shutil.rmtree(output)
