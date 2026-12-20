"""Independently captured containers can join one CBU-restored stack."""
import copy
from pathlib import Path
import pytest
from cbu.restore import RestoreManager
from cbu.restore_archive import RestoreError
from cbu import stack_restore as stacks
from test_restore import Engine,make_archive,options,IMAGE

ENGINE_A='a'*64
ENGINE_B='b'*64

@pytest.fixture
def target(tmp_path):
    e=Engine(tmp_path);r=RestoreManager(e,tmp_path,'self');r.initialize()
    original_start=e.start_container
    e.volume_extractions=0
    def count(cid):
        if cid in e.helpers:
            cfg=e.helpers[cid]['cfg']
            if cfg['Entrypoint'][-1]=='cbu.mount_restore' and cfg['HostConfig']['Mounts'][1]['Type']=='volume':
                e.volume_extractions+=1
        return original_start(cid)
    e.start_container=count
    return r,e


def add(r,e,name,engine=ENGINE_A,network_id='zabbix-network-id',network='zabbix_default'):
    e.target_id='id-'+name
    path=e.root/(name+'.cbu')
    make_archive(path,name=name,engine=engine,network_id=network_id,source_network=network,stack='zabbix')
    return r.ingest(path,path.name)['id']


def restore(r,e,iid,plan=None):
    p=plan or r.plan(iid)
    assert not p['errors'],p['errors']
    job=r.start(iid,options(p),True)
    r.worker.join(10)
    assert not r.worker.is_alive()
    current=next(j for j in r.list()['jobs'] if j['id']==job['id'])
    assert current['status']=='completed',current
    return current


@pytest.mark.parametrize('engine',[ENGINE_A,''])
def test_three_independent_members_share_stack_network_and_volume(target,engine):
    r,e=target
    # Existing unrelated network/volume names cause a rename on the first restore.
    e.nets['zabbix_default']=e.nets.pop('appnet');e.nets['zabbix_default']['Name']='zabbix_default'
    names=('zabbix-agent2','zabbix-postgres','zabbix-server')
    first_network=None;first_volume=None;group=None
    for index,name in enumerate(names):
        iid=add(r,e,name,engine)
        p=r.plan(iid)
        assert p['stack_name']=='zabbix'
        if index==0:
            assert p['networks'][0]['create'] and not p['join_stack']
            first_network=p['networks'][0]['name'];first_volume=p['mounts'][0]['target']
        else:
            assert p['join_stack'] and not p['join_requires_confirmation']
            assert p['networks'][0]['reuse'] and p['networks'][0]['name']==first_network
            assert p['mounts'][0]['reuse'] and p['mounts'][0]['target']==first_volume
        job=restore(r,e,iid,p)
        lab=e.created['Labels']
        group=group or lab[stacks.GROUP]
        assert lab['com.docker.compose.project']=='zabbix' and lab[stacks.GROUP]==group
        assert e.created['HostConfig']['NetworkMode']==first_network
        assert e.created['HostConfig']['Mounts'][0]['Source']==first_volume
        if index==0:
            # Docker would report the first member's occupied static endpoint.
            net=p['networks'][0]
            e.nets[first_network].setdefault('Containers',{})['first']={'IPv4Address':net['ipv4'],'IPv6Address':net['ipv6']}
        else:
            assert job['resources']['reused_networks']==[first_network]
            assert job['resources']['reused_volumes']==[first_volume]
            assert not job['resources']['networks'] and not job['resources']['volumes']
    assert e.volume_extractions==1
    assert len([n for n in e.nets.values() if n.get('Labels',{}).get(stacks.GROUP)==group])==1
    assert len([v for v in e.vols.values() if v.get('Labels',{}).get(stacks.GROUP)==group])==1


def test_same_engine_new_source_network_joins_stack(target):
    r,e=target
    first=add(r,e,'agent',network_id='agent-net-id',network='agent_net');restore(r,e,first)
    second=add(r,e,'db',network_id='db-net-id',network='zabbix_default')
    p=r.plan(second)
    assert p['stack_name']=='zabbix' and p['join_stack'] and p['networks'][0]['create']
    restore(r,e,second,p)
    assert e.created['Labels']['com.docker.compose.project']=='zabbix'


def test_legacy_new_network_requires_confirmation(target):
    r,e=target
    restore(r,e,add(r,e,'agent',engine='',network_id='first-net',network='agent_net'))
    iid=add(r,e,'db',engine='',network_id='different-net',network='zabbix_default')
    p=r.plan(iid)
    assert p['stack_name']=='zabbix' and p['join_requires_confirmation'] and p['errors']
    o=options(p);o['allow_unverified_stack']=True
    checked=r.plan(iid,o)
    assert not checked['errors']
    restore(r,e,iid,checked)
    assert e.created['Labels']['com.docker.compose.project']=='zabbix'


def test_other_docker_engine_does_not_join(target):
    r,e=target
    restore(r,e,add(r,e,'agent'))
    iid=add(r,e,'db',engine=ENGINE_B)
    p=r.plan(iid)
    assert p['stack_name']=='zabbix-restored' and not p['join_stack']
    assert not p['mounts'][0]['reuse'] and not p['networks'][0]['reuse']
    o=options(p);o['stack_name']='zabbix'
    assert r.plan(iid,o)['errors']


def test_native_stack_and_renamed_cbu_group(target):
    r,e=target
    e.instances['existing']['Labels']={'com.docker.compose.project':'zabbix'}
    restore(r,e,add(r,e,'agent'))
    iid=add(r,e,'db')
    p=r.plan(iid)
    assert p['stack_name']=='zabbix-restored' and p['join_stack']
    restore(r,e,iid,p)
    assert e.instances['existing']['Labels']=={'com.docker.compose.project':'zabbix'}


def test_recreated_source_network_is_blocked(target):
    r,e=target
    restore(r,e,add(r,e,'agent'))
    iid=add(r,e,'db',network_id='different-source-id')
    with pytest.raises(RestoreError,match='Source resource identity changed'):
        r.plan(iid)


def test_deleted_restore_history_preserves_stack_identity(target):
    r,e=target
    first=restore(r,e,add(r,e,'agent'))
    with pytest.raises(RestoreError,match='Confirm'):r.delete_history(first['id'],False)
    r.delete_history(first['id'],True)
    assert not r.list()['jobs']
    assert stacks.completed(r,first['id'])
    assert first['container_id'] in e.instances
    assert len(r.list()['imports'])==1
    # Must still join the original stack, after a CBU restart.
    restarted=RestoreManager(e,e.root,'self');restarted.initialize()
    assert not restarted.list()['jobs']
    iid=add(restarted,e,'db')
    p=restarted.plan(iid)
    assert p['join_stack'] and not p['errors']
    assert p['networks'][0]['reuse'] and p['mounts'][0]['reuse']
    restore(restarted,e,iid,p)


@pytest.mark.parametrize('status,helper',[('running',None),('queued',None),('failed',{'id':'temporary-helper'})])
def test_restore_history_protects_active_and_cleanup(target,status,helper):
    r,e=target
    j={'id':'a'*32,'status':status,'helper':helper,'created_at':'2026-01-01T00:00:00Z'}
    r.write_job(j)
    with pytest.raises(RestoreError,match='Finish'):r.delete_history(j['id'],True)
    assert len(r.list()['jobs'])==1
