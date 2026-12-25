import copy
import hashlib
import json
import tarfile
from pathlib import Path
import pytest
from cbu.backup import BackupManager, BackupError
from cbu.restore import RestoreManager
from cbu.restore_archive import RestoreError, read_json
from cbu.projects import backup_plan,start_backup,member_root,ordered,stage_project,inventory
from cbu.project_restore import plan_project,start_project,occupied_project_names
from cbu.docker_api import DockerNotFound
from test_backup import Engine as BEngine, SOURCE, wait
from test_restore import Engine as REngine, IMAGE, tar_bytes,json_bytes,options


class SourceEngine(BEngine):
    def __init__(self,data):
        super().__init__(data)
        self.members={}
        for i,service in enumerate(('db','web')):
            c=copy.deepcopy(SOURCE)
            c.update(Id=service,Name='/demo-'+service)
            c['Config']['Labels']={'com.docker.compose.project':'demo','com.docker.compose.service':service,
                                   'com.docker.compose.depends_on':'db:service_healthy:false' if service=='web' else ''}
            c['Config']['Labels'].update({'com.docker.compose.project.working_dir':'/old/server/path',
                                          'com.docker.compose.project.config_files':'/old/server/compose.yml',
                                          'com.docker.compose.config-hash':'old-hash','custom':'keep'})
            if service=='db':c['Config']['Healthcheck']={'Test':['CMD','true']}
            c['Mounts']=c['Mounts'][:1]
            c['HostConfig']['NetworkMode']='demo_default'
            c['HostConfig']['PortBindings']={'80/tcp':[{'HostPort':'8088'}]} if service=='web' else {}
            c['NetworkSettings']['Networks']={'demo_default':{'NetworkID':'net','IPAddress':'172.25.0.'+str(i+10),'IPAMConfig':{'IPv4Address':'172.25.0.'+str(i+10)},'Aliases':[service]}}
            self.members[service]=c
        self.other=False
    def containers(self):
        values=[{'Id':c['Id'],'Names':[c['Name']],'Labels':c['Config']['Labels'],'State':c['State']['Status'],'Mounts':c['Mounts']} for c in self.members.values()]
        if self.other:values.append({'Id':'outside','Names':['/outside'],'State':'running','Mounts':self.members['db']['Mounts']})
        return values
    def inspect_container(self,id):
        if id in self.members:return copy.deepcopy(self.members[id])
        matches=[c for c in self.members.values() if c['Name'].lstrip('/')==id.lstrip('/')]
        if len(matches)==1:return copy.deepcopy(matches[0])
        return super().inspect_container(id)
    def inspect_network(self,id):
        return {'Name':'demo_default','Id':'net','Driver':'bridge','IPAM':{'Config':[{'Subnet':'172.25.0.0/24','Gateway':'172.25.0.1'}]}}
    def stop_container(self,id):
        self.events.append('stop-'+id);self.members[id]['State'].update(Running=False,Status='exited')
    def resume_container_process(self,id):
        self.events.append('resume-'+id)
    def start_container(self,id):
        if id in self.members:
            if self.fail_start and id=='db':raise BackupError('Simulated restart failure')
            self.events.append('start-'+id);self.members[id]['State'].update(Running=True,Status='running')
        else:super().start_container(id)
    def commit_container(self,id,tag,pause):
        assert pause==self.members[id]['State']['Running']
        self.events.append('commit-'+id);self.snapshot=tag
        return IMAGE
    def save_image(self,tag,output):
        assert tag==self.snapshot
        output.write(tar_bytes({'manifest.json':json_bytes([{'Config':'config.json','RepoTags':[tag],'Layers':['layer.tar']}]),'config.json':b'{}','layer.tar':b'fixture'}))


class TargetEngine(REngine):
    def __init__(self,data):
        super().__init__(data)
        self.instances={'existing':{'Id':'existing','Names':['/demo-web'],'Labels':{'com.docker.compose.project':'demo'},'Ports':[{'PublicPort':8088,'Type':'tcp'}],'State':{'Running':True}}}
        self.nets['demo_default']=self.nets.pop('appnet');self.nets['demo_default']['Name']='demo_default'
        self.vols['test-data']={'Name':'test-data','Driver':'local','Labels':{}}
        self.created_configs={};self.start_order=[];self.volume_extracts=0
    def load_image(self,path):
        with tarfile.open(path) as f:tag=json.load(f.extractfile('manifest.json'))[0]['RepoTags'][0]
        self.images[tag]={'Id':IMAGE}
    def create_container(self,name,cfg):
        cid='id-'+name
        self.created_configs[name]=cfg
        self.instances[cid]={'Id':cid,'Names':['/'+name],'Image':self.images[cfg['Image']]['Id'],'Labels':cfg['Labels'],'HostConfig':cfg['HostConfig'],'State':{'Status':'created','Running':False},'NetworkSettings':{}}
        return cid
    def start_container(self,cid):
        if cid in self.instances and cid!='existing':
            self.start_order.append(cid)
            self.instances[cid]['State']={'Status':'running','Running':True,'Health':{'Status':'healthy'}}
        else:
            cfg=self.helpers[cid]['cfg']
            if cfg['Entrypoint'][-1]=='cbu.mount_restore' and cfg['HostConfig']['Mounts'][1]['Type']=='volume':self.volume_extracts+=1
            super().start_container(cid)


@pytest.fixture
def project(tmp_path):
    root=tmp_path/'source';root.mkdir()
    e=SourceEngine(root);b=BackupManager(e,root/'backups','self');b.initialize()
    return b,e


@pytest.mark.parametrize('occupied,legacy_cbu',[(True,False),(False,False),(False,True)])
def test_coordinated_backup_and_group_restore(project,tmp_path,occupied,legacy_cbu):
    b,e=project
    if legacy_cbu:
        # Archives of projects restored by CBU 0.4.0–0.4.2 have only CBU identity.
        for source in e.members.values():
            lab=source['Config']['Labels']
            for key in ('project','service','depends_on'):
                lab['cbu.project.'+('name' if key=='project' else key)]=lab.pop('com.docker.compose.'+key)
    p,_,_=backup_plan(b,'demo')
    assert not p['errors'],p
    assert p['startup_order']==['demo-db','demo-web']
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='completed',j
    assert e.events[:2]==['stop-web','stop-db']
    assert e.events[-2:]==['start-db','start-web']
    assert e.events.count('create-helper')==1
    path,name=b.download(j['id']);assert name.endswith('.cbp')
    dest=tmp_path/'target';dest.mkdir();target=TargetEngine(dest);r=RestoreManager(target,dest,'self');r.initialize()
    if not occupied:target.instances['existing']['Labels']={}
    expected='demo-restored' if occupied else 'demo'
    imported=r.ingest(path,name);assert imported['kind']=='project' and imported['member_count']==2
    p=plan_project(r,imported['id'])
    assert not p['errors'],p
    assert p['name']==expected
    first,second=p['members']
    assert first['service']=='db' and second['service']=='web'
    assert first['target_image']=='alpine:3.20'
    assert second['target_image'].startswith('alpine:3.20-restored-')
    assert first['target_image']!=second['target_image']
    assert first['mounts'][0]['target']==second['mounts'][0]['target']=='test-data-restored'
    assert first['networks'][0]['name']==second['networks'][0]['name']=='demo_default-restored'
    assert first['networks'][0]['ipv4']!=second['networks'][0]['ipv4']
    assert second['ports'][0]['host_port']==''
    payload={'name':p['name'],'members':[{'index':m['index'],**options(m)} for m in p['members']]}
    assert not plan_project(r,imported['id'],payload)['errors']
    start_project(r,imported['id'],payload,True);r.worker.join(10)
    job=r.list()['jobs'][0]
    assert job['status']=='completed',job
    assert target.volume_extracts==1
    assert target.start_order==['id-demo-db','id-demo-web-restored']
    assert job['resources']['volumes']==['test-data-restored']
    assert job['resources']['networks']==['demo_default-restored']
    for service,cfg in target.created_configs.items():
        assert cfg['HostConfig']['Mounts'][0]['Source']=='test-data-restored'
        assert target.images[cfg['Image']]['Id']==IMAGE
        assert cfg['Labels']['cbu.project.name']==expected
        assert cfg['Labels']['com.docker.compose.project']==expected
        assert cfg['Labels']['com.docker.compose.service']==cfg['Labels']['cbu.project.service']
        assert cfg['Labels']['custom']=='keep'
        for key in ('project.working_dir','project.config_files','config-hash'):
            assert not cfg['Labels'].get('com.docker.compose.'+key)
        assert cfg['Labels']['cbu.project.service'] in cfg['NetworkingConfig']['EndpointsConfig']['demo_default-restored']['Aliases']
    grouped=next(p for p in inventory(target) if p['name']==expected)
    assert grouped['managed'] and {m['service'] for m in grouped['members']}=={'db','web'}
    assert target.instances['existing']['Labels']==({'com.docker.compose.project':'demo'} if occupied else {})


def test_orphan_project_names_are_reserved(tmp_path):
    target=TargetEngine(tmp_path)
    target.nets['demo_default']['Labels']={'com.docker.compose.project':'network-only'}
    target.vols['test-data']['Labels']={'cbu.project.name':'volume-only'}
    assert occupied_project_names(target)=={'demo','network-only','volume-only'}


def test_outside_writer_blocks_project(project):
    b,e=project;e.other=True
    assert backup_plan(b,'demo')[0]['errors']
    with pytest.raises(BackupError):start_backup(b,'demo',True)
    assert not e.events


def test_project_failure_restarts_sources(project):
    b,e=project;e.fail_mount=True
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='failed' and not j['recovery_needed']
    assert all(c['State']['Running'] for c in e.members.values())


def test_project_failed_source_restart_recovery(project):
    b,e=project;e.fail_start=True
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='failed' and j['recovery_needed']
    assert not e.members['db']['State']['Running'] and e.members['web']['State']['Running']
    e.fail_start=False
    recovered=b.retry_recovery(j['id'])
    assert not recovered['recovery_needed'] and e.members['db']['State']['Running']


def test_project_crc_corruption(project,tmp_path):
    b,e=project;start_backup(b,'demo',True);j=wait(b);p,name=b.download(j['id'])
    broken=tmp_path/'broken.cbp'
    with tarfile.open(p,'r:gz') as f, tarfile.open(broken,'w:gz') as dest:
        for m in f:
            data=f.extractfile(m).read()
            if m.name.endswith('.cbu'):data=bytes([data[0]^1])+data[1:]
            import io
            dest.addfile(m,io.BytesIO(data))
    with pytest.raises(RestoreError,match='checksum'):stage_project(broken,tmp_path/'bad')
    assert not (tmp_path/'bad').exists()


def test_project_cross_member_conflict(project,tmp_path):
    b,e=project;start_backup(b,'demo',True);j=wait(b);path,name=b.download(j['id'])
    dest=tmp_path/'target';dest.mkdir();target=TargetEngine(dest);r=RestoreManager(target,dest,'self');r.initialize()
    iid=r.ingest(path,name)['id']
    p=plan_project(r,iid)
    payload={'name':p['name'],'members':[{'index':m['index'],**options(m)} for m in p['members']]}
    payload['members'][1]['mounts'][0]['target']='different'
    payload['members'][1]['networks'][0]['ipv4']=payload['members'][0]['networks'][0]['ipv4']
    payload['members'][1]['name']=payload['members'][0]['name']
    checked=plan_project(r,iid,payload)
    assert len(checked['errors'])>=3,checked
    with pytest.raises(RestoreError):start_project(r,iid,payload,True)
    assert not target.created_configs


def test_dependency_cycles(project):
    _,e=project
    e.members['db']['Config']['Labels']['com.docker.compose.depends_on']='web:service_started:false'
    with pytest.raises(RestoreError,match='cycle'):ordered(list(e.members.values()))


def test_project_api_import_and_restore(project,tmp_path,monkeypatch):
    from cbu.auth import AuthStore
    from cbu.main import create_app
    from fastapi.testclient import TestClient
    b,e=project;start_backup(b,'demo',True);j=wait(b);path,name=b.download(j['id'])
    dest=tmp_path/'target-api';dest.mkdir()
    engine=TargetEngine(dest);restore=RestoreManager(engine,dest,'self');backup=BackupManager(engine,dest/'backups','self')
    monkeypatch.setenv('CBU_ADMIN_PASSWORD','secure-test-password')
    with TestClient(create_app(engine,AuthStore(dest/'cbu.db'),dest/'static',backup,restore)) as client:
        assert client.get('/api/projects').status_code==401
        assert client.post('/api/auth/login',json={'username':'admin','password':'secure-test-password'},headers={'X-CBU-Request':'1'}).status_code==200
        assert client.get('/api/projects').status_code==200
        upload=client.post('/api/restores/imports?filename=demo.cbp',content=path.read_bytes(),headers={'X-CBU-Request':'1','Content-Type':'application/octet-stream'})
        assert upload.status_code==201,upload.text
        iid=upload.json()['id']
        assert client.get('/api/restores/imports/'+iid+'/plan').status_code==409
        plan=client.get('/api/projects/imports/'+iid+'/plan')
        assert plan.status_code==200,plan.text
        data=plan.json();data['confirmed']=True
        checked=client.post('/api/projects/imports/'+iid+'/check',json=data,headers={'X-CBU-Request':'1'})
        assert checked.status_code==200,checked.text
        start=client.post('/api/projects/imports/'+iid+'/start',json=data,headers={'X-CBU-Request':'1'})
        assert start.status_code==202,start.text
        restore.worker.join(10)
        assert restore.list()['jobs'][0]['status']=='completed'
        jid=start.json()['id']
        deleted=client.post('/api/restores/jobs/'+jid+'/delete',json={'confirmed':True},headers={'X-CBU-Request':'1'})
        assert deleted.status_code==200,deleted.text
        assert not client.get('/api/restores').json()['jobs']
        assert client.get('/api/restores').json()['imports'][0]['id']==iid
        assert all(c['State'].get('Running') for key,c in engine.instances.items() if key!='existing')


def test_project_mount_order_only_does_not_fail(project,monkeypatch,tmp_path):
    """Docker may return different ordering from its mount-map on every inspect."""
    b,e=project
    e.members['db']['Mounts'].append({'Type':'bind','Source':'/srv/postgres/config','Destination':'/etc/postgresql','RW':False})
    original=copy.deepcopy(e.members['db']['Mounts'])
    stop=e.stop_container
    def reordered_stop(cid):
        stop(cid)
        if cid=='db':e.members[cid]['Mounts'].reverse()
    monkeypatch.setattr(e,'stop_container',reordered_stop)
    start_backup(b,'demo',True);job=wait(b)
    assert job['status']=='completed',job
    assert e.events.count('create-helper')==2
    path,_=b.download(job['id'])
    staged=tmp_path/'project-staged';stage_project(path,staged)
    # The archived inspect and manifest remain aligned, with original mappings.
    source=read_json(member_root(staged,0)/'container.json')
    assert source['Mounts']==original
    assert [m['mount'] for m in read_json(member_root(staged,0)/'manifest.json')['mounts']]==original
    assert all(c['State']['Running'] for c in e.members.values())


@pytest.mark.parametrize('field,value',[('Source','/different/volume/_data'),('RW',False),('Name','replacement')])
def test_real_mount_change_blocks_project(project,monkeypatch,field,value):
    b,e=project;stop=e.stop_container
    def changed_stop(cid):
        stop(cid)
        if cid=='db':e.members[cid]['Mounts'][0][field]=value
    monkeypatch.setattr(e,'stop_container',changed_stop)
    start_backup(b,'demo',True);job=wait(b)
    assert job['status']=='failed'
    assert 'Project mount configuration changed for demo-db' in job['error']
    assert '/data' in job['error'] and field in job['error']
    assert 'commit-db' not in e.events
    assert all(c['State']['Running'] for c in e.members.values())
    assert not job['recovery_needed']


def test_new_writer_after_stop_is_reported(project,monkeypatch):
    b,e=project;stop=e.stop_container
    def writer_stop(cid):
        stop(cid)
        if cid=='db':e.other=True
    monkeypatch.setattr(e,'stop_container',writer_stop)
    start_backup(b,'demo',True);job=wait(b)
    assert job['status']=='failed' and 'External writable storage users detected for demo-db: outside' in job['error']
    assert not job['recovery_needed'] and all(c['State']['Running'] for c in e.members.values())


def test_new_writer_during_last_capture_blocks_finalization(project,monkeypatch):
    b,e=project;save=e.save_image
    def writer_save(tag,out):
        save(tag,out)
        if 'commit-web' in e.events:e.other=True
    monkeypatch.setattr(e,'save_image',writer_save)
    start_backup(b,'demo',True);job=wait(b)
    assert job['status']=='failed' and 'External writable storage users detected' in job['error']
    assert all(c['State']['Running'] for c in e.members.values())


def test_transient_restart_during_capture_is_detected(project,monkeypatch):
    b,e=project;save=e.save_image
    def restarted_save(tag,out):
        save(tag,out)
        # Simulate a member starting and stopping again before the final check.
        if 'commit-web' in e.events:
            e.members['db']['State'].update(StartedAt='new-start',FinishedAt='new-stop')
    monkeypatch.setattr(e,'save_image',restarted_save)
    start_backup(b,'demo',True);job=wait(b)
    assert job['status']=='failed' and 'Project member restarted or changed runtime state during backup: demo-db' in job['error']
    assert not job['recovery_needed'] and all(c['State']['Running'] for c in e.members.values())


def test_new_project_member_during_capture_blocks_backup(project,monkeypatch):
    b,e=project;save=e.save_image
    def member_save(tag,out):
        save(tag,out)
        if 'commit-web' in e.events:
            extra=copy.deepcopy(e.members['web']);extra.update(Id='extra',Name='/demo-extra')
            extra['Config']['Labels']['com.docker.compose.service']='extra'
            e.members['extra']=extra
    monkeypatch.setattr(e,'save_image',member_save)
    start_backup(b,'demo',True);job=wait(b)
    assert job['status']=='failed' and 'Project membership changed during backup' in job['error']
    assert e.members['db']['State']['Running'] and e.members['web']['State']['Running']


def test_mount_changes_detects_added_removed_and_duplicates():
    from cbu.projects import mount_changes
    one={'Type':'volume','Name':'db','Destination':'/data','Source':'/var/lib/docker/volumes/db/_data','RW':True}
    two={'Type':'bind','Destination':'/etc/localtime','Source':'/etc/localtime','RW':False}
    assert not mount_changes([one,two],[two,one])
    assert mount_changes([one],[one,two])==['/etc/localtime (added)']
    assert mount_changes([one,two],[one])==['/etc/localtime (removed)']
    assert mount_changes([one],[one,one])==['/data (mount entries changed)']


def test_pid_project_migration(project,tmp_path):
    """Two PID users, including one without Compose depends_on metadata."""
    b,e=project
    guard=copy.deepcopy(e.members['web'])
    guard.update(Id='guard',Name='/demo-guard')
    guard['Config']['Labels'].update({'com.docker.compose.service':'guard','com.docker.compose.depends_on':''})
    guard['HostConfig']['PortBindings']={}
    guard['HostConfig']['PidMode']='container:/demo-db'
    guard['NetworkSettings']['Networks']['demo_default']['IPAMConfig']['IPv4Address']='172.25.0.12'
    e.members['guard']=guard
    e.members['web']['HostConfig']['PidMode']='container:db'
    p,_,_=backup_plan(b,'demo')
    assert not p['errors'],p
    assert p['startup_order']==['demo-db','demo-guard','demo-web']
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='completed',j
    assert e.events[:4]==['stop-web','stop-guard','resume-db','stop-db']
    assert e.events[-3:]==['start-db','start-guard','start-web']
    path,name=b.download(j['id'])
    dest=tmp_path/'pid-target';dest.mkdir()
    target=TargetEngine(dest);r=RestoreManager(target,dest,'self');r.initialize()
    iid=r.ingest(path,name)['id']
    p=plan_project(r,iid)
    assert not p['errors'],p
    db,guard,web=p['members']
    for m in (guard,web):
        assert m['pid_target_index']==db['index']
        assert any(d['index']==db['index'] and d['condition']=='service_started' and d['required'] for d in m['dependencies'])
    assert read_json(member_root(r.import_path(iid),web['index'])/'container.json')['HostConfig']['PidMode']=='container:db'
    assert any('complete Project' in err for err in r.plan(iid,root=member_root(r.import_path(iid),web['index']))['errors'])
    payload={'name':p['name'],'members':[{'index':m['index'],**options(m)} for m in p['members']]}
    payload['members'][0]['start']=False
    assert any('must be started' in err for err in plan_project(r,iid,payload)['errors'])
    payload['members'][0]['start']=True
    # User-supplied target indexes must not control namespace selection.
    payload['members'][1]['pid_target_index']=web['index']
    # Rename the owner to confirm binding uses its newly created ID, not original name.
    payload['members'][0]['name']='new-collector'
    start_project(r,iid,payload,True);r.worker.join(10)
    job=r.list()['jobs'][0]
    assert job['status']=='completed',job
    assert target.start_order[0]=='id-new-collector'
    for m in (guard,web):
        assert target.created_configs[m['name']]['HostConfig']['PidMode']=='container:id-new-collector'
    assert target.volume_extracts==1


@pytest.mark.parametrize('ref', ['missing','web',''])
def test_pid_bad_reference_blocked(project,ref):
    b,e=project;e.members['web']['HostConfig']['PidMode']='container:'+ref
    assert backup_plan(b,'demo')[0]['errors']
    assert not e.events


def test_pid_cycle_and_conflicting_conditions(project):
    b,e=project
    e.members['db']['Config']['Labels']['com.docker.compose.depends_on']='web:service_started:false'
    e.members['web']['Config']['Labels']['com.docker.compose.depends_on']=''
    e.members['web']['HostConfig']['PidMode']='container:db'
    with pytest.raises(RestoreError,match='cycle'):ordered(list(e.members.values()))
    e.members['db']['Config']['Labels']['com.docker.compose.depends_on']=''
    e.members['web']['Config']['Labels']['com.docker.compose.depends_on']='db:service_completed_successfully:false'
    with pytest.raises(RestoreError,match='must remain running'):ordered(list(e.members.values()))


def test_external_pid_user_blocks_shutdown(project,monkeypatch):
    b,e=project
    original_list=e.containers
    original_inspect=e.inspect_container
    outside=copy.deepcopy(e.members['web'])
    outside.update(Id='external',Name='/external',Mounts=[])
    outside['HostConfig']['PidMode']='container:db'
    monkeypatch.setattr(e,'containers',lambda:original_list()+[{'Id':'external','State':'running','Mounts':[]}])
    monkeypatch.setattr(e,'inspect_container',lambda id:copy.deepcopy(outside) if id=='external' else original_inspect(id))
    assert any('external PID namespace user' in error for error in backup_plan(b,'demo')[0]['errors'])
    assert not e.events


@pytest.mark.parametrize('field,value',[('NetworkMode','container:db'),('IpcMode','container:db'),('Links',['db:db']),('VolumesFrom',['db'])])
def test_other_container_references_still_blocked(project,field,value):
    b,e=project;e.members['web']['HostConfig'][field]=value
    assert backup_plan(b,'demo')[0]['errors']


def test_pid_ambiguous_prefix():
    from cbu.projects import pid_targets
    sources=[{'Id':'abcdef123','Name':'a','HostConfig':{}},
             {'Id':'abcdef456','Name':'b','HostConfig':{}},
             {'Id':'other','Name':'c','HostConfig':{'PidMode':'container:abcdef'}}]
    with pytest.raises(RestoreError,match='ambiguous'):pid_targets(sources)


def test_running_pid_user_with_stopped_owner_blocked(project):
    b,e=project
    e.members['web']['HostConfig']['PidMode']='container:db'
    e.members['db']['State'].update(Running=False,Status='exited')
    assert any('stopped owner' in err for err in backup_plan(b,'demo')[0]['errors'])


def test_pid_owner_cannot_be_host_or_chain(project):
    _,e=project
    e.members['web']['HostConfig']['PidMode']='container:db'
    e.members['db']['HostConfig']['PidMode']='host'
    with pytest.raises(RestoreError,match='host PID'):ordered(list(e.members.values()))
    e.members['db']['HostConfig']['PidMode']='container:web'
    with pytest.raises(RestoreError,match='chained'):ordered(list(e.members.values()))


def test_live_pid_resolution_mismatch(project,monkeypatch):
    b,e=project
    e.members['web']['HostConfig']['PidMode']='container:demo-db'
    inspect=e.inspect_container
    monkeypatch.setattr(e,'inspect_container',lambda id:dict(e.members['db'],Id='other-owner') if id=='demo-db' else inspect(id))
    assert any('does not match' in err for err in backup_plan(b,'demo')[0]['errors'])


def test_missing_cbu_image_blocks_project_before_shutdown(project,monkeypatch):
    b,e=project
    old=e.inspect_image
    def inspect(ref):
        if ref==e.me['Image']:raise DockerNotFound('original CBU image removed')
        return old(ref)
    monkeypatch.setattr(e,'inspect_image',inspect)
    result,_,_=backup_plan(b,'demo')
    assert result['errors'] and 'running CBU container image is unavailable' in result['errors'][0]
    with pytest.raises(BackupError,match='recreate the CBU container'):
        start_backup(b,'demo',True)
    assert all(c['State']['Running'] for c in e.members.values())
    assert not e.events


def test_project_snapshot_tag_fallback(project,monkeypatch):
    b,e=project
    old=e.inspect_image
    def inspect(ref):
        if ref==IMAGE:raise DockerNotFound('snapshot ID cannot be resolved')
        if ref==e.snapshot:return {'Id':IMAGE,'Architecture':'amd64','Os':'linux'}
        return old(ref)
    monkeypatch.setattr(e,'inspect_image',inspect)
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='completed',j
    assert all(c['State']['Running'] for c in e.members.values())


def test_project_snapshot_tag_fallback_rejects_mismatched_metadata(project,monkeypatch):
    b,e=project
    old=e.inspect_image
    def inspect(ref):
        if ref==IMAGE:raise DockerNotFound('snapshot ID cannot be resolved')
        if ref==e.snapshot:return {'Id':'sha256:'+'1'*64,'Architecture':'amd64','Os':'linux'}
        return old(ref)
    monkeypatch.setattr(e,'inspect_image',inspect)
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='failed',j
    assert 'does not match the verified image archive' in j['error']
    assert j['failed_stage']=='Exporting image and layers: demo-db'
    assert all(c['State']['Running'] for c in e.members.values())
    assert not list(b.archives.iterdir())


def test_live_project_preserves_stopped_members_and_shared_storage(project):
    import io
    b,e=project
    e.members['web']['State'].update(Running=False,Status='exited')
    e.other=True
    assert backup_plan(b,'demo')[0]['errors']
    plan,_,_=backup_plan(b,'demo','live')
    assert not plan['errors']
    assert any('not application-consistent' in w for w in plan['warnings'])
    start_backup(b,'demo',True,mode='live');j=wait(b)
    assert j['status']=='completed',j
    assert j['mode']=='live' and not j['recovery_needed']
    assert e.members['db']['State']['Running'] and not e.members['web']['State']['Running']
    assert not any(str(ev).startswith(('stop-','start-db','start-web','resume-')) for ev in e.events)
    assert e.events.count('create-helper')==1
    path,_=b.download(j['id'])
    with tarfile.open(path,'r:gz') as outer:
        manifest=json.load(outer.extractfile('manifest.json'))
        assert manifest['mode']=='live'
        for member in manifest['members']:
            with tarfile.open(fileobj=io.BytesIO(outer.extractfile(member['path']).read()),mode='r:gz') as inner:
                meta=json.load(inner.extractfile('manifest.json'))
                assert meta['mode']=='live'
                assert any('not application-consistent' in w for w in meta['warnings'])


def test_live_project_fails_on_runtime_change_without_restarting(project,monkeypatch):
    b,e=project;save=e.save_image
    def changed_save(tag,out):
        save(tag,out)
        e.members['db']['State'].update(StartedAt='changed')
    monkeypatch.setattr(e,'save_image',changed_save)
    start_backup(b,'demo',True,mode='live');j=wait(b)
    assert j['status']=='failed' and 'runtime state' in j['error']
    assert not j['recovery_needed']
    assert not any(str(ev).startswith(('stop-','start-db','start-web','resume-')) for ev in e.events)


def test_consistent_project_restarts_after_unclean_stop(project,monkeypatch):
    b,e=project;stop=e.stop_container
    def forced_stop(cid):
        stop(cid)
        e.members[cid]['State']['ExitCode']=137
    monkeypatch.setattr(e,'stop_container',forced_stop)
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='failed' and 'exit code: 137' in j['error']
    assert not any(str(ev).startswith('commit-') for ev in e.events)
    assert all(c['State']['Running'] for c in e.members.values())
    assert not j['recovery_needed']
