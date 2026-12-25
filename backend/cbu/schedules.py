"""Durable, single-instance backup scheduling using the existing backup engines."""
import copy
import json
import logging
import os
import re
import shutil
import threading
import uuid
from datetime import datetime, timedelta, timezone, time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .backup import BackupError, ACTIVE, write_json
from .docker_api import DockerError, DockerNotFound
from .storage import StorageFull
from . import projects

LOG=logging.getLogger(__name__)
UTC=timezone.utc
GRACE=timedelta(hours=1)
WAITING={'waiting','starting','running'}
TERMINAL={'completed','failed','skipped'}
NAME=re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$')
CLOCK=re.compile(r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')
BOT_TOKEN=re.compile(r'^[0-9]{5,20}:[A-Za-z0-9_-]{20,100}$')
CHAT_ID=re.compile(r'^(?:-?[0-9]{1,20}|@[A-Za-z0-9_]{5,32})$')
MAX_SCHEDULES=128
MAX_HISTORY=1000


def utcnow():return datetime.now(UTC)
def stamp(dt):return dt.astimezone(UTC).isoformat()
def parse(value):return datetime.fromisoformat(value).astimezone(UTC)


def zone(name):
    if not isinstance(name,str) or len(name)>100 or name.startswith('/') or '..' in name.split('/'):
        raise BackupError('Enter a valid IANA time zone (for example Europe/Kyiv).')
    try:return ZoneInfo(name)
    except (ZoneInfoNotFoundError,ValueError):raise BackupError('Unknown IANA time zone.')


def next_run(schedule,after):
    """Next local calendar occurrence; fall-back uses the first fold, spring gaps shift forward."""
    tz=zone(schedule['timezone'])
    day=after.astimezone(tz).date()
    hours,minutes=map(int,schedule['time'].split(':'))
    for offset in range(9):
        date=day+timedelta(days=offset)
        if schedule['frequency']=='weekly' and date.weekday()!=schedule['weekday']:continue
        candidate=datetime.combine(date,time(hours,minutes),tzinfo=tz).astimezone(UTC)
        if candidate>after:return candidate
    raise BackupError('Could not calculate the next backup date.')


def validated(data):
    target=data.get('target')
    if not isinstance(target,str) or not NAME.fullmatch(target):raise BackupError('Invalid container or project name.')
    kind=data.get('kind')
    if kind not in ('container','project'):raise BackupError('Select a container or project.')
    mode=data.get('mode','consistent')
    if mode not in ('consistent','live'):raise BackupError('Select a valid backup mode.')
    frequency=data.get('frequency')
    if frequency not in ('daily','weekly'):raise BackupError('Select daily or weekly.')
    clock=data.get('time')
    if not isinstance(clock,str) or not CLOCK.fullmatch(clock):raise BackupError('Enter a time as HH:MM.')
    weekday=data.get('weekday',0)
    if type(weekday) is not int or not 0<=weekday<=6:raise BackupError('Invalid weekday.')
    tz=data.get('timezone')
    zone(tz)
    keep=data.get('keep',0)
    if type(keep) is not int or not 0<=keep<=365:raise BackupError('Retention must be between 0 and 365 backups.')
    enabled=bool(data.get('enabled',True))
    remote_id=data.get('remote_storage_id') or None
    if remote_id is not None and (not isinstance(remote_id,str) or not re.fullmatch(r'[0-9a-f]{32}',remote_id)):raise BackupError('Invalid remote storage profile.')
    if not data.get('confirmed'):raise BackupError('Confirm the selected backup mode and automatic retention.')
    return {'kind':kind,'target':target,'mode':mode,'frequency':frequency,'time':clock,'weekday':weekday,
            'timezone':tz,'keep':keep,'enabled':enabled,'remote_storage_id':remote_id}


def send_telegram(token,chat_id,message):
    """Never log credentials, HTTP URLs, response bodies or application secrets."""
    if not BOT_TOKEN.fullmatch(token) or not CHAT_ID.fullmatch(chat_id):raise BackupError('Invalid Telegram configuration.')
    body=json.dumps({'chat_id':chat_id,'text':message},ensure_ascii=False).encode()
    request=Request('https://api.telegram.org/bot'+token+'/sendMessage',data=body,headers={'Content-Type':'application/json'},method='POST')
    try:
        with urlopen(request,timeout=8) as response:
            result=json.loads(response.read(65536))
            if not result.get('ok'):raise ValueError('Telegram rejected message')
    except (OSError,URLError,ValueError,TypeError,AttributeError):
        raise BackupError('Telegram notification failed. Check bot token, chat ID and connectivity.') from None


class ScheduleManager:
    def __init__(self,engine,backups,restores,operations,import_guard,data_root,clock=utcnow,notifier=send_telegram,remotes=None):
        self.remotes=remotes;self.engine=engine;self.backups=backups;self.restores=restores;self.operations=operations;self.import_guard=import_guard
        self.root=Path(data_root)/'schedules';self.path=self.root/'state.json';self.config_path=self.root/'telegram.json'
        self.clock=clock;self.notifier=notifier;self.lock=threading.RLock();self.stop=threading.Event();self.wake=threading.Event();self.thread=None
        self.state={'schedules':{},'runs':[]}
        self.config={'enabled':False,'token':'','chat_id':''}

    def initialize(self,start_worker=True):
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True);self.root.chmod(0o700)
        if self.path.exists():self.state=json.loads(self.path.read_text())
        if self.config_path.exists():self.config=json.loads(self.config_path.read_text())
        # Notification requests are attempted at most once; ambiguous interrupted sends are not repeated.
        for item in self.state['schedules'].values():item.setdefault('mode','consistent')
        for run in self.state['runs']:
            run.setdefault('mode','consistent')
            if run.get('notification')=='sending':run['notification']='interrupted'
        self.save()
        self.stop.clear()
        if start_worker:
            self.thread=threading.Thread(target=self.loop,daemon=True,name='cbu-scheduler')
            self.thread.start()

    def close(self):
        self.stop.set();self.wake.set()
        if self.thread:self.thread.join(timeout=15)

    def save(self):
        # Never trim runs awaiting launch, reconciliation, retention or delivery.
        recent=self.state['runs']
        if len(recent)>MAX_HISTORY:
            pending=[r for r in recent if r['status'] not in TERMINAL or r.get('notification') in ('pending','sending')]
            done=[r for r in recent if r not in pending]
            self.state['runs']=sorted(pending+done[-max(1,MAX_HISTORY-len(pending)):],key=lambda r:r['created_at'])
        write_json(self.path,self.state)

    def loop(self):
        while not self.stop.is_set():
            try:self.tick()
            except Exception:LOG.error('Schedule processing failed')
            self.wake.wait(5);self.wake.clear()

    def targets(self):
        self_id=None
        try:self_id=self.engine.inspect_container(self.backups.self_reference).get('Id')
        except DockerError:pass
        containers=[]
        for c in self.engine.containers():
            name=(c.get('Names') or [c['Id']])[0].lstrip('/')
            if c['Id']==self_id or name==self.backups.self_reference:continue
            containers.append({'name':name,'state':c.get('State')})
        return {'containers':sorted(containers,key=lambda x:x['name']),
                'projects':[{'name':p['name'],'members':len(p['members'])} for p in projects.inventory(self.engine)
                            if not any(m['id']==self_id or m['name']==self.backups.self_reference for m in p['members'])]}

    def create(self,data):
        values=validated(data)
        if values['remote_storage_id']:
            if not self.remotes:raise BackupError('Remote storage is unavailable.')
            self.remotes.get(values['remote_storage_id'])
        with self.lock:
            if len(self.state['schedules'])>=MAX_SCHEDULES:raise BackupError('Schedule limit reached.')
            now=self.clock();sid=uuid.uuid4().hex
            item={**values,'id':sid,'created_at':stamp(now),'next_run':stamp(next_run(values,now)) if values['enabled'] else None,'retention_pending':False}
            self.state['schedules'][sid]=item;self.save();self.wake.set()
            return self.public_schedule(item)

    def get(self,sid):
        item=self.state['schedules'].get(sid)
        if item is None:raise BackupError('Schedule not found.')
        return item

    def update(self,sid,data):
        values=validated(data)
        if values['remote_storage_id']:
            if not self.remotes:raise BackupError('Remote storage is unavailable.')
            self.remotes.get(values['remote_storage_id'])
        with self.lock:
            item=self.get(sid)
            if any(values[k]!=item.get(k) for k in ('kind','target','remote_storage_id')):
                raise BackupError('Create a new schedule to change the backup target or storage destination.')
            if any(r['schedule_id']==sid and r['status'] in WAITING for r in self.state['runs']):
                raise BackupError('Wait for the current scheduled run to finish before editing.')
            changed=any(values[k]!=item[k] for k in ('enabled','frequency','time','weekday','timezone'))
            item.update(values)
            if changed:item['next_run']=stamp(next_run(item,self.clock())) if item['enabled'] else None
            self.save();self.wake.set()
            return self.public_schedule(item)

    def delete(self,sid):
        with self.lock:
            self.get(sid)
            if any(r['schedule_id']==sid and r['status'] in WAITING for r in self.state['runs']):
                raise BackupError('Wait for the current scheduled run to finish before deleting.')
            del self.state['schedules'][sid];self.save()
            return {'status':'ok'}

    def delete_history(self,rid,confirmed):
        if not confirmed:raise BackupError('Confirm deletion of the scheduled run history entry.')
        with self.lock:
            run=next((r for r in self.state['runs'] if r['id']==rid),None)
            if run is None:raise BackupError('Scheduled run not found.')
            if run['status'] not in TERMINAL or run.get('notification') in ('pending','sending'):
                raise BackupError('Wait for the scheduled backup and notification to finish.')
            # Keep the scheduler journal for retention and last-run information.
            run['history_hidden']=True
            self.save()
            return {'status':'ok'}

    def public_schedule(self,item):
        return {k:v for k,v in item.items() if k!='retention_pending'}

    def telegram(self):
        return {'enabled':bool(self.config['enabled']),'chat_id':self.config['chat_id'],'token_configured':bool(self.config['token'])}

    def configure_telegram(self,data):
        with self.lock:
            token=data.get('token') or self.config['token']
            if data.get('clear_token'):token=''
            chat_id=data.get('chat_id','').strip()
            enabled=bool(data.get('enabled'))
            if token and not BOT_TOKEN.fullmatch(token):raise BackupError('Invalid Telegram bot token format.')
            if chat_id and not CHAT_ID.fullmatch(chat_id):raise BackupError('Invalid Telegram chat ID.')
            if enabled and (not token or not chat_id):raise BackupError('Telegram bot token and chat ID are required.')
            self.config={'enabled':enabled,'token':token,'chat_id':chat_id}
            write_json(self.config_path,self.config)
            return self.telegram()

    def test_telegram(self):
        with self.lock:config=copy.deepcopy(self.config)
        if not config['token'] or not config['chat_id']:raise BackupError('Save Telegram settings first.')
        self.notifier(config['token'],config['chat_id'],'Container Backup Utilities: notification test.')
        return {'status':'ok'}

    def listing(self):
        with self.lock:
            with self.backups.lock:jobs=self.backups._all()
            storage=shutil.disk_usage(self.backups.root)
            complete=[j for j in jobs if j['status']=='completed']
            scheduled=[j for j in complete if j.get('schedule_id')]
            runs=self.state['runs']
            last_runs={r['schedule_id']:r for r in runs if r['schedule_id'] in self.state['schedules']}
            return {'items':[self.public_schedule(s) for s in self.state['schedules'].values()],
                    'runs':copy.deepcopy([r for r in runs if not r.get('history_hidden')][-200:][::-1]),
                    'last_runs':copy.deepcopy(last_runs),
                    'telegram':self.telegram(),
                    'storage':{'total':storage.total,'free':storage.free,'disk_used':storage.used,
                               'archive_bytes':sum(j.get('size') or 0 for j in complete),
                               'scheduled_count':len(scheduled),'manual_count':len(complete)-len(scheduled),
                               'low_space':storage.free<max(1024**3,storage.total//10)}}

    def _new(self,item,due,trigger):
        run={'id':uuid.uuid4().hex,'schedule_id':item['id'],'kind':item['kind'],'target':item['target'],'mode':item['mode'],
             'trigger':trigger,'due_at':stamp(due),'created_at':stamp(self.clock()),'status':'waiting',
             'backup_id':None,'notification':'none','error':None,'finished_at':None,'retention_deleted':0}
        self.state['runs'].append(run);return run

    def run_now(self,sid,confirmed):
        if not confirmed:raise BackupError('Confirm the selected backup mode and schedule retention before running now.')
        with self.lock:
            item=self.get(sid)
            if any(r['schedule_id']==sid and r['status'] in WAITING for r in self.state['runs']):
                raise BackupError('This schedule already has a waiting or running backup.')
            run=self._new(item,self.clock(),'on_demand')
            self.save();self.wake.set()
            return copy.deepcopy(run)

    def finish(self,run,status,error=None,job=None):
        run.update(status=status,error=error,finished_at=(job or {}).get('finished_at') or stamp(self.clock()))
        if job:run['size']=job.get('size')
        run['notification']='pending' if self.config['enabled'] else 'disabled'
        item=self.state['schedules'].get(run['schedule_id'])
        if item and status=='completed' and item['keep']>0:item['retention_pending']=True

    def reconcile(self,jobs):
        by_run={j.get('schedule_run_id'):j for j in jobs if j.get('schedule_run_id')}
        for run in self.state['runs']:
            if run['status'] not in ('starting','running'):continue
            job=by_run.get(run['id'])
            if not job:
                self.finish(run,'failed','CBU interrupted the scheduled launch before a backup record was available.')
                continue
            run['backup_id']=job['id']
            run['remote_status']=job.get('remote_status')
            if job['status'] in ACTIVE:run['status']='running'
            elif job['status']=='completed':
                if job.get('remote_status') in ('pending','running'):
                    run['status']='running'
                elif job.get('remote_status')=='failed':
                    self.finish(run,'failed','Local backup completed; remote copy failed: '+(job.get('remote_error') or 'Check Storage.'),job)
                else:self.finish(run,'completed',job=job)
            elif job['status']=='failed':self.finish(run,'failed',job.get('error') or 'Backup failed.',job)

    def busy(self,jobs):
        return self.restores.active() or bool(self.backups.worker and self.backups.worker.is_alive()) or any(
            j['status'] in ACTIVE or any(j.get(k) for k in ('restart_ids','restart_needed','helper','snapshot')) for j in jobs)

    def launch(self,run,item):
        run['status']='starting';self.save() # durable before the backup job is created
        try:
            metadata={'schedule_id':item['id'],'schedule_run_id':run['id'],'scheduled_for':run['due_at']}
            if item.get('remote_storage_id'):
                metadata.update(self.remotes.metadata(item['remote_storage_id'],item['keep']))
            if item['kind']=='project':job=projects.start_backup(self.backups,item['target'],True,schedule=metadata,mode=run['mode'])
            else:
                matches=[c for c in self.engine.containers() if item['target'] in [n.lstrip('/') for n in c.get('Names',[])]]
                if len(matches)!=1:raise BackupError('Scheduled container no longer exists under this name.')
                job=self.backups.start(matches[0]['Id'],run['mode'],True,schedule=metadata)
            run['backup_id']=job['id'];run['status']='running'
        except (BackupError,DockerError,StorageFull) as exc:
            self.finish(run,'failed',str(exc))
        except Exception:
            LOG.error('Scheduled backup launch failed')
            self.finish(run,'failed','Scheduled backup launch failed. Check CBU logs.')
        self.save()

    def prune(self,item):
        if not item['retention_pending']:return
        keep=item['keep']
        if not keep:item['retention_pending']=False;return
        # Missing files must never count toward the number of retained usable archives.
        jobs=sorted((j for j in self.backups._all() if j.get('schedule_id')==item['id'] and j.get('schedule_run_id')
                     and j['status']=='completed' and j.get('remote_status') not in ('pending','running','failed') and j.get('size') and self.backups.archive_path(j).is_file()),key=lambda j:(j['created_at'],j['id']),reverse=True)
        for job in jobs[keep:]:
            # Never delete a backup pinned by an HTTP download, import or unfinished recovery.
            try:self.backups.delete(job['id'])
            except BackupError:continue
            prior=next((r for r in self.state['runs'] if r['backup_id']==job['id']),None)
            if prior:prior['archive_deleted']=True
            latest=next((r for r in reversed(self.state['runs']) if r['schedule_id']==item['id'] and r['status']=='completed'),None)
            if latest:latest['retention_deleted']+=1
        remaining=[j for j in self.backups._all() if j.get('schedule_id')==item['id'] and j.get('schedule_run_id') and j['status']=='completed' and j.get('remote_status') not in ('pending','running','failed') and j.get('size') and self.backups.archive_path(j).is_file()]
        item['retention_pending']=len(remaining)>keep

    def tick(self):
        pending_notification=None
        with self.lock:
            before=json.dumps(self.state,sort_keys=True)
            now=self.clock()
            with self.backups.lock:jobs=self.backups._all()
            self.reconcile(jobs)
            for item in self.state['schedules'].values():
                if not item['enabled'] or not item['next_run'] or parse(item['next_run'])>now:continue
                due=parse(item['next_run'])
                item['next_run']=stamp(next_run(item,now))
                if any(r['schedule_id']==item['id'] and r['status'] in WAITING for r in self.state['runs']):
                    continue # coalesce, never queue duplicate work for the same schedule
                run=self._new(item,due,'scheduled')
                if now-due>GRACE:self.finish(run,'skipped','Missed backup window (more than 60 minutes late).')
            for run in self.state['runs']:
                if run['status']=='waiting' and now-parse(run['due_at'])>GRACE:
                    self.finish(run,'skipped','Backup window expired while waiting for another operation.')
            if json.dumps(self.state,sort_keys=True)!=before:self.save()
            # Use the same operations lock as the authenticated manual Backup/Restore endpoints.
            if self.operations.acquire(blocking=False):
                try:
                    with self.backups.lock:jobs=self.backups._all()
                    if not self.busy(jobs):
                        if self.import_guard.acquire(blocking=False):
                            try:
                                with self.backups.lock:
                                    for item in self.state['schedules'].values():self.prune(item)
                                ready=next((r for r in self.state['runs'] if r['status']=='waiting'),None)
                                if ready and not self.stop.is_set():
                                    item=self.state['schedules'].get(ready['schedule_id'])
                                    if item:self.launch(ready,item)
                                    else:self.finish(ready,'skipped','Schedule removed.')
                            finally:self.import_guard.release()
                finally:self.operations.release()
            run=next((r for r in self.state['runs'] if r.get('notification')=='pending'),None)
            if run:
                if self.config['enabled']:
                    run['notification']='sending';pending_notification=(run['id'],copy.deepcopy(run),copy.deepcopy(self.config))
                else:run['notification']='disabled'
            if json.dumps(self.state,sort_keys=True)!=before:self.save()
        if pending_notification:
            rid,run,config=pending_notification
            try:
                self.notifier(config['token'],config['chat_id'],f"CBU backup: {run['target']} ({run['kind']}) — {run['status'].upper()}\nRun: {run['id'][:8]}")
                status='sent'
            except Exception:
                LOG.warning('Scheduled Telegram notification failed')
                status='failed'
            with self.lock:
                current=next((r for r in self.state['runs'] if r['id']==rid),None)
                if current:current['notification']=status;self.save()
