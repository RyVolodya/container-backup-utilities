"""Durable remote-copy jobs. Local archives are retained until explicitly deleted or locally pruned."""
import copy
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path

from .backup import write_json, now, BackupError
from .storage import GuardedWriter, ensure_space, StorageFull
from .restore_archive import RestoreError
from .remote_storage import (ID, RemoteError, validated, public, repository, catalog,
                             read_marker, verify_stream, find_archive, named_marker, read_named)

LOG=logging.getLogger(__name__)
ACTIVE_REMOTE={'pending','running'}
MAX_IMPORT_HISTORY=200

class RemoteManager:
    def __init__(self,backups,restores,import_guard,data_root,connector=repository):
        self.backups=backups;self.restores=restores;self.import_guard=import_guard;self.connector=connector
        self.root=Path(data_root)/'remote';self.path=self.root/'state.json'
        self.lock=threading.RLock();self.io_lock=threading.Lock();self.stop=threading.Event();self.wake=threading.Event();self.thread=None
        self.state={'origin':uuid.uuid4().hex,'profiles':{},'imports':[]}
        self.import_passwords={}

    def save(self):
        pending=[r for r in self.state['imports'] if r['status'] in ACTIVE_REMOTE]
        done=[r for r in self.state['imports'] if r['status'] not in ACTIVE_REMOTE]
        self.state['imports']=sorted(pending+done[-MAX_IMPORT_HISTORY:],key=lambda r:r['created_at'])
        write_json(self.path,self.state)

    def initialize(self,start_worker=True):
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True);self.root.chmod(0o700)
        if self.path.is_file():self.state=json.loads(self.path.read_text())
        for r in self.state['imports']:
            if r['status']=='running' or (r['status']=='pending' and r.get('requires_password')):r.update(status='failed',error='CBU restarted during remote import. Check Restore for an existing import, or try again.',finished_at=now())
        with self.backups.lock:
            for j in self.backups._all():
                if j.get('remote_status')=='running':
                    j.update(remote_status='pending',remote_phase='Waiting to reconnect',remote_progress=0)
                    self.backups._write(j)
        self.backups.archive_origin=self.state['origin']
        self.save();self.stop.clear()
        if start_worker:
            self.thread=threading.Thread(target=self.loop,daemon=True,name='cbu-remote-storage');self.thread.start()

    def close(self):
        self.stop.set();self.wake.set()
        if self.thread:self.thread.join(timeout=15)

    def loop(self):
        while not self.stop.is_set():
            try:self.tick()
            except Exception:LOG.error('Remote storage worker could not process its queue')
            self.wake.wait(2);self.wake.clear()

    def get(self,sid):
        with self.lock:
            p=self.state['profiles'].get(sid)
            if p is None:raise RemoteError('Storage profile does not exist.')
            return copy.deepcopy(p)

    def profiles(self):
        with self.lock:return [public(p) for p in self.state['profiles'].values()]

    def create(self,data):
        p=validated(data)
        with self.lock:
            if len(self.state['profiles'])>=64:raise RemoteError('Storage profile limit reached.')
            p['id']=uuid.uuid4().hex
            self.state['profiles'][p['id']]=p;self.save()
            return public(p)

    def update(self,sid,data):
        with self.lock:
            p=validated(data,self.get(sid));p['id']=sid
            self.state['profiles'][sid]=p;self.save();return public(p)

    def delete(self,sid):
        with self.lock:
            self.get(sid)
            if any(r['storage_id']==sid and r['status'] in ACTIVE_REMOTE for r in self.state['imports']):
                raise RemoteError('Wait for the remote import.')
            with self.backups.lock:
                if any(j.get('remote_storage_id')==sid and j.get('remote_status') in ACTIVE_REMOTE and j['status']!='failed' for j in self.backups._all()):
                    raise RemoteError('Wait for pending remote copies.')
            del self.state['profiles'][sid];self.save()
        return {'status':'ok'}

    def metadata(self,sid,keep=0):
        if not sid:return {}
        self.get(sid)
        return {'remote_storage_id':sid,'remote_status':'pending','remote_progress':0,
                'remote_phase':'Waiting for local backup','remote_keep':keep,'remote_error':None}

    def queue_upload(self,jid,sid):
        metadata=self.metadata(sid)
        with self.backups.lock:
            j=self.backups._read(jid)
            if j['status']!='completed':raise RemoteError('A completed local archive is required.')
            path,_=self.backups.download(jid)
            # Direct manager tests/legacy offline consumers may omit an encryption
            # key; the running CBU service always initializes it before use.
            if self.backups.archive_password:self.backups.require_protected(path)
            if j.get('remote_status') in ACTIVE_REMOTE:raise RemoteError('A remote copy is already queued or running.')
            if j.get('remote_storage_id') and j['remote_storage_id']!=sid:
                raise RemoteError('This archive already has a remote storage destination.')
            if j.get('remote_status')=='completed':raise RemoteError('Archive was already copied. Browse the remote repository.')
            metadata['remote_keep']=j.get('remote_keep',0)
            metadata['remote_history_hidden']=False
            j.update(metadata);self.backups._write(j)
        self.wake.set();return self.backups.public(j)

    def listing(self):
        with self.lock:imports=copy.deepcopy(self.state['imports'][-200:][::-1])
        with self.backups.lock:
            uploads=[self.backups.public(j) for j in self.backups._all() if j.get('remote_storage_id') and not j.get('remote_history_hidden')]
        return {'profiles':self.profiles(),'uploads':sorted(uploads,key=lambda j:j['created_at'],reverse=True)[:200],'imports':imports}

    def delete_copy_history(self,jid,confirmed):
        if not confirmed:raise RemoteError('Confirm deletion of the remote copy history entry.')
        with self.backups.lock:
            j=self.backups._read(jid)
            if not j.get('remote_storage_id'):raise RemoteError('Remote copy not found.')
            if j['status'] not in ('completed','failed') or j.get('remote_status') not in ('completed','failed'):
                raise RemoteError('Wait for the remote copy to finish.')
            # Retain verified copy metadata for retention, integrity and retry policy.
            j['remote_history_hidden']=True
            self.backups._write(j)
        return {'status':'ok'}

    def delete_import_history(self,rid,confirmed):
        if not confirmed:raise RemoteError('Confirm deletion of the remote import history entry.')
        with self.lock:
            run=next((r for r in self.state['imports'] if r['id']==rid),None)
            if run is None:raise RemoteError('Remote import not found.')
            if run['status'] not in ('completed','failed'):raise RemoteError('Wait for the remote import to finish.')
            self.state['imports'].remove(run)
            self.save()
        return {'status':'ok'}

    def list_archives(self,sid):
        with self.connector(self.get(sid)) as repo:return catalog(repo)

    def test(self,sid):
        # Check list, create, read/integrity and delete with a unique non-catalog test object.
        cfg=self.get(sid);key='cbu-'+uuid.uuid4().hex+'.cbu';path=self.root/(uuid.uuid4().hex+'.probe')
        data=os.urandom(64);ensure_space(self.root,len(data))
        with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as f:f.write(data)
        try:
            with self.connector(cfg) as repo:
                repo.list()
                try:
                    repo.put_file(key,path,lambda n:None)
                    with repo.open_read(key) as f:
                        if f.read(65)!=data:raise RemoteError('Remote storage read/write verification failed.')
                except Exception:
                    # Cleanup must not hide the original connection/write error.
                    try:
                        if repo.exists(key):repo.remove(key)
                    except Exception:pass
                    raise
                repo.remove(key)
                return {'status':'ok','space':repo.space(),**({'smb':repo.connection_info()} if cfg['kind']=='smb' and hasattr(repo,'connection_info') else {})}
        finally:path.unlink(missing_ok=True)

    def delete_archive(self,sid,aid,confirmed):
        if not confirmed:raise RemoteError('Confirm permanent deletion of this remote archive.')
        if not ID.fullmatch(aid):raise RemoteError('Invalid remote archive ID.')
        if not self.io_lock.acquire(blocking=False):raise RemoteError('Wait for the active remote transfer to finish.')
        try:
            with self.lock:
                if any(r['storage_id']==sid and r['archive_id']==aid and r['status'] in ACTIVE_REMOTE for r in self.state['imports']):
                    raise RemoteError('Wait for the queued remote import.')
            with self.connector(self.get(sid)) as repo:
                m=find_archive(repo,aid)
                repo.remove(m['object'])
                if m['format']==1:repo.remove('cbu-'+aid+'.json')
            return {'status':'ok'}
        finally:self.io_lock.release()

    def queue_import(self,sid,aid,password=None):
        self.get(sid)
        if not ID.fullmatch(aid):raise RemoteError('Invalid remote archive ID.')
        with self.lock:
            if any(r['storage_id']==sid and r['archive_id']==aid and r['status'] in ACTIVE_REMOTE for r in self.state['imports']):
                raise RemoteError('This remote archive is already queued for import.')
            if sum(r['status'] in ACTIVE_REMOTE for r in self.state['imports'])>=32:raise RemoteError('Too many queued remote imports.')
            job={'id':uuid.uuid4().hex,'storage_id':sid,'archive_id':aid,'created_at':now(),'status':'pending',
                 'progress':0,'phase':'Queued','import_id':None,'error':None}
            if password:
                self.import_passwords[job['id']]=password
                job['requires_password']=True
            self.state['imports'].append(job);self.save()
        self.wake.set();return copy.deepcopy(job)

    def upload_update(self,jid,**values):
        with self.backups.lock:
            job=self.backups._read(jid);job.update(values);self.backups._write(job)

    def import_update(self,rid,**values):
        with self.lock:
            r=next(r for r in self.state['imports'] if r['id']==rid);r.update(values);self.save()

    def progress(self,total,update):
        count=0;last=-1;started=time.monotonic()
        def advance(n):
            nonlocal count,last
            if self.stop.is_set():raise RemoteError('CBU stopped during transfer. Retry after restart.')
            count+=n
            pct=min(100,int(count*100/max(1,total)))
            if pct>=last+3 or pct==100:
                last=pct;update(pct,count,int(count/max(0.001,time.monotonic()-started)))
        return advance

    def marker(self,j):
        kind=j.get('kind') or 'container'
        return {'format':1,'id':j['id'],'object':'cbu-'+j['id']+('.cbp' if kind=='project' else '.cbu'),
                'filename':j['filename'],'sha256':j['sha256'],'size':j['size'],'kind':kind,
                'created_at':j['created_at'],'target':j['container_name'],'origin':self.state['origin'],
                'schedule_id':j.get('schedule_id'),'encrypted':bool(j.get('encrypted'))}

    def upload(self,j):
        jid=j['id'];leased=False
        try:
            cfg=self.get(j['remote_storage_id']);marker=self.marker(j);key='cbu-'+jid+'.json'
            path,_=self.backups.claim_download(jid);leased=True
            from .archive_file import MAGIC as FILE_MAGIC,read_header
            with path.open('rb') as f:
                if f.read(len(FILE_MAGIC))==FILE_MAGIC:
                    f.seek(0);header,offset=read_header(f)
                    marker=named_marker(header,offset)
                    if marker['id']!=jid or marker['filename']!=j['filename'] or marker['size']!=j['size']:
                        raise RemoteError('Local archive metadata does not match backup job.')

            if self.backups.archive_password:self.backups.require_protected(path)
            self.upload_update(jid,remote_status='running',remote_phase='Uploading',remote_progress=0,remote_error=None)
            with self.connector(cfg) as repo:
                named=marker['format']==2
                existing=repo.exists(marker['object'] if named else key)
                if existing and (read_named(repo,marker['object']) if named else read_marker(repo,key))!=marker:raise RemoteError('Remote archive metadata conflicts with this backup.')
                uploaded=False
                if not repo.exists(marker['object']):
                    if existing:raise RemoteError('The remote archive is missing; remove the invalid object before retrying.')
                    space=repo.space()
                    if space and space['free']<marker['size']:raise RemoteError('Insufficient free space on remote storage.')
                    repo.put_file(marker['object'],path,self.progress(j['size'],lambda p,n,s:self.upload_update(jid,remote_progress=p,remote_bytes=n,remote_speed=s)))
                    uploaded=True
                self.upload_update(jid,remote_phase='Verifying SHA-256',remote_progress=0)
                try:verify_stream(repo,marker,progress=self.progress(j['size'],lambda p,n,s:self.upload_update(jid,remote_progress=p,remote_bytes=n,remote_speed=s)),expected_sha=j['sha256'])
                except Exception:
                    if uploaded and not existing:
                        try:repo.remove(marker['object'])
                        except Exception:pass
                    raise
                if not named:
                    if not existing:repo.put_marker(key,json.dumps(marker,ensure_ascii=False).encode())
                    if read_marker(repo,key)!=marker:raise RemoteError('Remote archive metadata verification failed.')
                elif read_named(repo,marker['object'])!=marker:
                    raise RemoteError('Remote archive metadata verification failed.')
                # Remote retention is opt-in per scheduled backup by its existing keep count;
                # never touch manually created or another installation's archives.
                warning=None
                if marker['schedule_id'] and j.get('remote_keep',0)>0:
                    try:self.prune(repo,marker,j['remote_keep'])
                    except Exception:warning='Archive verified, but remote retention could not finish. Check repository permissions.'
                self.upload_update(jid,remote_status='completed',remote_phase='Verified',remote_progress=100,
                                   remote_finished_at=now(),remote_error=None,remote_warning=warning)
        except Exception as exc:
            message=str(exc) if isinstance(exc,(RemoteError,BackupError,StorageFull)) else 'Remote copy failed. Check storage settings.'
            self.upload_update(jid,remote_status='failed',remote_phase='Failed',remote_error=message,remote_finished_at=now())
        finally:
            if leased:self.backups.release_download(jid)

    @staticmethod
    def prune(repo,marker,keep):
        entries=[m for m in catalog(repo)['items'] if m['origin']==marker['origin'] and m['schedule_id']==marker['schedule_id']]
        # Count only complete objects whose markers are in the catalog. Never delete the current verified copy.
        for m in sorted(entries,key=lambda v:(v['created_at'],v['id']),reverse=True)[keep:]:
            if m['id']==marker['id']:continue
            repo.remove(m['object'])
            if m['format']==1:repo.remove('cbu-'+m['id']+'.json')

    def import_archive(self,r):
        rid=r['id'];path=None
        try:
            cfg=self.get(r['storage_id'])
            self.import_update(rid,status='running',phase='Downloading',progress=0,error=None)
            with self.connector(cfg) as repo:
                marker=find_archive(repo,r['archive_id'])
                if marker.get('encrypted') and not self.import_passwords.get(rid):raise RestoreError('Enter the original archive encryption password.')
                path=self.restores.upload_path();ensure_space(self.restores.root,marker['size'])
                with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as f:
                    writer=GuardedWriter(f,self.restores.root)
                    verify_stream(repo,marker,write=writer.write,progress=self.progress(marker['size'],lambda p,n,s:self.import_update(rid,progress=p,bytes=n,speed=s)))
                    f.flush();os.fsync(f.fileno())
            self.import_update(rid,phase='Validating and staging for restore',progress=100)
            password=self.import_passwords.get(rid)
            if r.get('requires_password') and not password:raise RestoreError('Re-enter the archive password and try again.')
            imported=self.restores.ingest(path,marker['filename'],password) if password else self.restores.ingest(path,marker['filename'])
            self.import_update(rid,status='completed',phase='Ready to restore',import_id=imported['id'],
                               kind=imported['kind'],filename=imported['filename'],finished_at=now())
        except Exception as exc:
            message=str(exc) if isinstance(exc,(BackupError,RemoteError,StorageFull,RestoreError)) else 'Remote import failed or archive validation failed.'
            self.import_update(rid,status='failed',phase='Failed',error=message,finished_at=now())
        finally:
            with self.lock:self.import_passwords.pop(rid,None)
            if path:path.unlink(missing_ok=True)

    def tick(self):
        if self.stop.is_set():return
        # A single background worker performs transfers. Release other operation locks during upload.
        with self.backups.lock:
            jobs=self.backups._all()
            for job in jobs:
                if job.get('remote_status')=='pending' and job['status']=='failed':
                    job.update(remote_status='failed',remote_phase='Local backup failed',remote_error='Remote copy was not attempted because the local backup failed.',remote_finished_at=now())
                    self.backups._write(job)
            j=next((j for j in sorted(jobs,key=lambda j:j['created_at']) if j['status']=='completed' and j.get('remote_status')=='pending'),None)
        if j:
            if self.io_lock.acquire(blocking=False):
                try:self.upload(j)
                finally:self.io_lock.release()
            return
        with self.lock:r=next((copy.deepcopy(r) for r in self.state['imports'] if r['status']=='pending'),None)
        if r and self.io_lock.acquire(blocking=False):
            try:
                if self.import_guard.acquire(blocking=False):
                    try:self.import_archive(r)
                    finally:self.import_guard.release()
            finally:self.io_lock.release()
