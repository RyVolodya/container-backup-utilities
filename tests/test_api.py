import pytest
from fastapi.testclient import TestClient
from cbu.main import create_app
from cbu.auth import AuthStore
from cbu.docker_api import DockerError, DockerNotFound

C = {'Id':'abc','Names':['/postgres'],'Image':'postgres:16','State':'running','Status':'Up','Created':123,'Labels':{'com.docker.compose.project':'demo'},'Ports':[{'IP':'0.0.0.0','PrivatePort':5432,'PublicPort':15432,'Type':'tcp'}],'NetworkSettings':{'Networks':{'demo':{'IPAddress':'172.20.0.2','GlobalIPv6Address':'fd00::2'}}},'Mounts':[{'Type':'volume','Name':'db','Source':'/vol/db','Destination':'/data','RW':True}]}
N = {'Id':'net','Name':'demo','Driver':'bridge','Scope':'local','EnableIPv6':True,'IPAM':{'Config':[{'Subnet':'172.20.0.0/24'},{'Subnet':'fd00::/64'}]},'Containers':{'abc':{'Name':'postgres','IPv4Address':'172.20.0.2/24'}}}
V = {'Name':'db','Driver':'local','Scope':'local','Mountpoint':'/vol/db','Options':{'password':'sensitive'}}
D = {'Id':'abc','Name':'/postgres','Image':'sha256:foo','State':{'Status':'running','Running':True},'Config':{'Image':'postgres:16','Env':['POSTGRES_PASSWORD=topsecret','TZ=Europe/Kyiv'],'Labels':{'secret':'hiddenvalue','com.docker.compose.project':'demo'},'Cmd':['--password=topsecret']},'HostConfig':{'PortBindings':{'5432/tcp':[{'HostPort':'15432'}]},'Memory':1024},'Mounts':C['Mounts'],'NetworkSettings':{'Networks':C['NetworkSettings']['Networks']}}

class FakeDocker:
    def version(self): return {'Version':'28.0','ApiVersion':'1.48'}
    def info(self): return {'Name':'test','NCPU':4,'MemTotal':1024}
    def containers(self): return [C,dict(C,Id='def',Names=['/stopped'],State='exited',Mounts=[])]
    def networks(self): return [N]
    def volumes(self): return [V], []
    def images(self): return [{'Id':'image'}]
    def inspect_container(self, resource):
        if resource != 'abc': raise DockerNotFound('Missing container')
        return D
    def inspect_network(self, resource): return N
    def inspect_volume(self, resource): return V

HEADERS={'X-CBU-Request':'1'}
PASSWORD='example-only-password'

@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.setenv('CBU_ADMIN_PASSWORD', PASSWORD)
    store=AuthStore(tmp_path/'db.sqlite3'); engine=FakeDocker()
    with TestClient(create_app(engine, store, tmp_path/'static')) as client:
        yield client, engine, store

def sign_in(client, password=PASSWORD):
    return client.post('/api/auth/login',json={'username':'admin','password':password},headers=HEADERS)

def test_requires_auth(context):
    c,_,_=context
    for endpoint in ['dashboard','containers','containers/abc','networks','networks/net','volumes','volumes/db','auth/me']:
        assert c.get('/api/'+endpoint).status_code==401
    assert c.get('/api/health').json()['version']=='1.1.10'

def test_auth_and_logout(context):
    c,_,_=context
    assert sign_in(c,'wrong').status_code==401
    r=sign_in(c); assert r.status_code==200
    assert 'HttpOnly' in r.headers['set-cookie'] and 'SameSite=strict' in r.headers['set-cookie']
    assert c.get('/api/auth/me').json()['username']=='admin'
    assert c.post('/api/auth/logout',headers=HEADERS).status_code==200
    assert c.get('/api/auth/me').status_code==401

def test_inventory_and_redaction(context):
    c,_,_=context; sign_in(c)
    d=c.get('/api/dashboard').json()
    assert d['counts']=={'containers':2,'running':1,'stopped':1,'images':1,'networks':1,'volumes':1}
    assert c.get('/api/containers').json()[0]['networks'][0]['ipv6']=='fd00::2'
    r=c.get('/api/containers/abc'); assert r.status_code==200
    assert r.json()['env_names']==['POSTGRES_PASSWORD','TZ']
    assert 'topsecret' not in r.text and 'hiddenvalue' not in r.text
    assert c.get('/api/networks/net').json()['containers'][0]['name']=='postgres'
    r=c.get('/api/volumes'); assert r.json()['items'][0]['containers']==['postgres']
    assert 'sensitive' not in r.text
    assert c.get('/api/volumes/db').json()['name']=='db'
    assert c.get('/api/containers/gone').status_code==404

def test_docker_offline(context):
    c,engine,_=context; sign_in(c)
    def fail(): raise DockerError('Cannot communicate with Docker Engine.')
    engine.info=fail
    assert c.get('/api/dashboard').status_code==503

def test_csrf_and_validation(context):
    c,_,_=context
    assert c.post('/api/auth/login',json={'username':'admin','password':PASSWORD}).status_code==403
    assert c.post('/api/auth/login',json={'username':'admin','password':PASSWORD},headers={**HEADERS,'Origin':'https://evil.example'}).status_code==403
    r=c.post('/api/auth/login',json={'username':'admin','password':'secret'*100},headers=HEADERS)
    assert r.status_code==422 and 'secretsecret' not in r.text
    assert sign_in(c).status_code==200
    assert c.get('/api/dashboard').headers['cache-control']=='no-store'

def test_change_password_and_persistence(context,monkeypatch):
    c,_,store=context; sign_in(c)
    assert c.post('/api/auth/password',json={'current':PASSWORD,'new':'another-secure-password'},headers=HEADERS).status_code==200
    assert c.get('/api/auth/me').status_code==401
    monkeypatch.delenv('CBU_ADMIN_PASSWORD'); store.init()
    assert sign_in(c).status_code==401
    assert sign_in(c,'another-secure-password').status_code==200

def test_initial_password_required(tmp_path,monkeypatch):
    monkeypatch.delenv('CBU_ADMIN_PASSWORD',raising=False)
    with pytest.raises(RuntimeError): AuthStore(tmp_path/'db').init()

def test_rate_limiting(context):
    c,_,_=context
    for _ in range(8): assert sign_in(c,'wrong').status_code==401
    assert sign_in(c).status_code==429


def test_schedules_auth_csrf_config_and_validation(context):
    c,_,_=context
    data={'kind':'container','target':'postgres','frequency':'weekly','weekday':2,
          'time':'02:30','timezone':'Europe/Kyiv','keep':7,'enabled':False,'confirmed':True}
    assert c.get('/api/schedules').status_code==401
    assert c.post('/api/schedules',json=data,headers=HEADERS).status_code==401
    assert sign_in(c).status_code==200
    assert c.post('/api/schedules',json=data).status_code==403
    assert c.post('/api/schedules',json=data|{'confirmed':False},headers=HEADERS).status_code==409
    assert c.post('/api/schedules',json=data|{'time':'99:99'},headers=HEADERS).status_code==409
    r=c.post('/api/schedules',json=data,headers=HEADERS);assert r.status_code==201,r.text
    sid=r.json()['id']
    assert c.get('/api/schedules').json()['items'][0]['id']==sid
    assert r.json()['mode']=='consistent'
    assert c.post('/api/schedules',json=data|{'mode':'invalid'},headers=HEADERS).status_code==422
    assert c.get('/api/schedules/targets').status_code==200
    token='123456789:'+('a'*35)
    assert c.post('/api/schedules/telegram/settings',json={'enabled':False,'token':token,'chat_id':'-100123456'},headers=HEADERS).status_code==200
    assert token not in c.get('/api/schedules').text
    assert c.post('/api/schedules/'+sid+'/update',json=data|{'keep':3,'mode':'live'},headers=HEADERS).status_code==200
    assert c.get('/api/schedules').json()['items'][0]['mode']=='live'
    assert c.post('/api/schedules/'+sid+'/run',json={'confirmed':False},headers=HEADERS).status_code==409
    assert c.post('/api/schedules/'+sid+'/delete',json={},headers=HEADERS).status_code==200
    assert c.get('/api/schedules').json()['items']==[]


def test_remote_storage_auth_csrf_and_secret_redaction(context):
    c,_,_=context
    data={'kind':'s3','name':'NAS','bucket':'test-bucket','endpoint':'https://s3.example.com',
          'access_key':'access-value','secret_key':'secret-value','region':'us-east-1'}
    assert c.get('/api/storage').status_code==401
    assert sign_in(c).status_code==200
    assert c.post('/api/storage',json=data).status_code==403
    assert c.post('/api/storage',json=data|{'endpoint':'http://s3.example.com'},headers=HEADERS).status_code==409
    response=c.post('/api/storage',json=data,headers=HEADERS);assert response.status_code==201,response.text
    sid=response.json()['id']
    assert 'secret-value' not in c.get('/api/storage').text and 'access-value' not in c.get('/api/storage').text
    cfg={'kind':'container','target':'postgres','frequency':'daily','time':'03:00','timezone':'Europe/Kyiv',
         'keep':7,'enabled':False,'confirmed':True,'remote_storage_id':sid}
    r=c.post('/api/schedules',json=cfg,headers=HEADERS);assert r.status_code==201,r.text
    assert c.post('/api/storage/'+sid+'/delete',json={},headers=HEADERS).status_code==409
    assert c.post('/api/schedules/'+r.json()['id']+'/delete',json={},headers=HEADERS).status_code==200
    assert c.post('/api/storage/'+sid+'/delete',json={},headers=HEADERS).status_code==200
    assert c.get('/api/storage').json()['profiles']==[]


def test_smb_profile_dialect_and_security_options(context):
    c,_,_=context;assert sign_in(c).status_code==200
    payload={'name':'RouterOS','kind':'smb','host':'192.168.0.1','share':'backup/','folder':'/',
             'username':'test-account','password':'test-password','encrypt':True,'smb_dialect':'2.1'}
    response=c.post('/api/storage',json=payload,headers=HEADERS)
    assert response.status_code==409 and 'encryption' in response.text
    response=c.post('/api/storage',json=payload|{'encrypt':False,'require_signing':False},headers=HEADERS)
    assert response.status_code==201,response.text
    p=response.json()
    assert p['share']=='backup' and p['folder']=='' and p['smb_dialect']=='2.1'
    assert p['encrypt'] is False and p['require_signing'] is False
    assert 'test-password' not in c.get('/api/storage').text
    response=c.post('/api/storage/'+p['id']+'/update',json=payload|{'password':'','encrypt':False,'require_signing':True},headers=HEADERS)
    assert response.status_code==200,response.text
    assert response.json()['require_signing'] and response.json()['credentials_configured']


def test_sftp_host_key_and_password_profile(context,monkeypatch):
    c,_,_=context
    from cbu import main
    calls=[]
    fp='SHA256:'+'A'*43
    def discovery(host,port):
        calls.append((host,port))
        return {'host':host,'port':port,'fingerprint':fp,'algorithm':'ssh-ed25519'}
    monkeypatch.setattr(main,'discover_sftp_host_key',discovery)
    body={'host':'192.168.0.1','port':22}
    assert c.post('/api/storage/sftp/host-key',json=body,headers=HEADERS).status_code==401
    assert sign_in(c).status_code==200
    assert c.post('/api/storage/sftp/host-key',json=body).status_code==403
    response=c.post('/api/storage/sftp/host-key',json=body,headers=HEADERS)
    assert response.status_code==200 and response.json()['fingerprint']==fp
    assert calls==[('192.168.0.1',22)]
    payload={'kind':'sftp','name':'SFTP','host':'192.168.0.1','port':22,'username':'backup','password':'test-password',
             'sftp_auth':'password','folder':'/backup','fingerprint':fp}
    response=c.post('/api/storage',json=payload,headers=HEADERS)
    assert response.status_code==201,response.text
    p=response.json()
    assert p['sftp_auth']=='password' and p['password_configured'] and not p['private_key_configured']
    assert 'test-password' not in c.get('/api/storage').text
    update=payload|{'sftp_auth':'key','password':'','private_key':'fixture-key'}
    response=c.post('/api/storage/'+p['id']+'/update',json=update,headers=HEADERS)
    assert response.status_code==200,response.text
    assert response.json()['sftp_auth']=='key' and not response.json()['password_configured']
    assert response.json()['private_key_configured']


def test_history_delete_endpoints_require_auth_csrf_and_confirmation(context):
    c,_,_=context
    jid='a'*32
    paths=['/api/restores/jobs/'+jid+'/delete','/api/schedules/history/'+jid+'/delete',
           '/api/storage/history/copies/'+jid+'/delete','/api/storage/history/imports/'+jid+'/delete']
    for path in paths:assert c.post(path,json={'confirmed':True},headers=HEADERS).status_code==401
    assert sign_in(c).status_code==200
    for path in paths:
        assert c.post(path,json={'confirmed':True}).status_code==403
        res=c.post(path,json={'confirmed':False},headers=HEADERS)
        assert res.status_code==409 and 'Confirm' in res.json()['detail']


def test_dashboard_container_state_groups(context):
    c,engine,_=context
    assert sign_in(c).status_code==200
    fixtures=[
        ('running','Up 3 hours'),
        ('running','Up 4 minutes (healthy)'),
        ('running','Up 4 seconds (health: starting)'),
        ('running','Up 5 minutes (unhealthy)'),
        ('exited','Exited (0) 12 seconds ago'),
        ('exited','Exited (143) 2 minutes ago'),
        ('exited','Exited (1) 1 hour ago'),
        ('exited','Exited (137) 2 days ago'),
        ('created','Created'),
        ('restarting','Restarting (1) 5 seconds ago'),
        ('dead','Dead'),
        ('paused','Up 3 hours (Paused)'),
        ('removing','Removal In Progress'),
        ('unknown','Unknown'),
    ]
    engine.containers=lambda:[dict(C,Id=str(i),State=state,Status=status) for i,(state,status) in enumerate(fixtures)]
    dashboard=c.get('/api/dashboard').json()
    assert dashboard['container_states']=={'running':3,'stopped':3,'error':5,'other':3}
    assert sum(dashboard['container_states'].values())==dashboard['counts']['containers']==len(fixtures)
    # Raw states and the legacy recently-created API field remain available.
    assert dashboard['states']['running']==4
    assert 'recent' in dashboard
    engine.containers=lambda:[]
    dashboard=c.get('/api/dashboard').json()
    assert dashboard['container_states']=={'running':0,'stopped':0,'error':0,'other':0}

def test_confidential_error_responses(context,caplog):
    c,engine,_=context;sign_in(c)
    sentinel='fixture-daemon-warning-secret'
    engine.volumes=lambda:([V],[sentinel])
    for route in ('/api/dashboard','/api/volumes'):
        response=c.get(route);assert response.status_code==200
        assert sentinel not in response.text and response.json()['warnings']
    def invalid():raise ValueError(sentinel)
    engine.info=invalid
    response=c.get('/api/dashboard')
    assert response.status_code==500 and sentinel not in response.text and sentinel not in caplog.text
    response=c.post('/api/auth/login',json={'username':'admin','password':sentinel*100},headers=HEADERS)
    assert response.status_code==422 and sentinel not in response.text

def test_secret_response_allowlists():
    from cbu.remote_storage import public
    from cbu.restore import public_restore_plan
    from cbu.project_restore import public_plan
    sentinel='fixture-never-return-secret'
    result=public({'kind':'sftp','name':'Backup','id':'profile','sftp_auth':'password','password':sentinel,'future_secret':sentinel})
    assert result['password_configured'] and sentinel not in str(result)
    plan={'id':'backup','name':'container','ports':[],'network_definitions':{'password':sentinel},'raw_config':sentinel}
    assert public_restore_plan(plan)=={'id':'backup','name':'container','ports':[]}
    result=public_plan({'id':'backup','name':'project','kind':'project','members':[plan],'source_files':{'compose_files':['compose.yaml'],'raw_text':sentinel},'raw_config':sentinel})
    assert sentinel not in str(result) and result['source_files']['compose_files']==['compose.yaml']
