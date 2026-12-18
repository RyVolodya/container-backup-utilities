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
    assert c.get('/api/health').json()['version']=='0.2.0'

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
