import copy
import hashlib
import io
import json
import os
import tarfile
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from cbu.restore import RestoreManager
from cbu.restore_archive import RestoreError,stage_archive,validate_mount_tar
from cbu.backup import BackupManager,BackupError
from cbu.auth import AuthStore
from cbu.main import create_app
from cbu.docker_api import DockerNotFound
from cbu import mount_restore
from test_backup import Engine as BackupEngine,wait as backup_wait

ID='a'*32
TAG='cbu-snapshot:'+ID
IMAGE='sha256:'+hashlib.sha256(b'{}').hexdigest()

def tar_bytes(entries):
    dst=io.BytesIO()
    with tarfile.open(fileobj=dst,mode='w') as t:
        for name,content in entries.items():
            item=tarfile.TarInfo(name);item.size=len(content);item.mode=0o640;item.uid=os.getuid();item.gid=os.getgid()
            t.addfile(item,io.BytesIO(content))
    return dst.getvalue()

def json_bytes(obj):return json.dumps(obj).encode()

def make_archive(path,version=2,external=True,bad_checksum=False,bad_mount=False,unsafe_outer=False,name='app',engine='',network_id='oldnet',source_network='appnet',stack='old'):
    source={'Id':'original','Name':'/app','Config':{'Image':'alpine:3.20','Env':['TEST_SECRET=confidential'],'Cmd':['sleep','3600'],'Labels':{'custom':'yes','com.docker.compose.project':'old'},'ExposedPorts':{'80/tcp':{}}},
            'HostConfig':{'NetworkMode':'appnet','PortBindings':{'80/tcp':[{'HostIp':'','HostPort':'8080'}]},'RestartPolicy':{'Name':'unless-stopped'},
                          'Memory':134217728,'NanoCpus':1000000000,'CapAdd':['NET_ADMIN'],'Tmpfs':{'/tmp':'rw,size=65536'}},
            'State':{'Running':True},'Mounts':[{'Type':'volume','Name':'data','Source':'/var/lib/docker/volumes/data/_data','Destination':'/data','RW':True},
                                              {'Type':'bind','Source':'/opt/conf.txt','Destination':'/conf.txt','RW':False}],
            'NetworkSettings':{'Networks':{'appnet':{'NetworkID':'oldnet','IPAddress':'172.25.0.20','GlobalIPv6Address':'fd42::20','IPAMConfig':{'IPv4Address':'172.25.0.20','IPv6Address':'fd42::20'},'Aliases':['app']}}}}
    source.update(Id='original-'+name,Name='/'+name)
    source['Config']['Labels'].update({'com.docker.compose.project':stack,'com.docker.compose.service':name})
    endpoint=source['NetworkSettings']['Networks'].pop('appnet')
    endpoint['NetworkID']=network_id
    source['NetworkSettings']['Networks'][source_network]=endpoint
    source['HostConfig']['NetworkMode']=source_network
    if external:
        source['Mounts'].append({'Type':'bind','Source':'/var/run/docker.sock','Destination':'/var/run/docker.sock','RW':False})
    image_tar=tar_bytes({'manifest.json':json_bytes([{'Config':'config.json','RepoTags':[TAG],'Layers':['layer.tar']}]),'config.json':b'{}','layer.tar':b'fixture'})
    files={'container.json':json_bytes(source),'image-original.json':json_bytes({'Id':'original'}),'image-snapshot.json':json_bytes({'Id':IMAGE,'Architecture':'amd64','Os':'linux'}),
           'networks.json':json_bytes({source_network:{'Name':source_network,'Id':network_id,'Driver':'bridge','EnableIPv6':True,'IPAM':{'Config':[{'Subnet':'172.25.0.0/24','Gateway':'172.25.0.1'},{'Subnet':'fd42::/64','Gateway':'fd42::1'}]}}}),
           'volumes.json':json_bytes({'data':{'Name':'data','Driver':'local','Labels':{'custom':'yes'}}}),'images/image.tar':image_tar,
           'mounts/000/data.tar':tar_bytes({'../bad' if bad_mount else './hello':b'volume fixture'}),
           'mounts/000/kind.json':json_bytes({'kind':'directory'}),'mounts/001/data.tar':tar_bytes({'cbu-source':b'bind fixture'}),
           'mounts/001/kind.json':json_bytes({'kind':'file'})}
    entries=[{'mount':source['Mounts'][0],'kind':'directory','archive':'mounts/000/data.tar'},{'mount':source['Mounts'][1],'kind':'file','archive':'mounts/001/data.tar'}]
    if external:entries.append({'mount':source['Mounts'][2],'kind':'external','archive':None})
    manifest={'format':'CBU','format_version':version,'cbu_version':'0.3.0','backup_id':ID,'container_name':name,'container_id':'original-'+name,'source_engine':engine,
              'created_at':'2026-12-18','mode':'consistent','image':{'tag':TAG,'id':IMAGE,'archive':'images/image.tar'},'mounts':entries,'warnings':[],
              'files':{k:{'size':len(v),'sha256':hashlib.sha256(v).hexdigest()} for k,v in files.items()}}
    if bad_checksum:manifest['files']['container.json']['sha256']='0'*64
    if unsafe_outer:files['../evil']=b'evil'
    with tarfile.open(path,'w:gz') as archive:
        for name,content in {'manifest.json':json_bytes(manifest),**files}.items():
            member=tarfile.TarInfo(name);member.size=len(content);archive.addfile(member,io.BytesIO(content))
    return source

class Engine:
    def __init__(self,root):
        self.root=root
        self.me={'Id':'cbu','Image':'sha256:cbu','Mounts':[{'Type':'volume','Name':'cbu_data','Destination':str(root),'Source':str(root),'RW':True}]}
        self.vols={'data':{'Name':'data','Driver':'local','Labels':{}}}
        self.nets={'appnet':{'Name':'appnet','Id':'net','Driver':'bridge','EnableIPv6':True,'IPAM':{'Config':[{'Subnet':'172.25.0.0/24','Gateway':'172.25.0.1'},{'Subnet':'fd42::/64','Gateway':'fd42::1'}]},'Containers':{'old':{'IPv4Address':'172.25.0.20/24','IPv6Address':'fd42::20/64'}}}}
        self.instances={'existing':{'Id':'existing','Names':['/app'],'Ports':[{'PublicPort':8080,'Type':'tcp'}],'State':{'Running':True}}}
        self.helpers={};self.images={};self.created=None;self.target_id='restored-id';self.fail_start=False
    def info(self):return {'Architecture':'x86_64'}
    def containers(self):return list(self.instances.values())
    def volumes(self):return list(self.vols.values()),[]
    def networks(self):return list(self.nets.values())
    def inspect_volume(self,name):
        if name not in self.vols:raise DockerNotFound('missing')
        return self.vols[name]
    def inspect_network(self,name):
        if name not in self.nets:raise DockerNotFound('missing')
        return self.nets[name]
    def inspect_container(self,name):
        if name=='self':return self.me
        if name in self.helpers:return self.helpers[name]
        if name in self.instances:return self.instances[name]
        raise DockerNotFound('missing')
    def inspect_image(self,tag):
        if tag==self.me['Image']:return {'Id':tag}
        if tag not in self.images:raise DockerNotFound('missing')
        return self.images[tag]
    def load_image(self,path):self.images[TAG]={'Id':IMAGE}
    def tag_image(self,image_id,target):
        assert target not in self.images
        self.images[target]={'Id':image_id}
    def remove_image(self,tag):del self.images[tag]
    def create_volume(self,cfg):
        assert cfg['Name'] not in self.vols
        self.vols[cfg['Name']]=copy.deepcopy(cfg)
        return cfg
    def create_network(self,cfg):
        assert cfg['Name'] not in self.nets
        self.nets[cfg['Name']]=copy.deepcopy(cfg)
        self.nets[cfg['Name']]['Id']='id-'+cfg['Name']
        return {'Id':'new'}
    def create_helper(self,name,cfg):
        self.helpers[name]={'Id':name,'Config':{'Labels':cfg['Labels']},'cfg':cfg}
        return name
    def start_container(self,cid):
        if cid==self.target_id:
            if self.fail_start:raise RestoreError('Simulated port start error')
            self.instances[cid]['State']={'Running':True,'Status':'running','Health':{'Status':'starting'}}
        else:
            cfg=self.helpers[cid]['cfg']
            if cfg['Entrypoint'][-1]=='cbu.mount_restore':
                dest=cfg['HostConfig']['Mounts'][1]
                if dest['Type']=='bind':
                    Path(dest['Source'],'cbu-source').write_text('bind fixture')
            elif cfg['Entrypoint'][-1]=='cbu.port_probe':
                p=Path(cfg['HostConfig']['Mounts'][0]['Source'])
                (p/'ports.json').write_text(json.dumps({'ports':[['udp',2055]],'unavailable_ips':[]}))
    def wait_container(self,id):return {'StatusCode':0}
    def remove_helper(self,id):del self.helpers[id]
    def create_container(self,name,cfg):
        assert name not in [n.lstrip('/') for c in self.instances.values() for n in c['Names']]
        self.created=cfg
        self.instances[self.target_id]={'Id':self.target_id,'Names':['/'+name],'Image':self.images[cfg['Image']]['Id'],'Labels':copy.deepcopy(cfg['Labels']),'State':{'Running':False,'Status':'created'},'NetworkSettings':{'Ports':{'80/tcp':[{'HostIp':'0.0.0.0','HostPort':'32768'}]},'Networks':{'appnet':{'IPAddress':'172.25.0.2','GlobalIPv6Address':'fd42::2'}}}}
        return self.target_id

@pytest.fixture
def prepared(tmp_path):
    e=Engine(tmp_path);r=RestoreManager(e,tmp_path,'self');r.initialize()
    p=tmp_path/'test.cbu';make_archive(p);record=r.ingest(p,p.name)
    return r,e,record['id']

def options(plan):
    return {k:copy.deepcopy(plan[k]) for k in ('name','ports','mounts','networks','start','stack_name','target_image','allow_unverified_stack')}

def test_plan_proposes_conflicts_and_external(prepared):
    r,e,iid=prepared
    plan=r.plan(iid)
    assert not plan['errors'],plan['errors']
    assert plan['name']=='app-restored'
    assert plan['ports'][0]['host_port']==''
    assert plan['networks'][0]['name']=='appnet-restored'
    assert plan['networks'][0]['create']
    assert plan['networks'][0]['ipv4'] and plan['networks'][0]['ipv6']
    assert plan['mounts'][0]['target']=='data-restored'
    assert plan['mounts'][2]['target']=='/var/run/docker.sock'
    assert not e.helpers

def test_restore_preserves_configuration(prepared):
    r,e,iid=prepared
    plan=r.plan(iid)
    with pytest.raises(RestoreError,match='Confirm'):r.start(iid,options(plan),False)
    r.start(iid,options(plan),True);r.worker.join(10)
    j=r.list()['jobs'][0]
    assert j['status']=='completed',j
    cfg=e.created
    assert cfg['Image']=='alpine:3.20' and 'TEST_SECRET=confidential' in cfg['Env']
    assert cfg['Cmd']==['sleep','3600'] and cfg['Labels']['custom']=='yes'
    assert cfg['Labels']['com.docker.compose.project']=='old'
    assert cfg['Labels']['cbu.project.name']=='old'
    assert e.images['alpine:3.20']['Id']==IMAGE
    assert TAG not in e.images
    assert cfg['Labels']['cbu.original.image']=='alpine:3.20'
    assert cfg['HostConfig']['Memory']==134217728
    assert cfg['HostConfig']['CapAdd']==['NET_ADMIN']
    assert cfg['HostConfig']['Tmpfs']['/tmp']=='rw,size=65536'
    assert cfg['HostConfig']['RestartPolicy']['Name']=='unless-stopped'
    assert cfg['HostConfig']['PortBindings']['80/tcp'][0]['HostPort']==''
    n=plan['networks'][0]
    assert cfg['NetworkingConfig']['EndpointsConfig'][n['name']]['IPAMConfig']=={'IPv4Address':n['ipv4'],'IPv6Address':n['ipv6']}
    assert cfg['HostConfig']['Mounts'][0]['Source']=='data-restored'
    assert cfg['HostConfig']['Mounts'][1]['Source'].endswith('/cbu-source')
    assert Path(cfg['HostConfig']['Mounts'][1]['Source']).read_text()=='bind fixture'
    assert cfg['HostConfig']['Mounts'][2]['Source']=='/var/run/docker.sock'
    assert cfg['HostConfig']['Mounts'][2]['ReadOnly'] is True
    assert j['runtime_state']=='running' and j['actual_ports']['80/tcp'][0]['HostPort']=='32768'
    assert 'existing' in e.instances and 'data' in e.vols and not e.helpers

def test_single_restore_image_and_stack_conflict(prepared):
    r,e,iid=prepared
    e.images['alpine:3.20']={'Id':'sha256:unrelated'}
    e.instances['existing']['Labels']={'com.docker.compose.project':'old'}
    p=r.plan(iid)
    assert p['stack_name']=='old-restored'
    assert p['target_image'].startswith('alpine:3.20-restored-')
    assert p['networks'][0]['name']=='appnet-restored'
    bad=options(p);bad['target_image']='alpine:3.20';bad['stack_name']='old'
    assert len(r.plan(iid,bad)['errors'])>=2
    r.start(iid,options(p),True);r.worker.join(10)
    assert r.list()['jobs'][0]['status']=='completed'
    assert e.created['Labels']['com.docker.compose.project']=='old-restored'
    assert e.images['alpine:3.20']['Id']=='sha256:unrelated'
    assert e.images[p['target_image']]['Id']==IMAGE
    assert e.instances['existing']['Labels']['com.docker.compose.project']=='old'


def test_single_restore_image_alias_race(prepared):
    r,e,iid=prepared
    p=r.plan(iid)
    original_load=e.load_image
    def load(path):
        original_load(path)
        e.images[p['target_image']]={'Id':'sha256:external'}
    e.load_image=load
    r.start(iid,options(p),True);r.worker.join(10)
    job=r.list()['jobs'][0]
    assert job['status']=='failed' and 'Image tag became occupied' in job['error']
    assert e.images[p['target_image']]['Id']=='sha256:external' and e.created is None


def test_new_network_subnet_conflict(prepared):
    r,e,iid=prepared
    e.nets['other']=e.nets.pop('appnet');e.nets['other']['Name']='other'
    p=r.plan(iid)
    assert p['networks'][0]['create'] and p['networks'][0]['subnets'][0]!='172.25.0.0/24'
    assert p['networks'][0]['subnets'][1]!='fd42::/64'
    assert not p['errors']
    r.start(iid,options(p),True);r.worker.join(10)
    assert r.list()['jobs'][0]['status']=='completed'
    assert 'appnet' in e.nets and 'other' in e.nets

def test_explicit_conflicts_blocked(prepared):
    r,e,iid=prepared
    p=r.plan(iid);o=options(p)
    o['name']='app';o['ports'][0]['host_port']='8080';o['mounts'][0]['target']='data';o['networks'][0]['ipv4']='172.25.0.20'
    updated=r.plan(iid,o)
    assert len(updated['errors'])>=4
    with pytest.raises(RestoreError):r.start(iid,o,True)
    assert e.created is None

@pytest.mark.parametrize('kwargs',[{'bad_checksum':True},{'bad_mount':True},{'unsafe_outer':True}])
def test_reject_invalid_archive(tmp_path,kwargs):
    p=tmp_path/'test.cbu';make_archive(p,**kwargs)
    with pytest.raises(RestoreError):stage_archive(p,tmp_path/'extract')
    assert not (tmp_path/'extract').exists() and not (tmp_path/'evil').exists()

def test_v1_archive_supported(tmp_path):
    p=tmp_path/'test.cbu';make_archive(p,version=1,external=False)
    assert stage_archive(p,tmp_path/'extract')['format_version']==1

def test_mount_restore_real_tar(tmp_path,monkeypatch):
    out=tmp_path/'out';out.mkdir();archive=tmp_path/'data.tar'
    archive.write_bytes(tar_bytes({'./hello':b'restored'}))
    monkeypatch.setattr(mount_restore,'TARGET',out);monkeypatch.setattr(mount_restore,'ARCHIVE',archive)
    monkeypatch.setattr(mount_restore.sys,'argv',['helper','directory'])
    assert mount_restore.main()==0
    assert (out/'hello').read_bytes()==b'restored'
    assert (out/'hello').stat().st_mode & 0o777==0o640
    assert mount_restore.main()==1 # no overwrites

def test_backup_runtime_mount_is_reference(tmp_path):
    e=BackupEngine(tmp_path)
    e.source['Mounts'].append({'Type':'bind','Source':'/var/run/docker.sock','Destination':'/var/run/docker.sock','RW':False})
    b=BackupManager(e,tmp_path/'backups','self');b.initialize()
    assert b.preflight('test-source')['mounts'][2]['external']
    b.start('test-source','consistent',True);j=backup_wait(b)
    assert j['status']=='completed',j
    path,_=b.download(j['id'])
    with tarfile.open(path,'r:gz') as f:
        mf=json.load(f.extractfile('manifest.json'))
        assert mf['format_version']==2 and mf['mounts'][2]['kind']=='external' and mf['mounts'][2]['archive'] is None

def test_api_upload_and_access(tmp_path,monkeypatch):
    e=Engine(tmp_path);r=RestoreManager(e,tmp_path,'self');b=BackupManager(e,tmp_path/'backups','self')
    store=AuthStore(tmp_path/'cbu.db');monkeypatch.setenv('CBU_ADMIN_PASSWORD','secure-test-password')
    p=tmp_path/'test.cbu';make_archive(p)
    with TestClient(create_app(e,store,tmp_path/'static',b,r)) as client:
        headers={'X-CBU-Request':'1','Content-Type':'application/octet-stream'}
        assert client.get('/api/restores').status_code==401
        assert client.post('/api/auth/login',headers={'X-CBU-Request':'1'},json={'username':'admin','password':'secure-test-password'}).status_code==200
        response=client.post('/api/restores/imports?filename=test.cbu',headers=headers,content=p.read_bytes())
        assert response.status_code==201,response.text
        iid=response.json()['id']
        response=client.get('/api/restores/imports/'+iid+'/plan')
        assert response.status_code==200,response.text
        assert 'TEST_SECRET' not in response.text
        payload=options(response.json());payload['confirmed']=True
        response=client.post('/api/restores/imports/'+iid+'/start',headers={'X-CBU-Request':'1'},json=payload)
        assert response.status_code==202,response.text
        r.worker.join(10)
        assert r.list()['jobs'][0]['status']=='completed'


def test_separate_bind_storage(tmp_path, monkeypatch):
    data=tmp_path/'cbu-data';data.mkdir()
    monkeypatch.setenv('CBU_RESTORED_BINDS_DIR',str(tmp_path/'separate-binds'))
    e=Engine(data);r=RestoreManager(e,data,'self');r.initialize()
    p=tmp_path/'test.cbu';make_archive(p);iid=r.ingest(p,p.name)['id']
    e.me['Mounts'].append({'Type':'bind','Source':str(r.binds),'Destination':str(r.binds),'RW':True})
    plan=r.plan(iid)
    assert not plan['errors'],plan['errors']
    r.start(iid,options(plan),True);r.worker.join(10)
    job=r.list()['jobs'][0]
    assert job['status']=='completed',job
    restored=Path(e.created['HostConfig']['Mounts'][1]['Source'])
    assert restored.is_relative_to(r.binds)
    assert restored.read_text()=='bind fixture'


def test_missing_cbu_image_blocks_restore_before_creating_resources(prepared,monkeypatch):
    from cbu.docker_api import DockerError
    r,e,iid=prepared
    old=e.inspect_image
    def inspect(ref):
        if ref==e.me['Image']:raise DockerNotFound('missing')
        return old(ref)
    monkeypatch.setattr(e,'inspect_image',inspect)
    with pytest.raises(DockerError,match='recreate the CBU container'):
        r.plan(iid)
    assert not e.helpers and e.created is None


@pytest.mark.parametrize("source_stack",["","old"])
def test_standalone_restore_creates_compose_project(tmp_path,monkeypatch,source_stack):
    from cbu import project_files as pf
    dest=tmp_path/'management';dest.mkdir()
    monkeypatch.setattr(pf,'DEST',dest)
    monkeypatch.setenv('CBU_RESTORED_PROJECTS_HOST_DIR','/export')
    e=Engine(tmp_path);r=RestoreManager(e,tmp_path,'self');r.initialize()
    archive=tmp_path/'standalone.cbu';make_archive(archive,stack=source_stack)
    iid=r.ingest(archive,archive.name)['id']
    p=r.plan(iid)
    assert p['original_stack']==source_stack and not p['source_files']
    if source_stack:
        assert not p['source_export']['management_available']
        assert r.plan(iid,options(p)|{'generate_compose':True})['errors']
    else:assert p['source_export']['management_available'] and p['source_export']['management_enabled']
    payload=options(p)|{'stack_name':'','generate_compose':True,'source_folder':'custom-folder'}
    assert not r.plan(iid,payload)['errors']
    r.start(iid,payload,True);r.worker.join(10)
    job=r.list()['jobs'][0];assert job['status']=='completed',job
    source=job['resources']['project_files']
    assert source['management_status']=='completed'
    assert source['management_file']=='/export/custom-folder/compose.yaml'
    assert source['project_name']==p['name']
    doc=json.loads((dest/'custom-folder'/'compose.yaml').read_text())
    assert doc['name']==p['name'] and doc['services'][p['name']]['container_name']==p['name']
    assert e.created['Labels']['com.docker.compose.project']==p['name']
    assert e.created['Labels']['com.docker.compose.service']==p['name']
    assert e.created['Labels']['com.docker.compose.project.config_files']==source['management_file']
    assert all(v['external'] for v in doc['volumes'].values())
    assert all(v['external'] for v in doc['networks'].values())
    assert 'confidential' not in str(job)
