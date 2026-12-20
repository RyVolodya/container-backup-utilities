import copy
import hashlib
import io
import json
import os
import tarfile
import time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from cbu.auth import AuthStore
from cbu.main import create_app
from cbu.backup import BackupManager, BackupError
from cbu.docker_api import DockerNotFound
from cbu import mount_backup

SOURCE = {'Id':'test-source','Name':'/test-source','Image':'sha256:source','State':{'Status':'running','Running':True,'ExitCode':0},
          'Config':{'Image':'alpine:3.20','Env':['PASSWORD=confidential'],'Labels':{'demo':'yes'}},
          'HostConfig':{'PortBindings':{'80/tcp':[{'HostPort':'8088'}]}},
          'Mounts':[{'Type':'volume','Name':'test-data','Source':'/docker/volumes/test-data/_data','Destination':'/data','RW':True},
                    {'Type':'bind','Source':'/srv/config/file.conf','Destination':'/etc/test.conf','RW':False}],
          'NetworkSettings':{'Networks':{'bridge':{'NetworkID':'network','IPAddress':'172.17.0.2'}}}}


class Engine:
    def __init__(self, data):
        self.source=copy.deepcopy(SOURCE)
        self.data=data
        self.me={'Id':'cbu-id','Image':'sha256:cbu','Mounts':[{'Type':'volume','Name':'cbu_data','Source':str(data),'Destination':str(data),'RW':True}]}
        self.helper=None
        self.events=[]
        self.shared=False
        self.fail_mount=False
        self.fail_start=False
        self.snapshot=None
    def version(self): return {'Version':'28.0','ApiVersion':'1.48'}
    def info(self): return {'ID':'source-docker-engine'}
    def inspect_container(self,id):
        if id=='self': return copy.deepcopy(self.me)
        if id==self.source['Id']: return copy.deepcopy(self.source)
        if self.helper and id==self.helper['Name']: return copy.deepcopy(self.helper)
        raise DockerNotFound('missing')
    def containers(self):
        return [{'Id':'other','State':'running','Names':['/other'],'Mounts':[copy.deepcopy(self.source['Mounts'][0])]}] if self.shared else []
    def inspect_image(self,id): return {'Id':id,'Architecture':'amd64','Os':'linux'}
    def inspect_network(self,id): return {'Id':id,'Name':'bridge','IPAM':{'Config':[{'Subnet':'172.17.0.0/16'}]}}
    def inspect_volume(self,id): return {'Name':id,'Driver':'local','Labels':{}}
    def stop_container(self,id):
        assert id=='test-source';self.events.append('stop');self.source['State'].update(Status='exited',Running=False)
    def start_container(self,id):
        if id=='test-source':
            if self.fail_start: raise BackupError('Restart failed')
            self.events.append('start-source');self.source['State'].update(Status='running',Running=True)
        else:
            assert self.helper and id==self.helper['Id'];self.events.append('start-helper')
            dest=Path(self.helper['HostConfig']['Mounts'][1]['Source'])
            if self.fail_mount:
                (dest/'error.txt').write_text('Simulated mount failure.')
            else:
                data=b'mount backup'
                with tarfile.open(dest/'data.tar','w') as tar:
                    t=tarfile.TarInfo('payload');t.size=len(data);tar.addfile(t,io.BytesIO(data))
                (dest/'kind.json').write_text('{"kind":"directory"}')
    def commit_container(self,id,tag,pause):
        self.events.append(('commit',pause));self.snapshot=tag;return 'sha256:'+hashlib.sha256(b'{}').hexdigest()
    def save_image(self,tag,output):
        assert tag==self.snapshot
        self.events.append('save')
        with tarfile.open(fileobj=output,mode='w') as tar:
            content=json.dumps([{'RepoTags':[tag],'Config':'config.json','Layers':[]}]).encode()
            for name,data in [('manifest.json',content),('config.json',b'{}')]:
                t=tarfile.TarInfo(name);t.size=len(data);tar.addfile(t,io.BytesIO(data))
        return output.tell()
    def create_helper(self,name,config):
        assert config['HostConfig']['NetworkMode']=='none'
        assert config['HostConfig']['Mounts'][0]['ReadOnly'] is True
        assert config['Image']=='sha256:cbu'
        self.helper={'Id':'helper-id','Name':name,'Config':{'Labels':config['Labels']},**config};self.events.append('create-helper');return self.helper['Id']
    def wait_container(self,id): return {'StatusCode':int(self.fail_mount)}
    def remove_helper(self,id): assert id=='helper-id';self.events.append('remove-helper');self.helper=None
    def remove_image(self,tag):
        if not self.snapshot: raise DockerNotFound('missing')
        assert tag==self.snapshot;self.events.append('remove-snapshot');self.snapshot=None


@pytest.fixture
def manager(tmp_path):
    engine=Engine(tmp_path)
    manager=BackupManager(engine,tmp_path/'backups',self_reference='self');manager.initialize()
    return manager,engine


def wait(m):
    m.worker.join(timeout=8)
    assert not m.worker.is_alive()
    return m.list()['items'][0]


def test_consistent_archive_and_cleanup(manager):
    m,e=manager
    p=m.preflight('test-source')
    assert p['running'] and p['consistent_available'] and len(p['mounts'])==2
    m.start('test-source','consistent',True)
    j=wait(m)
    assert j['status']=='completed', j
    assert j['progress']==100 and j['size']>0
    path, filename=m.download(j['id'])
    assert filename.endswith('.cbu') and path.stat().st_mode & 0o777==0o600
    assert hashlib.sha256(path.read_bytes()).hexdigest()==j['sha256']
    with tarfile.open(path,'r:gz') as tar:
        manifest=json.load(tar.extractfile('manifest.json'))
        assert manifest['format_version']==2 and len(manifest['mounts'])==2
        assert manifest['source_engine']==hashlib.sha256(b'source-docker-engine').hexdigest()
        assert json.load(tar.extractfile('container.json'))['Config']['Env']==['PASSWORD=confidential']
        assert json.load(tar.extractfile('networks.json'))['bridge']['Name']=='bridge'
        assert json.load(tar.extractfile('volumes.json'))['test-data']['Driver']=='local'
        for name, info in manifest['files'].items():
            b=tar.extractfile(name).read()
            assert len(b)==info['size'] and hashlib.sha256(b).hexdigest()==info['sha256']
        assert 'images/image.tar' in manifest['files']
    assert e.events==['stop',('commit',False),'create-helper','start-helper','remove-helper','create-helper','start-helper','remove-helper','start-source','save','remove-snapshot']
    assert e.source['State']['Running'] and not e.helper and not e.snapshot
    assert not (m.work/j['id']).exists()
    m.delete(j['id']);assert not path.exists() and m.list()['items']==[]


def test_live_does_not_stop(manager):
    m,e=manager
    m.start('test-source','live',True);j=wait(m)
    assert j['status']=='completed'
    assert 'stop' not in e.events and 'start-source' not in e.events and ('commit',True) in e.events
    assert any('not application-consistent' in w for w in j['warnings'])


def test_stopped_stays_stopped(manager):
    m,e=manager;e.source['State']={'Status':'exited','Running':False,'ExitCode':0}
    m.start('test-source','consistent',True);assert wait(m)['status']=='completed'
    assert 'stop' not in e.events and 'start-source' not in e.events and not e.source['State']['Running']


def test_shared_writer_and_confirmation(manager):
    m,e=manager;e.shared=True
    assert not m.preflight('test-source')['consistent_available']
    with pytest.raises(BackupError,match='Shared writable'):m.start('test-source','consistent',True)
    with pytest.raises(BackupError,match='confirmation'):m.start('test-source','live',False)
    assert not e.events


def test_mount_failure_recovers(manager):
    m,e=manager;e.fail_mount=True
    m.start('test-source','consistent',True);j=wait(m)
    assert j['status']=='failed' and 'Simulated mount failure' in j['error']
    assert e.source['State']['Running'] and not e.helper and not e.snapshot
    assert not (m.work/j['id']).exists()
    with pytest.raises(BackupError):m.download(j['id'])


def test_restart_failure_recovery(manager):
    m,e=manager;e.fail_start=True
    m.start('test-source','consistent',True);j=wait(m)
    assert j['status']=='failed' and j['recovery_needed']
    with pytest.raises(BackupError):m.delete(j['id'])
    with pytest.raises(BackupError):m.start('test-source','consistent',True)
    e.fail_start=False
    assert not m.retry_recovery(j['id'])['recovery_needed']
    assert e.source['State']['Running']


def test_startup_recovery(manager):
    m,e=manager;e.source['State']={'Status':'exited','Running':False,'ExitCode':0}
    j={'id':'a'*32,'container_id':'test-source','status':'running','warnings':[],'restart_needed':True,'snapshot':None,'helper':None,'created_at':'2026-01-01'}
    m._write(j)
    m.initialize()
    assert e.source['State']['Running'] and m._read(j['id'])['status']=='failed'


def test_unsupported_mounts_and_storage(manager):
    m,e=manager;e.source['Mounts'][0]['Type']='image'
    with pytest.raises(BackupError,match='Unsupported mount'):m.preflight('test-source')
    e.source['Mounts'][0]={'Type':'bind','Source':str(e.data),'Destination':'/data'}
    with pytest.raises(BackupError,match='overlaps'):m.preflight('test-source')


def test_authenticated_backup_endpoints(tmp_path,monkeypatch):
    monkeypatch.setenv('CBU_ADMIN_PASSWORD','test-password-123456')
    e=Engine(tmp_path);m=BackupManager(e,tmp_path/'backups',self_reference='self')
    store=AuthStore(tmp_path/'auth.db')
    with TestClient(create_app(e,store,tmp_path/'static',m)) as c:
        assert c.get('/api/backups').status_code==401
        assert c.get('/api/backups/preflight/test-source').status_code==401
        headers={'X-CBU-Request':'1'}
        assert c.post('/api/auth/login',headers=headers,json={'username':'admin','password':'test-password-123456'}).status_code==200
        payload={'container_id':'test-source','mode':'consistent','confirmed':True}
        assert c.post('/api/backups',json=payload).status_code==403
        r=c.post('/api/backups',headers=headers,json=payload)
        assert r.status_code==202,r.text
        j=wait(m);assert j['status']=='completed'
        assert 'confidential' not in c.get('/api/backups').text
        r=c.get('/api/backups/'+j['id']+'/download')
        assert r.status_code==200 and 'attachment' in r.headers['content-disposition']
        assert hashlib.sha256(r.content).hexdigest()==j['sha256']
        assert c.post('/api/backups/'+j['id']+'/delete',headers=headers).status_code==200
        assert c.get('/api/backups/'+j['id']+'/download').status_code==409


def test_real_gnu_tar_mount_metadata(tmp_path,monkeypatch):
    src=tmp_path/'source';src.mkdir();out=tmp_path/'out';out.mkdir()
    f=src/'.hidden';f.write_text('content');f.chmod(0o640)
    os.link(f,src/'hardlink');(src/'link').symlink_to('.hidden')
    monkeypatch.setattr(mount_backup,'SOURCE',src);monkeypatch.setattr(mount_backup,'OUTPUT',out)
    assert mount_backup.main()==0
    with tarfile.open(out/'data.tar','r:') as tar:
        member=tar.getmember('./.hidden')
        assert member.mode==0o640 and member.uid==os.getuid()
        assert tar.extractfile('./.hidden').read()==b'content'
        assert tar.getmember('./link').issym()
        assert tar.getmember('./hardlink').islnk() or member.islnk()
    assert json.loads((out/'kind.json').read_text())['kind']=='directory'


def test_special_file_rejected(tmp_path,monkeypatch):
    src=tmp_path/'source';src.mkdir();out=tmp_path/'out';out.mkdir()
    os.mkfifo(src/'fifo')
    monkeypatch.setattr(mount_backup,'SOURCE',src);monkeypatch.setattr(mount_backup,'OUTPUT',out)
    assert mount_backup.main()==1
    assert 'Unsupported special file' in (out/'error.txt').read_text()


def test_single_file_bind(tmp_path,monkeypatch):
    src=tmp_path/'source.txt';src.write_text('bind file');src.chmod(0o640)
    out=tmp_path/'out';out.mkdir()
    monkeypatch.setattr(mount_backup,'SOURCE',src);monkeypatch.setattr(mount_backup,'OUTPUT',out)
    assert mount_backup.main()==0
    with tarfile.open(out/'data.tar') as tar:
        assert tar.getmember('source.txt').mode==0o640
        assert tar.extractfile('source.txt').read()==b'bind file'
    assert json.loads((out/'kind.json').read_text())['kind']=='file'


def test_storage_guard(tmp_path,monkeypatch):
    from cbu import storage
    monkeypatch.setattr(storage.shutil,'disk_usage',lambda p: type('Usage',(),{'free':storage.RESERVE_BYTES})())
    with (tmp_path/'out').open('wb') as f:
        with pytest.raises(storage.StorageFull):
            storage.GuardedWriter(f,tmp_path).write(b'x')


def test_storage_capacity_is_one_filesystem_snapshot(manager,monkeypatch):
    import shutil
    b,_=manager
    calls=[]
    def capacity(path):
        calls.append(path)
        return shutil._ntuple_diskusage(1000,600,300)
    monkeypatch.setattr(shutil,'disk_usage',capacity)
    storage=b.list()['storage']
    assert storage=={'total':1000,'free':300,'used':0}
    assert len(calls)==1
