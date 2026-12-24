import io
import os
import pytest
from cbu.archive_crypto import EncryptedWriter,decrypt_stream,decrypted_archive,load_password,MAGIC,CHUNK,is_encrypted
from cbu.restore_archive import RestoreError
from test_backup import Engine,wait
from cbu.backup import BackupManager
from cbu.restore import RestoreManager
from test_remote_storage import setup,backup

PASSWORD='fixture-key-use-only-for-tests'
OTHER='fixture-different-server-password'

def encode(data,pw=PASSWORD):
    result=io.BytesIO()
    writer=EncryptedWriter(result,pw)
    for offset in range(0,len(data),333333):writer.write(data[offset:offset+333333])
    writer.finish()
    return result.getvalue()

def decode(blob,pw=PASSWORD):
    out=io.BytesIO();decrypt_stream(io.BytesIO(blob),out,pw);return out.getvalue()

def test_archive_password_generated_persistent_and_private(tmp_path,monkeypatch):
    monkeypatch.delenv('CBU_ARCHIVE_PASSWORD',raising=False)
    first=load_password(tmp_path)
    assert len(first)==64 and first==load_password(tmp_path)
    assert (tmp_path/'archive-password').stat().st_mode&0o777==0o600
    monkeypatch.setenv('CBU_ARCHIVE_PASSWORD',PASSWORD)
    assert load_password(tmp_path)==PASSWORD
    monkeypatch.setenv('CBU_ARCHIVE_PASSWORD','weak')
    with pytest.raises(ValueError):load_password(tmp_path)

@pytest.mark.parametrize('size',[0,200,CHUNK,2*CHUNK+7])
def test_envelope_round_trip_and_randomness(size):
    data=os.urandom(size);a=encode(data);b=encode(data)
    assert a.startswith(MAGIC) and a!=b
    assert decode(a)==data and decode(b)==data

def test_envelope_rejects_wrong_key_tamper_truncation_and_append(tmp_path):
    data=os.urandom(CHUNK+18);blob=encode(data)
    for bad,pw in [(blob,OTHER),(blob[:-1],PASSWORD),(blob+b'x',PASSWORD),
                   (blob[:80]+bytes([blob[80]^1])+blob[81:],PASSWORD)]:
        path=tmp_path/'backup.cbu';path.write_bytes(bad)
        with pytest.raises(RestoreError):
            with decrypted_archive(path,tmp_path,pw):
                pytest.fail('A damaged archive was exposed to parser')
        assert not list(tmp_path.glob('decrypt-*.part'))

def test_encrypted_single_backup_and_cross_server_restore(tmp_path,monkeypatch):
    source_dir=tmp_path/'source';source_dir.mkdir()
    engine=Engine(source_dir);b=BackupManager(engine,source_dir/'backups','self');b.initialize()
    b.archive_password=PASSWORD
    b.start('test-source','consistent',True)
    j=wait(b);assert j['status']=='completed' and j['encrypted']
    path,name=b.download(j['id']);assert is_encrypted(path)
    assert PASSWORD.encode() not in path.read_bytes()
    target=tmp_path/'destination';target.mkdir();r=RestoreManager(engine,target,'self');r.initialize();r.archive_password=OTHER
    with pytest.raises(RestoreError,match='Enter the original archive encryption password'):r.ingest(path,name)
    with pytest.raises(RestoreError,match='incorrect archive password'):r.ingest(path,name,OTHER)
    assert not r.list()['imports'] and not list(r.uploads.iterdir())
    imp=r.ingest(path,name,PASSWORD)
    assert imp['encrypted'] and imp['archive_sha256']==j['sha256']
    assert (r.import_path(imp['id'])/'container.json').is_file()

@pytest.mark.parametrize('kind',['container','project'])
def test_encrypted_remote_roundtrip(tmp_path,kind):
    m,b,r,repo,sid=setup(tmp_path,kind)
    b.archive_password=PASSWORD
    j=backup(b,kind,m.metadata(sid));m.tick()
    assert b._read(j['id'])['remote_status']=='completed'
    assert set(repo.objects)=={j['filename']}
    assert repo.objects[j['filename']].startswith(b'CBUFILE\x01')
    assert repo.objects[j['filename']]==b.download(j['id'])[0].read_bytes()
    dr=tmp_path/'other';dr.mkdir()
    other,_,restore,_,other_sid=setup(dr,kind,repo)
    restore.archive_password=OTHER
    other.queue_import(other_sid,j['id'],PASSWORD)
    assert PASSWORD not in other.path.read_text()
    other.tick()
    assert other.listing()['imports'][0]['status']=='completed'
    assert restore.list()['imports'][0]['encrypted']
    assert not other.import_passwords

@pytest.mark.parametrize('kind',['container','project'])
def test_optional_custom_password_and_named_single_file(tmp_path,kind):
    from cbu.archive_file import read_header
    from cbu import projects
    m,b,r,repo,sid=setup(tmp_path,kind)
    b.archive_password=PASSWORD
    r.archive_password=PASSWORD
    custom='example-custom-archive-password-9876'
    if kind=='project':
        projects.start_backup(b,'demo',True,schedule=m.metadata(sid),archive_password=custom)
    else:
        b.start('test-source','consistent',True,schedule=m.metadata(sid),archive_password=custom)
    j=wait(b);assert j['status']=='completed',j
    path,name=b.download(j['id'])
    assert path.name==name==j['filename'] and custom not in b._path(j['id']).read_text()
    with path.open('rb') as f:header,offset=read_header(f)
    assert header['filename']==name and header['size']+offset==path.stat().st_size
    with pytest.raises(RestoreError,match='Enter the original'):r.ingest(path,name)
    with pytest.raises(RestoreError,match='incorrect archive password'):r.ingest(path,name,PASSWORD)
    result=r.ingest(path,name,custom);assert result['encrypted']
    assert custom not in str(r.list())
    m.tick();assert b._read(j['id'])['remote_status']=='completed'
    assert list(repo.objects)==[name]
    assert repo.objects[name]==path.read_bytes()
    # Both default and explicitly custom password are never auto-selected.
    m.queue_import(sid,j['id']);m.tick()
    assert m.listing()['imports'][0]['status']=='failed'
    m.queue_import(sid,j['id'],custom);m.tick()
    assert m.listing()['imports'][0]['status']=='completed'
    assert not m.import_passwords
    # Incomplete and modified archives cannot import.
    data=repo.objects[name];repo.objects[name]=data[:-1]
    assert not m.list_archives(sid)['items']
    repo.objects[name]=data[:-1]+bytes([data[-1]^1])
    m.queue_import(sid,j['id'],custom);m.tick()
    assert m.listing()['imports'][0]['status']=='failed'
    repo.objects[name]=data
    m.delete_archive(sid,j['id'],True);assert not repo.objects
    b.delete(j['id']);assert not path.exists()

def test_old_encrypted_format_remains_importable_with_manual_password(tmp_path):
    e=Engine(tmp_path);b=BackupManager(e,tmp_path/'backup','self');b.initialize()
    b.start('test-source','consistent',True);old=wait(b)
    path,name=b.download(old['id']);legacy=tmp_path/'legacy.cbu'
    legacy.write_bytes(encode(path.read_bytes(),PASSWORD))
    r=RestoreManager(e,tmp_path,'self');r.initialize();r.archive_password=PASSWORD
    with pytest.raises(RestoreError,match='Enter the original'):r.ingest(legacy,name)
    assert r.ingest(legacy,name,PASSWORD)['encrypted']

def test_prepare_restore_verifies_password_without_exposing_verifier(tmp_path,monkeypatch):
    from urllib.parse import quote
    from fastapi.testclient import TestClient
    from cbu.auth import AuthStore
    from cbu.main import create_app
    from cbu.backup import write_json
    from cbu.restore_archive import read_json
    from test_restore import Engine as RestoreEngine,make_archive

    root=tmp_path;engine=RestoreEngine(root)
    b=BackupManager(engine,root/'backups','self');r=RestoreManager(engine,root,'self')
    store=AuthStore(root/'cbu.db');monkeypatch.setenv('CBU_ADMIN_PASSWORD','secure-test-password')
    archive=root/'test.cbu';make_archive(archive)
    encrypted=encode(archive.read_bytes(),PASSWORD)
    with TestClient(create_app(engine,store,root/'static',b,r)) as client:
        csrf={'X-CBU-Request':'1'}
        assert client.post('/api/restores/imports/'+'a'*32+'/verify-password',json={'archive_password':PASSWORD},headers=csrf).status_code==401
        assert client.post('/api/auth/login',json={'username':'admin','password':'secure-test-password'},headers=csrf).status_code==200
        headers={**csrf,'Content-Type':'application/octet-stream','X-CBU-Archive-Password':quote(OTHER,safe='')}
        wrong=client.post('/api/restores/imports?filename=test.cbu',content=encrypted,headers=headers)
        assert wrong.status_code==409 and 'incorrect archive password' in wrong.json()['detail']
        assert not r.list()['imports']
        headers['X-CBU-Archive-Password']=quote(PASSWORD,safe='')
        imported=client.post('/api/restores/imports?filename=test.cbu',content=encrypted,headers=headers)
        assert imported.status_code==201
        imp=imported.json();iid=imp['id'];assert imp['password_check_available']
        target=r.import_path(iid);proof=target/'archive-password-verifier.json'
        verifier=read_json(proof)['verifier']
        assert proof.stat().st_mode&0o777==0o600 and verifier.startswith('$argon2id$')
        assert PASSWORD not in proof.read_text()
        assert verifier not in imported.text and verifier not in client.get('/api/restores').text
        url='/api/restores/imports/'+iid+'/verify-password'
        assert client.post(url,json={'archive_password':PASSWORD}).status_code==403
        assert client.post(url,headers=csrf,json={'archive_password':''}).status_code==409
        wrong=client.post(url,headers=csrf,json={'archive_password':OTHER})
        assert wrong.status_code==409 and wrong.json()['detail']=='Incorrect archive password.'
        assert OTHER not in wrong.text
        assert client.post(url,headers=csrf,json={'archive_password':PASSWORD}).json()=={'status':'ok'}
        # The confirmation does not change the existing plan API contract.
        assert client.get('/api/restores/imports/'+iid+'/plan').status_code==200
        # Older verified imports remain accessible; there was no saved verifier.
        record=read_json(target/'import.json');record.pop('password_check_available')
        write_json(target/'import.json',record);proof.unlink()
        assert client.post(url,headers=csrf,json={'archive_password':PASSWORD}).status_code==409
        assert client.get('/api/restores/imports/'+iid+'/plan').status_code==200
        assert PASSWORD not in client.get('/api/restores').text

        legacy=client.post('/api/restores/imports?filename=legacy.cbu',content=archive.read_bytes(),headers={**csrf,'Content-Type':'application/octet-stream'})
        assert legacy.status_code==201 and not legacy.json()['password_check_available']
        assert not (r.import_path(legacy.json()['id'])/'archive-password-verifier.json').exists()
