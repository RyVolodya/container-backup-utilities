import contextlib
import hashlib
import io
import json
import threading
from pathlib import Path
import pytest
from cbu.backup import BackupManager, BackupError
from cbu.restore import RestoreManager
from cbu.remotes import RemoteManager
from cbu.remote_storage import RemoteError, validated, public, read_marker, catalog, verify_stream, NFSRepository, SFTPRepository, SMBRepository, S3Repository, discover_sftp_host_key
from cbu.schedules import ScheduleManager
from cbu import projects
from test_backup import Engine, wait
from test_projects import SourceEngine
from test_schedules import Clock, ContainerEngine, options

class Repo:
    """Deterministic repository fixture for remote-copy protocol contract."""
    def __init__(self):self.objects={};self.corrupt=False;self.fail=False
    def list(self):return list(self.objects)
    def exists(self,k):return k in self.objects
    def put_file(self,key,path,callback):
        if self.fail:raise RemoteError('Simulated network failure')
        data=path.read_bytes();callback(len(data));self.objects[key]=(bytes([data[0]^1])+data[1:]) if self.corrupt else data
    def put_marker(self,key,data):self.objects[key]=data
    def open_read(self,key):
        if key not in self.objects:raise RemoteError('Object not found.')
        return io.BytesIO(self.objects[key])
    def remove(self,key):del self.objects[key]
    def space(self):return None

def setup(tmp_path,kind='container',repo=None):
    b=BackupManager((ContainerEngine if kind=='container' else SourceEngine)(tmp_path),tmp_path/'backups','self');b.initialize()
    r=RestoreManager(b.engine,tmp_path,'self');r.initialize()
    repo=repo or Repo()
    @contextlib.contextmanager
    def connector(cfg):yield repo
    guard=threading.Lock()
    m=RemoteManager(b,r,guard,tmp_path,connector=connector);m.initialize(False)
    p=m.create({'kind':'s3','name':'NAS','bucket':'backup-bucket','region':'us-east-1','access_key':'test-access','secret_key':'test-secret'})
    return m,b,r,repo,p['id']

def backup(b,kind,meta=None):
    if kind=='container':b.start('test-source','consistent',True,schedule=meta)
    else:projects.start_backup(b,'demo',True,schedule=meta)
    j=wait(b);assert j['status']=='completed',j
    return j

@pytest.mark.parametrize('kind',['container','project'])
def test_copy_import_and_delete(tmp_path,kind):
    m,b,r,repo,sid=setup(tmp_path,kind)
    j=backup(b,kind,m.metadata(sid))
    with pytest.raises(BackupError,match='remote copy'):b.delete(j['id'])
    assert m.test(sid)['status']=='ok' and not repo.objects
    m.tick()
    j=b.public(b._read(j['id']));assert j['remote_status']=='completed',j
    assert b.download(j['id'])[0].is_file()
    listing=m.list_archives(sid);assert len(listing['items'])==1
    a=listing['items'][0];assert a['sha256']==j['sha256'] and a['kind']==kind
    # On a DIFFERENT CBU installation, using only the shared remote repository.
    other_dir=tmp_path/'destination';other_dir.mkdir()
    other,_,restores,_,other_sid=setup(other_dir,kind,repo)
    assert other.list_archives(other_sid)['items'][0]['id']==j['id']
    run=other.queue_import(other_sid,j['id'])
    with pytest.raises(RemoteError,match='queued remote import'):other.delete_archive(other_sid,j['id'],True)
    other.tick()
    result=other.listing()['imports'][0]
    assert result['status']=='completed',result
    assert restores.list()['imports'][0]['kind']==kind
    assert restores.list()['imports'][0]['archive_sha256']==j['sha256']
    assert result['import_id']==restores.list()['imports'][0]['id']
    with pytest.raises(RemoteError,match='Confirm'):m.delete_archive(sid,j['id'],False)
    m.delete_archive(sid,j['id'],True)
    assert not repo.objects and b.download(j['id'])[0].is_file()

def test_verification_failure_retry_and_restart(tmp_path):
    m,b,r,repo,sid=setup(tmp_path)
    j=backup(b,'container',m.metadata(sid));repo.corrupt=True
    m.tick();current=b._read(j['id'])
    assert current['remote_status']=='failed' and 'verification failed' in current['remote_error']
    assert b.download(j['id'])[0].is_file() and not repo.objects
    repo.corrupt=False;m.queue_upload(j['id'],sid);m.tick()
    assert b._read(j['id'])['remote_status']=='completed'
    # Simulate restart after a legacy marker commit, but before recording success.
    marker_key='cbu-'+j['id']+'.json';old_marker=json.loads(repo.objects[marker_key]);old_marker.pop('encrypted',None);repo.objects[marker_key]=json.dumps(old_marker).encode()
    j=b._read(j['id']);j['remote_status']='running';b._write(j)
    restarted=RemoteManager(b,r,m.import_guard,tmp_path,connector=m.connector);restarted.initialize(False)
    restarted.tick();assert b._read(j['id'])['remote_status']=='completed'
    # A tampered remote object fails verification before restore staging.
    repo.objects['cbu-'+j['id']+'.cbu']+=b'corrupt'
    restarted.queue_import(sid,j['id']);restarted.tick()
    assert restarted.listing()['imports'][0]['status']=='failed'
    assert not r.list()['imports']

@pytest.mark.parametrize('encrypted',[False,True])
def test_scheduled_remote_retention_and_failed_copy(tmp_path,encrypted):
    m,b,r,repo,sid=setup(tmp_path)
    if encrypted:b.archive_password='fixture-scheduled-archive-password'
    clock=Clock();s=ScheduleManager(b.engine,b,r,threading.Lock(),m.import_guard,tmp_path,clock=clock,remotes=m)
    s.initialize(False);schedule=s.create(options(enabled=False,remote_storage_id=sid,keep=1))
    manual=backup(b,'container',m.metadata(sid));m.tick()
    def run():
        s.run_now(schedule['id'],True);s.tick();j=wait(b)
        s.tick();assert s.listing()['runs'][0]['status']=='running'
        m.tick();s.tick()
        return j
    first=run();assert s.listing()['runs'][0]['status']=='completed'
    failed=None
    repo.fail=True;failed=run()
    assert s.listing()['runs'][0]['status']=='failed'
    assert b.download(first['id'])[0].is_file() and b.download(failed['id'])[0].is_file()
    repo.fail=False;second=run()
    assert s.listing()['runs'][0]['status']=='completed'
    assert {a['id'] for a in m.list_archives(sid)['items']}=={manual['id'],second['id']}
    assert {j['id'] for j in b.list()['items']}=={manual['id'],failed['id'],second['id']}

@pytest.mark.parametrize('encrypted',[False,True])
def test_other_installation_never_pruned(tmp_path,encrypted):
    m,b,r,repo,sid=setup(tmp_path)
    if encrypted:b.archive_password='fixture-scheduled-archive-password'
    schedule_id='a'*32
    j=backup(b,'container',m.metadata(sid,1)|{'schedule_id':schedule_id,'schedule_run_id':'b'*32});m.tick()
    otherdir=tmp_path/'other';otherdir.mkdir()
    other,ob,_,_,other_sid=setup(otherdir,repo=repo)
    if encrypted:ob.archive_password='another-fixture-archive-password'
    k=backup(ob,'container',other.metadata(other_sid,1)|{'schedule_id':schedule_id,'schedule_run_id':'c'*32})
    other.tick()
    assert {a['id'] for a in other.list_archives(other_sid)['items']}=={j['id'],k['id']}

def test_invalid_configs_and_secret_redaction(tmp_path):
    fingerprint='SHA256:'+'A'*43
    sftp=validated({'kind':'sftp','name':'SSH','host':'192.168.1.2','username':'backup','password':'secret','folder':'/archives','fingerprint':fingerprint})
    assert sftp['port']==22 and 'password' not in public(sftp)
    smb=validated({'kind':'smb','name':'SMB','host':'nas.local','username':'domain\\user','password':'secret','share':'backups'})
    assert smb['port']==445 and smb['encrypt']
    assert validated({'kind':'nfs','name':'NFS','folder':'nas/archives'})['folder']=='nas/archives'
    for c in [
        {'kind':'sftp','name':'SSH','host':'a','username':'u','password':'x','folder':'/archives','fingerprint':'unverified'},
        {'kind':'nfs','name':'NFS','folder':'../etc'},
        {'kind':'s3','name':'S3','bucket':'my-bucket','endpoint':'http://nas','access_key':'x','secret_key':'y'},
        {'kind':'smb','name':'SMB','host':'a','username':'u','password':'x','share':'../bad'},
    ]:
        with pytest.raises(RemoteError):validated(c)
    m,b,r,repo,sid=setup(tmp_path)
    assert 'test-secret' not in str(m.listing())
    assert m.path.stat().st_mode&0o777==0o600
    with pytest.raises(RemoteError,match='location'):m.update(sid,{'kind':'s3','name':'S3','bucket':'other-bucket','region':'us-east-1'})
    with pytest.raises(RemoteError):m.queue_import(sid,'../../etc/passwd')

def test_missing_or_untrusted_marker(tmp_path):
    m,b,r,repo,sid=setup(tmp_path)
    j=backup(b,'container',m.metadata(sid));m.tick()
    key='cbu-'+j['id']+'.json';marker=json.loads(repo.objects[key]);marker['object']='../../etc/passwd'
    repo.objects[key]=json.dumps(marker).encode()
    listing=m.list_archives(sid);assert listing['invalid']==1 and listing['items']==[]
    m.queue_import(sid,j['id']);m.tick()
    assert m.listing()['imports'][0]['status']=='failed'

def test_sftp_host_key_pin(monkeypatch):
    import paramiko,base64
    key=paramiko.RSAKey.generate(1024)
    fp='SHA256:'+base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')
    class Channel:
        def settimeout(self,t):assert t==60
    class SFTP:
        def get_channel(self):return Channel()
        def stat(self,path):
            import stat
            return type('Stat',(),{'st_mode':stat.S_IFDIR})()
    class SSH:
        def set_missing_host_key_policy(self,p):self.policy=p
        def connect(self,hostname,**kwargs):
            assert not kwargs['allow_agent'] and not kwargs['look_for_keys']
            assert kwargs['pkey'] is None and kwargs['password']=='x'
            self.policy.missing_host_key(self,hostname,key)
        def open_sftp(self):return SFTP()
        def close(self):pass
    monkeypatch.setattr(paramiko,'SSHClient',SSH)
    c=validated({'kind':'sftp','name':'SSH','host':'nas','username':'u','password':'x','fingerprint':fp,'folder':'/backups'})
    SFTPRepository(c).close()
    with pytest.raises(RemoteError,match='fingerprint'):SFTPRepository(c|{'fingerprint':'SHA256:'+'A'*43})

def fake_smb_session(dialect=0x0311,encrypted=True,signing=False,key=b'fixture-key'):
    from types import SimpleNamespace
    return SimpleNamespace(connection=SimpleNamespace(dialect=dialect),session_key=key,
                           encrypt_data=encrypted,signing_required=signing)


def test_smb_signing_and_encryption(monkeypatch):
    import smbclient
    calls=[]
    def register(host,**kwargs):
        calls.append((host,kwargs));return fake_smb_session()
    def listing(path,**kwargs):
        calls.append((path,kwargs));return []
    monkeypatch.setattr(smbclient,'register_session',register)
    monkeypatch.setattr(smbclient,'listdir',listing)
    c=validated({'kind':'smb','name':'SMB','host':'nas','username':'u','password':'pw','share':'backups','folder':'cbu'})
    repo=SMBRepository(c);repo.list();repo.close()
    assert calls[0][0]=='nas'
    assert calls[1][0]==chr(92)*2+'nas'+chr(92)+'backups'+chr(92)+'cbu'
    assert calls[0][1]['require_signing'] and calls[0][1]['encrypt'] and calls[0][1]['auth_protocol']=='ntlm'
    assert repo.connection_info()=={'dialect':'3.1.1','session_encrypted':True,'signing_required':False}


def test_smb_missing_file_and_path_fallback(monkeypatch):
    import smbclient
    from smbprotocol.exceptions import SMBOSError
    from smbprotocol.header import NtStatus
    monkeypatch.setattr(smbclient,'register_session',lambda *args,**kwargs:fake_smb_session())
    monkeypatch.setattr(smbclient,'listdir',lambda *args,**kwargs:[])
    c=validated({'kind':'smb','name':'SMB','host':'nas','username':'u','password':'pw','share':'backups/','folder':'/'})
    assert c['share']=='backups' and c['folder']==''
    repo=SMBRepository(c);obj='cbu-'+'a'*32+'.cbu'
    def error_with(status):
        def fail(path,**kwargs):raise SMBOSError(status,path)
        return fail
    monkeypatch.setattr(smbclient,'stat',error_with(NtStatus.STATUS_OBJECT_NAME_NOT_FOUND))
    assert repo.exists(obj) is False
    monkeypatch.setattr(smbclient,'stat',error_with(NtStatus.STATUS_OBJECT_PATH_NOT_FOUND))
    assert repo.exists(obj) is False
    monkeypatch.setattr(smbclient,'stat',error_with(NtStatus.STATUS_NOT_SUPPORTED))
    monkeypatch.setattr(smbclient,'listdir',lambda *args,**kwargs:[obj.upper()])
    assert repo.exists(obj) is True
    monkeypatch.setattr(smbclient,'stat',error_with(NtStatus.STATUS_ACCESS_DENIED))
    with pytest.raises(RemoteError,match='Access denied.*0xC0000022'):repo.exists(obj)
    monkeypatch.setattr(smbclient,'stat',error_with(NtStatus.STATUS_BAD_NETWORK_NAME))
    with pytest.raises(RemoteError,match='Share not found'):repo.exists(obj)
    repo.close()


def test_smb_compatibility_dialect_and_server_encryption(monkeypatch):
    import smbclient
    import smbprotocol.connection
    calls=[]
    class Connection:
        def __init__(self,guid,server,port,require_signing=True):
            self.server=server;self.port=port;self.sign= require_signing
        def connect(self,*,dialect,timeout):calls.append(('connect',dialect,self.sign))
        def disconnect(self,**kwargs):pass
    monkeypatch.setattr(smbprotocol.connection,'Connection',Connection)
    def reg(host,**kwargs):
        calls.append(('register',kwargs))
        assert kwargs['connection_cache']['nas:445'].server=='nas'
        return fake_smb_session(dialect=0x0210,encrypted=False,signing=False)
    monkeypatch.setattr(smbclient,'register_session',reg)
    c=validated({'kind':'smb','name':'RouterOS','host':'nas','username':'u','password':'pw','share':'backup',
                 'encrypt':False,'require_signing':False,'smb_dialect':'2.1'})
    repo=SMBRepository(c)
    assert calls[0]==('connect',0x0210,False)
    assert calls[1][1]['encrypt'] is None and calls[1][1]['require_signing'] is False
    assert repo.connection_info()['dialect']=='2.1'
    repo.close()
    with pytest.raises(RemoteError,match='does not support encryption'):
        validated(c|{'encrypt':True})
    # Auto mode must honor server-required encryption (None instead of False).
    monkeypatch.setattr(smbclient,'register_session',lambda *a,**kw:fake_smb_session(encrypted=True))
    auto=SMBRepository(c|{'smb_dialect':'auto','require_signing':True})
    assert auto.args['encrypt'] is None and auto.connection_info()['session_encrypted']
    auto.close()


def test_smb_specific_diagnostics_and_guest_rejection(monkeypatch):
    import smbclient
    from smbprotocol.exceptions import SMBException,SMBAuthenticationError
    c=validated({'kind':'smb','name':'RouterOS','host':'nas','username':'u','password':'secret-fixture','share':'backup'})
    def fail(exception):
        def bad(*a,**kw):raise exception
        return bad
    for error,expected in [
        (SMBException('SMB encryption is required but the connection does not support it'),'cannot use required encryption'),
        (SMBException('signature verification failed secret-fixture'),'signing negotiation'),
        (SMBAuthenticationError('bad login secret-fixture'),'Authentication rejected'),
        (TimeoutError('timed out'),'Cannot reach the SMB service'),
        (SMBException('arbitrary credentials secret-fixture'),'protocol error')
    ]:
        monkeypatch.setattr(smbclient,'register_session',fail(error))
        with pytest.raises(RemoteError,match=expected) as caught:SMBRepository(c)
        assert 'secret-fixture' not in str(caught.value)
    monkeypatch.setattr(smbclient,'register_session',lambda *args,**kw:fake_smb_session(key=None))
    with pytest.raises(RemoteError,match='guest or anonymous'):SMBRepository(c|{'encrypt':False,'require_signing':False})

def test_s3_client_tls_and_prefix(monkeypatch):
    import boto3
    received={}
    class Fake:
        def close(self):pass
    def client(service,**kw):received.update(kw);return Fake()
    monkeypatch.setattr(boto3,'client',client)
    c=validated({'kind':'s3','name':'S3','bucket':'my-bucket','endpoint':'https://minio.example.com:9000',
                 'folder':'backup/cbu','access_key':'my-access','secret_key':'my-secret'})
    repo=S3Repository(c)
    assert received['endpoint_url']=='https://minio.example.com:9000'
    assert received.get('verify',True) is True
    assert received['config'].s3['addressing_style']=='path'
    assert repo.path('cbu-'+'a'*32+'.cbu')=='backup/cbu/cbu-'+'a'*32+'.cbu'
    repo.close()

def test_nfs_mount_detection():
    with pytest.raises(RemoteError,match='mounted NFS'):NFSRepository({'folder':'nonexistent-test-nfs-dir'})


def test_copy_existing_local_archive(tmp_path):
    m,b,r,repo,sid=setup(tmp_path)
    j=backup(b,'container')
    assert not j.get('remote_storage_id')
    m.queue_upload(j['id'],sid);m.tick()
    assert b._read(j['id'])['remote_status']=='completed'
    assert m.list_archives(sid)['items'][0]['id']==j['id']


def test_sftp_real_protocol_roundtrip(tmp_path):
    """In-process SSH/SFTP server; skip only if socket binding is prohibited."""
    import base64
    import errno
    import os
    import socket
    import time
    import paramiko
    root=tmp_path/'remote-files';root.mkdir()
    listener=None
    try:
        listener=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        listener.bind(('127.0.0.1',0));listener.listen(3);listener.settimeout(.2)
    except OSError as exc:
        if listener is not None:listener.close()
        if exc.errno in (errno.EACCES,errno.EPERM,errno.EAFNOSUPPORT,errno.EPROTONOSUPPORT):
            pytest.skip('Execution environment forbids TCP loopback sockets')
        raise
    hostkey=paramiko.RSAKey.generate(2048)
    userkey=paramiko.RSAKey.generate(2048)
    port=listener.getsockname()[1]
    errors=[];auth_attempts=[]
    class Auth(paramiko.ServerInterface):
        def get_allowed_auths(self,username):return 'password,publickey'
        def check_auth_password(self,username,password):
            auth_attempts.append('password')
            return paramiko.AUTH_SUCCESSFUL if (username,password)==('backup','fixture-password') else paramiko.AUTH_FAILED
        def check_auth_publickey(self,username,key):
            auth_attempts.append('key')
            return paramiko.AUTH_SUCCESSFUL if username=='backup' and key==userkey else paramiko.AUTH_FAILED
        def check_channel_request(self,kind,chanid):
            return paramiko.OPEN_SUCCEEDED if kind=='session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED
    class Files(paramiko.SFTPServerInterface):
        def local(self,path):
            p=(root/path.lstrip('/')).resolve()
            if not p.is_relative_to(root):raise PermissionError()
            return p
        def list_folder(self,path):
            try:
                out=[]
                for p in self.local(path).iterdir():
                    a=paramiko.SFTPAttributes.from_stat(p.stat());a.filename=p.name;out.append(a)
                return out
            except OSError as e:return paramiko.SFTPServer.convert_errno(e.errno)
        def stat(self,path):
            try:return paramiko.SFTPAttributes.from_stat(self.local(path).stat())
            except OSError as e:return paramiko.SFTPServer.convert_errno(e.errno)
        lstat=stat
        def open(self,path,flags,attr):
            try:
                fd=os.open(self.local(path),flags,0o600)
                handle=paramiko.SFTPHandle(flags)
                f=os.fdopen(fd,'r+b' if flags&os.O_RDWR else 'wb' if flags&os.O_WRONLY else 'rb')
                handle.readfile=f;handle.writefile=f;return handle
            except OSError as e:return paramiko.SFTPServer.convert_errno(e.errno)
        def rename(self,old,new):
            try:os.rename(self.local(old),self.local(new));return paramiko.SFTP_OK
            except OSError as e:return paramiko.SFTPServer.convert_errno(e.errno)
        def remove(self,path):
            try:self.local(path).unlink();return paramiko.SFTP_OK
            except OSError as e:return paramiko.SFTPServer.convert_errno(e.errno)
    stop=threading.Event()
    def serve():
        try:
            for _ in range(3):
                deadline=time.monotonic()+30
                while not stop.is_set():
                    try:
                        conn,_=listener.accept()
                        break
                    except socket.timeout:
                        if time.monotonic()>=deadline:raise TimeoutError('SFTP fixture did not receive the next connection.')
                else:return
                with conn:
                    transport=paramiko.Transport(conn)
                    try:
                        transport.add_server_key(hostkey)
                        transport.set_subsystem_handler('sftp',paramiko.SFTPServer,Files)
                        # Discovery intentionally closes immediately after key exchange.
                        # Synchronous start_server() can raise EOFError if the client
                        # disconnects before its polling loop observes negotiation
                        # completion. That must not shut down the listening socket
                        # needed by the password and private-key sessions.
                        negotiated=threading.Event()
                        transport.start_server(event=negotiated,server=Auth())
                        deadline=time.monotonic()+20
                        while not negotiated.wait(.1):
                            if stop.is_set():return
                            if time.monotonic()>=deadline:raise TimeoutError('SFTP fixture handshake timed out.')
                        deadline=time.monotonic()+120
                        while transport.is_active():
                            if stop.wait(.05):return
                            if time.monotonic()>=deadline:raise TimeoutError('SFTP fixture session did not close.')
                        # Clients may close the TCP socket immediately after a
                        # successful exchange (EOF/reset is normal). The client
                        # assertions below still require successful fingerprint
                        # discovery, both auth methods, and actual SFTP file I/O.
                        exc=transport.get_exception()
                        if exc is not None and not isinstance(exc,(EOFError,ConnectionResetError,ConnectionAbortedError)):
                            raise exc
                    finally:transport.close()
        except Exception as exc:
            if not stop.is_set():errors.append(exc)
        finally:listener.close()
    thread=threading.Thread(target=serve,daemon=True);thread.start()
    try:
        fp='SHA256:'+base64.b64encode(hashlib.sha256(hostkey.asbytes()).digest()).decode().rstrip('=')
        candidate=discover_sftp_host_key('127.0.0.1',port)
        assert candidate=={'host':'127.0.0.1','port':port,'fingerprint':fp,'algorithm':'ssh-rsa'}
        assert auth_attempts==[], 'host key discovery must never authenticate'
        c=validated({'kind':'sftp','name':'SFTP','host':'127.0.0.1','port':port,'username':'backup','password':'fixture-password','fingerprint':fp,'folder':'/','sftp_auth':'password'})
        assert c['private_key']=='' and c['sftp_auth']=='password'
        def roundtrip(config):
            repo=SFTPRepository(config)
            try:
                p=tmp_path/'fixture';p.write_bytes(b'archive contents')
                obj='cbu-'+'a'*32+'.cbu'
                assert not repo.exists(obj)
                repo.put_file(obj,p,lambda n:None)
                assert obj in repo.list()
                with repo.open_read(obj) as f:assert f.read()==p.read_bytes()
                repo.remove(obj)
                assert not repo.exists(obj)
            finally:repo.close()
        roundtrip(c)
        assert auth_attempts==['password']
        pem=io.StringIO();userkey.write_private_key(pem,password='key-passphrase')
        key_config=validated(c|{'sftp_auth':'key','private_key':pem.getvalue(),'passphrase':'key-passphrase'})
        assert not key_config['password']
        roundtrip(key_config)
        thread.join(10)
        assert not thread.is_alive(), 'SFTP fixture did not finish all three connections'
        assert not errors, repr(errors)
        assert auth_attempts==['password','key']
    finally:
        stop.set()
        listener.close()
        thread.join(5)
        assert not thread.is_alive(), 'SFTP fixture thread did not terminate'


def test_nfs_file_operations_and_unmount_guard(tmp_path,monkeypatch):
    import cbu.remote_storage as module
    root=tmp_path/'mounts';folder=root/'nas';folder.mkdir(parents=True)
    monkeypatch.setattr(module,'NFS_ROOT',root)
    fstype=['nfs4']
    monkeypatch.setattr(module,'mount_type',lambda p:fstype[0])
    repo=NFSRepository({'folder':'nas'})
    source=tmp_path/'archive';source.write_bytes(b'fixture')
    obj='cbu-'+'1'*32+'.cbu'
    repo.put_file(obj,source,lambda n:None)
    assert repo.exists(obj) and obj in repo.list()
    with repo.open_read(obj) as f:assert f.read()==b'fixture'
    fstype[0]='ext4'
    with pytest.raises(RemoteError,match='no longer available'):repo.remove(obj)
    assert (folder/obj).exists()
    fstype[0]='nfs4';repo.remove(obj)
    assert not repo.exists(obj)


def test_s3_real_sdk_operations():
    from botocore.stub import Stubber
    from botocore.response import StreamingBody
    c=validated({'kind':'s3','name':'S3','bucket':'test-bucket','endpoint':'https://s3.example.com',
                 'folder':'archives','access_key':'fixture-access','secret_key':'fixture-secret'})
    repo=S3Repository(c)
    obj='cbu-'+'a'*32+'.cbu';key='archives/'+obj
    with Stubber(repo.client) as stub:
        stub.add_response('list_objects_v2',{'Contents':[{'Key':key}],'IsTruncated':False},
                          {'Bucket':'test-bucket','Prefix':'archives/','Delimiter':'/'})
        stub.add_response('head_object',{'ContentLength':3},{'Bucket':'test-bucket','Key':key})
        stub.add_response('get_object',{'Body':StreamingBody(io.BytesIO(b'abc'),3)},
                          {'Bucket':'test-bucket','Key':key})
        stub.add_response('put_object',{},None)
        stub.add_response('delete_object',{}, {'Bucket':'test-bucket','Key':key})
        assert repo.list()==[obj] and repo.exists(obj)
        with repo.open_read(obj) as f:assert f.read()==b'abc'
        repo.put_marker('cbu-'+'a'*32+'.json',b'{}')
        repo.remove(obj)
        stub.assert_no_pending_responses()
    repo.close()


def test_smb_real_protocol_roundtrip(tmp_path):
    """Exercise the actual SMB2 client against an independent loopback SMB server."""
    pytest.importorskip('impacket')
    import socket,subprocess,sys,select
    from cbu.remote_storage import repository
    root=tmp_path/'remote';root.mkdir()
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as listener:
            listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
    except OSError:pytest.skip('Execution environment forbids TCP loopback sockets')
    server_code="""
from impacket.smbserver import SimpleSMBServer
from impacket.ntlm import compute_lmhash,compute_nthash
import sys
s=SimpleSMBServer(listenAddress='127.0.0.1',listenPort=int(sys.argv[1]))
s.addShare('backup',sys.argv[2],'CBU test',readOnly='no')
s.addCredential('fixture',0,compute_lmhash('fixture-password'),compute_nthash('fixture-password'))
s.setSMB2Support(True)
print('READY',flush=True)
s.start()
"""
    server=subprocess.Popen([sys.executable,'-u','-c',server_code,str(port),str(root)],
                            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
    try:
        assert select.select([server.stdout],[],[],10)[0], 'SMB server did not start'
        assert server.stdout.readline().strip()=='READY'
        # Use the same real adapters as the application; the fixture server
        # implements SMB2.0.2 and requires no forced encryption/signing.
        c=validated({'kind':'smb','name':'SMB','host':'127.0.0.1','port':port,'username':'fixture','password':'fixture-password',
                     'share':'backup/','folder':'/','encrypt':False,'require_signing':False})
        with repository(c) as repo:
            assert repo.connection_info()['dialect'].startswith('2.')
            key='cbu-'+'a'*32+'.cbu'
            source=tmp_path/'archive';source.write_bytes(b'test archive bytes')
            assert not repo.exists(key)
            repo.put_file(key,source,lambda n:None)
            with repo.open_read(key) as f:assert f.read()==source.read_bytes()
            assert repo.exists(key) and key in repo.list()
            repo.remove(key);assert not repo.exists(key)
        # Full CBU archive upload/catalog/import flow using that repository.
        local=tmp_path/'local';local.mkdir()
        manager,b,r,_,_=setup(local)
        manager.connector=repository
        b.archive_password="smb-fixture-archive-password"
        profile=manager.create(c);sid=profile['id']
        info=manager.test(sid)
        assert info['status']=='ok' and info['smb']['dialect'].startswith('2.')
        j=backup(b,'container',manager.metadata(sid))
        manager.tick()
        assert b._read(j['id'])['remote_status']=='completed',b._read(j['id'])
        assert manager.list_archives(sid)['items'][0]['filename']==j['filename']
        assert [f.name for f in root.iterdir()]==[j['filename']]
        manager.queue_import(sid,j['id'],b.archive_password);manager.tick()
        assert manager.listing()['imports'][0]['status']=='completed',manager.listing()
        manager.delete_archive(sid,j['id'],True)
        assert not manager.list_archives(sid)['items']
    finally:
        server.terminate()
        try:server.wait(timeout=3)
        except subprocess.TimeoutExpired:server.kill();server.wait()
        server.stdout.close()


def test_sftp_explicit_auth_methods_and_legacy_profiles():
    base={'kind':'sftp','name':'SSH','host':'nas','username':'user','folder':'/','fingerprint':'SHA256:'+'A'*43}
    password=validated(base|{'sftp_auth':'password','password':'secret-password','private_key':'ignored-private-key','passphrase':'ignored'})
    assert password['sftp_auth']=='password' and password['password']=='secret-password'
    assert password['private_key']=='' and password['passphrase']==''
    assert public(password)['password_configured'] and not public(password)['private_key_configured']
    assert 'secret-password' not in str(public(password))
    key=validated(base|{'sftp_auth':'key','private_key':'private-fixture','password':'ignored','passphrase':'fixture-passphrase'})
    assert key['sftp_auth']=='key' and key['private_key']=='private-fixture' and key['password']==''
    assert public(key)['private_key_configured'] and 'private-fixture' not in str(public(key))
    # Editing one credential mode must not accidentally use the other mode.
    with pytest.raises(RemoteError,match='password is required'):
        validated(base|{'sftp_auth':'password'},key)
    with pytest.raises(RemoteError,match='private key is required'):
        validated(base|{'sftp_auth':'key'},password)
    switched=validated(base|{'sftp_auth':'password','password':'new-password'},key)
    assert switched['private_key']=='' and switched['passphrase']==''
    assert public({k:v for k,v in password.items() if k!='sftp_auth'})['sftp_auth']=='password'
    assert public({k:v for k,v in key.items() if k!='sftp_auth'})['sftp_auth']=='key'
    with pytest.raises(RemoteError,match='password is required'):
        validated(base|{'sftp_auth':'password','private_key':'not-used'})


def test_host_key_discovery_validation():
    with pytest.raises(RemoteError,match='server DNS name'):discover_sftp_host_key('https://example.com',22)
    with pytest.raises(RemoteError,match='Invalid SFTP port'):discover_sftp_host_key('nas',0)


def test_remote_history_deletion_preserves_archives_and_retry(tmp_path):
    m,b,r,repo,sid=setup(tmp_path)
    j=backup(b,'container',m.metadata(sid))
    with pytest.raises(RemoteError,match='Wait'):m.delete_copy_history(j['id'],True)
    repo.fail=True;m.tick()
    with pytest.raises(RemoteError,match='Confirm'):m.delete_copy_history(j['id'],False)
    m.delete_copy_history(j['id'],True)
    assert not m.listing()['uploads']
    assert b.download(j['id'])[0].is_file()
    repo.fail=False;m.queue_upload(j['id'],sid)
    assert m.listing()['uploads'][0]['remote_status']=='pending'
    m.tick()
    m.delete_copy_history(j['id'],True)
    assert not m.listing()['uploads'] and m.list_archives(sid)['items']
    assert b._read(j['id'])['remote_status']=='completed'
    run=m.queue_import(sid,j['id'])
    with pytest.raises(RemoteError,match='Wait'):m.delete_import_history(run['id'],True)
    m.tick()
    imported=m.listing()['imports'][0]
    assert imported['status']=='completed'
    with pytest.raises(RemoteError,match='Confirm'):m.delete_import_history(run['id'],False)
    m.delete_import_history(run['id'],True)
    assert not m.listing()['imports']
    restarted=RemoteManager(b,r,m.import_guard,tmp_path,connector=m.connector);restarted.initialize(False)
    assert not restarted.listing()['imports'] and not restarted.listing()['uploads']
    assert r.list()['imports'][0]['id']==imported['import_id']
    assert m.list_archives(sid)['items'][0]['id']==j['id']

def test_legacy_project_remote_copy_protection(tmp_path):
    """Pending plaintext jobs from earlier releases must not upload after upgrade."""
    from cbu.archive_crypto import is_encrypted
    m,b,r,repo,sid=setup(tmp_path,'project')
    old=backup(b,'project',m.metadata(sid))
    path,_=b.download(old['id']);original=path.read_bytes()
    b.archive_password='fixture-archive-password-1234'
    r.archive_password=b.archive_password
    m.tick()
    assert b._read(old['id'])['remote_status']=='failed'
    assert 'Encrypt copy' in b._read(old['id'])['remote_error']
    assert not repo.objects
    with pytest.raises(BackupError,match='Encrypt copy'):m.queue_upload(old['id'],sid)
    b.protect(old['id']);new=wait(b)
    assert new['status']=='completed' and new['kind']=='project' and new['filename'].endswith('.cbp')
    assert path.read_bytes()==original and is_encrypted(b.download(new['id'])[0])
    m.queue_upload(new['id'],sid);m.tick()
    assert b._read(new['id'])['remote_status']=='completed'
    listing=m.list_archives(sid)['items'];assert len(listing)==1 and listing[0]['encrypted']
    assert listing[0]['id']==new['id']
    other_dir=tmp_path/'other';other_dir.mkdir()
    other,_,restores,_,other_sid=setup(other_dir,'project',repo)
    restores.archive_password='different-target-password'
    other.queue_import(other_sid,new['id'],b.archive_password);other.tick()
    imported=other.listing()['imports'][0]
    assert imported['status']=='completed',imported
    assert restores.list()['imports'][0]['kind']=='project'
    assert restores.list()['imports'][0]['archive_sha256']==new['sha256']
    assert b.archive_password not in str(other.listing())


def test_local_failure_does_not_attempt_remote_copy(tmp_path):
    m,b,r,repo,sid=setup(tmp_path,'project')
    b.engine.fail_mount=True
    projects.start_backup(b,'demo',True,schedule=m.metadata(sid))
    j=wait(b)
    assert j['status']=='failed' and j['failed_stage'].startswith('Copying mount')
    m.tick();j=b._read(j['id'])
    assert j['remote_status']=='failed'
    assert 'not attempted because the local backup failed' in j['remote_error']
    assert j['remote_finished_at'] and not repo.objects
    assert not list(b.archives.iterdir())
