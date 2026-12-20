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
from .docker_api import DockerError, DockerNotFound
from .storage import GuardedWriter, StorageFull, ensure_space

LOG = logging.getLogger(__name__)
JOB_ID = re.compile(r'^[0-9a-f]{32}$')
ACTIVE = {'queued', 'running'}
TERMINAL = {'completed', 'failed'}



class BackupError(Exception):
    pass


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
        self.work = self.root / '.work'
        self.archives = self.root / 'archives'
        self.self_reference = self_reference or os.getenv('CBU_SELF_CONTAINER') or socket.gethostname()
        self.lock = threading.RLock()
        self.worker = None
        self.download_leases = {}

    def initialize(self):
        for d in (self.root, self.jobs, self.work, self.archives):
            d.mkdir(mode=0o700, exist_ok=True, parents=True)
            d.chmod(0o700)
        # A previous CBU crash can leave a stopped source, helper or image.
        # Replay the small durable cleanup journal before accepting new work.
        for job in self._all():
            if job['status'] == 'completed':
                shutil.rmtree(self.work / job['id'], ignore_errors=True)
            if job['status'] in ACTIVE or job.get('restart_ids') or job.get('restart_needed') or job.get('helper') or job.get('snapshot'):
                job['status'] = 'failed'
                job['stage'] = 'Interrupted backup'
                job['error'] = 'CBU restarted before completing the backup.'
                if self._recover(job):
                    self._discard_files(job['id'])
                job['finished_at'] = now()
                self._write(job)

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
        keys = ('id','kind','member_count','container_id','container_name','mode','status','progress','stage','created_at','finished_at','filename','size','sha256','error','warnings','schedule_id','schedule_run_id','scheduled_for','remote_storage_id','remote_status','remote_phase','remote_progress','remote_bytes','remote_speed','remote_error','remote_warning','remote_finished_at')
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
        if labels.get('com.docker.compose.project') and not project_ids:
            warnings.append('This is a Compose service. Other services, .env and original Compose project files are not included.')
        conflicts = []
        for other in self.engine.containers():
            if other['Id'] == source['Id'] or other['Id'] in (project_ids or ()) or other.get('State') not in ('running','paused','restarting'):
                continue
            if any(om.get('RW', True) and same_storage(m, om) for m in mounts if not external_mount(m) and not (other['Id']==me['Id'] and managed_source(m)) for om in other.get('Mounts') or []):
                conflicts.append((other.get('Names') or [other['Id'][:12]])[0].lstrip('/'))
        if conflicts:
            warnings.append('Running containers share writable storage: ' + ', '.join(sorted(conflicts)) + '. Stop them manually for a consistent backup.')
        return source, me, data_mount, mounts, warnings, conflicts

    def preflight(self, cid):
        source, _, _, mounts, warnings, conflicts = self.plan(cid)
        try:
            ensure_space(self.root)
        except StorageFull as exc:
            raise BackupError(str(exc)) from exc
        return {'id':source['Id'], 'name':source_name(source), 'running':bool(source['State'].get('Running')),
                'mounts':[{'type':m['Type'],'source':m.get('Name') or m['Source'],'destination':m['Destination'],'external':external_mount(m)} for m in mounts],
                'warnings':warnings, 'consistent_available':not conflicts, 'free_bytes':shutil.disk_usage(self.root).free}

    def start(self, cid, mode, confirmed, schedule=None):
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
                   'warnings':plan['warnings'],'error':None,'restart_needed':False,
                   'helper':None,'snapshot':None}
            if schedule:job.update(schedule)
            self._write(job)
            self.worker = threading.Thread(target=self._run, args=(job,), daemon=True, name='cbu-backup')
            self.worker.start()
            return self.public(job)

    def _update(self, job, progress, stage):
        job.update(status='running', progress=progress, stage=stage)
        self._write(job)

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
                LOG.exception('Backup recovery operation failed for %s',job['id'])
                if msg not in job['warnings']:
                    job['warnings'].append(msg)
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

    def _discard_files(self, jid):
        shutil.rmtree(self.work/jid, ignore_errors=True)
        (self.archives/(jid+'.part')).unlink(missing_ok=True)
        (self.archives/(jid+'.cbu')).unlink(missing_ok=True)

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
            cid = self.engine.create_helper(helper, config)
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

    def _run(self, job):
        jid=job['id']; work=self.work/jid
        part=self.archives/(jid+'.part'); final=self.archives/(jid+'.cbu')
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
                self.engine.stop_container(source['Id'])
                stopped=self.engine.inspect_container(source['Id'])['State']
                if stopped.get('Running') or stopped.get('ExitCode')==137:
                    raise BackupError('Source did not shut down cleanly. Use a graceful application shutdown and retry.')
            self._update(job,15,'Creating container image snapshot')
            tag='cbu-snapshot:'+jid
            job['snapshot']=tag
            self._write(job)
            image_id=self.engine.commit_container(source['Id'],tag,pause=job['mode']=='live')
            write_json(work/'image-snapshot.json',self.engine.inspect_image(image_id))
            entries=[]
            for i,m in enumerate(mounts):
                self._update(job,25+int(35*i/max(1,len(mounts))),f'Copying mount {i+1} of {len(mounts)}')
                if external_mount(m):
                    entries.append({'mount':m,'archive':None,'kind':'external'})
                else:
                    entries.append(self.copy_mount(job,work,i,m,me,data_mount))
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
            write_json(work/'manifest.json',manifest)
            self._update(job,90,'Compressing and finalizing archive')
            with os.fdopen(os.open(part,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as raw:
                with gzip.GzipFile(fileobj=GuardedWriter(raw,self.root),mode='wb',compresslevel=3,mtime=0) as compressed:
                    with tarfile.open(fileobj=compressed,mode='w|',format=tarfile.PAX_FORMAT) as archive:
                        archive.add(work/'manifest.json',arcname='manifest.json',recursive=False)
                        for p in files:
                            archive.add(p,arcname=p.relative_to(work).as_posix(),recursive=False)
                raw.flush(); os.fsync(raw.fileno())
            size=part.stat().st_size; digest=sha256(part)
            os.replace(part,final)
            job.update(status='completed',stage='Completed',progress=100,size=size,sha256=digest,finished_at=now())
            self._write(job)
            shutil.rmtree(work,ignore_errors=True)
        except Exception as exc:
            LOG.exception('Backup %s failed',jid)
            job.update(status='failed',stage='Failed',error=str(exc) if isinstance(exc,(BackupError,DockerError,StorageFull)) else 'Backup failed. Check CBU logs and storage space.',finished_at=now())
            if self._recover(job):
                self._discard_files(jid)
            self._write(job)

    def download(self, jid):
        with self.lock:
            job=self._read(jid)
            path=self.archives/(jid+'.cbu')
            if job['status']!='completed' or not path.is_file():
                raise BackupError('Completed backup archive is not available.')
            return path,job['filename']

    def claim_download(self,jid):
        with self.lock:
            path,name=self.download(jid)
            self.download_leases[jid]=self.download_leases.get(jid,0)+1
            return path,name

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
                if (self.work/jid).exists():
                    shutil.rmtree(self.work/jid)
                (self.archives/(jid+'.part')).unlink(missing_ok=True)
                (self.archives/(jid+'.cbu')).unlink(missing_ok=True)
                self._path(jid).unlink()
            except OSError as exc:
                raise BackupError('Could not delete the backup files. Check storage permissions.') from exc
