import io
import json
import tarfile
import pytest
from cbu import project_files as pf
from cbu.backup import BackupManager,sha256
from cbu.projects import start_backup
from cbu.restore import RestoreManager
from cbu.restore_archive import RestoreError,read_json
from cbu.archive_crypto import is_encrypted
from test_backup import wait
from test_projects import SourceEngine,TargetEngine

@pytest.fixture
def tree(tmp_path,monkeypatch):
    source=tmp_path/'compose-root';source.mkdir()
    work=source/'demo';work.mkdir()
    (work/'compose.yaml').write_text('services: {}\n')
    (work/'credentials.conf').write_text('TOKEN=fixture-other-secret\n')
    (work/'.env').write_text('DB_PASSWORD=fixture-not-real\n')
    (work/'Dockerfile').write_text('FROM alpine\n')
    (work/'nested').mkdir();(work/'nested'/'config.bin').write_bytes(b'\x00\x01')
    (work/'nested'/'script.sh').write_text('echo hi\n');(work/'nested'/'script.sh').chmod(0o755)
    outside=tmp_path/'outside';outside.write_text('must not capture')
    (work/'symlink').symlink_to(outside)
    dest=tmp_path/'restored';dest.mkdir()
    monkeypatch.setattr(pf,'SOURCE',source);monkeypatch.setattr(pf,'DEST',dest)
    monkeypatch.setenv('CBU_PROJECTS_HOST_DIR','/home/docker')
    monkeypatch.setenv('CBU_RESTORED_PROJECTS_HOST_DIR','/export')
    return work,dest

def setup_source(tmp_path,tree):
    source=tmp_path/'engine';source.mkdir()
    e=SourceEngine(source)
    for c in e.members.values():
        labels=c['Config']['Labels']
        labels['com.docker.compose.project.working_dir']='/home/docker/demo'
        labels['com.docker.compose.project.config_files']='/home/docker/demo/compose.yaml'
    # Simulate the real isolated reader's two bind mounts. The data source
    # fixture lives at a different local path from its advertised host path.
    e.me['Mounts'].append({'Type':'bind','Source':'/home/docker','Destination':str(pf.SOURCE),'RW':False})
    calls=[];e.project_source_calls=calls
    original=e.start_container
    def start(cid):
        if e.helper and cid==e.helper['Id'] and e.helper['Entrypoint'][-1]=='cbu.project_source_helper':
            from cbu.project_source_helper import run
            cfg=e.helper['HostConfig']
            assert cfg['NetworkMode']=='none' and cfg['ReadonlyRootfs']
            assert cfg['CapDrop']==['ALL'] and cfg['CapAdd']==['DAC_OVERRIDE']
            assert len(cfg['Mounts'])==2 and cfg['Mounts'][0]=={'Type':'bind','Source':'/home/docker','Target':'/project-source','ReadOnly':True,'BindOptions':{'NonRecursive':True}}
            from pathlib import Path
            out=Path(cfg['Mounts'][1]['Source'])
            assert 'backup-project' in out.parts or 'backup-container' in out.parts
            assert out.stat().st_mode&0o777==0o700
            data=json.loads((out/'request.json').read_text())
            calls.append(data['mode'])
            assert 'fixture-not-real' not in str(data) and 'fixture-other-secret' not in str(data)
            run(out)
        else:original(cid)
    e.start_container=start
    b=BackupManager(e,source/'backups','self');b.initialize()
    return b,e

def test_complete_encrypted_project_source_export(tmp_path,tree):
    work,dest=tree;b,e=setup_source(tmp_path,tree)
    b.archive_password='source-server-archive-password'
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='completed' and j['encrypted'],j
    assert 'preview' in e.project_source_calls and 'capture' in e.project_source_calls
    assert not list(b.project_work.iterdir()) and not list(b.work.iterdir())
    archive,name=b.download(j['id']);assert is_encrypted(archive)
    target=tmp_path/'target';target.mkdir()
    r=RestoreManager(TargetEngine(target),target,'self');r.initialize()
    imp=r.ingest(archive,name,b.archive_password)
    root=r.import_path(imp['id']);mf=read_json(root/'manifest.json')
    assert mf['format_version']==2
    entry=mf['source_files'];path=root/pf.BUNDLE
    entries=pf.inspect_bundle(path,entry)
    assert '.env' in entries and 'Dockerfile' in entries and 'nested/config.bin' in entries and 'symlink' not in entries
    assert pf.read_text(path,entry,'.env')=='DB_PASSWORD=fixture-not-real\n'
    with pytest.raises(RestoreError,match='binary'):pf.read_text(path,entry,'nested/config.bin')
    result=pf.export(path,entry,'demo-restored',{'compose.yaml':'services: {new: {image: alpine}}\n'})
    assert result['folder']=='/export/demo-restored'
    target_path=dest/'demo-restored'
    assert (target_path/'.env').read_bytes()==(work/'.env').read_bytes()
    assert (target_path/'.env').stat().st_mode&0o777==0o600
    assert (target_path/'nested/config.bin').read_bytes()==b'\x00\x01'
    assert (target_path/'nested/script.sh').stat().st_mode&0o100
    assert 'new' in (target_path/'compose.yaml').read_text()
    assert (work/'compose.yaml').read_text()=='services: {}\n'
    with pytest.raises(RestoreError,match='already exists'):pf.export(path,entry,'demo-restored',{})
    with pytest.raises(RestoreError):pf.export(path,entry,'../escape',{})
    with pytest.raises(RestoreError):pf.export(path,entry,'another',{'../bad':'a'})
    assert not (dest/'another').exists()

def test_source_path_requirements(tmp_path,tree):
    b,e=setup_source(tmp_path,tree)
    root=tmp_path/'stage';root.mkdir()
    c=list(e.members.values())
    c[0]['Config']['Labels']['com.docker.compose.project.config_files']='/outside/compose.yaml'
    value,warnings=pf.capture(c,root);assert value is None and 'outside' in warnings[0]
    c[0]['Config']['Labels']['com.docker.compose.project.config_files']='/home/docker/demo/absent.yaml'
    value,warnings=pf.capture(c,root);assert value is None and 'missing' in warnings[0]
    assert not (root/pf.BUNDLE).exists()

@pytest.mark.parametrize('bad_name',['../x','/etc/passwd','nested/../bad'])
def test_project_source_unsafe_member_rejected(tmp_path,bad_name):
    path=tmp_path/'bad.tar'
    with tarfile.open(path,'w') as archive:
        m=tarfile.TarInfo(bad_name);m.size=1;archive.addfile(m,io.BytesIO(b'x'))
    meta={'path':pf.BUNDLE,'file_count':1,'size':path.stat().st_size,'sha256':sha256(path),'compose_files':['compose.yaml']}
    with pytest.raises(RestoreError):pf.inspect_bundle(path,meta)

@pytest.mark.parametrize('kind',['project','container'])
def test_project_files_api(tmp_path,tree,monkeypatch,kind):
    from cbu.auth import AuthStore
    from cbu.main import create_app
    from fastapi.testclient import TestClient
    b,e=setup_source(tmp_path,tree);b.archive_password='source-server-archive-password-і'
    if kind=='project':start_backup(b,'demo',True)
    else:
        del e.members['web']
        b.start('db','consistent',True)
    j=wait(b);assert j['status']=='completed'
    archive,name=b.download(j['id'])
    dest=tmp_path/'api-target';dest.mkdir()
    engine=TargetEngine(dest);r=RestoreManager(engine,dest,'self');backup=BackupManager(engine,dest/'backups','self')
    monkeypatch.setenv('CBU_ADMIN_PASSWORD','fixture-login-password')
    headers={'X-CBU-Request':'1'}
    with TestClient(create_app(engine,AuthStore(dest/'auth.db'),dest/'static',backup,r)) as c:
        assert c.post('/api/auth/login',json={'username':'admin','password':'fixture-login-password'},headers=headers).status_code==200
        from urllib.parse import quote
        upload_headers={**headers,'Content-Type':'application/octet-stream'}
        upload_path='/api/restores/imports?filename=demo.'+('cbp' if kind=='project' else 'cbu')
        assert c.post(upload_path,content=archive.read_bytes(),headers=upload_headers).status_code==409
        upload=c.post(upload_path,content=archive.read_bytes(),headers={**upload_headers,'X-CBU-Archive-Password':quote(b.archive_password)})
        assert upload.status_code==201,upload.text
        url='/api/projects/imports/'+upload.json()['id']+'/files'
        data=c.get(url).json();assert '.env' in [x['path'] for x in data['files']]
        for name in ('.env','compose.yaml','credentials.conf','nested/config.bin','../archive-password'):
            response=c.post(url+'/read',headers=headers,json={'path':name})
            assert response.status_code==403 and 'text' not in response.json()
            assert 'fixture-not-real' not in response.text and 'fixture-other-secret' not in response.text
        assert 'fixture-not-real' not in c.get(url).text
        assert 'fixture-other-secret' not in c.get(url).text
        assert b.archive_password not in c.get('/api/restores').text
        plan=c.get('/api/'+('projects' if kind=='project' else 'restores')+'/imports/'+upload.json()['id']+'/plan')
        assert plan.status_code==200,plan.text
        for secret in ('fixture-not-real','fixture-other-secret',b.archive_password):
            assert secret not in plan.text
        assert c.post(url+'/read',json={'path':'.env'}).status_code==403
        assert c.post(url+'/export',headers=headers,json={'folder':'api-demo','edits':{},'confirmed':True}).status_code==200
        assert c.post(url+'/export',headers=headers,json={'folder':'api-demo','edits':{},'confirmed':True}).status_code==409

        _,output=tree
        assert (output/'api-demo'/'.env').read_bytes()==(tree[0]/'.env').read_bytes()
        assert (output/'api-demo'/'.env').stat().st_mode&0o777==0o600
        replacement='DB_PASSWORD=new-fixture-secret\n'
        result=c.post(url+'/export',headers=headers,json={'folder':'api-replaced','edits':{'.env':replacement},'confirmed':True})
        assert result.status_code==200 and replacement.strip() not in result.text
        assert (output/'api-replaced'/'.env').read_text()==replacement
        assert (tree[0]/'.env').read_text()=='DB_PASSWORD=fixture-not-real\n'
        c.post('/api/auth/logout',headers=headers)
        assert c.get(url).status_code==401
        assert c.post(url+'/read',headers=headers,json={'path':'.env'}).status_code==401

def test_project_source_preflight_metadata_only(tmp_path,tree):
    from cbu.projects import backup_plan
    b,e=setup_source(tmp_path,tree)
    result,_,_=backup_plan(b,'demo')
    source=result['source_files']
    assert source['available'] and source['directory']=='/home/docker/demo' and source['method']=='isolated-helper'
    assert not list(b.project_work.iterdir())
    assert source['compose_files']==['compose.yaml']
    assert {f['path'] for f in source['files'] if f['kind']=='file'} >= {'.env','compose.yaml','credentials.conf','nested/config.bin'}
    assert any(f['path']=='symlink' and f['kind']=='skipped' for f in source['files'])
    assert 'fixture-not-real' not in str(result) and 'fixture-other-secret' not in str(result)
    (tree[0]/'compose.yaml').unlink()
    result,_,_=backup_plan(b,'demo')
    assert not result['source_files']['available'] and result['source_files']['warning']

def test_project_restore_exports_original_sources_and_records_path(tmp_path,tree):
    from cbu.project_restore import plan_project,start_project
    from test_restore import options
    b,e=setup_source(tmp_path,tree)
    (tree[0]/'.env').write_text('COMPOSE_FILE=other.yml\nCOMPOSE_PROJECT_NAME=wrong-project\n')
    (tree[0]/'compose.override.yaml').write_text('services: {}\n')
    b.archive_password='fixture-project-password-1234'
    start_backup(b,'demo',True);j=wait(b)
    path,name=b.download(j['id'])
    target=tmp_path/'target';target.mkdir();r=RestoreManager(TargetEngine(target),target,'self');r.initialize()
    imp=r.ingest(path,name,b.archive_password)
    p=plan_project(r,imp['id']);assert p['source_export']['enabled']
    payload={'name':p['name'],'members':[{'index':m['index'],**options(m)} for m in p['members']],
             'restore_source_files':True,'source_folder':'recovered-netflow'}
    assert not plan_project(r,imp['id'],payload)['errors']
    start_project(r,imp['id'],payload,True);r.worker.join(10)
    job=r.list()['jobs'][0];assert job['status']=='completed',job
    exported=job['resources']['project_files']
    assert exported['status']=='completed' and exported['directory']=='/export/recovered-netflow'
    assert (tree[1]/'recovered-netflow'/'original-source'/'.env').read_bytes()==(tree[0]/'.env').read_bytes()
    assert (tree[1]/'recovered-netflow'/'original-source'/'compose.yaml').read_bytes()==(tree[0]/'compose.yaml').read_bytes()
    assert exported['original_directory']=='/export/recovered-netflow/original-source'
    assert not (tree[1]/'recovered-netflow'/'compose.override.yaml').exists()
    assert (tree[1]/'recovered-netflow'/'original-source'/'compose.override.yaml').read_bytes()==(tree[0]/'compose.override.yaml').read_bytes()
    assert not (tree[1]/'recovered-netflow'/'.env').exists()
    assert 'fixture-not-real' not in str(job)
    assert exported['management_status']=='completed'
    assert exported['management_file']=='/export/recovered-netflow/compose.yaml'
    path=tree[1]/'recovered-netflow'/'compose.yaml'
    assert path.stat().st_mode&0o777==0o600
    doc=json.loads(path.read_text())
    assert doc['name']==p['name']
    assert set(doc['services'])=={'db','web'}
    for member in p['members']:
        cfg=r.engine.created_configs[member['name']]
        labels=cfg['Labels']
        assert labels['com.docker.compose.project.working_dir']==exported['directory']
        assert labels['com.docker.compose.project.config_files']==exported['management_file']
        assert labels['com.docker.compose.project']==p['name']
        assert labels['com.docker.compose.config-hash']!='old-hash'
        assert labels['com.docker.compose.oneoff']=='False'
        service=doc['services'][member['service']]
        assert service['image']==cfg['Image'] and service['container_name']==member['name']
        assert service['pull_policy']=='never'
        for mount in service.get('volumes',[]):
            if mount['type']=='volume':
                target=doc['volumes'][mount['source']]
                assert target['external'] and target['name'] in job['resources']['volumes']
        for net in service['networks']:
            assert doc['networks'][net]['external'] and doc['networks'][net]['name'] in job['resources']['networks']
    assert 'environment' not in str(job)


def test_restored_project_source_context(tmp_path,tree):
    from cbu.project_source import source_context
    b,e=setup_source(tmp_path,tree)
    e.me['Mounts'].append({'Type':'bind','Source':'/export','Destination':str(pf.DEST),'RW':True})
    for c in e.members.values():
        c['Config']['Labels'].update({
            'com.docker.compose.project.working_dir':'/export/recovered',
            'com.docker.compose.project.config_files':'/export/recovered/docker-compose.restored.yml',
        })
    context,warning=source_context(list(e.members.values()),e.me,e.me['Mounts'][0])
    assert warning is None and context[1]==('recovered',)
    assert context[2]=={'docker-compose.restored.yml'}
    # Unapproved host path remains inaccessible.
    e.me['Mounts'][-1]['Source']='/etc'
    context,warning=source_context(list(e.members.values()),e.me,e.me['Mounts'][0])
    assert context is None and warning


def test_reader_bypasses_application_access_without_exposing_contents(tmp_path,tree,monkeypatch):
    from cbu.projects import backup_plan
    b,e=setup_source(tmp_path,tree)
    original_open=pf.open_dir
    start=e.start_container
    in_helper=False
    def open_dir(parts):
        if not in_helper:raise PermissionError('Application cannot traverse protected project directory')
        return original_open(parts)
    def start_helper(cid):
        nonlocal in_helper
        in_helper=bool(e.helper and cid==e.helper['Id'] and e.helper['Entrypoint'][-1]=='cbu.project_source_helper')
        try:return start(cid)
        finally:in_helper=False
    monkeypatch.setattr(pf,'open_dir',open_dir)
    monkeypatch.setattr(e,'start_container',start_helper)
    assert not pf.preview(list(e.members.values()))['available']
    plan,_,_=backup_plan(b,'demo')
    assert plan['source_files']['available']
    assert '.env' in [item['path'] for item in plan['source_files']['files']]
    assert 'fixture-not-real' not in str(plan)
    b.archive_password='test-protected-source-password'
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='completed' and j['encrypted'],j
    assert not list(b.project_work.iterdir())
    target=tmp_path/'target';target.mkdir()
    r=RestoreManager(TargetEngine(target),target,'self');r.initialize()
    path,name=b.download(j['id'])
    imported=r.ingest(path,name,b.archive_password)
    mf=read_json(r.import_path(imported['id'])/'manifest.json')
    assert mf['source_files']['compose_files']==['compose.yaml']
    assert '.env' in pf.inspect_bundle(r.import_path(imported['id'])/pf.BUNDLE,mf['source_files'])


@pytest.mark.parametrize('bad_mount',['writable','wrong-source','own-config','outside-root'])
def test_privileged_reader_rejects_unapproved_mounts(tmp_path,tree,bad_mount):
    from cbu.projects import backup_plan
    b,e=setup_source(tmp_path,tree)
    if bad_mount=='writable':e.me['Mounts'][-1]['RW']=True
    if bad_mount=='wrong-source':e.me['Mounts'][-1]['Source']='/etc'
    if bad_mount=='own-config':
        e.me['Config']={'Labels':{'com.docker.compose.project.working_dir':'/home/docker/demo'}}
    if bad_mount=='outside-root':
        for c in e.members.values():
            c['Config']['Labels']['com.docker.compose.project.working_dir']='/etc'
            c['Config']['Labels']['com.docker.compose.project.config_files']='/etc/compose.yaml'
    plan,_,_=backup_plan(b,'demo')
    assert not plan['source_files']['available']
    assert not e.project_source_calls
    assert not list(b.project_work.iterdir())


def test_failed_capture_after_successful_preview_is_not_silently_runtime_only(tmp_path,tree,monkeypatch):
    b,e=setup_source(tmp_path,tree)
    from pathlib import Path
    start=e.start_container
    def fail_capture(cid):
        if e.helper and cid==e.helper['Id'] and e.helper['Entrypoint'][-1]=='cbu.project_source_helper':
            dest=Path(e.helper['HostConfig']['Mounts'][1]['Source'])
            if json.loads((dest/'request.json').read_text())['mode']=='capture':
                (dest/pf.BUNDLE).write_bytes(b'partial plaintext')
                return
        return start(cid)
    monkeypatch.setattr(e,'start_container',fail_capture)
    b.archive_password='test-protected-source-password'
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='failed' and 'No incomplete project archive' in j['error']
    assert all(c['State']['Running'] for c in e.members.values())
    assert not list(b.project_work.iterdir()) and not list(b.archives.iterdir())
    assert e.helper is None


def test_recover_interrupted_preview_and_legacy_staging(tmp_path,tree):
    b,e=setup_source(tmp_path,tree)
    owner='a'*32
    preview=b.project_work/('preview-'+owner);preview.mkdir(mode=0o700)
    (preview/'request.json').write_text('{}')
    e.helper={'Id':'helper-id','Name':'cbu-project-preview-'+owner,
              'Config':{'Labels':{'cbu.internal.helper':owner,'cbu.internal.project-preview':owner}}}
    # Simulate restart after a successful archive but before old staging cleanup.
    jid='b'*32
    b.legacy_work.mkdir();old=b.legacy_work/jid;old.mkdir()
    (old/'secrets').write_text('private fixture')
    b._write({'id':jid,'status':'completed','created_at':'2026-01-01'})
    b.initialize()
    assert not preview.exists() and e.helper is None
    assert not old.exists()

@pytest.mark.parametrize('singleton',[True,False])
def test_single_container_archive_with_compose_sources(tmp_path,tree,singleton):
    from cbu.restore import public_restore_plan
    from test_restore import options
    from cbu.archive_crypto import decrypted_archive
    from cbu.restore_archive import stage_archive
    work,dest=tree;b,e=setup_source(tmp_path,tree)
    if singleton:
        del e.members['web']
    else:
        # Other members remain outside the selected backup, including stopped
        # containers that still belong to the same Compose project.
        e.members['web']['State'].update(Running=False,Status='exited')
    b.archive_password='fixture-single-source-password'
    preview=b.preflight('db')
    assert preview['source_files']['available']
    assert {'compose.yaml','.env'}.issubset({f['path'] for f in preview['source_files']['files']})
    assert 'fixture-not-real' not in str(preview)
    b.start('db','consistent',True);j=wait(b)
    assert j['status']=='completed' and j['source_files_included'] and j['encrypted'],j
    assert e.members['db']['State']['Running']
    if not singleton:assert not e.members['web']['State']['Running']
    assert not list(b.work.iterdir()) and not list(b.project_work.iterdir())
    path,name=b.download(j['id']);assert name.endswith('.cbu') and is_encrypted(path)
    target=tmp_path/'target';target.mkdir();r=RestoreManager(TargetEngine(target),target,'self');r.initialize()
    imp=r.ingest(path,name,b.archive_password);root=r.import_path(imp['id']);mf=read_json(root/'manifest.json')
    assert mf['format_version']==3
    assert mf['source_project_members']==(1 if singleton else 2)
    assert mf['source_files']['sha256']==sha256(root/pf.BUNDLE)
    assert pf.read_text(root/pf.BUNDLE,mf['source_files'],'.env')==(work/'.env').read_text()
    plan=r.plan(imp['id'])
    assert plan['source_export']['enabled'] and not plan['errors'],plan['errors']
    assert plan['source_export']['management_available']==singleton
    assert 'fixture-not-real' not in str(public_restore_plan(plan))
    payload=options(plan)|{'restore_source_files':True,'source_folder':'recovered-db'}
    r.start(imp['id'],payload,True);r.worker.join(10)
    job=r.list()['jobs'][0];assert job['status']=='completed',job
    exported=job['resources']['project_files']
    assert exported['status']=='completed'
    folder=dest/'recovered-db'
    originals=folder/'original-source' if singleton else folder
    assert (originals/'.env').read_bytes()==(work/'.env').read_bytes()
    assert (originals/'compose.yaml').read_bytes()==(work/'compose.yaml').read_bytes()
    assert (originals/'.env').stat().st_mode&0o777==0o600
    cfg=r.engine.created_configs[plan['name']]
    if singleton:
        assert exported['management_status']=='completed'
        management=folder/'compose.yaml'
        assert not (folder/'.env').exists()
        assert exported['original_directory']=='/export/recovered-db/original-source'
        generated=json.loads(management.read_text())
        assert generated['name']==plan['stack_name'] and set(generated['services'])=={'db'}
        assert generated['services']['db']['container_name']==plan['name']
        assert cfg['Labels']['com.docker.compose.project.working_dir']==exported['directory']
        assert cfg['Labels']['com.docker.compose.project.config_files']==exported['management_file']
        assert all(v['external'] for v in generated['volumes'].values())
    else:
        assert exported['management_status']=='unavailable'
        assert not (folder/'original-source').exists()
        assert not cfg['Labels'].get('com.docker.compose.project.config_files')
    assert 'fixture-not-real' not in str(job)
    # A new source-bearing format must validate the source bundle before import.
    with decrypted_archive(path,r.uploads,b.archive_password) as plain:
        with tarfile.open(plain,'r:gz') as old:
            files={m.name:old.extractfile(m).read() for m in old if m.isreg()}
        mf=json.loads(files['manifest.json']);mf['source_files']['sha256']='0'*64
        files['manifest.json']=json.dumps(mf).encode()
        corrupt=target/'broken.cbu'
        with tarfile.open(corrupt,'w:gz') as new:
            for n,data in files.items():
                item=tarfile.TarInfo(n);item.size=len(data);new.addfile(item,io.BytesIO(data))
        with pytest.raises(RestoreError,match='does not match the file manifest'):
            stage_archive(corrupt,target/'invalid-source')

def test_single_container_capture_failure_restarts_source(tmp_path,tree,monkeypatch):
    from cbu import project_source
    b,e=setup_source(tmp_path,tree);del e.members['web']
    assert b.preflight('db')['source_files']['available']
    monkeypatch.setattr(project_source,'capture',lambda *args:(None,['simulated failure']))
    b.start('db','consistent',True);j=wait(b)
    assert j['status']=='failed' and 'No incomplete container archive' in j['error']
    assert e.members['db']['State']['Running']
    assert not list(b.work.iterdir()) and not list(b.archives.iterdir())


def test_runtime_only_project_gets_compose_file(tmp_path,tree):
    from cbu.project_restore import plan_project,start_project
    from test_restore import options
    b,e=setup_source(tmp_path,tree)
    (tree[0]/'compose.yaml').unlink()
    b.archive_password='runtime-only-project-fixture'
    start_backup(b,'demo',True);j=wait(b)
    assert j['status']=='completed',j
    target=tmp_path/'target';target.mkdir();r=RestoreManager(TargetEngine(target),target,'self');r.initialize()
    imp=r.ingest(*b.download(j['id']),b.archive_password)
    p=plan_project(r,imp['id'])
    assert not p['source_files'] and p['source_export']['management_enabled']
    payload={'name':p['name'],'members':[{'index':m['index'],**options(m)} for m in p['members']],
             'generate_compose':True,'source_folder':'runtime-only'}
    start_project(r,imp['id'],payload,True);r.worker.join(10)
    job=r.list()['jobs'][0];assert job['status']=='completed',job
    exported=job['resources']['project_files']
    assert exported['management_status']=='completed' and exported['file_count']==0
    assert set(json.loads((tree[1]/'runtime-only'/'compose.yaml').read_text())['services'])=={'db','web'}
    assert not (tree[1]/'runtime-only'/'original-source').exists()
