"""Project-wide preflight and coordinated restore using the single-container engine."""
import logging
import threading
import time
import uuid
from .backup import now
from .docker_api import DockerError
from .restore import valid_name,suggest
from .restore_archive import RestoreError,read_json
from .projects import occupied_project_names,member_root,ordered,pid_targets,service_name,source_name
from .storage import StorageFull

LOG=logging.getLogger(__name__)


def plan_project(manager,iid,options=None):
    root=manager.import_path(iid)
    manifest=read_json(root/'manifest.json')
    if manifest.get('format')!='CBU-PROJECT':raise RestoreError('Select a verified project archive.')
    sources=[read_json(member_root(root,m['index'])/'container.json') for m in manifest['members']]
    order,conditions,warnings=ordered(sources)
    targets=pid_targets(sources)
    warnings=list(manifest.get('warnings') or [])+warnings
    names=occupied_project_names(manager.engine)
    original=valid_name(manifest['project_name'])
    name=suggest(original,names) if options is None else valid_name(options.get('name'))
    errors=[]
    if name in names:errors.append('Project name is already in use: '+name)
    if name!=original:warnings.append('Project name changed: '+original+' → '+name)
    if options is not None:
        edits=options.get('members')
        if not isinstance(edits,list) or len(edits)!=len(sources) or {m.get('index') for m in edits}!=set(range(len(sources))):
            raise RestoreError('Project restore options must include every member exactly once.')
        edits={m['index']:m for m in edits}
    else:edits={}
    context={'names':set(),'ports':set(),'mounts':{},'networks':{},'image_targets':set(),'stack_name':name,'restore_group':uuid.uuid4().hex}
    plans={}
    for index in order:
        p=manager.plan(iid,edits.get(index),root=member_root(root,index),group=context,pid_target_index=targets.get(index))
        p.update(index=index,service=service_name(sources[index]),dependencies=conditions[index],stack_name=name)
        if index in targets:
            p['pid_target_index']=targets[index]
            p['warnings'].append('PID namespace will be joined to restored container '+plans[targets[index]]['name']+'.')
        plans[index]=p
        errors.extend(p['name']+': '+e for e in p['errors'])
    for index in order:
        if not plans[index]['start']:continue
        for dep in conditions[index]:
            target=plans[dep['index']];src=sources[dep['index']]
            completed=dep['condition']=='service_completed_successfully' and src.get('State',{}).get('Status')=='exited' and src['State'].get('ExitCode')==0
            if not target['start']:
                if completed:
                    warnings.append(target['name']+' was successfully completed at backup; it will not be rerun unless Start is selected.')
                elif dep['required']:
                    errors.append(plans[index]['name']+': required dependency '+target['name']+' must be started.')
                else:warnings.append('Optional dependency will not be started: '+target['name'])
            if target['start'] and dep['condition']=='service_healthy' and not (src.get('Config',{}).get('Healthcheck') or {}).get('Test'):
                errors.append(target['name']+': service_healthy requires an archived healthcheck.')
    warnings.append('Project services are recreated as a CBU-managed group with Compose project/service labels and original service DNS aliases. Portainer can discover the group as an external stack; original Compose YAML is not available. Do not redeploy with Compose without reviewing the configuration.')
    warnings.append('New isolated networks and new volumes protect existing projects. External services, physical LAN addresses and application-level dependencies need review.')
    return {'id':iid,'kind':'project','name':name,'original_name':original,'members':[plans[i] for i in order],
            'warnings':list(dict.fromkeys(warnings)),'errors':list(dict.fromkeys(errors))}


def public_plan(value):
    return {**value,'members':[{k:v for k,v in p.items() if k!='network_definitions'} for p in value['members']]}


def start_project(manager,iid,options,confirmed):
    if not confirmed:raise RestoreError('Confirm trusted archive and project restore configuration.')
    with manager.lock:
        if manager.active():raise RestoreError('A restore operation is already running.')
        plan=plan_project(manager,iid,options)
        if plan['errors']:raise RestoreError('; '.join(plan['errors']))
        job={'id':uuid.uuid4().hex,'kind':'project','import_id':iid,'name':plan['name'],'status':'queued','stage':'Queued',
             'progress':0,'created_at':now(),'warnings':plan['warnings'],'resources':{'volumes':[],'networks':[],'bind_paths':[],'containers':[],'images':[]},
             'members':[{'index':p['index'],'name':p['name'],'service':p['service'],'state':'queued'} for p in plan['members']],'helper':None}
        manager.write_job(job)
        manager.worker=threading.Thread(target=run_project,args=(manager,job,plan),daemon=True,name='cbu-project-restore')
        manager.worker.start()
        return manager.public(job)


def refresh_state(manager,entry):
    if not entry.get('id'):return {}
    result=manager.engine.inspect_container(entry['id'])
    state=result.get('State') or {};ns=result.get('NetworkSettings') or {}
    entry.update(state=state.get('Status') or ('running' if state.get('Running') else 'unknown'),
                 health=(state.get('Health') or {}).get('Status'),exit_code=state.get('ExitCode'),
                 ports=ns.get('Ports') or {},networks={n:{'ipv4':e.get('IPAddress') or '','ipv6':e.get('GlobalIPv6Address') or ''} for n,e in (ns.get('Networks') or {}).items()})
    return state


def wait_condition(manager,job,entry,condition,timeout=180):
    limit=time.monotonic()+timeout
    while True:
        state=refresh_state(manager,entry);manager.write_job(job)
        running=bool(state.get('Running'))
        if condition=='service_started' and running:return
        if condition=='service_healthy' and running and entry.get('health')=='healthy':return
        if condition=='service_completed_successfully' and entry.get('state')=='exited' and entry.get('exit_code')==0:return
        if entry.get('state') in ('exited','dead') or entry.get('health')=='unhealthy' or time.monotonic()>=limit:
            raise RestoreError(entry['name']+' did not satisfy '+condition+'; check Docker logs.')
        time.sleep(2)


def run_project(manager,job,plan):
    shared={'name':plan['name'],'mounts':{},'networks':set(),'pid_containers':{}}
    by_index={m['index']:m for m in job['members']}
    choices={p['index']:p for p in plan['members']}
    count=len(choices)
    try:
        root=manager.import_path(job['import_id'])
        if plan['name'] in occupied_project_names(manager.engine):raise RestoreError('Project name became occupied.')
        for i,p in enumerate(plan['members']):
            entry=by_index[p['index']];entry['state']='creating'
            job.update(member_offset=int(75*i/count),member_span=max(1,int(75/count)),member_label=entry['name'])
            manager.write_job(job)
            cid=manager.materialize(job,p,member_root(root,p['index']),shared,p['index'])
            shared['pid_containers'][p['index']]=cid
            entry['id']=cid;entry['state']='created';manager.write_job(job)
        for k in ('member_offset','member_span','member_label'):job.pop(k,None)
        # All containers, volumes and networks exist before any service starts.
        completed_targets={d['index'] for p in plan['members'] if p['start'] for d in p['dependencies'] if d['condition']=='service_completed_successfully'}
        for i,p in enumerate(plan['members']):
            entry=by_index[p['index']]
            manager.update(job,'Starting '+p['name'] if p['start'] else 'Preserving stopped '+p['name'],75+int(22*i/count))
            if not p['start']:refresh_state(manager,entry);manager.write_job(job);continue
            for dep in p['dependencies']:
                target=by_index[dep['index']]
                if not choices[dep['index']]['start']:continue # preflight validated archived completed / optional
                try:wait_condition(manager,job,target,dep['condition'])
                except RestoreError as exc:
                    if dep['required']:raise
                    job['warnings'].append(str(exc))
            manager.engine.start_container(entry['id'])
            state=refresh_state(manager,entry);manager.write_job(job)
            if not state.get('Running') and p['index'] not in completed_targets:
                raise RestoreError(entry['name']+' was created but is not running.')
        for p in plan['members']:
            entry=by_index[p['index']]
            if p['start'] and p['index'] in completed_targets:
                wait_condition(manager,job,entry,'service_completed_successfully')
            else:
                state=refresh_state(manager,entry)
                if p['start'] and not state.get('Running'):raise RestoreError(entry['name']+' stopped during project startup.')
            if entry.get('health') in ('starting','unhealthy'):
                job['warnings'].append(entry['name']+': health is '+entry['health']+'; verify application readiness.')
        job.update(status='completed',stage='Completed',progress=100,finished_at=now());manager.write_job(job)
    except Exception as exc:
        LOG.exception('Project restore failed: %s',job['id'])
        try:manager.remove_helper(job)
        except Exception:job['warnings'].append('Restore helper cleanup failed.')
        for entry in job['members']:
            try:refresh_state(manager,entry)
            except Exception:pass
        job.update(status='failed',stage='Failed',finished_at=now(),error=str(exc) if isinstance(exc,(RestoreError,DockerError,StorageFull)) else 'Project restore failed. Check CBU logs.')
        job['warnings'].append('Created resources are retained for review. Existing resources are not deleted or overwritten.')
        manager.write_job(job)
