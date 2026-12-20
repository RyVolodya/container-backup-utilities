"""Provenance and ownership checks for incremental restoration of Compose stacks."""
import hashlib
import json
import re
import uuid
from .docker_api import DockerError
from .restore_archive import RestoreError,read_json

PREFIX='cbu.project.'
GROUP=PREFIX+'restore_group'
SOURCE=PREFIX+'source_stack'
ENGINE=PREFIX+'source_engine'
NETWORKS=PREFIX+'source_networks'
RESOURCE=PREFIX+'source_resource'
RESOURCE_ID=PREFIX+'source_resource_id'
JOB='cbu.restore.job'
HEX=re.compile(r'^[0-9a-f]{64}$')
TOKEN=re.compile(r'^[0-9a-f]{32}$')


def engine_fingerprint(engine):
    try:value=engine.info().get('ID')
    except DockerError:return ''
    return hashlib.sha256(value.encode()).hexdigest() if isinstance(value,str) and value else ''


def origin(manifest,source,networks):
    from .projects import project_name
    fingerprint=manifest.get('source_engine','')
    if not isinstance(fingerprint,str) or not HEX.fullmatch(fingerprint):fingerprint=''
    endpoints=(source.get('NetworkSettings') or {}).get('Networks') or {}
    ids=sorted({v for name,e in endpoints.items() for v in [(networks.get(name) or {}).get('Id') or e.get('NetworkID')]
                if isinstance(v,str) and 0<len(v)<=128})
    return {'source':project_name(source) or '', 'engine':fingerprint,'network_ids':ids}


def identity_labels(stack,group,identity):
    return {PREFIX+'name':stack,GROUP:group,SOURCE:identity['source'],ENGINE:identity['engine'],
            NETWORKS:json.dumps(identity['network_ids'],separators=(',',':'))}


def resource_labels(stack,group,identity,key,resource_id,job):
    return identity_labels(stack,group,identity)|{RESOURCE:key,RESOURCE_ID:resource_id,JOB:job}


def inventory(engine):
    from .projects import labels
    groups={}
    for kind,items in (('container',engine.containers()),('network',engine.networks()),('volume',engine.volumes()[0])):
        for item in items:
            lab=labels(item)
            for name in {lab.get(PREFIX+'name'),lab.get('com.docker.compose.project')}-{None,''}:
                groups.setdefault(name,[]).append((kind,item,lab))
    return groups


def completed(manager,job):
    if not isinstance(job,str) or not TOKEN.fullmatch(job):return False
    path=manager.jobs/(job+'.json')
    return path.is_file() and read_json(path).get('status')=='completed'


def match_group(manager,items,identity):
    """Only join a single CBU group with at least one successfully restored member."""
    if not items:return None
    tokens={lab.get(GROUP) for _,_,lab in items}
    if len(tokens)!=1:return None
    token=next(iter(tokens))
    if not isinstance(token,str) or not TOKEN.fullmatch(token):return None
    if any(lab.get(SOURCE)!=identity['source'] for _,_,lab in items):return None
    if not any(kind=='container' and completed(manager,lab.get(JOB)) for kind,_,lab in items):return None
    fingerprints={lab.get(ENGINE) for _,_,lab in items if lab.get(ENGINE)}
    if len(fingerprints)>1 or (fingerprints and identity['engine'] and identity['engine'] not in fingerprints):return None
    verified=bool(identity['engine'] and identity['engine'] in fingerprints)
    if not verified:
        for _,_,lab in items:
            try:network_ids=json.loads(lab.get(NETWORKS,'[]'))
            except (ValueError,TypeError):continue
            if isinstance(network_ids,list) and set(identity['network_ids']).intersection(v for v in network_ids if isinstance(v,str)):
                verified=True;break
    return {'id':token,'verified':verified}


def choose_stack(manager,identity,options,warnings,errors):
    from .restore import suggest,valid_name
    source=valid_name(identity['source'])
    existing=inventory(manager.engine)
    candidates={name:match for name,items in existing.items() if (match:=match_group(manager,items,identity))}
    requested=options.get('stack_name') if options is not None else None
    allow=bool(options and options.get('allow_unverified_stack'))
    if requested is None:
        verified=[name for name,v in candidates.items() if v['verified']]
        uncertain=[name for name,v in candidates.items() if not v['verified']]
        if source in verified or len(verified)==1:name=source if source in verified else verified[0]
        elif not verified and (source in uncertain or len(uncertain)==1):name=source if source in uncertain else uncertain[0]
        else:
            name=suggest(source,set(existing))
            if len(verified)>1:warnings.append('More than one matching restored stack exists. Enter the intended stack name to join it.')
    else:name=valid_name(requested) if requested else ''
    match=candidates.get(name)
    joining=bool(match)
    requires_confirmation=bool(match and not match['verified'])
    if name in existing and not match:errors.append('Stack name is already in use by an unrelated or unverified restore: '+name)
    if requires_confirmation and not allow:
        errors.append('Confirm joining this previously restored stack: source identity cannot be verified from this legacy archive.')
    if joining:
        warnings.append('Join existing restored stack '+name+'. Matching restored networks and volumes will be reused; shared volume contents will not be overwritten.')
    if name!=source:warnings.append('Stack name changed: '+source+' → '+(name or '(none)'))
    if requires_confirmation:warnings.append('Legacy archive: verify both backups came from the same source project before joining.')
    return {'name':name,'group':match['id'] if match else uuid.uuid4().hex,'joining':joining,
            'requires_confirmation':requires_confirmation,'allow_unverified':allow,
            'candidates':sorted(candidates),'identity':identity}


def check_stack(manager,stack,group,identity,job,joining=False,allow_unverified=False):
    if not stack:return
    items=inventory(manager.engine).get(stack,[])
    other=[(kind,item,lab) for kind,item,lab in items if lab.get(JOB)!=job]
    if any(lab.get(GROUP)!=group or lab.get(SOURCE)!=identity['source'] for _,_,lab in items):
        raise RestoreError('Stack name became occupied by another project: '+stack)
    if joining:
        match=match_group(manager,other,identity)
        if not match or match['id']!=group or (not match['verified'] and not allow_unverified):
            raise RestoreError('Existing restored stack changed; check configuration again.')
    elif other:
        raise RestoreError('Stack name became occupied: '+stack)


def find_resource(items,stack,group,key,source_id):
    from .projects import labels
    matches=[item for item in items if labels(item).get(GROUP)==group and labels(item).get(PREFIX+'name')==stack
             and labels(item).get(RESOURCE)==key]
    if len(matches)>1:raise RestoreError('Multiple restored resources match '+key+'; manual review required.')
    if not matches:return None
    item=matches[0]
    if source_id and labels(item).get(RESOURCE_ID)!=source_id:
        raise RestoreError('Source resource identity changed since the previous backup: '+key)
    return item


def verify_resource(manager,item,stack,group,key,source_id,require_completed=False):
    from .projects import labels
    lab=labels(item)
    if (lab.get(GROUP)!=group or lab.get(PREFIX+'name')!=stack or lab.get(RESOURCE)!=key
            or (source_id and lab.get(RESOURCE_ID)!=source_id)
            or (require_completed and not completed(manager,lab.get(JOB)))):
        raise RestoreError('Restored resource ownership or completion could not be verified: '+key)
