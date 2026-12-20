import pytest
from cbu.image_names import tag_ref,canonical,plan_image
from cbu.restore_archive import RestoreError
from cbu.docker_api import DockerNotFound

class Engine:
    def __init__(self):self.refs={}
    def inspect_image(self,ref):
        key=canonical(ref)
        if key not in self.refs:raise DockerNotFound('missing')
        return self.refs[key]

IMAGE={'tag':'cbu-snapshot:'+'a'*32,'id':'sha256:source'}

@pytest.mark.parametrize('ref,expected',[('alpine','alpine:latest'),('localhost:5000/zabbix/agent:8.0','localhost:5000/zabbix/agent:8.0'),('zabbix/zabbix-agent2:alpine-8.0-latest','zabbix/zabbix-agent2:alpine-8.0-latest')])
def test_reference(ref,expected):
    assert tag_ref(ref)==expected

@pytest.mark.parametrize('ref',['../bad:tag','sha256:'+'a'*64,'foo@sha256:'+'a'*64,'foo:bad tag','https://x/foo:tag'])
def test_invalid_reference(ref):
    with pytest.raises(RestoreError):tag_ref(ref)

def test_canonical_collision_and_digest_fallback():
    e=Engine();warnings=[];errors=[];reserved=set()
    original='zabbix/zabbix-agent2:alpine-8.0-latest'
    assert plan_image(e,original,IMAGE,None,reserved,warnings,errors)==original
    assert '-restored-' in plan_image(e,'docker.io/'+original,IMAGE,None,reserved,warnings,errors)
    assert not errors
    assert plan_image(e,'zabbix/zabbix-agent2@sha256:'+'b'*64,IMAGE,None,set(),[],[])=='zabbix/zabbix-agent2:restored-'+'a'*12

def test_same_image_can_reuse_tag():
    e=Engine();e.refs[canonical('alpine:latest')]={'Id':IMAGE['id']}
    assert plan_image(e,'alpine:latest',IMAGE,None,set(),[],[])=='alpine:latest'
