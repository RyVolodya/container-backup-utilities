import json
import pytest
from cbu.compose_management import Management,eligibility


def test_adapted_compose_preserves_actual_resources_and_secrets(tmp_path):
    plan={'name':'demo-restored-2','members':[{'index':0,'service':'db'}, {'index':1,'service':'web'}]}
    (tmp_path/'original-source').mkdir()
    original=tmp_path/'original-source'/'compose.yaml'
    original.write_text('original retained')
    m=Management(plan,tmp_path,'/var/lib/cbu/restored-projects/demo-restored-2')
    db={'index':0,'service':'db','name':'db-restored','dependencies':[]}
    web={'index':1,'service':'web','name':'web-restored','pid_target_index':0,
         'dependencies':[{'index':0,'condition':'service_healthy','required':True}]}
    cfg={'Image':'demo:restored-db','Env':['PASSWORD=secret$literal${OTHER}'],
         'Labels':{'custom.label':'value$literal','com.docker.compose.project':'demo-restored-2'},
         'Cmd':['sh','-c','echo $HOME'],'Healthcheck':{'Test':['CMD-SHELL','test "$$A"'], 'Interval':1000000000},
         'HostConfig':{'NetworkMode':'demo-net-restored','Mounts':[
             {'Type':'volume','Source':'db-data-restored','Target':'/data'},
             {'Type':'bind','Source':'/restored-binds/real/file','Target':'/config','ReadOnly':True},
         ], 'PortBindings':{},'RestartPolicy':{'Name':'unless-stopped'}},
         'NetworkingConfig':{'EndpointsConfig':{'demo-net-restored':{'Aliases':['db'],'IPAMConfig':{'IPv4Address':'172.20.1.9'}}}}}
    m.add(db,cfg)
    web_cfg={'Image':'demo:restored-web','Labels':{},'HostConfig':{
        'NetworkMode':'demo-net-restored','PidMode':'container:new-id',
        'Mounts':[{'Type':'volume','Source':'db-data-restored','Target':'/shared'}],
        'PortBindings':{'80/tcp':[{'HostIp':'127.0.0.1','HostPort':''}], '53/udp':[{'HostIp':'0.0.0.0','HostPort':'5354'}]}},
        'NetworkingConfig':{'EndpointsConfig':{'demo-net-restored':{'Aliases':['web']}}}}
    m.add(web,web_cfg)
    m.resolve_ports([{'service':'web','ports':{'80/tcp':[{'HostIp':'127.0.0.1','HostPort':'32779'}]}}])
    m.write()
    target=tmp_path/m.filename
    assert target.name=='compose.yaml'
    assert original.read_text()=='original retained'
    assert target.stat().st_mode&0o777==0o600
    d=json.loads(target.read_text())
    assert d['name']==plan['name']
    assert d['volumes']=={'volume_001':{'external':True,'name':'db-data-restored'}}
    assert d['networks']=={'network_001':{'external':True,'name':'demo-net-restored'}}
    dbs=d['services']['db'];webs=d['services']['web']
    assert dbs['environment']==['PASSWORD=secret$$literal$${OTHER}']
    assert dbs['command']==['sh','-c','echo $$HOME']
    assert dbs['labels']==['custom.label=value$$literal']
    assert dbs['networks']['network_001']['ipv4_address']=='172.20.1.9'
    assert dbs['volumes'][1]['source']=='/restored-binds/real/file'
    assert dbs['volumes'][1]['bind']['create_host_path'] is False
    assert dbs['volumes'][1]['read_only']
    assert webs['volumes'][0]['source']=='volume_001'
    assert webs['ports']==[
        {'target':80,'protocol':'tcp','host_ip':'127.0.0.1','published':'32779'},
        {'target':53,'protocol':'udp','host_ip':'0.0.0.0','published':'5354'}]
    assert webs['pid']=='service:db'
    assert webs['depends_on']['db']=={'condition':'service_healthy','required':True}
    assert cfg['Labels']['com.docker.compose.project.config_files']==m.host_file
    assert len(cfg['Labels']['com.docker.compose.config-hash'])==64
    assert web_cfg['Labels']['com.docker.compose.project.working_dir']==m.host_directory
    assert 'secret' not in str(m.warnings)
    with pytest.raises(FileExistsError): m.write()


def test_management_eligibility():
    assert eligibility({'name':'demo-restored','members':[{'service':'web'}]}) is None
    assert eligibility({'name':'demo-restored','members':[{'service':'web'},{'service':'web'}]})
    assert eligibility({'name':'Demo.Restored','members':[{'service':'web'}]})
