"""Project inventory, coordinated backup and verified project bundles.

A project bundle is a gzip TAR containing complete single-container CBU members.
Shared storage is captured once per project backup (with sources stopped in
consistent mode); each portable member includes that capture, and restore recreates a single shared resource.
"""
import copy
import gzip
import hashlib
import json
import os
import re
import shutil
import tarfile
import threading
import uuid
from pathlib import Path
from datetime import datetime, timezone
from . import __version__
from .backup import BackupError, ACTIVE, now, write_json, sha256, source_name, external_mount, overlap, graceful_stop
from .docker_api import DockerError,DockerNotFound
from .restore_archive import RestoreError, stage_archive, read_json, validate_image, META_LIMIT, HEX
from .storage import GuardedWriter, ensure_space, StorageFull

PROJECT_LIMIT=64
PROJECT_NAME=re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$')
MEMBER_PATH=re.compile(r'^members/([0-9]{3})\.cbu$')


def labels(c):
    return (c.get('Config') or {}).get('Labels') or c.get('Labels') or {}


def project_name(c):
    lab=labels(c)
    return lab.get('com.docker.compose.project') or lab.get('cbu.project.name')


def occupied_project_names(engine):
    resources=engine.containers()+engine.networks()+engine.volumes()[0]
    return {name for resource in resources for key in ('com.docker.compose.project','cbu.project.name')
            if (name:=labels(resource).get(key))}


def service_name(c):
    lab=labels(c)
    return lab.get('com.docker.compose.service') or lab.get('cbu.project.service') or source_name(c)


def dependencies(c):
    lab=labels(c)
    value=lab.get('com.docker.compose.depends_on') or lab.get('cbu.project.depends_on') or ''
    result=[]
    for item in value.split(','):
        if not item:continue
        parts=item.split(':')
        condition=parts[1] if len(parts)>1 else 'service_started'
        if condition not in ('service_started','service_healthy','service_completed_successfully'):
            raise RestoreError('Unsupported dependency condition: '+condition)
        # Compose encodes service:condition:restart, newer releases may include required.
        required=not (len(parts)>3 and parts[3]=='false')
        result.append({'service':parts[0],'condition':condition,'required':required})
    return result


def pid_reference(c):
    mode=(c.get('HostConfig') or {}).get('PidMode') or ''
    return mode[len('container:'):] if mode.startswith('container:') else None


def reference_matches(ref,sources):
    """Match archived Docker container IDs or names, never a host-side lookup."""
    if not ref:return []
    ref=ref.lstrip('/')
    return [i for i,c in enumerate(sources)
            if c['Id']==ref or source_name(c)==ref
            or (re.fullmatch(r'[0-9a-f]{1,64}',ref) and c['Id'].startswith(ref))]


def pid_targets(sources):
    targets={}
    for i,c in enumerate(sources):
        ref=pid_reference(c)
        if ref is None:continue
        matches=reference_matches(ref,sources)
        if len(matches)!=1:
            raise RestoreError(source_name(c)+': PID namespace target is missing from the project or ambiguous. Back up the complete project.')
        target=matches[0]
        if target==i:
            raise RestoreError(source_name(c)+': PID namespace cannot reference itself.')
        targets[i]=target
    for i,target in targets.items():
        if target in targets or (sources[target].get('HostConfig') or {}).get('PidMode')=='host':
            raise RestoreError(source_name(sources[i])+': chained or host PID namespace targets are not supported; share a private project container PID namespace directly.')
    return targets


def verify_external_pid_users(manager,sources):
    """Do not stop a PID owner while another running container depends on it."""
    ids={c['Id'] for c in sources}
    for c in manager.engine.containers():
        if c['Id'] in ids or c.get('State') not in ('running','paused','restarting'):continue
        try:other=manager.engine.inspect_container(c['Id'])
        except DockerNotFound:continue # Container was removed during enumeration.
        ref=pid_reference(other)
        if ref is not None and reference_matches(ref,sources):
            raise BackupError(source_name(other)+': external PID namespace user of this project. Stop it before backing up the project.')


def ordered(sources):
    by_service={}
    warnings=[]
    for i,c in enumerate(sources):
        by_service.setdefault(service_name(c),[]).append(i)
    edges={i:set() for i in range(len(sources))}
    conditions={}
    for i,c in enumerate(sources):
        deps=dependencies(c);conditions[i]=[]
        for dep in deps:
            targets=by_service.get(dep['service'],[])
            if not targets:
                if dep['required']:
                    raise RestoreError('Required service missing from project: '+dep['service'])
                warnings.append('Optional service missing: '+dep['service'])
                continue
            edges[i].update(targets)
            conditions[i].extend({**dep,'index':j} for j in targets)
    for i,target in pid_targets(sources).items():
        edges[i].add(target)
        # PID sharing always requires a running owner, even without Compose labels
        # or when a Compose dependency is optional.
        if any(d['index']==target and d['condition']=='service_completed_successfully' for d in conditions[i]):
            raise RestoreError(source_name(sources[i])+': a PID namespace owner must remain running, not complete successfully.')
        started=next((d for d in conditions[i] if d['index']==target and d['condition']=='service_started'),None)
        if started:started['required']=True
        else:conditions[i].append({'service':service_name(sources[target]),'index':target,'condition':'service_started','required':True})
    result=[]
    while len(result)<len(sources):
        ready=[i for i in edges if i not in result and edges[i].issubset(result)]
        if not ready:raise RestoreError('Project dependency cycle; cannot determine safe startup order.')
        result.extend(ready)
    return result,conditions,warnings


def inventory(engine):
    projects={}
    for c in engine.containers():
        name=project_name(c)
        if not name:continue
        value=projects.setdefault(name,{'name':name,'members':[],'managed':False})
        value['managed']|=bool(labels(c).get('cbu.project.name'))
        value['members'].append({'id':c['Id'],'name':(c.get('Names') or [c['Id'][:12]])[0].lstrip('/'),
                                 'service':service_name(c),'state':c.get('State'),'image':c.get('Image')})
    return sorted(projects.values(),key=lambda p:p['name'])


def mount_key(m):
    return m['Type']+':'+(m.get('Name') or m.get('Source') or m['Destination'])


def check_overlapping_mounts(sources):
    ordinary={}
    for c in sources:
        for m in c.get('Mounts') or []:
            if external_mount(m):continue
            key=mount_key(m)
            for other,existing in ordinary.items():
                if key!=other and overlap(m.get('Source'),existing.get('Source')):
                    raise RestoreError('Overlapping distinct data mounts cannot preserve shared paths safely: '+key+' and '+other)
            ordinary[key]=m


LIVE_WARNING = 'Live project backup is not application-consistent or an atomic snapshot across containers. Database files may not be recoverable. Docker may briefly pause running members during image commit.'


def backup_plan(manager,name,mode='consistent'):
    if mode not in ('consistent','live'):raise BackupError('Invalid backup mode.')
    if not PROJECT_NAME.fullmatch(name):raise BackupError('Invalid project name.')
    groups={p['name']:p for p in inventory(manager.engine)}
    if name not in groups:raise BackupError('Compose project not found.')
    members=groups[name]['members']
    if not 1<=len(members)<=PROJECT_LIMIT:raise BackupError('Project must have 1–64 containers.')
    ids={c['id'] for c in members}
    raw=[];warnings=[];errors=[]
    for m in sorted(members,key=lambda c:c['name']):
        try:
            source,me,dm,mounts,warn,conflicts=manager.plan(m['id'],ids)
            if project_name(source)!=name:raise BackupError('Project membership changed; refresh.')
            raw.append((source,me,dm,mounts,warn))
            warnings.extend(warn)
            if conflicts and mode=='consistent':errors.append(source_name(source)+': external writable storage users: '+', '.join(conflicts))
        except (BackupError,DockerError) as exc:
            errors.append(m['name']+': '+str(exc))
    sources=[item[0] for item in raw]
    try:
        order,_,warn=ordered(sources);warnings.extend(warn)
        check_overlapping_mounts(sources)
        targets=pid_targets(sources)
        for i,target in targets.items():
            try:actual=manager.engine.inspect_container(pid_reference(sources[i]).lstrip('/'))
            except DockerNotFound as exc:
                raise RestoreError(source_name(sources[i])+': PID namespace owner cannot be resolved on the source Docker engine.') from exc
            if actual['Id']!=sources[target]['Id']:
                raise RestoreError(source_name(sources[i])+': PID namespace owner does not match the project member.')
            if sources[i]['State'].get('Running') and not sources[target]['State'].get('Running'):
                raise RestoreError(source_name(sources[i])+': running PID namespace user has a stopped owner.')
        if not errors:verify_external_pid_users(manager,sources)
    except (RestoreError,BackupError,DockerError) as exc:
        errors.append(str(exc));order=list(range(len(sources)))
    for c in sources:
        hc=c['HostConfig']
        if any(str(hc.get(k,'')).startswith('container:') for k in ('NetworkMode','IpcMode')) or hc.get('Links') or hc.get('VolumesFrom'):
            errors.append(source_name(c)+': Network/IPC namespace sharing, legacy links and VolumesFrom are not yet portable.')
    if not sources:errors.append('No supported project members.')
    if not errors and not any(dependencies(c) or pid_reference(c) is not None for c in sources):
        warnings.append('No explicit dependency metadata found. Stable name order will be used.')
    if mode=='consistent' and not errors and any(pid_reference(c) is not None for c in sources):
        warnings.append('Shared PID namespaces are preserved within the project. Running PID owners receive SIGCONT after their users stop, before graceful shutdown.')
    if mode=='consistent':
        warnings.append('All running project containers are stopped together for a consistent backup, then restarted in dependency order. External host writers are not detected.')
    else:
        warnings.append(LIVE_WARNING)
    from .project_source import preview
    source_preview=preview(manager,sources,raw)
    if source_preview['warning']:warnings.append(source_preview['warning'])
    ensure_space(manager.root)
    return {'name':name,'members':[{'id':c['Id'],'name':source_name(c),'service':service_name(c),'running':bool(c['State'].get('Running'))} for c in sources],
            'startup_order':[source_name(sources[i]) for i in order],'errors':list(dict.fromkeys(errors)),'warnings':list(dict.fromkeys(warnings)),
            'free_bytes':shutil.disk_usage(manager.root).free,'source_files':source_preview},raw,order


def start_backup(manager,name,confirmed,schedule=None,archive_password=None,mode='consistent'):
    password=manager.encryption_password(archive_password)
    if not confirmed or mode not in ('consistent','live'):raise BackupError('Explicit confirmation and a valid backup mode are required.')
    with manager.lock:
        if (manager.worker and manager.worker.is_alive()) or any(j['status'] in ACTIVE or j.get('restart_needed') or j.get('restart_ids') or j.get('helper') or j.get('snapshot') for j in manager._all()):
            raise BackupError('A backup or recovery is already in progress.')
        plan,_,_=backup_plan(manager,name,mode)
        if plan['errors']:raise BackupError('; '.join(plan['errors']))
        jid=uuid.uuid4().hex
        safe=re.sub(r'[^a-zA-Z0-9_.-]','_',name)[:64]
        job={'id':jid,'kind':'project','container_id':None,'container_name':name,'member_count':len(plan['members']),
             'mode':mode,'status':'queued','progress':0,'stage':'Queued','created_at':now(),
             'filename':f'{safe}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{jid[:8]}.cbp',
             'warnings':plan['warnings'],'source_expected':bool(plan['source_files']['available']),'restart_ids':[],'restart_needed':False,'helper':None,'snapshot':None,'error':None}
        if schedule:job.update(schedule)
        manager._write(job)
        manager.worker=threading.Thread(target=run_backup,args=(manager,job,[m['id'] for m in plan['members']],password),daemon=True,name='cbu-project-backup')
        manager.worker.start()
        return manager.public(job)


def pack(path,root,manifest,files,storage,password=None,metadata=None):
    with os.fdopen(os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as raw:
        from .archive_crypto import archive_output
        with archive_output(raw,storage,password,metadata) as output:
            with gzip.GzipFile(fileobj=output,mode='wb',compresslevel=3,mtime=0) as compressed:
                with tarfile.open(fileobj=compressed,mode='w|',format=tarfile.PAX_FORMAT) as archive:
                    archive.add(manifest,arcname='manifest.json',recursive=False)
                    for f in files:archive.add(f,arcname=f.relative_to(root).as_posix(),recursive=False)
        raw.flush();os.fsync(raw.fileno())


def mount_changes(before,after):
    """Compare the complete mount descriptors, independent of API list order.

    Docker can enumerate a container's mount-point map in a different order on
    each inspect. Do not ignore any descriptor fields, added/removed mounts, or
    duplicate entries: only the ordering of mount entries is insignificant.
    """
    def grouped(mounts):
        result={}
        for mount in mounts:
            result.setdefault(mount['Destination'],[]).append(
                json.dumps(mount,sort_keys=True,separators=(',',':')))
        return {destination:sorted(entries) for destination,entries in result.items()}
    original=grouped(before);current=grouped(after)
    differences=[]
    for destination in sorted(set(original)|set(current)):
        old=original.get(destination);new=current.get(destination)
        if old==new:continue
        if old is None:reason='added'
        elif new is None:reason='removed'
        elif len(old)==len(new)==1:
            old_fields=json.loads(old[0]);new_fields=json.loads(new[0])
            fields=[k for k in sorted(set(old_fields)|set(new_fields))
                    if k not in old_fields or k not in new_fields or old_fields[k]!=new_fields[k]]
            reason='changed fields: '+', '.join(fields)
        else:reason='mount entries changed'
        differences.append(destination+' ('+reason+')')
    return differences


def stopped_marker(source):
    state=source.get('State') or {}
    return (state.get('StartedAt'),state.get('FinishedAt'),source.get('RestartCount'))


def verify_project_membership(manager,name,expected):
    actual={c['Id'] for c in manager.engine.containers() if project_name(c)==name}
    if actual!=set(expected):
        raise BackupError('Project membership changed during backup. Stop external deployment automation and retry.')


def verify_member_state(manager,source,mounts,expected,marker,live=False):
    name=source_name(source)
    try:
        current,_,_,current_mounts,_,conflicts=manager.plan(source['Id'],expected)
    except (BackupError,DockerError) as exc:
        raise BackupError('Project member '+name+': '+str(exc)) from exc
    state=current.get('State') or {}
    if bool(state.get('Running'))!=(live and bool(source['State'].get('Running'))) or state.get('Restarting') or stopped_marker(current)!=marker:
        raise BackupError('Project member restarted or changed runtime state during backup: '+name+'. Stop external restart automation and retry.')
    if current.get('Id')!=source['Id'] or project_name(current)!=project_name(source) or current.get('Image')!=source.get('Image') or source_name(current)!=name:
        raise BackupError('Project member identity changed during backup: '+name)
    if pid_reference(current)!=pid_reference(source):
        raise BackupError('Project PID namespace configuration changed during backup: '+name)
    changes=mount_changes(mounts,current_mounts)
    if changes:
        raise BackupError('Project mount configuration changed for '+name+': '+ '; '.join(changes))
    if conflicts and not live:
        raise BackupError('External writable storage users detected for '+name+': '+', '.join(sorted(set(conflicts)))+'. Stop these containers before retrying.')



def run_backup(manager,job,expected,password=None):
    jid=job['id'];work=manager.project_work/jid;part=manager.archives/(jid+'.part')
    try:
        manager._update(job,2,'Checking project')
        mode=job['mode'];live=mode=='live'
        plan,raw,order=backup_plan(manager,job['container_name'],mode)
        if plan['errors']:raise BackupError('; '.join(plan['errors']))
        job['warnings']=list(dict.fromkeys(job['warnings']+plan['warnings']))
        if job.get('source_expected') and not plan['source_files']['available']:
            raise BackupError('Compose source files became unavailable after preflight. Refresh the project before retrying.')
        if set(expected)!={r[0]['Id'] for r in raw}:raise BackupError('Project membership changed before backup.')
        work.mkdir(mode=0o700);(work/'members').mkdir(mode=0o700)
        sources=[item[0] for item in raw]
        job['restart_ids']=[sources[i]['Id'] for i in order if not live and sources[i]['State'].get('Running')]
        # Persist all originally running IDs before any stop. Recovery ignores IDs already running.
        manager._write(job)
        stopped_markers={}
        pid_owners=set(pid_targets(sources).values())
        for index in reversed(order):
            source=sources[index]
            if not live and source['State'].get('Running'):
                manager._update(job,5,'Stopping '+source_name(source))
                verify_external_pid_users(manager,[source])
                if index in pid_owners:
                    # Namespace users are stopped first. A spool guard (for example)
                    # may have sent SIGSTOP to PID 1; resume it for graceful shutdown.
                    manager.engine.resume_container_process(source['Id'])
                stopped=graceful_stop(manager.engine,source,'Project member did not stop cleanly: '+source_name(source))
                stopped_markers[source['Id']]=stopped_marker(stopped)
            else:
                stopped_markers[source['Id']]=stopped_marker(source)
        verify_project_membership(manager,job['container_name'],expected)
        from .stack_restore import engine_fingerprint
        source_engine=engine_fingerprint(manager.engine)
        cache={};members=[]
        for index in order:
            source,me,dm,mounts,warn=raw[index]
            progress=10+int(75*len(members)/len(raw));name=source_name(source)
            manager._update(job,progress,('Verifying live member: ' if live else 'Verifying stopped member: ')+name)
            verify_member_state(manager,source,mounts,set(expected),stopped_markers[source['Id']],live=live)
            manager._update(job,progress,'Capturing '+name)
            stage=work/'capture'/str(index).zfill(3);stage.mkdir(mode=0o700,parents=True)
            write_json(stage/'container.json',source)
            manager._update(job,progress,'Reading original image: '+name)
            write_json(stage/'image-original.json',manager.engine.inspect_image(source['Image']))
            networks={}
            for n,e in (source.get('NetworkSettings',{}).get('Networks') or {}).items():
                manager._update(job,progress,'Reading network '+n+': '+name)
                networks[n]=manager.engine.inspect_network(e.get('NetworkID') or n)
            write_json(stage/'networks.json',networks)
            volumes={}
            for m in mounts:
                if m['Type']=='volume':
                    manager._update(job,progress,'Reading volume '+m['Name']+': '+name)
                    volumes[m['Name']]=manager.engine.inspect_volume(m['Name'])
            write_json(stage/'volumes.json',volumes)
            member_id=uuid.uuid4().hex;tag='cbu-snapshot:'+member_id
            job['snapshot']=tag;manager._write(job)
            manager._update(job,progress,'Creating image snapshot: '+name)
            image_id=manager.engine.commit_container(source['Id'],tag,pause=live and bool(source['State'].get('Running')))
            manager._update(job,progress,'Inspecting image snapshot: '+name)
            snapshot=manager.snapshot_metadata(tag,image_id)
            write_json(stage/'image-snapshot.json',snapshot)
            entries=[]
            for i,m in enumerate(mounts):
                if external_mount(m):
                    entries.append({'mount':m,'kind':'external','archive':None});continue
                key=mount_key(m)
                if key not in cache:
                    manager._update(job,progress,f'Copying mount {i+1} of {len(mounts)}: '+name)
                    entry=manager.copy_mount(job,stage,i,m,me,dm)
                    cache[key]=(entry['kind'],stage/entry['archive'] if entry['archive'] else None)
                else:
                    kind,original=cache[key]
                    if original:
                        dest=stage/'mounts'/str(i).zfill(3);dest.mkdir(mode=0o700,parents=True)
                        os.link(original,dest/'data.tar')
                        write_json(dest/'kind.json',{'kind':kind})
                        entry={'mount':m,'kind':kind,'archive':(dest/'data.tar').relative_to(stage).as_posix()}
                    else:entry={'mount':m,'kind':'external','archive':None}
                entries.append(entry)
            manager._update(job,progress,'Exporting image and layers: '+name)
            (stage/'images').mkdir(mode=0o700)
            with os.fdopen(os.open(stage/'images/image.tar',os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as out:
                manager.engine.save_image(tag,GuardedWriter(out,manager.root))
            identity=validate_image(stage/'images/image.tar',tag,image_id)
            manager.verify_snapshot_metadata(snapshot,identity)
            manager._cleanup_snapshot(job)
            files=sorted(p for p in stage.rglob('*') if p.is_file())
            checks={p.relative_to(stage).as_posix():{'size':p.stat().st_size,'sha256':sha256(p)} for p in files}
            manifest={'format':'CBU','format_version':2,'cbu_version':__version__,'created_at':job['created_at'],'backup_id':member_id,
                      'mode':mode,'container_id':source['Id'],'container_name':source_name(source),
                      'image':{'tag':tag,'id':image_id,'config_digest':identity['config_digest'],'archive':'images/image.tar'},'mounts':entries,'warnings':warn+([LIVE_WARNING] if live else []),
                      'files':checks,'source_docker':manager.engine.version(),'source_engine':source_engine}
            write_json(stage/'manifest.json',manifest)
            member_path=work/'members'/(str(index).zfill(3)+'.cbu')
            manager._update(job,progress,'Packing member: '+name)
            pack(member_path,stage,stage/'manifest.json',files,manager.root)
            # Retain only mount cache data until all members are captured.
            shutil.rmtree(stage/'images')
            members.append({'index':index,'path':member_path.relative_to(work).as_posix(),'name':source_name(source),
                            'size':member_path.stat().st_size,'sha256':sha256(member_path)})
        # Recheck every member after all data is captured, before publishing a
        # consistent archive or intentionally restarting any source.
        manager._update(job,85,'Verifying captured project')
        verify_project_membership(manager,job['container_name'],expected)
        for source,_,_,mounts,_ in raw:
            verify_member_state(manager,source,mounts,set(expected),stopped_markers[source['Id']],live=live)
        from .project_source import capture
        manager._update(job,85,'Capturing Compose project files')
        source_files,source_warnings=capture(manager,job,sources,raw,work)
        if (job.get('source_expected') or plan['source_files']['available']) and not source_files:
            raise BackupError('Compose source preview was available, but capture failed. No incomplete project archive was published. '+('; '.join(source_warnings)))
        job['warnings'].extend(source_warnings)
        if not live:
            manager._update(job,86,'Restarting original project')
            manager._restart(job)
        shutil.rmtree(work/'capture')
        meta={'format':'CBU-PROJECT','format_version':1,'cbu_version':__version__,'project_name':job['container_name'],
              'created_at':job['created_at'],'mode':mode,'members':sorted(members,key=lambda m:m['index']),'warnings':job['warnings']}
        if source_files:meta['format_version']=2;meta['source_files']=source_files
        write_json(work/'manifest.json',meta)
        manager._update(job,93,'Finalizing project archive')
        bundle_files=[work/m['path'] for m in meta['members']]
        if source_files:bundle_files.append(work/source_files['path'])
        pack(part,work,work/'manifest.json',bundle_files,manager.root,password,manager.archive_metadata(job))
        digest=sha256(part);size=part.stat().st_size
        os.replace(part,manager.named_archive_path(job))
        job.update(status='completed',progress=100,stage='Completed',finished_at=now(),size=size,sha256=digest,encrypted=bool(password));manager._write(job)
        manager._discard_work(jid)
    except Exception as exc:
        manager._record_failed(job,exc,(BackupError,RestoreError,DockerError,StorageFull),'Project backup failed. Check CBU logs.')
        if manager._recover(job):manager._discard_files(jid)
        manager._write(job)


def member_root(root,index):
    return root/'members'/str(index).zfill(3)


def stage_project(path,root):
    root.mkdir(mode=0o700,parents=True)
    try:
        manifest=None;seen=set();mapping={}
        with tarfile.open(path,'r|gz') as archive:
            for m in archive:
                if not m.isreg() or m.name in seen:raise RestoreError('Unsafe project archive member.')
                seen.add(m.name)
                if manifest is None:
                    if m.name!='manifest.json' or m.size>META_LIMIT:raise RestoreError('Missing project manifest.')
                    manifest=json.load(archive.extractfile(m))
                    if not isinstance(manifest,dict) or manifest.get('format')!='CBU-PROJECT' or manifest.get('format_version') not in (1,2):
                        raise RestoreError('Unsupported project archive format.')
                    if not isinstance(manifest.get('project_name'),str) or not PROJECT_NAME.fullmatch(manifest['project_name']):
                        raise RestoreError('Invalid project name.')
                    members=manifest.get('members')
                    if not isinstance(members,list) or not 1<=len(members)<=PROJECT_LIMIT:raise RestoreError('Invalid project member count.')
                    for i,entry in enumerate(members):
                        expected=f'members/{i:03}.cbu'
                        if entry.get('index')!=i or entry.get('path')!=expected or type(entry.get('size')) is not int or entry['size']<=0 or not isinstance(entry.get('sha256'),str) or not HEX.fullmatch(entry['sha256']):
                            raise RestoreError('Invalid project member manifest.')
                        mapping[expected]=entry
                    if manifest['format_version']==2:
                        from .project_files import validate_entry,BUNDLE
                        validate_entry(manifest.get('source_files'))
                        mapping[BUNDLE]=manifest['source_files']
                    elif 'source_files' in manifest:raise RestoreError('Unexpected Compose source archive metadata.')
                    continue
                entry=mapping.get(m.name)
                if not entry or m.size!=entry['size']:raise RestoreError('Unexpected project archive member.')
                ensure_space(root,m.size)
                temp=root/'member.part';digest=hashlib.sha256()
                with os.fdopen(os.open(temp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as out:
                    writer=GuardedWriter(out,root);f=archive.extractfile(m)
                    while chunk:=f.read(1024*1024):digest.update(chunk);writer.write(chunk)
                if temp.stat().st_size!=m.size or digest.hexdigest()!=entry['sha256']:raise RestoreError('Project member checksum mismatch.')
                if m.name=='project-files.tar':
                    from .project_files import inspect_bundle
                    inspect_bundle(temp,entry);os.replace(temp,root/m.name)
                else:
                    stage_archive(temp,member_root(root,entry['index']));temp.unlink()
        if manifest is None or seen-{'manifest.json'}!=set(mapping):raise RestoreError('Incomplete project archive.')
        sources=[];ids=set();names=set();tags=set();shared={};network_defs={}
        for m in manifest['members']:
            target=member_root(root,m['index']);src=read_json(target/'container.json');mf=read_json(target/'manifest.json')
            name=source_name(src)
            if project_name(src)!=manifest['project_name'] or name!=m['name'] or name!=mf['container_name'] or src['Id'] in ids or name in names or mf['image']['tag'] in tags:
                raise RestoreError('Project member identity or membership mismatch.')
            ids.add(src['Id']);names.add(name);tags.add(mf['image']['tag']);sources.append(src)
            for entry in mf['mounts']:
                if entry['mount']['Type']=='tmpfs':continue
                key=mount_key(entry['mount'])
                signature=(entry['kind'],mf['files'][entry['archive']]['sha256'] if entry['archive'] else None)
                if key in shared and shared[key]!=signature:raise RestoreError('Shared mount data differs across project members.')
                shared[key]=signature
            for n,definition in read_json(target/'networks.json').items():
                # Container endpoint membership may differ, but configuration must be identical.
                sig={k:v for k,v in definition.items() if k in ('Driver','IPAM','Options','EnableIPv4','EnableIPv6','Internal','Attachable','Id')}
                if n in network_defs and sig!=network_defs[n]:raise RestoreError('Shared network definitions differ.')
                network_defs[n]=sig
        check_overlapping_mounts(sources);ordered(sources)
        write_json(root/'manifest.json',manifest)
        return manifest
    except Exception as exc:
        shutil.rmtree(root,ignore_errors=True)
        if isinstance(exc,RestoreError):raise
        if isinstance(exc,StorageFull):raise RestoreError(str(exc)) from exc
        raise RestoreError('Invalid or corrupt project archive.') from exc
