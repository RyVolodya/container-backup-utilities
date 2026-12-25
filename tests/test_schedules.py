import threading
from datetime import datetime, timezone, timedelta
import pytest
from cbu.backup import BackupManager, BackupError
from cbu.schedules import ScheduleManager, next_run
from test_backup import Engine, wait
from test_projects import SourceEngine

UTC=timezone.utc
class Clock:
    def __init__(self):self.now=datetime(2026,12,19,0,0,tzinfo=UTC)
    def __call__(self):return self.now
class Restores:
    active_flag=False
    def active(self):return self.active_flag
class ContainerEngine(Engine):
    def containers(self):
        return [{'Id':self.source['Id'],'Names':[self.source['Name']],
                 'State':self.source['State']['Status'],'Labels':self.source['Config']['Labels'],
                 'Mounts':self.source['Mounts']},*super().containers()]

def setup(tmp_path,kind='container'):
    engine=(ContainerEngine if kind=='container' else SourceEngine)(tmp_path)
    b=BackupManager(engine,tmp_path/'backups','self');b.initialize()
    restores=Restores();clock=Clock();ops=threading.Lock();imports=threading.Lock()
    sent=[]
    m=ScheduleManager(engine,b,restores,ops,imports,tmp_path,clock=clock,notifier=lambda *args:sent.append(args))
    m.initialize(False)
    return m,b,engine,clock,sent

def settings(**kwargs):
    return dict(kind='container',target='test-source',frequency='daily',time='03:00',
                weekday=0,timezone='Europe/Kyiv',keep=1,enabled=True,confirmed=True,**kwargs)

# Dict union supports overrides without duplicate keyword arguments.
def options(**kwargs):
    return settings() | kwargs

def run_now(m,b,sid):
    m.run_now(sid,True);m.tick()
    job=wait(b);assert job['status']=='completed', job
    m.tick();return job

def test_daily_weekly_and_dst():
    after=datetime(2026,12,19,0,0,tzinfo=UTC)
    assert next_run(options(),after)==datetime(2026,12,19,1,0,tzinfo=UTC)
    assert next_run(options(frequency='weekly',weekday=0),after)==datetime(2026,12,21,1,0,tzinfo=UTC)
    # 02:30 in Warsaw on the DST spring gap moves forward to 03:30.
    schedule=options(time='02:30',timezone='Europe/Warsaw')
    assert next_run(schedule,datetime(2026,3,29,0,0,tzinfo=UTC))==datetime(2026,3,29,1,30,tzinfo=UTC)
    # Repeated fall-back hour is scheduled just once, on the first fold.
    first=next_run(schedule,datetime(2026,10,25,0,0,tzinfo=UTC))
    assert first==datetime(2026,10,25,0,30,tzinfo=UTC)
    assert next_run(schedule,first)==datetime(2026,10,26,1,30,tzinfo=UTC)

@pytest.mark.parametrize('kind,target',[('container','test-source'),('project','demo')])
def test_schedule_runs_existing_engines(tmp_path,kind,target):
    m,b,e,clock,_=setup(tmp_path,kind)
    targets=m.targets()
    assert target in [t['name'] for t in targets['containers' if kind=='container' else 'projects']]
    s=m.create(options(kind=kind,target=target))
    clock.now+=timedelta(hours=1)
    m.tick();j=wait(b);assert j['status']=='completed', j
    m.tick();m.tick()
    listing=m.listing();r=listing['runs'][0]
    assert len(listing['runs'])==1 and r['status']=='completed' and r['backup_id']==j['id']
    assert j['schedule_id']==s['id'] and j['schedule_run_id']==r['id']
    assert listing['storage']['scheduled_count']==1
    assert listing['items'][0]['next_run']=='2026-12-20T01:00:00+00:00'

def test_retention_preserves_manual_and_download(tmp_path):
    m,b,e,clock,_=setup(tmp_path)
    b.start('test-source','consistent',True);manual=wait(b)
    assert manual['status']=='completed'
    s=m.create(options(enabled=False))
    first=run_now(m,b,s['id'])
    b.claim_download(first['id'])
    second=run_now(m,b,s['id'])
    assert len(b.list()['items'])==3
    with pytest.raises(BackupError,match='download'):b.delete(first['id'])
    b.release_download(first['id']);m.tick()
    assert {j['id'] for j in b.list()['items']}=={manual['id'],second['id']}
    assert b.download(manual['id'])[0].is_file()
    assert [r for r in m.listing()['runs'] if r['backup_id']==first['id']][0]['archive_deleted']
    m.delete(s['id'])
    assert len(b.list()['items'])==2

def test_missing_archive_does_not_displace_valid_backup(tmp_path):
    m,b,e,clock,_=setup(tmp_path)
    s=m.create(options(enabled=False,keep=0))
    first=run_now(m,b,s['id']);second=run_now(m,b,s['id'])
    b.download(second['id'])[0].unlink()
    m.update(s['id'],options(enabled=False,keep=1))
    m.get(s['id'])['retention_pending']=True
    m.tick()
    assert b.download(first['id'])[0].is_file()

def test_busy_queue_restart_and_expiry(tmp_path):
    m,b,e,clock,_=setup(tmp_path)
    s=m.create(options())
    m.restores.active_flag=True
    clock.now+=timedelta(hours=1)
    m.tick();m.tick()
    assert len(m.listing()['runs'])==1 and m.listing()['runs'][0]['status']=='waiting'
    with pytest.raises(BackupError):m.run_now(s['id'],True)
    restarted=ScheduleManager(e,b,m.restores,m.operations,m.import_guard,tmp_path,clock=clock)
    restarted.initialize(False)
    assert len(restarted.listing()['runs'])==1
    clock.now+=timedelta(minutes=61)
    restarted.tick();m.restores.active_flag=False;restarted.tick()
    assert restarted.listing()['runs'][0]['status']=='skipped'
    assert not b.list()['items']
    restarted.run_now(s['id'],True)
    with m.import_guard:
        restarted.tick()
        assert restarted.listing()['runs'][0]['status']=='waiting'
    restarted.tick();wait(b);restarted.tick()
    assert restarted.listing()['runs'][0]['status']=='completed'

def test_reconcile_after_interruption(tmp_path):
    m,b,e,clock,_=setup(tmp_path)
    s=m.create(options(enabled=False))
    # Persist "starting" before a backup record exists. Restart must not retry.
    r=m.run_now(s['id'],True)
    m.state['runs'][0]['status']='starting';m.save()
    other=ScheduleManager(e,b,m.restores,m.operations,m.import_guard,tmp_path,clock=clock)
    other.initialize(False);other.tick()
    assert other.listing()['runs'][0]['status']=='failed' and not b.list()['items']
    # If the backup record did exist but the run had not yet been reconciled, recover it.
    other.run_now(s['id'],True);other.tick();job=wait(b)
    again=ScheduleManager(e,b,m.restores,m.operations,m.import_guard,tmp_path,clock=clock)
    again.initialize(False);again.tick();again.tick()
    assert again.listing()['runs'][0]['backup_id']==job['id']
    assert again.listing()['runs'][0]['status']=='completed'
    assert len(b.list()['items'])==1

def test_telegram_and_failure_do_not_prune(tmp_path):
    m,b,e,clock,sent=setup(tmp_path)
    token='123456789:'+('a'*35)
    cfg=m.configure_telegram({'enabled':True,'token':token,'chat_id':'-100123456789'})
    assert cfg['token_configured'] and 'token' not in cfg
    assert m.config_path.stat().st_mode & 0o777 == 0o600
    assert m.test_telegram()['status']=='ok'
    s=m.create(options(enabled=False));good=run_now(m,b,s['id'])
    assert m.listing()['runs'][0]['notification']=='sent'
    assert 'COMPLETED' in sent[-1][2] and token not in sent[-1][2]
    e.fail_mount=True;m.run_now(s['id'],True);m.tick();bad=wait(b);m.tick()
    assert bad['status']=='failed' and m.listing()['runs'][0]['notification']=='sent'
    assert 'FAILED' in sent[-1][2]
    assert b.download(good['id'])[0].is_file()
    assert token not in str(m.listing())

def test_validation_and_pause(tmp_path):
    m,b,e,clock,_=setup(tmp_path)
    for opts in [options(confirmed=False),options(time='25:01'),options(timezone='unknown/no'),
                 options(keep=-1),options(target='x/y')]:
        with pytest.raises(BackupError):m.create(opts)
    s=m.create(options())
    with pytest.raises(BackupError):m.update(s['id'],options(target='other'))
    assert m.update(s['id'],options(enabled=False))['next_run'] is None
    clock.now+=timedelta(days=2);m.tick()
    assert not m.listing()['runs']
    with pytest.raises(BackupError):m.run_now(s['id'],False)
    m.delete(s['id']);assert not m.listing()['items']


def test_delete_scheduled_history_retains_archive_and_retention(tmp_path):
    m,b,e,clock,_=setup(tmp_path)
    s=m.create(options(enabled=False))
    queued=m.run_now(s['id'],True)
    with pytest.raises(BackupError,match='Wait'):m.delete_history(queued['id'],True)
    m.tick();first=wait(b);m.tick()
    rid=m.listing()['runs'][0]['id']
    with pytest.raises(BackupError,match='Confirm'):m.delete_history(rid,False)
    m.delete_history(rid,True)
    assert not m.listing()['runs']
    assert m.listing()['last_runs'][s['id']]['id']==rid
    assert b.download(first['id'])[0].is_file()
    assert m.listing()['storage']['scheduled_count']==1
    restarted=ScheduleManager(e,b,m.restores,m.operations,m.import_guard,tmp_path,clock=clock)
    restarted.initialize(False)
    assert not restarted.listing()['runs']
    second=run_now(restarted,b,s['id'])
    assert {j['id'] for j in b.list()['items']}=={second['id']}
    assert len(restarted.listing()['runs'])==1


def test_history_pending_notification_protected(tmp_path):
    m,b,e,clock,_=setup(tmp_path)
    s=m.create(options(enabled=False))
    r=m.run_now(s['id'],True)
    m.state['runs'][0].update(status='completed',notification='pending')
    m.save()
    with pytest.raises(BackupError,match='notification'):m.delete_history(r['id'],True)


@pytest.mark.parametrize('kind,target',[('container','test-source'),('project','demo')])
@pytest.mark.parametrize('trigger',['scheduled','on_demand'])
def test_live_schedule_mode_encrypted_and_no_stop(tmp_path,kind,target,trigger):
    import tarfile,json
    from cbu.archive_crypto import decrypted_archive
    m,b,e,clock,_=setup(tmp_path,kind)
    b.archive_password='fixture-archive-password'
    sid=m.create(options(kind=kind,target=target,mode='live'))['id']
    if trigger=='scheduled':
        clock.now+=timedelta(hours=1)
    else:
        assert m.run_now(sid,True)['mode']=='live'
    m.tick();j=wait(b);m.tick()
    assert j['status']=='completed',j
    assert j['mode']=='live' and j['encrypted']
    run=m.listing()['runs'][0]
    assert run['status']=='completed' and run['mode']=='live'
    assert run['trigger']==trigger
    assert not any(str(ev).startswith(('stop','start-source','start-db','start-web','resume-')) for ev in e.events)
    assert m.listing()['items'][0]['mode']=='live'
    with decrypted_archive(b.download(j['id'])[0],tmp_path,b.archive_password) as decrypted:
        with tarfile.open(decrypted,'r:gz') as tar:
            assert json.load(tar.extractfile('manifest.json'))['mode']=='live'


def test_schedule_mode_migration_edit_and_restart(tmp_path):
    m,b,e,clock,_=setup(tmp_path)
    s=m.create(options(enabled=False))
    assert s['mode']=='consistent'
    old_run=m.run_now(s['id'],True)
    m.get(s['id']).pop('mode')
    m.state['runs'][0].pop('mode')
    m.save()
    restarted=ScheduleManager(e,b,m.restores,m.operations,m.import_guard,tmp_path,clock=clock)
    restarted.initialize(False)
    assert restarted.get(s['id'])['mode']=='consistent'
    assert restarted.listing()['runs'][0]['mode']=='consistent'
    restarted.tick();j=wait(b);restarted.tick()
    assert j['mode']=='consistent'
    assert restarted.update(s['id'],options(enabled=False,mode='live'))['mode']=='live'
    e.events.clear()
    j=run_now(restarted,b,s['id'])
    assert j['mode']=='live' and 'stop' not in e.events
    with pytest.raises(BackupError,match='valid backup mode'):
        restarted.create(options(mode='invalid'))
