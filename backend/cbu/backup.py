"""Single-container, portable full backups. No archive is exposed until finalized."""
import gzip
import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import socket
import tarfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from . import __version__
from .docker_api import DockerError, DockerNotFound, helper_image_reference, create_cbu_helper
from .storage import GuardedWriter, StorageFull, ensure_space

LOG = logging.getLogger(__name__)
JOB_ID = re.compile(r'^[0-9a-f]{32}$')
ACTIVE = {'queued', 'running'}
TERMINAL = {'completed', 'failed'}



class BackupError(Exception):
    pass


def graceful_stop(engine, source, error_prefix):
    """Use a finite grace period and reject forced or OOM termination."""
    try:timeout=int(os.getenv('CBU_STOP_TIMEOUT','90'))
    except ValueError:raise BackupError('CBU_STOP_TIMEOUT must be an integer from 10 to 3600 seconds.') from None
    if not 10<=timeout<=3600:raise BackupError('CBU_STOP_TIMEOUT must be between 10 and 3600 seconds.')
    configured=(source.get('Config') or {}).get('StopTimeout')
    if type(configured) is int and configured>0:
        if configured>3600:raise BackupError('Container StopTimeout exceeds the supported maximum of 3600 seconds.')
        timeout=max(timeout,configured)
    if timeout==90:engine.stop_container(source['Id'])
    else:engine.stop_container(source['Id'],timeout_seconds=timeout)
    stopped=engine.inspect_container(source['Id'])
    state=stopped['State'];exit_code=state.get('ExitCode')
    if state.get('Running') or state.get('Restarting') or exit_code==137 or state.get('OOMKilled'):
        code=str(exit_code) if type(exit_code) is int else 'unknown'
        raise BackupError(error_prefix+f' (exit code: {code}, running: {bool(state.get("Running"))}, OOM killed: {bool(state.get("OOMKilled"))}, grace period: {timeout}s). Use a graceful application shutdown and retry.')
    return stopped


def now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(path.suffix + '.tmp')
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as f:
        json.dump(value, f, indent=2, ensure_ascii=False)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def overlap(a, b):
    if not a or not b or not a.startswith('/') or not b.startswith('/'):
        return False
    a, b = posixpath.normpath(a), posixpath.normpath(b)
    return posixpath.commonpath([a, b]) in (a, b)


def same_storage(a, b):
    return (a.get('Type') == b.get('Type') == 'volume' and bool(a.get('Name')) and a.get('Name') == b.get('Name')) or overlap(a.get('Source'), b.get('Source'))


def external_mount(m):
    if m.get('Type') == 'tmpfs':
        return True
    if m.get('Type') != 'bind':
        return False
    path = posixpath.normpath(m.get('Source') or '')
    return path in ('/','/var/lib/docker') or any(path == root or path.startswith(root+'/') for root in ('/proc','/sys','/dev','/run','/var/run','/var/lib/docker/containers','/lib/modules'))


def source_name(source):
    return (source.get('Name') or source['Id'][:12]).lstrip('/')


class BackupManager:
    def __init__(self, engine, root, self_reference=None):
        self.engine = engine
        self.root = Path(root)
        self.jobs = self.root / 'jobs'
        self.work = self.root / 'backup-container'
        self.project_work = self.root / 'backup-project'
        self.legacy_work = self.root / '.work'
        self.archives = self.root / 'archives'
        self.self_reference = self_reference or os.getenv('CBU_SELF_CONTAINER') or socket.gethostname()
        self.lock = threading.RLock()
        self.worker = None
        self.download_leases = {}
        self.archive_password = None
        self.archive_origin = uuid.uuid4().hex

    def initialize(self):
        for d in (self.root, self.jobs, self.work, self.project_work, self.archives):
            d.mkdir(mode=0o700, exist_ok=True, parents=True)
            d.chmod(0o700)
        # A previous CBU crash can leave a stopped source, helper or image.
        # Replay the small durable cleanup journal before accepting new work.
        for job in self._all():
            if job['status'] == 'completed' or (job['status']=='failed' and not job.get('helper')):
                self._discard_work(job['id'])
            if job['status'] in ACTIVE or job.get('restart_ids') or job.get('restart_needed') or job.get('helper') or job.get('snapshot'):
                job['status'] = 'failed'
                job['stage'] = 'Interrupted backup'
                job['error'] = 'CBU restarted before completing the backup.'
                if self._recover(job):
                    self._discard_files(job['id'])
                job['finished_at'] = now()
                self._write(job)
        from .project_source import cleanup_previews
        cleanup_previews(self)

    def close(self):
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=15)

    def _path(self, jid):
        if not JOB_ID.fullmatch(jid):
            raise BackupError('Backup not found.')
        return self.jobs / (jid + '.json')

    def _write(self, job):
        with self.lock:
            write_json(self._path(job['id']), job)

    def _read(self, jid):
        path = self._path(jid)
        if not path.is_file():
            raise BackupError('Backup not found.')
        return json.loads(path.read_text(encoding='utf-8'))

    def _all(self):
        return [json.loads(p.read_text(encoding='utf-8')) for p in self.jobs.glob('*.json')]

    @staticmethod
    def public(job):
        keys = ('id','kind','member_count','container_id','container_name','mode','status','progress','stage','failed_stage','created_at','finished_at','filename','size','sha256','error','warnings','schedule_id','schedule_run_id','scheduled_for','remote_storage_id','remote_status','remote_phase','remote_progress','remote_bytes','remote_speed','remote_error','remote_warning','remote_finished_at','encrypted','source_files_included')
        return {**{k: job.get(k) for k in keys}, 'recovery_needed':bool(job.get('restart_ids') or job.get('restart_needed') or job.get('helper') or job.get('snapshot')) if job['status']=='failed' else False}

    def list(self):
        with self.lock:
            values = sorted(self._all(), key=lambda x:x['created_at'], reverse=True)
            capacity=shutil.disk_usage(self.root)
            return {'items':[self.public(j) for j in values],
                    'storage':{'total':capacity.total,'free':capacity.free,
                               'used':sum(j.get('size') or 0 for j in values if j['status']=='completed')}}

    def plan(self, cid, project_ids=None):
        me = self.engine.inspect_container(self.self_reference)
        source = self.engine.inspect_container(cid)
        state = source.get('State') or {}
        host = source.get('HostConfig') or {}
        data_mount = next((m for m in me.get('Mounts') or [] if m.get('Destination') == str(self.root.parent)), None)
        if not data_mount or not data_mount.get('Source') or data_mount.get('RW') is False:
            raise BackupError('CBU backup storage must be on the writable /data Docker mount.')
        if source['Id'] == me['Id']:
            raise BackupError('CBU cannot back up its own running management container.')
        labels = (source.get('Config') or {}).get('Labels') or {}
        if labels.get('com.docker.swarm.service.id') or labels.get('cbu.internal.helper') or host.get('AutoRemove'):
            raise BackupError('Swarm-managed, auto-remove and CBU helper containers are unsupported.')
        if state.get('Status') not in ('running','exited','created') or state.get('Paused') or state.get('Restarting'):
            raise BackupError('Only running, exited or created containers can be backed up.')
        mounts = source.get('Mounts') or []
        managed_dir=os.getenv('CBU_RESTORED_BINDS_DIR',str(self.root.parent/'restored-binds'))
        managed_mount=next((m for m in me.get('Mounts') or [] if m.get('Destination')==managed_dir),None)
        managed_root=posixpath.normpath(managed_mount['Source'] if managed_mount else posixpath.join(data_mount['Source'],'restored-binds'))+'/'
        def managed_source(m):
            return m.get('Type')=='bind' and posixpath.normpath(m.get('Source') or '').startswith(managed_root)
        warnings = []
        for m in mounts:
            if m.get('Type') not in ('volume','bind','tmpfs'):
                raise BackupError('Unsupported mount type: ' + str(m.get('Type')))
            if not m.get('Destination'):
                raise BackupError('Mount destination is not available.')
            if external_mount(m):
                warnings.append('External mount: '+str(m.get('Source') or 'tmpfs')+' → '+m['Destination']+'. Configuration only; contents are not copied.')
                continue
            if not m.get('Source') or not m['Source'].startswith('/'):
                raise BackupError('Mount source is not available.')
            if m.get('Type') == 'volume' and not m.get('Name'):
                raise BackupError('Unnamed or inaccessible Docker volume.')
            if any(storage.get('Destination')=='/remote-storage' and same_storage(m,storage) for storage in me.get('Mounts',[])):
                raise BackupError('A source mount overlaps CBU remote storage. Recursive backup is prohibited.')
            if same_storage(m, data_mount) and not managed_source(m):
                raise BackupError('A source mount overlaps CBU backup storage. Recursive backup is prohibited.')
        if any((m.get('VolumeOptions') or {}).get('Subpath') or (m.get('VolumeOptions') or {}).get('SubPath') for m in host.get('Mounts') or []):
            raise BackupError('Volume subpaths are not supported in this release.')
        if host.get('Tmpfs'):
            warnings.append('tmpfs configuration is preserved; ephemeral contents are not copied.')
        if host.get('Devices') or host.get('DeviceRequests') or host.get('Privileged'):
            warnings.append('Host-specific devices or privileged settings may require manual configuration during restore.')
        if str(host.get('NetworkMode','')).startswith('container:') or (not project_ids and str(host.get('PidMode','')).startswith('container:')) or str(host.get('IpcMode','')).startswith('container:') or host.get('VolumesFrom'):
            warnings.append('Container references another container. A single-container backup does not include its dependencies.')
        if not project_ids:
            if labels.get('com.docker.compose.project') or labels.get('cbu.project.name'):
                warnings.append('This is a Compose service. Other containers and their private data are not included; original source files may describe the entire project.')
            else:
                warnings.append('No original Compose project labels detected. Runtime configuration and mounted data are included, but original Compose source files cannot be located.')
        conflicts = []
        for other in self.engine.containers():
            if other['Id'] == source['Id'] or other['Id'] in (project_ids or ()) or other.get('State') not in ('running','paused','restarting'):
                continue
            if any(om.get('RW', True) and same_storage(m, om) for m in mounts if not external_mount(m) and not (other['Id']==me['Id'] and managed_source(m)) for om in other.get('Mounts') or []):
                conflicts.append((other.get('Names') or [other['Id'][:12]])[0].lstrip('/'))
        if any(not external_mount(m) for m in mounts):
            helper_image_reference(self.engine, me)
        if conflicts:
            warnings.append('Running containers share writable storage: ' + ', '.join(sorted(conflicts)) + '. Stop them manually for a consistent backup.')
        return source, me, data_mount, mounts, warnings, conflicts

    def preflight(self, cid):
        source, me, data_mount, mounts, warnings, conflicts = self.plan(cid)
        try:
            ensure_space(self.root)
        except StorageFull as exc:
            raise BackupError(str(exc)) from exc
        from .projects import project_name
        from .project_source import preview
        sources=preview(self,[source],[(source,me,data_mount,mounts,warnings,conflicts)]) if project_name(source) else None
        return {'id':source['Id'], 'name':source_name(source), 'running':bool(source['State'].get('Running')),
                'mounts':[{'type':m['Type'],'source':m.get('Name') or m['Source'],'destination':m['Destination'],'external':external_mount(m)} for m in mounts],
                'warnings':warnings, 'consistent_available':not conflicts, 'free_bytes':shutil.disk_usage(self.root).free,'source_files':sources}

    def encryption_password(self,override=None):
        from .archive_crypto import password_bytes
        password=override or self.archive_password
        if password:
            try:password_bytes(password)
            except ValueError as exc:raise BackupError(str(exc)) from None
        return password

    def named_archive_path(self,job):
        from .archive_file import valid_filename
        filename=job.get('filename')
        if not valid_filename(filename):raise BackupError('Invalid backup filename.')
        return self.archives/filename

    def archive_path(self,job):
        named=self.named_archive_path(job)
        return named if named.is_file() else self.archives/(job['id']+'.cbu')

    def archive_metadata(self,job):
        from .archive_file import metadata
        return metadata(job,self.archive_origin)

    def start(self, cid, mode, confirmed, schedule=None, archive_password=None):
        password=self.encryption_password(archive_password)
        if mode not in ('consistent','live') or not confirmed:
            raise BackupError('Explicit confirmation and a valid backup mode are required.')
        with self.lock:
            if self.worker and self.worker.is_alive() or any(j['status'] in ACTIVE or j.get('restart_ids') or j.get('restart_needed') or j.get('helper') or j.get('snapshot') for j in self._all()):
                raise BackupError('A backup or recovery is already in progress. Check Backups for details.')
            plan = self.preflight(cid)
            if mode == 'consistent' and not plan['consistent_available']:
                raise BackupError('Shared writable storage detected. Stop other writers before creating a consistent backup.')
            jid = uuid.uuid4().hex
            name = re.sub(r'[^A-Za-z0-9_.-]', '_', plan['name'])[:64] or 'container'
            job = {'id':jid,'container_id':plan['id'],'container_name':plan['name'],'mode':mode,
                   'status':'queued','stage':'Queued','progress':0,'created_at':now(),
                   'filename':f'{name}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{jid[:8]}.cbu',
                   'warnings':plan['warnings'],'source_expected':bool((plan.get('source_files') or {}).get('available')),'error':None,'restart_needed':False,
                   'helper':None,'snapshot':None}
            if schedule:job.update(schedule)
            self._write(job)
            self.worker = threading.Thread(target=self._run, args=(job,password), daemon=True, name='cbu-backup')
            self.worker.start()
            return self.public(job)

    def _update(self, job, progress, stage):
        job.update(status='running', progress=progress, stage=stage)
        self._write(job)

    def _record_failed(self, job, exc, types, fallback):
        failed_stage=job.get('stage') or 'Checking backup'
        message=str(exc) if isinstance(exc,types) else fallback
        # Only log the stage and exception class; daemon bodies, raw container
        # config and file contents must never enter the logs.
        LOG.error('Backup %s failed at %s (%s)',job['id'],failed_stage,type(exc).__name__)
        job.update(status='failed',stage='Failed',failed_stage=failed_stage,error=message,finished_at=now())

    def _restart(self, job):
        # Project journal: restart in dependency order, continuing after a failure.
        failed=[]
        for cid in list(job.get('restart_ids') or []):
            try:
                if not self.engine.inspect_container(cid)['State'].get('Running'):
                    self.engine.start_container(cid)
                if not self.engine.inspect_container(cid)['State'].get('Running'):
                    raise BackupError('Source container did not restart.')
                job['restart_ids'].remove(cid)
                self._write(job)
            except Exception:
                failed.append(cid)
        if failed:
            raise BackupError('One or more project containers could not be restarted. Retry recovery.')
        if job.get('restart_needed'):
            current = self.engine.inspect_container(job['container_id'])
            if not current['State'].get('Running'):
                self.engine.start_container(job['container_id'])
            if not self.engine.inspect_container(job['container_id'])['State'].get('Running'):
                raise BackupError('Source container did not return to running state. Check it manually.')
            job['restart_needed'] = False
            self._write(job)

    def _cleanup_helper(self, job):
        name = job.get('helper')
        if not name:
            return
        try:
            current = self.engine.inspect_container(name)
            labels = (current.get('Config') or {}).get('Labels') or {}
            if labels.get('cbu.internal.helper') != job['id']:
                raise BackupError('Temporary helper ownership could not be verified.')
            self.engine.remove_helper(current['Id'])
        except DockerNotFound:
            pass
        job['helper'] = None
        self._write(job)

    def _cleanup_snapshot(self, job):
        tag = job.get('snapshot')
        if tag:
            try:
                # Unique, randomly generated temporary name; never delete by image ID or force.
                self.engine.remove_image(tag)
            except DockerNotFound:
                pass
            job['snapshot'] = None
            self._write(job)

    def _recover(self, job):
        ok = True
        # Restart first, even if cleanup of temporary resources fails.
        for f, msg in ((self._restart,'Source restart failed. Start the original container manually.'),
                       (self._cleanup_helper,'Temporary backup helper could not be removed.'),
                       (self._cleanup_snapshot,'Temporary snapshot image could not be removed.')):
            try:
                f(job)
            except Exception:
                ok = False
                LOG.warning('Backup recovery operation failed for %s',job['id'])
                if msg not in job['warnings']:
                    job['warnings'].append(msg)
        # No helper can still write plaintext: erase staging even when a
        # source restart or snapshot deletion requires later recovery.
        if not job.get('helper'):
            self._discard_work(job['id'])
        self._write(job)
        return ok

    def retry_recovery(self, jid):
        with self.lock:
            if self.worker and self.worker.is_alive():
                raise BackupError('A backup is running.')
            job = self._read(jid)
            if job['status'] != 'failed':
                raise BackupError('Only failed backups can be recovered.')
            if self._recover(job):
                self._discard_files(jid)
            return self.public(job)

    def _discard_work(self,jid):
        if not JOB_ID.fullmatch(jid):raise BackupError('Invalid backup job ID.')
        for stage in (self.work,self.project_work,self.legacy_work):
            shutil.rmtree(stage/jid,ignore_errors=True)
            if (stage/jid).exists():
                LOG.warning('Private staging cleanup incomplete for %s; retry on restart.',jid)

    def _discard_files(self, jid):
        self._discard_work(jid)
        (self.archives/(jid+'.part')).unlink(missing_ok=True)
        (self.archives/(jid+'.cbu')).unlink(missing_ok=True)
        job=self._read(jid)
        if job.get('filename'):self.named_archive_path(job).unlink(missing_ok=True)

    def copy_mount(self, job, work, i, m, me, data_mount):
        dest = work / 'mounts' / str(i).zfill(3)
        dest.mkdir(mode=0o700,parents=True)
        source = {'Type':m['Type'],'Source':m['Name'] if m['Type']=='volume' else m['Source'],
                  'Target':'/cbu-source','ReadOnly':True}
        if m['Type']=='volume':
            source['VolumeOptions']={'NoCopy':True}
        relative = dest.relative_to(self.root.parent).as_posix()
        out = {'Type':'bind','Source':posixpath.join(data_mount['Source'],relative),'Target':'/cbu-output','ReadOnly':False}
        helper = 'cbu-backup-' + job['id'] + '-' + str(i)
        job['helper']=helper
        self._write(job)
        config={'Image':me['Image'],'User':'0:0','Entrypoint':['python','-m','cbu.mount_backup'],'Cmd':[],
                'Labels':{'cbu.internal.helper':job['id']},'WorkingDir':'/app',
                'HostConfig':{'NetworkMode':'none','Mounts':[source,out],'ReadonlyRootfs':True,
                              'SecurityOpt':['no-new-privileges:true'],'CapDrop':['ALL'],
                              'CapAdd':['DAC_OVERRIDE'],'RestartPolicy':{'Name':'no'},
                              'LogConfig':{'Type':'none'}}}
        try:
            cid = create_cbu_helper(self.engine, helper, config, me)
            self.engine.start_container(cid)
            status=self.engine.wait_container(cid)
            if status.get('StatusCode')!=0 or status.get('Error') or not (dest/'kind.json').is_file():
                error=(dest/'error.txt').read_text(encoding='utf-8')[:300] if (dest/'error.txt').is_file() else 'Mount helper failed.'
                raise BackupError(error)
            meta=json.loads((dest/'kind.json').read_text())
            if meta['kind']=='external' and m['Type']=='bind':
                job['warnings'].append('Special-file bind '+m['Source']+' → '+m['Destination']+' is saved as an external reference.')
                return {'mount':m,'archive':None,'kind':'external'}
            if meta['kind'] not in ('directory','file') or not (dest/'data.tar').is_file():
                raise BackupError('Mount helper did not produce a complete data archive.')
            return {'mount':m,'archive':(dest/'data.tar').relative_to(work).as_posix(),'kind':meta['kind']}
        finally:
            self._cleanup_helper(job)

    def snapshot_metadata(self, tag, image_id):
        # The commit ID is always retained as the expected archive identity.
        # A containerd-backed engine may only resolve a fresh snapshot by tag.
        try:
            return self.engine.inspect_image(image_id)
        except DockerNotFound:
            return self.engine.inspect_image(tag)

    @staticmethod
    def verify_snapshot_metadata(snapshot, identity):
        if snapshot.get('Id') not in identity['identities']:
            raise BackupError('Snapshot inspection does not match the verified image archive.')

    def _run(self, job, password=None):
        jid=job['id']; work=self.work/jid
        part=self.archives/(jid+'.part'); final=self.named_archive_path(job)
        try:
            self._update(job,3,'Checking source and storage')
            source, me, data_mount, mounts, warnings, conflicts=self.plan(job['container_id'])
            from .stack_restore import engine_fingerprint
            source_engine=engine_fingerprint(self.engine)
            job['warnings']=warnings
            if job['mode']=='consistent' and conflicts:
                raise BackupError('A running container shares writable storage. Stop it and retry.')
            if job['mode']=='live':
                job['warnings'].append('Live backup is not application-consistent. Database files may not be recoverable.')
            job['warnings'].append('External host writers, remote systems and special filesystem metadata are not covered by consistency checks.')
            work.mkdir(mode=0o700)
            write_json(work/'container.json', source)
            write_json(work/'image-original.json',self.engine.inspect_image(source['Image']))
            networks={}
            for name, n in ((source.get('NetworkSettings') or {}).get('Networks') or {}).items():
                networks[name]=self.engine.inspect_network(n.get('NetworkID') or name)
            write_json(work/'networks.json',networks)
            volumes={}
            for m in mounts:
                if m['Type']=='volume':
                    volumes[m['Name']]=self.engine.inspect_volume(m['Name'])
            write_json(work/'volumes.json',volumes)
            ensure_space(self.root)
            if job['mode']=='consistent' and source['State'].get('Running'):
                self._update(job,10,'Stopping source container')
                job['restart_needed']=True
                self._write(job)
                graceful_stop(self.engine,source,'Source did not shut down cleanly')
            self._update(job,15,'Creating container image snapshot')
            tag='cbu-snapshot:'+jid
            job['snapshot']=tag
            self._write(job)
            image_id=self.engine.commit_container(source['Id'],tag,pause=job['mode']=='live')
            self._update(job,15,'Inspecting container image snapshot')
            snapshot=self.snapshot_metadata(tag,image_id)
            write_json(work/'image-snapshot.json',snapshot)
            entries=[]
            for i,m in enumerate(mounts):
                self._update(job,25+int(35*i/max(1,len(mounts))),f'Copying mount {i+1} of {len(mounts)}')
                if external_mount(m):
                    entries.append({'mount':m,'archive':None,'kind':'external'})
                else:
                    entries.append(self.copy_mount(job,work,i,m,me,data_mount))
            from .projects import project_name
            source_files=None
            source_project_members=None
            stack=project_name(source)
            if stack:
                from .project_source import capture
                self._update(job,58,'Copying original Compose source files')
                # Count actual stack members, not just running members. Only
                # a verified one-member source stack can receive an independent
                # generated Compose management file during single restore.
                source_project_members=sum(project_name(c)==stack for c in self.engine.containers())
                source_files,source_warnings=capture(self,job,[source],[(source,me,data_mount,mounts,warnings,conflicts)],work)
                job['warnings'].extend(source_warnings)
            if job.get('source_expected') and not source_files:
                raise BackupError('Compose source preview was available, but capture failed. No incomplete container archive was published.')
            self._update(job,60,'Restarting source (if required)')
            self._restart(job)
            self._update(job,65,'Exporting image and all layers')
            (work/'images').mkdir(mode=0o700)
            with os.fdopen(os.open(work/'images'/'image.tar',os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as output:
                self.engine.save_image(tag,GuardedWriter(output,self.root))
            # Verify classic and OCI identities before finalizing the backup.
            from .restore_archive import validate_image,RestoreError
            try:
                identity=validate_image(work/'images'/'image.tar',tag,image_id)
                self.verify_snapshot_metadata(snapshot,identity)
            except RestoreError as exc:
                raise BackupError(str(exc)) from exc
            self._cleanup_snapshot(job)
            self._update(job,85,'Calculating archive checksums')
            files=sorted(p for p in work.rglob('*') if p.is_file())
            checks={p.relative_to(work).as_posix():{'sha256':sha256(p),'size':p.stat().st_size} for p in files}
            manifest={'format':'CBU','format_version':2,'cbu_version':__version__,'created_at':job['created_at'],
                      'backup_id':jid,'mode':job['mode'],'container_id':source['Id'],'container_name':source_name(source),
                      'image':{'tag':tag,'id':image_id,'config_digest':identity['config_digest'],'archive':'images/image.tar'},'mounts':entries,
                      'files':checks,'warnings':job['warnings'],'source_docker':self.engine.version(),'source_engine':source_engine}
            if source_files:
                manifest.update(format_version=3,source_files=source_files,
                                source_project_members=source_project_members)
                job['source_files_included']=True
            write_json(work/'manifest.json',manifest)
            self._update(job,90,'Compressing and finalizing archive')
            with os.fdopen(os.open(part,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as raw:
                from .archive_crypto import archive_output
                with archive_output(raw,self.root,password,self.archive_metadata(job)) as output:
                    with gzip.GzipFile(fileobj=output,mode='wb',compresslevel=3,mtime=0) as compressed:
                        with tarfile.open(fileobj=compressed,mode='w|',format=tarfile.PAX_FORMAT) as archive:
                            archive.add(work/'manifest.json',arcname='manifest.json',recursive=False)
                            for p in files:
                                archive.add(p,arcname=p.relative_to(work).as_posix(),recursive=False)
                raw.flush(); os.fsync(raw.fileno())
            size=part.stat().st_size; digest=sha256(part)
            os.replace(part,final)
            job.update(status='completed',stage='Completed',progress=100,size=size,sha256=digest,finished_at=now(),encrypted=bool(password))
            self._write(job)
            self._discard_work(jid)
        except Exception as exc:
            self._record_failed(job,exc,(BackupError,DockerError,StorageFull),'Backup failed. Check CBU logs and storage space.')
            if self._recover(job):
                self._discard_files(jid)
            self._write(job)

    def download(self, jid):
        with self.lock:
            job=self._read(jid)
            path=self.archive_path(job)
            if job['status']!='completed' or not path.is_file():
                raise BackupError('Completed backup archive is not available.')
            return path,job['filename']

    def claim_download(self,jid):
        with self.lock:
            path,name=self.download(jid)
            self.download_leases[jid]=self.download_leases.get(jid,0)+1
            return path,name

    def require_protected(self,path):
        from .archive_crypto import is_encrypted
        if not is_encrypted(path):
            raise BackupError('Legacy archive is not encrypted. Use Encrypt copy in Backups before downloading or copying to remote storage.')

    def claim_protected_download(self,jid):
        path,name=self.claim_download(jid)
        try:
            self.require_protected(path)
        except Exception:
            self.release_download(jid)
            raise
        return path,name

    def protect(self,jid):
        """Create a separately tracked encrypted copy; never rewrite the source."""
        from .archive_crypto import is_encrypted
        with self.lock:
            if not self.archive_password:raise BackupError('Archive encryption is not configured.')
            if self.worker and self.worker.is_alive() or any(j['status'] in ACTIVE or j.get('restart_ids') or j.get('restart_needed') or j.get('helper') or j.get('snapshot') for j in self._all()):
                raise BackupError('A backup or recovery is already in progress.')
            source=self._read(jid)
            path,name=self.download(jid)
            if is_encrypted(path):raise BackupError('This archive is already encrypted.')
            if not source.get('sha256'):raise BackupError('Legacy archive has no recorded checksum.')
            new_id=uuid.uuid4().hex
            stem=Path(name).stem[:125]
            ext='.cbp' if name.lower().endswith('.cbp') else '.cbu'
            job={k:source.get(k) for k in ('kind','member_count','container_id','container_name','mode','source_files_included')}
            job.update(id=new_id,filename=f'{stem}-protected-{new_id[:8]}{ext}',status='queued',stage='Queued for encryption',
                       progress=0,created_at=now(),warnings=list(source.get('warnings') or [])+['Encrypted copy of an existing backup; original archive retained.'],error=None)
            self.claim_download(jid)
            try:
                self._write(job)
                self.worker=threading.Thread(target=self._protect,args=(job,jid,path,source['sha256']),daemon=True,name='cbu-protect')
                self.worker.start()
            except Exception:
                self.release_download(jid)
                self._path(new_id).unlink(missing_ok=True)
                raise
            return self.public(job)

    def _protect(self,job,source_id,path,expected_digest):
        from .archive_crypto import archive_output
        jid=job['id'];part=self.archives/(jid+'.part');final=self.named_archive_path(job)
        try:
            self._update(job,5,'Verifying and encrypting legacy archive')
            digest=hashlib.sha256();total=path.stat().st_size;done=0;last=5
            with path.open('rb') as src, os.fdopen(os.open(part,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as raw:
                with archive_output(raw,self.root,self.archive_password,self.archive_metadata(job)) as out:
                    while chunk:=src.read(1024*1024):
                        digest.update(chunk);out.write(chunk);done+=len(chunk)
                        progress=min(90,5+int(85*done/max(1,total)))
                        if progress>=last+5:
                            self._update(job,progress,'Verifying and encrypting legacy archive');last=progress
                    if digest.hexdigest()!=expected_digest:
                        raise BackupError('Legacy archive checksum mismatch. The original archive was not modified.')
                raw.flush();os.fsync(raw.fileno())
            size=part.stat().st_size;checksum=sha256(part)
            os.replace(part,final)
            job.update(status='completed',stage='Completed',progress=100,finished_at=now(),size=size,sha256=checksum,encrypted=True)
            self._write(job)
        except Exception as exc:
            LOG.warning('Archive protection failed for %s (%s)',jid,type(exc).__name__)
            self._discard_files(jid)
            job.update(status='failed',stage='Failed',finished_at=now(),error=str(exc) if isinstance(exc,(BackupError,StorageFull)) else 'Archive encryption failed. Check CBU storage space and permissions.')
            self._write(job)
        finally:
            self.release_download(source_id)

    def release_download(self,jid):
        with self.lock:
            count=self.download_leases.get(jid,0)
            if count<=1:self.download_leases.pop(jid,None)
            else:self.download_leases[jid]=count-1

    def delete(self,jid):
        with self.lock:
            job=self._read(jid)
            if self.download_leases.get(jid):raise BackupError('Wait for the backup download to finish.')
            if job.get('remote_status') in ('pending','running') and job['status']=='completed':raise BackupError('Wait for the remote copy to finish.')
            if job['status'] not in TERMINAL or any(job.get(k) for k in ('restart_ids','restart_needed','helper','snapshot')):
                raise BackupError('Finish backup or recovery before deleting this record.')
            try:
                self._discard_work(jid)
                (self.archives/(jid+'.part')).unlink(missing_ok=True)
                (self.archives/(jid+'.cbu')).unlink(missing_ok=True)
                if job.get('filename'):self.named_archive_path(job).unlink(missing_ok=True)
                self._path(jid).unlink()
            except OSError as exc:
                raise BackupError('Could not delete the backup files. Check storage permissions.') from exc
