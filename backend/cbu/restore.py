"""Plan and restore a standalone container. Never overwrite an existing container or volume."""
import copy
import ipaddress
import json
import logging
import os
import posixpath
import re
import shutil
import threading
import tempfile
import tarfile
import uuid
from pathlib import Path
from .backup import now,write_json,sha256,JOB_ID
from .docker_api import DockerError,DockerNotFound,helper_image_reference,create_cbu_helper
from .restore_archive import RestoreError,read_json,stage_archive,validate_image
from .storage import ensure_space,StorageFull,GuardedWriter
from .image_names import plan_image,inspect_optional
from . import stack_restore as stacks

LOG=logging.getLogger(__name__)
NAME=re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$')
BUILTIN={'bridge','host','none'}
HOST_KEYS=set('CapAdd CapDrop Cgroup CgroupParent CgroupnsMode CpuCount CpuPercent CpuPeriod CpuQuota CpuRealtimePeriod CpuRealtimeRuntime CpuShares CpusetCpus CpusetMems NanoCpus Memory MemoryReservation MemorySwap MemorySwappiness OomKillDisable OomScoreAdj PidsLimit BlkioWeight BlkioWeightDevice BlkioDeviceReadBps BlkioDeviceWriteBps BlkioDeviceReadIOps BlkioDeviceWriteIOps DNS Dns DnsOptions DnsSearch ExtraHosts GroupAdd IpcMode PidMode UTSMode UsernsMode Privileged ReadonlyRootfs RestartPolicy Runtime SecurityOpt ShmSize Sysctls Ulimits Init LogConfig StorageOpt Devices DeviceRequests DeviceCgroupRules MaskedPaths ReadonlyPaths Isolation VolumeDriver PublishAllPorts Tmpfs ConsoleSize'.split())
CONFIG_KEYS=set('Hostname Domainname User AttachStdin AttachStdout AttachStderr ExposedPorts Tty OpenStdin StdinOnce Env Cmd Healthcheck ArgsEscaped Volumes WorkingDir Entrypoint NetworkDisabled MacAddress OnBuild Labels StopSignal StopTimeout Shell'.split())


def public_restore_plan(plan):
    """Expose only the restore choices the UI needs, not internal Docker config."""
    fields=('id','name','original_name','image','target_image','original_stack','stack_name',
            'service','stack_plan','join_stack','join_requires_confirmation','allow_unverified_stack',
            'stack_candidates','start','ports','mounts','networks','warnings','errors',
            'index','dependencies','pid_target_index','source_files','source_export')
    return {k:plan[k] for k in fields if k in plan}


def valid_name(name):
    if not isinstance(name,str) or not NAME.fullmatch(name):
        raise RestoreError('Invalid Docker resource name: use letters, numbers, periods, dashes or underscores.')
    return name


def suggest(name,occupied):
    if name not in occupied:
        return name
    for i in range(1,10000):
        result=name[:112]+'-restored'+('' if i==1 else '-'+str(i))
        if result not in occupied:
            return result
    raise RestoreError('No unused resource name found.')


def arch(value):
    return {'x86_64':'amd64','aarch64':'arm64','armv7l':'arm','i386':'386','i686':'386'}.get(value,value)


def configs(network):
    return (network.get('IPAM') or {}).get('Config') or []


def subnet_list(network):
    return [ipaddress.ip_network(c['Subnet'],strict=False) for c in configs(network) if c.get('Subnet')]


def collides(n,others):
    return any(n.version==x.version and n.overlaps(x) for x in others)


def available_subnet(version,occupied):
    if version==4:
        for second in range(16,32):
            for third in range(256):
                n=ipaddress.ip_network(f'172.{second}.{third}.0/24')
                if not collides(n,occupied):
                    return n
    else:
        for i in range(1,65536):
            n=ipaddress.ip_network(f'fdcb:1:{i:x}::/64')
            if not collides(n,occupied):
                return n
    raise RestoreError('No automatically available Docker subnet. Choose an existing target network.')


def occupied_ips(network):
    result=set()
    for endpoint in (network.get('Containers') or {}).values():
        for k in ('IPv4Address','IPv6Address'):
            if endpoint.get(k):
                result.add(str(ipaddress.ip_interface(endpoint[k]).ip))
    for c in configs(network):
        if c.get('Gateway'):
            result.add(str(ipaddress.ip_address(c['Gateway'])))
        for address in (c.get('AuxiliaryAddresses') or c.get('AuxAddress') or {}).values():
            result.add(str(ipaddress.ip_address(address)))
    return result


def allowed_ip(address,version,network):
    if not address:
        return True
    try:
        addr=ipaddress.ip_address(address)
        if addr.version!=version or str(addr) in occupied_ips(network):
            return False
        for net in subnet_list(network):
            if net.version==version and addr in net and addr!=net.network_address and (version==6 or addr!=net.broadcast_address):
                # Docker allocates .1 as default gateway when no explicit gateway exists.
                return not (net.num_addresses>2 and addr==net.network_address+1 and not any(c.get('Gateway') for c in configs(network) if c.get('Subnet')==str(net)))
        return False
    except ValueError:
        return False


def alternate_ip(version,network):
    for net in subnet_list(network):
        if net.version!=version:
            continue
        for index,addr in enumerate(net.hosts()):
            if index>2048:
                break
            if allowed_ip(str(addr),version,network):
                return str(addr)
    return ''


def clean_labels(labels):
    # Orchestration identity is reconstructed separately; never copy stale source metadata.
    return {k:v for k,v in (labels or {}).items() if not k.startswith(('com.docker.compose.','com.docker.swarm.','cbu.internal.','cbu.project.'))}


class RestoreManager:
    def __init__(self,engine,data_root,self_reference):
        self.engine=engine
        self.data=Path(data_root)
        self.root=self.data/'restores'
        self.imports=self.root/'imports'
        self.jobs=self.root/'jobs'
        self.uploads=self.root/'uploads'
        self.binds=Path(os.getenv('CBU_RESTORED_BINDS_DIR',str(self.data/'restored-binds')))
        self.self_reference=self_reference
        self.lock=threading.RLock()
        self.worker=None
        self.archive_password=None

    def initialize(self):
        for p in (self.root,self.imports,self.jobs,self.uploads,self.binds):
            p.mkdir(mode=0o700,parents=True,exist_ok=True)
            p.chmod(0o700)
        for p in self.uploads.glob('*.part'):
            p.unlink(missing_ok=True)
        for p in self.uploads.glob('image-check-*'):
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p,ignore_errors=True)
        for p in self.imports.iterdir():
            if p.is_dir() and not (p/'import.json').is_file():
                shutil.rmtree(p,ignore_errors=True)
        for p in self.jobs.glob('*.json'):
            j=read_json(p)
            if j['status'] in ('queued','running') or j.get('helper'):
                j.update(status='failed',stage='Interrupted restore',error='CBU restarted. Check the created resources before retrying.',finished_at=now())
                source=(j.get('resources') or {}).get('project_files')
                if source and source.get('status')=='running':source['status']='interrupted'
                if source and source.get('management_status')=='pending':source['management_status']='interrupted'
                try:
                    self.remove_helper(j)
                except Exception:
                    j['warnings'].append('Temporary helper cleanup failed.')
                self.write_job(j)

    def close(self):
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=15)

    def active(self):
        return bool(self.worker and self.worker.is_alive())

    def import_path(self,iid):
        if not JOB_ID.fullmatch(iid) or not (self.imports/iid/'import.json').is_file():
            raise RestoreError('Imported backup not found.')
        return self.imports/iid

    def upload_path(self):
        return self.uploads/(uuid.uuid4().hex+'.part')

    def ingest(self,path,filename,password=None):
        iid=uuid.uuid4().hex
        target=self.imports/iid
        ensure_space(self.root)
        project=filename.lower().endswith('.cbp')
        from .archive_crypto import decrypted_archive,is_encrypted
        encrypted=is_encrypted(path)
        if encrypted and not password:raise RestoreError('Enter the original archive encryption password. Automatic decryption is disabled.')
        with decrypted_archive(path,self.uploads,password) as plain:
            if project:
                from .projects import stage_project
                manifest=stage_project(plain,target)
            else:
                manifest=stage_archive(plain,target)
        record={'id':iid,'filename':Path(filename).name[:200],'container_name':manifest.get('project_name') if project else manifest.get('container_name'),'kind':'project' if project else 'container','member_count':len(manifest.get('members',[])) if project else 1,
                'created_at':now(),'backup_created_at':manifest.get('created_at'),'version':manifest.get('cbu_version'),
                'encrypted':encrypted,'archive_sha256':sha256(path),'size':path.stat().st_size,'mode':manifest.get('mode')}
        # A verified import is staged as plaintext. For subsequent GUI
        # Prepare restore actions, retain only a freshly salted Argon2id
        # verifier (never the original password or the archive encryption key).
        # The verifier is separate from the public import record.
        try:
            if encrypted:
                from nacl import pwhash
                from .archive_crypto import password_bytes
                verifier=pwhash.argon2id.str(password_bytes(password),opslimit=3,memlimit=64*1024*1024)
                write_json(target/'archive-password-verifier.json',{'verifier':verifier.decode('ascii')})
                record['password_check_available']=True
            else:
                record['password_check_available']=False
            write_json(target/'import.json',record)
        except Exception:
            shutil.rmtree(target,ignore_errors=True)
            raise
        return record

    def verify_import_password(self,iid,password):
        from nacl import pwhash
        from nacl.exceptions import CryptoError
        from .archive_crypto import password_bytes
        with self.lock:
            target=self.import_path(iid)
            record=read_json(target/'import.json')
            if not record.get('encrypted'):
                return {'status':'ok'}
            if not record.get('password_check_available') or not (target/'archive-password-verifier.json').is_file():
                raise RestoreError('This archive was already verified before password confirmation was supported. Re-import the original archive to check its password.')
            if not password:
                raise RestoreError('Enter the original archive encryption password.')
            try:
                verifier=read_json(target/'archive-password-verifier.json')['verifier'].encode('ascii')
                valid=pwhash.argon2id.verify(verifier,password_bytes(password))
            except (CryptoError,ValueError,TypeError,KeyError,UnicodeError):
                valid=False
            if not valid:
                raise RestoreError('Incorrect archive password.')
            return {'status':'ok'}

    def list(self):
        imports=[read_json(p) for p in self.imports.glob('*/import.json')]
        jobs=[self.public(j) for p in self.jobs.glob('*.json') if not (j:=read_json(p)).get('history_hidden')]
        return {'imports':sorted(imports,key=lambda x:x['created_at'],reverse=True),'jobs':sorted(jobs,key=lambda x:x['created_at'],reverse=True)}

    def delete_history(self,jid,confirmed):
        """Remove a finished operation from history, not its provenance or resources."""
        if not confirmed:raise RestoreError('Confirm deletion of the restore history entry.')
        if not JOB_ID.fullmatch(jid):raise RestoreError('Restore operation not found.')
        with self.lock:
            path=self.jobs/(jid+'.json')
            if not path.is_file():raise RestoreError('Restore operation not found.')
            job=read_json(path)
            if self.active() or job['status'] not in ('completed','failed') or job.get('helper'):
                raise RestoreError('Finish the restore or helper cleanup before deleting its history.')
            # Retain the original status and job identity for stack provenance:
            # incremental restores use it to verify existing resources.
            self.write_job({**job,'history_hidden':True})
            return {'status':'ok'}

    def delete_import(self,iid):
        with self.lock:
            if self.active():
                raise RestoreError('Wait for the restore operation before deleting imports.')
            shutil.rmtree(self.import_path(iid))

    def write_job(self,j):
        write_json(self.jobs/(j['id']+'.json'),j)

    @staticmethod
    def public(j):
        return {k:j.get(k) for k in ('id','kind','members','import_id','name','status','stage','progress','created_at','finished_at','error','warnings','resources','container_id','runtime_state','health','actual_ports','runtime_networks')}

    def self_mount(self):
        me=self.engine.inspect_container(self.self_reference)
        mount=next((m for m in me.get('Mounts') or [] if m.get('Destination')==str(self.data)),None)
        if not mount or not mount.get('Source') or mount.get('RW') is False:
            raise RestoreError('CBU requires a writable /data mount.')
        for other in me.get('Mounts') or []:
            destination=other.get('Destination','')
            if destination.startswith(str(self.data)+'/') and any(destination==str(p) or str(p).startswith(destination+'/') or destination.startswith(str(p)+'/') for p in (self.root,self.binds)):
                raise RestoreError('Nested CBU restore storage mounts are unsupported; use the single /data mount.')
        helper_image_reference(self.engine,me)
        return me,mount

    def host_path(self,path,mount):
        return posixpath.join(mount['Source'],path.relative_to(Path(mount['Destination'])).as_posix())

    def bind_storage_mount(self,me,data_mount):
        if self.binds==self.data/'restored-binds':
            return data_mount
        value=next((m for m in me.get('Mounts') or [] if m.get('Destination')==str(self.binds) and m.get('RW',True)),None)
        if not value or not value.get('Source'):
            raise RestoreError('Managed restored-bind storage must be mounted on its configured path.')
        return value


    def probe_ports(self,root,me,mount,ips):
        # No host files are modified; read host-network socket table via a CBU helper.
        probe=root/('.probe-'+uuid.uuid4().hex)
        probe.mkdir(mode=0o700)
        write_json(probe/'ips.json',sorted(set(ips)))
        name='cbu-port-probe-'+probe.name[7:]
        cid=None
        try:
            cfg={'Image':me['Image'],'Entrypoint':['python','-m','cbu.port_probe'],'Cmd':[],'Labels':{'cbu.internal.helper':name},
                'HostConfig':{'NetworkMode':'host','ReadonlyRootfs':True,'CapDrop':['ALL'],'SecurityOpt':['no-new-privileges:true'],
                              'Mounts':[{'Type':'bind','Source':self.host_path(probe,mount),'Target':'/cbu-output'}],
                              'LogConfig':{'Type':'none'}}}
            cid=create_cbu_helper(self.engine,name,cfg,me)
            self.engine.start_container(cid)
            result=self.engine.wait_container(cid)
            if result.get('StatusCode')!=0:
                raise RestoreError('Host port probe failed.')
            data=read_json(probe/'ports.json')
            return {(str(p),int(n)) for p,n in data['ports']},set(data['unavailable_ips'])
        finally:
            if cid:
                try:self.engine.remove_helper(cid)
                except DockerError:LOG.warning('Could not remove port probe %s',name)
            shutil.rmtree(probe,ignore_errors=True)

    def verify_external(self,path,me):
        name='cbu-bind-probe-'+uuid.uuid4().hex
        cid=None
        try:
            cfg={'Image':me['Image'],'Entrypoint':['python','-c','pass'],'Cmd':[],
                 'Labels':{'cbu.internal.helper':name},
                 'HostConfig':{'NetworkMode':'none','ReadonlyRootfs':True,'CapDrop':['ALL'],
                               'SecurityOpt':['no-new-privileges:true'],
                               'Mounts':[{'Type':'bind','Source':path,'Target':'/cbu-check','ReadOnly':True}],
                               'LogConfig':{'Type':'none'}}}
            cid=create_cbu_helper(self.engine,name,cfg,me)
            self.engine.start_container(cid)
            return self.engine.wait_container(cid).get('StatusCode')==0
        except DockerError:
            return False
        finally:
            if cid:
                try:self.engine.remove_helper(cid)
                except DockerError:LOG.warning('External bind probe cleanup failed: %s',name)

    def plan(self,iid,options=None,probe=True,root=None,group=None,pid_target_index=None):
        root=root or self.import_path(iid)
        if read_json(root/'manifest.json').get('format')!='CBU':
            raise RestoreError('Select Project / Docker Compose in Restore to restore a project archive.')
        mf=read_json(root/'manifest.json');src=read_json(root/'container.json')
        image=read_json(root/'image-snapshot.json')
        host=src['HostConfig']
        me,data_mount=self.self_mount()
        self.bind_storage_mount(me,data_mount)
        info=self.engine.info()
        errors=[];warnings=list(mf.get('warnings') or [])
        if image.get('Os','linux')!='linux' or arch(image.get('Architecture'))!=arch(info.get('Architecture')):
            errors.append('Image CPU architecture or OS is incompatible with this Docker host.')
        if any(str(host.get(k,'')).startswith('container:') for k in ('NetworkMode','IpcMode')) or host.get('VolumesFrom') or host.get('Links'):
            errors.append('Network/IPC namespace sharing, links or VolumesFrom are not supported.')
        if str(host.get('PidMode','')).startswith('container:') and (group is None or pid_target_index is None):
            errors.append('PID namespace sharing requires a complete Project backup and restore.')
        if host.get('Devices') or host.get('DeviceRequests') or host.get('Privileged'):
            warnings.append('Original privileged/device settings will be preserved. Device paths and permissions must exist on this host.')
        if host.get('NetworkMode')=='host':
            warnings.append('Host networking is preserved; application-level listening ports cannot be preflighted.')
        from .projects import service_name
        source_nets=read_json(root/'networks.json')
        identity=stacks.origin(mf,src,source_nets)
        source_stack=identity['source']
        stack_plan={'name':'','group':'','joining':False,'requires_confirmation':False,'allow_unverified':False,'candidates':[],'identity':identity}
        if group is not None:
            stack_plan.update(name=group['stack_name'],group=group['restore_group'])
        elif source_stack:
            stack_plan=stacks.choose_stack(self,identity,options,warnings,errors)
            warnings.append('Only this container is restored. For independently captured shared data, the first restored volume wins; use the Project / Docker Compose option in Backups for coordinated backups and shared bind mounts.')
        stack_name=stack_plan['name']
        stack_group=stack_plan['group']
        joining=stack_plan['joining']
        original_image=(src['Config'].get('Labels') or {}).get('cbu.original.image') or src['Config'].get('Image') or mf['image']['tag']
        target_image=plan_image(self.engine,original_image,mf['image'],options.get('target_image') if options is not None else None,
                                group['image_targets'] if group is not None else set(),warnings,errors)
        if host.get('PublishAllPorts'):
            warnings.append('PublishAllPorts is retained. Docker can assign additional dynamic host ports.')
        if host.get('StorageOpt'):
            warnings.append('Host-specific storage-driver options must be supported by the target Engine.')
        if options is not None:
            for key in ('ports','networks','mounts'):
                if not isinstance(options.get(key),list):
                    raise RestoreError('Restore options are incomplete.')
        names={n.lstrip('/') for c in self.engine.containers() for n in c.get('Names',[])}
        if group is not None:names|=group['names']
        original=valid_name(mf.get('container_name'))
        name=suggest(original,names) if options is None else valid_name(options.get('name'))
        if name in names:errors.append('Container name is already in use: '+name)
        if group is not None:group['names'].add(name)
        if name!=original:warnings.append('Container name changed: '+original+' → '+name)
        mounts=[];existing_volumes=self.engine.volumes()[0];used_volumes={v['Name'] for v in existing_volumes}
        if group is not None:
            used_volumes|={v['target'] for v in group['mounts'].values() if v['type']=='volume'}
        groups={}
        for e in mf['mounts']:
            m=e['mount']
            if m['Type']=='tmpfs':
                continue
            key=m['Type']+':'+(m.get('Name') or m.get('Source') or m['Destination'])
            if key not in groups:groups[key]={'entry':e,'destinations':[]}
            groups[key]['destinations'].append(m['Destination'])
        if options is not None and len(options['mounts'])!=len(groups):
            raise RestoreError('Mount mappings no longer match the backup.')
        for index,(key,mount_group) in enumerate(groups.items()):
            entry=mount_group['entry'];m=entry['mount'];kind=entry['kind']
            row={'key':key,'type':m['Type'],'kind':kind,'original':m.get('Name') or m.get('Source'),'destinations':mount_group['destinations'],'target':'','editable':True,'reuse':False}
            if kind=='external':
                row['target']=m['Source']
            elif m['Type']=='volume':
                row['target']=suggest(valid_name(m['Name']),used_volumes)
            else:
                row['target']='CBU-managed bind storage (new path)'
                row['editable']=False
            prior=group['mounts'].get(key) if group is not None else None
            if prior:row['target']=prior['target']
            matched_volume=None
            if joining and m['Type']=='volume' and kind!='external':
                matched_volume=stacks.find_resource(existing_volumes,stack_name,stack_group,key,'')
                if matched_volume:
                    stacks.verify_resource(self,matched_volume,stack_name,stack_group,key,'',require_completed=True)
                    row.update(target=matched_volume['Name'],reuse=True,editable=False)
                    warnings.append('Reuse shared volume '+matched_volume['Name']+'; existing data is retained, not overwritten by this archive.')
            if options is not None:
                edited=options['mounts'][index]
                if edited.get('key')!=key:raise RestoreError('Invalid mount mapping.')
                if row['editable']:row['target']=edited.get('target')
                elif matched_volume and edited.get('target')!=row['target']:errors.append('Shared volume must use the existing restored target: '+row['target'])
            if prior and row['target']!=prior['target']:
                errors.append('Shared mount must use one identical target: '+key)
            if kind=='external':
                if not isinstance(row['target'],str) or not row['target'].startswith('/') or '\x00' in row['target'] or '..' in row['target'].split('/'):
                    errors.append('External bind source must be an absolute host path.')
                elif probe and not self.verify_external(row['target'],me):
                    errors.append('External host path is missing or cannot be mounted: '+row['target'])
                warnings.append('External bind '+str(row['original'])+' → '+str(row['target'])+' must exist on the destination. No contents were copied.')
            elif m['Type']=='volume':
                valid_name(row['target'])
                if row['target'] in used_volumes and not row['reuse'] and (not prior or row['target']!=prior['target']):errors.append('Volume already exists or is repeated: '+row['target'])
                used_volumes.add(row['target'])
                if row['target']!=row['original']:warnings.append('Volume renamed: '+str(row['original'])+' → '+row['target'])
            else:
                warnings.append('Bind data for '+str(row['original'])+' will be stored in a new CBU-managed host path; the in-container destination is unchanged.')
            mounts.append(row)
            if group is not None and not prior:group['mounts'][key]=row

        port_rows=[];used_ports=set()
        for c in self.engine.containers():
            for p in c.get('Ports') or []:
                if p.get('PublicPort'):used_ports.add((p.get('Type','tcp'),int(p['PublicPort'])))
        if group is not None:used_ports|=group['ports']
        unavailable=set()
        if probe and host.get('PortBindings'):
            requested=[b.get('HostIp') for values in host['PortBindings'].values() for b in values or [] if b.get('HostIp')]
            if options is not None:requested=[p.get('host_ip') for p in options['ports'] if p.get('host_ip')]
            try:
                bound,unavailable=self.probe_ports(root,me,data_mount,requested)
                used_ports|=bound
            except Exception:warnings.append('Host process port scan unavailable. Docker will check port binding again on startup.')
        else:
            warnings.append('Port conflicts are checked again by Docker at startup.')
        binding_list=[(key,b) for key,values in (host.get('PortBindings') or {}).items() for b in values or []]
        if options is not None and len(options['ports'])!=len(binding_list):
            raise RestoreError('Port mappings no longer match the backup.')
        for i,(key,b) in enumerate(binding_list):
            proto=key.split('/')[-1]
            hp=str(b.get('HostPort') or '')
            target=hp
            if hp.isdigit() and (proto,int(hp)) in used_ports:target=''
            row={'key':key,'index':i,'original_host_ip':b.get('HostIp') or '','original_host_port':hp,
                 'host_ip':b.get('HostIp') or '','host_port':target}
            if options is not None:
                edited=options['ports'][i]
                if edited.get('index')!=i or edited.get('key')!=key:raise RestoreError('Invalid port mapping.')
                row['host_ip']=edited.get('host_ip');row['host_port']=edited.get('host_port')
            if options is None and row['host_ip'] in unavailable:
                old_ip=row['host_ip']
                row['host_ip']='::1' if ':' in old_ip else '127.0.0.1'
                warnings.append('Original host bind IP '+old_ip+' is not available. Proposed loopback '+row['host_ip']+'; edit if remote access is required.')
            port=row['host_port'];ip=row['host_ip']
            if ip in unavailable:
                errors.append('Host bind IP is not assigned on this server: '+ip)
            if not isinstance(ip,str) or not isinstance(port,str):
                raise RestoreError('Invalid port or host address.')
            if ip:
                try:ipaddress.ip_address(ip)
                except ValueError:errors.append('Invalid host bind IP: '+ip)
            if port not in ('','0'):
                if not port.isdigit() or not 1<=int(port)<=65535:
                    errors.append('Invalid host port for '+key)
                elif (proto,int(port)) in used_ports:
                    errors.append('Host port already in use: '+port+'/'+proto)
                else:used_ports.add((proto,int(port)))
            if port!=hp:warnings.append('Host port '+(hp or 'auto')+'/'+proto+' → '+(port or 'auto')+' for '+key)
            port_rows.append(row)
        if group is not None:group['ports']|=used_ports

        endpoints=(src.get('NetworkSettings') or {}).get('Networks') or {}
        targets={n['Name']:n for n in self.engine.networks()}
        real_targets=set(targets)
        if group is not None:
            targets.update({v['name']:v['actual'] for v in group['networks'].values()})
        allocated=[s for n in targets.values() for s in subnet_list(n)]
        network_rows=[];definitions={};used_network_names=set()
        if options is not None and len(options['networks'])!=len(endpoints):
            raise RestoreError('Network mappings no longer match the backup.')
        for index,(source_name,endpoint) in enumerate(endpoints.items()):
            original_net=source_nets.get(source_name) or {}
            driver=original_net.get('Driver','bridge')
            prior=group['networks'].get(source_name) if group is not None else None
            source_id=original_net.get('Id') or endpoint.get('NetworkID') or ''
            matched_network=None
            if joining and source_name not in BUILTIN:
                matched_network=stacks.find_resource(list(targets.values()),stack_name,stack_group,'network:'+source_name,source_id)
                if matched_network:
                    stacks.verify_resource(self,matched_network,stack_name,stack_group,'network:'+source_name,source_id,require_completed=True)
                    warnings.append('Reuse shared network '+matched_network['Name']+' for stack '+stack_name+'.')
            target=prior['name'] if prior else matched_network['Name'] if matched_network else source_name
            if stack_name and not prior and not matched_network and source_name not in BUILTIN:
                target=suggest(valid_name(source_name),set(targets)|used_network_names)
                if target!=source_name:warnings.append('Project network '+source_name+' will be isolated as '+target+'.')
            if source_name not in BUILTIN and target in targets and targets[target].get('Driver')!=driver and not matched_network:
                target=suggest(valid_name(source_name),set(targets)|used_network_names)
            ipam=endpoint.get('IPAMConfig') or {}
            ip4=ipam.get('IPv4Address') or '';ip6=ipam.get('IPv6Address') or ''
            if options is not None:
                selected=options['networks'][index]
                if selected.get('source')!=source_name:raise RestoreError('Invalid network mapping.')
                target=valid_name(selected.get('name'));ip4=selected.get('ipv4') or '';ip6=selected.get('ipv6') or ''
            if prior and target!=prior['name']:
                errors.append('Shared network must use one identical target: '+source_name)
            if matched_network and target!=matched_network['Name']:
                errors.append('Shared network must use the existing restored target: '+matched_network['Name'])
            if stack_name and not prior and not matched_network and target not in BUILTIN:
                if target in real_targets:
                    errors.append('Project restore requires a new isolated network: '+target)
                elif target in targets:
                    errors.append('Different project networks cannot share target '+target)
            if source_name in BUILTIN and target!=source_name:
                errors.append('Built-in network mode cannot be changed.')
            if target in used_network_names:
                errors.append('Multiple source networks cannot map to the same target network.')
            used_network_names.add(target)
            if prior and target==prior['name']:
                actual=copy.deepcopy(prior['actual']);create=prior['create']
                if options is not None and driver in ('macvlan','ipvlan') and selected.get('parent','')!=(actual.get('Options') or {}).get('parent',''):
                    errors.append('Shared network parent must match: '+source_name)
            elif target in targets:
                actual=copy.deepcopy(targets[target]) if target not in real_targets else self.engine.inspect_network(target)
                create=False
                if actual.get('Driver')!=driver:
                    errors.append('Network driver conflicts for '+target)
                if target not in BUILTIN and [str(x) for x in subnet_list(actual)] != [str(x) for x in subnet_list(original_net)]:
                    warnings.append('Target network '+target+' uses different subnets.')
            else:
                create=True
                if target in BUILTIN:
                    errors.append('Required built-in network is missing: '+target)
                if driver not in ('bridge','macvlan','ipvlan'):
                    errors.append('Network driver '+str(driver)+' must be configured manually on the destination.')
                new_config=copy.deepcopy(configs(original_net))
                if driver=='bridge':
                    for i,c in enumerate(new_config):
                        if not c.get('Subnet'):continue
                        n=ipaddress.ip_network(c['Subnet'],strict=False)
                        if collides(n,allocated):
                            new=available_subnet(n.version,allocated)
                            new_config[i]={'Subnet':str(new)}
                            warnings.append('Subnet '+str(n)+' overlaps destination; new subnet '+str(new)+' will be used.')
                        allocated.append(ipaddress.ip_network(new_config[i]['Subnet'],strict=False))
                else:
                    if any(collides(n,allocated) for n in subnet_list(original_net)):
                        errors.append('Macvlan/ipvlan subnet overlaps existing Docker network. Map to a compatible existing network.')
                    warnings.append('Macvlan/ipvlan parent interface and external IP conflicts must be verified on the target.')
                network_options=copy.deepcopy(original_net.get('Options') or {})
                if driver=='bridge':
                    network_options.pop('com.docker.network.bridge.name',None)
                if options is not None and driver in ('macvlan','ipvlan'):
                    parent=selected.get('parent')
                    if parent:network_options['parent']=parent
                actual={'Name':target,'Driver':driver,'EnableIPv6':bool(original_net.get('EnableIPv6')),
                        'IPAM':{'Driver':(original_net.get('IPAM') or {}).get('Driver') or 'default','Config':new_config,
                                'Options':(original_net.get('IPAM') or {}).get('Options') or {}},
                        'Options':network_options,'Internal':bool(original_net.get('Internal')),
                        'Attachable':bool(original_net.get('Attachable')),'Labels':clean_labels(original_net.get('Labels'))}
                if 'EnableIPv4' in original_net:actual['EnableIPv4']=original_net['EnableIPv4']
                definitions[target]=copy.deepcopy(actual)
            for family,value in ((4,ip4),(6,ip6)):
                if target in BUILTIN and value:
                    if options is not None:errors.append('Static addressing is not supported on built-in network '+target)
                    value=''
                if value and not allowed_ip(value,family,actual):
                    if options is None:
                        changed=alternate_ip(family,actual)
                        warnings.append('IP address '+value+' unavailable on '+target+'; proposed '+(changed or 'automatic')+'.')
                        value=changed
                    else:errors.append('IP '+str(value)+' is unavailable or outside the subnet of '+target)
                if family==4:ip4=value
                else:ip6=value
            if group is not None:
                # Reserve static endpoint addresses for remaining project members.
                reserved=copy.deepcopy(actual)
                endpoint_reservation={}
                for family,address in ((4,ip4),(6,ip6)):
                    if address:endpoint_reservation['IPv'+str(family)+'Address']=address+('/32' if family==4 else '/128')
                if endpoint_reservation:reserved.setdefault('Containers',{})['cbu-plan-'+original]=endpoint_reservation
                if not prior or target==prior['name']:
                    group['networks'][source_name]={'name':target,'actual':reserved,'create':create}
            network_rows.append({'source':source_name,'name':target,'driver':driver,'create':create,'ipv4':ip4,'ipv6':ip6,
                                 'original_ipv4':endpoint.get('IPAddress') or '', 'original_ipv6':endpoint.get('GlobalIPv6Address') or '',
                                 'subnets':[str(n) for n in subnet_list(actual)],'parent':(actual.get('Options') or {}).get('parent',''),
                                 'reuse':bool(matched_network),'source_id':source_id,'target_id':actual.get('Id') or ''})
        # Only top-level single-container archives export sources here;
        # project members are handled by the coordinated project restore.
        entry=mf.get('source_files') if group is None else None
        source_export=None
        if group is None:
            from .compose_management import eligibility,layout_plan
            from .projects import labels,occupied_project_names
            # Standalone Docker containers get their own isolated Compose
            # project when management is selected; do not change the existing
            # incremental-restore rules for containers belonging to a stack.
            if not stack_name:
                management_project=suggest(re.sub(r'[^a-z0-9_-]','-',name.lower()),occupied_project_names(self.engine))
                management_service=name
                management_error=eligibility({'name':management_project,'members':[{'service':management_service}]})
                if source_stack:
                    warnings.append('Without a stack name, Compose management creates an independent one-container project. Other original services are not restored.')
            else:
                management_project=stack_name
                management_service=service_name(src)
                one_member=mf.get('source_project_members')==1 and not joining and bool(stack_name)
                has_deps=any(labels(src).get(k) for k in ('com.docker.compose.depends_on','cbu.project.depends_on','cbu.project.original_depends_on'))
                management_error=eligibility({'name':stack_name,'members':[{'service':management_service}]}) if one_member and not has_deps else 'A partial or joined stack is not linked to its own Compose file; use a complete Project restore for coordinated management.'
            source_export=layout_plan(options,entry,name,management_project,management_error,warnings,errors)
            source_export['management_service']=management_service
        return {'id':iid,'name':name,'original_name':original,'image':original_image,'target_image':target_image,
                'original_stack':source_stack,'stack_name':stack_name,'service':service_name(src) if source_stack else '',
                'stack_plan':stack_plan,'join_stack':joining,'join_requires_confirmation':stack_plan['requires_confirmation'],
                'allow_unverified_stack':stack_plan['allow_unverified'],'stack_candidates':stack_plan['candidates'],
                'start':bool(src.get('State',{}).get('Running')) if options is None else bool(options.get('start')),
                'ports':port_rows,'mounts':mounts,'networks':network_rows,'network_definitions':definitions,
                'source_files':{k:entry[k] for k in ('size','file_count','compose_files') if k in entry} if entry else None,'source_export':source_export,
                'warnings':list(dict.fromkeys(warnings)),'errors':list(dict.fromkeys(errors))}

    def start(self,iid,options,confirmed):
        if not confirmed:raise RestoreError('Confirm the archive is trusted and the restore plan is correct.')
        with self.lock:
            if self.active():raise RestoreError('A restore operation is already running.')
            plan=self.plan(iid,options)
            if plan['errors']:raise RestoreError('; '.join(plan['errors']))
            job={'id':uuid.uuid4().hex,'import_id':iid,'name':plan['name'],'status':'queued','stage':'Queued','progress':0,
                 'created_at':now(),'warnings':plan['warnings'],'resources':{'volumes':[],'networks':[],'bind_paths':[]},'helper':None}
            self.write_job(job)
            self.worker=threading.Thread(target=self.run,args=(job,plan),daemon=True,name='cbu-restore')
            self.worker.start()
            return self.public(job)

    def update(self,j,stage,progress):
        if j.get('kind')=='project' and 'member_offset' in j:
            stage=j['member_label']+': '+stage
            progress=j['member_offset']+int(progress*j['member_span']/100)
        j.update(status='running',stage=stage,progress=progress)
        self.write_job(j)

    def remove_helper(self,j):
        if not j.get('helper'):return
        try:
            helper=self.engine.inspect_container(j['helper'])
            if (helper.get('Config',{}).get('Labels') or {}).get('cbu.internal.helper')!=j['id']:
                raise RestoreError('Restore helper ownership mismatch.')
            self.engine.remove_helper(helper['Id'])
        except DockerNotFound:pass
        j['helper']=None
        self.write_job(j)

    def restore_mount(self,j,path,entry,me,data_mount,target_mount,index):
        name='cbu-restore-'+j['id']+'-'+str(index)
        j['helper']=name;self.write_job(j)
        input_mount={'Type':'bind','Source':self.host_path((path/entry['archive']).parent,data_mount),'Target':'/cbu-input','ReadOnly':True}
        cfg={'Image':me['Image'],'User':'0:0','Entrypoint':['python','-m','cbu.mount_restore'],'Cmd':[entry['kind']],
             'Labels':{'cbu.internal.helper':j['id']},'WorkingDir':'/app',
             'HostConfig':{'NetworkMode':'none','Mounts':[input_mount,target_mount],'ReadonlyRootfs':True,
                           'SecurityOpt':['no-new-privileges:true'],'CapDrop':['ALL'],'CapAdd':['CHOWN','DAC_OVERRIDE','FOWNER','FSETID','SETFCAP'],
                           'LogConfig':{'Type':'none'}}}
        try:
            cid=create_cbu_helper(self.engine,name,cfg,me)
            self.engine.start_container(cid)
            result=self.engine.wait_container(cid)
            if result.get('StatusCode')!=0 or result.get('Error'):
                raise RestoreError('Mount extraction failed. No existing volume was overwritten; check newly created resources.')
        finally:self.remove_helper(j)

    def ensure_image(self,root,image):
        """Compare portable config identity, not just storage-specific image IDs."""
        tag=image['tag'];path=root/image['archive']
        identity=validate_image(path,tag,image['id'],image.get('config_digest'))
        existing=True
        try:
            inspected=self.engine.inspect_image(tag)
        except DockerNotFound:
            existing=False
            self.engine.load_image(path)
            inspected=self.engine.inspect_image(tag)
        target_id=inspected.get('Id')
        if target_id not in identity['identities']:
            # A classic archive loaded into containerd (or an Engine that
            # re-serializes a manifest) can receive a new manifest digest.
            # Re-export without modifying any tag, verify its own linked ID
            # and require exactly the same portable config digest; no blind
            # trust in the daemon's ID, tag, or image metadata.
            try:
                with tempfile.TemporaryDirectory(prefix='image-check-',dir=self.uploads) as folder:
                    target=Path(folder)/'image.tar'
                    with target.open('xb') as out:
                        self.engine.save_image(tag,GuardedWriter(out,self.root))
                    validate_image(target,tag,target_id,identity['config_digest'])
                if self.engine.inspect_image(tag).get('Id')!=target_id:
                    raise RestoreError('Snapshot image changed during verification.')
            except (RestoreError,DockerError,StorageFull,OSError,tarfile.TarError,ValueError) as exc:
                prefix='Snapshot tag exists with a different or unverifiable image. No image was overwritten.' if existing else 'Loaded image could not be verified against the backup.'
                raise RestoreError(prefix+' '+str(exc)) from exc
        return tag

    def materialize(self,j,plan,root,shared=None,member_index=0,management=None):
        mf=read_json(root/'manifest.json');src=read_json(root/'container.json')
        pid_target_id=None
        if str(src['HostConfig'].get('PidMode','')).startswith('container:'):
            if shared is None or plan.get('pid_target_index') not in shared.get('pid_containers',{}):
                raise RestoreError('PID namespace owner has not been created in this project.')
            pid_target_id=shared['pid_containers'][plan['pid_target_index']]
        me,dm=self.self_mount()
        bind_storage=self.bind_storage_mount(me,dm)
        self.update(j,'Importing Docker image',10)
        stack=plan['stack_name']
        sp=plan['stack_plan']
        group_id=sp['group']
        identity=sp['identity']
        def check_stack():
            stacks.check_stack(self,stack,group_id,identity,j['id'],sp['joining'],sp['allow_unverified'])
        if stack:check_stack()
        snapshot=mf['image']['tag']
        preexisting_snapshot=inspect_optional(self.engine,snapshot) is not None
        tag=self.ensure_image(root,mf['image'])
        image_id=self.engine.inspect_image(tag)['Id']
        target=plan['target_image']
        existing=inspect_optional(self.engine,target)
        if existing is not None and existing.get('Id')!=image_id:
            raise RestoreError('Image tag became occupied: '+target+'. Existing image was not overwritten.')
        if existing is None:self.engine.tag_image(image_id,target)
        if self.engine.inspect_image(target).get('Id')!=image_id:
            raise RestoreError('Restored image tag could not be verified.')
        if shared is not None:j['resources'].setdefault('images',[]).append(target)
        else:j['resources']['image']=target
        self.write_job(j)
        for n,definition in plan['network_definitions'].items():
            if shared is not None and n in shared['networks']:continue
            self.update(j,'Creating network '+n,20)
            try:self.engine.inspect_network(n)
            except DockerNotFound:pass
            else:raise RestoreError('Network name became occupied: '+n)
            definition=copy.deepcopy(definition)
            nr=next(r for r in plan['networks'] if r['name']==n)
            if stack:
                definition['Labels'].update(stacks.resource_labels(stack,group_id,identity,'network:'+nr['source'],nr['source_id'],j['id']))
            response=self.engine.create_network({**definition,'CheckDuplicate':True})
            if stack:
                stacks.verify_resource(self,self.engine.inspect_network(n),stack,group_id,'network:'+nr['source'],nr['source_id'])
            j['resources']['networks'].append(n);self.write_job(j)
            if shared is not None:shared['networks'].add(n)
        rows={r['key']:r for r in plan['mounts']}
        restored=shared['mounts'] if shared is not None else {};mounts=[]
        volume_configs=read_json(root/'volumes.json')
        source_host=src['HostConfig']
        original_mounts={m.get('Target'):m for m in source_host.get('Mounts') or []}
        for i,entry in enumerate(mf['mounts']):
            m=entry['mount'];kind=entry['kind']
            if m['Type']=='tmpfs':
                if m['Destination'] not in (source_host.get('Tmpfs') or {}):
                    mounts.append(copy.deepcopy(original_mounts.get(m['Destination']) or {'Type':'tmpfs','Target':m['Destination']}))
                continue
            key=m['Type']+':'+(m.get('Name') or m.get('Source') or m['Destination'])
            row=rows[key]
            if key not in restored:
                self.update(j,'Restoring mount '+str(i+1),35+int(35*i/max(1,len(mf['mounts']))))
                if kind=='external':
                    restored[key]=row['target']
                elif m['Type']=='volume' and row['reuse']:
                    name=row['target']
                    stacks.verify_resource(self,self.engine.inspect_volume(name),stack,group_id,key,'',require_completed=True)
                    restored[key]=name
                    j['resources'].setdefault('reused_volumes',[]).append(name);self.write_job(j)
                elif m['Type']=='volume':
                    name=row['target']
                    try:self.engine.inspect_volume(name)
                    except DockerNotFound:pass
                    else:raise RestoreError('Volume name became occupied: '+name)
                    old=volume_configs.get(m['Name']) or {}
                    # Always use a new local volume; reusing NFS/plugin options could overwrite remote data.
                    volume_labels=clean_labels(old.get('Labels'))|{'cbu.restore.job':j['id']}
                    if stack:volume_labels.update(stacks.resource_labels(stack,group_id,identity,key,'',j['id']))
                    self.engine.create_volume({'Name':name,'Driver':'local','Labels':volume_labels})
                    if (self.engine.inspect_volume(name).get('Labels') or {}).get('cbu.restore.job')!=j['id']:
                        raise RestoreError('Restore volume ownership could not be verified. No data written.')
                    j['resources']['volumes'].append(name);self.write_job(j)
                    target={'Type':'volume','Source':name,'Target':'/cbu-target','VolumeOptions':{'NoCopy':True}}
                    self.restore_mount(j,root,entry,me,dm,target,i)
                    restored[key]=name
                    if old.get('Driver') not in (None,'local') or old.get('Options'):
                        j['warnings'].append('Source volume '+m['Name']+' restored to a fresh local volume; original storage driver/options recorded in archive.')
                else:
                    dest=self.binds/j['id']/(str(member_index).zfill(3)+'-'+str(i).zfill(3) if shared is not None else str(i).zfill(3))
                    dest.mkdir(mode=0o700,parents=True)
                    host_dest=self.host_path(dest,bind_storage)
                    j['resources']['bind_paths'].append(posixpath.join(host_dest,'cbu-source') if kind=='file' else host_dest);self.write_job(j)
                    self.restore_mount(j,root,entry,me,dm,{'Type':'bind','Source':host_dest,'Target':'/cbu-target'},i)
                    restored[key]=posixpath.join(host_dest,'cbu-source') if kind=='file' else host_dest
                    self.write_job(j)
            config={'Type':m['Type'],'Source':restored[key],'Target':m['Destination'],'ReadOnly':not m.get('RW',True)}
            if m['Type']=='volume':config['VolumeOptions']={'NoCopy':True}
            else:
                prop=m.get('Propagation')
                if prop in ('private','rprivate','shared','rshared','slave','rslave'):config['BindOptions']={'Propagation':prop}
                original=(original_mounts.get(m['Destination']) or {}).get('BindOptions') or {}
                for k in ('NonRecursive','ReadOnlyNonRecursive','ReadOnlyForceRecursive'):
                    if k in original:config.setdefault('BindOptions',{})[k]=original[k]
            mounts.append(config)
        # Copy original tmpfs definitions not listed by Inspect.Mounts.
        for target,orig in original_mounts.items():
            if orig.get('Type')=='tmpfs' and target not in {m.get('Target') for m in mounts} and target not in (source_host.get('Tmpfs') or {}):
                mounts.append(copy.deepcopy(orig))
        config={k:copy.deepcopy(v) for k,v in src['Config'].items() if k in CONFIG_KEYS and v is not None}
        target_image=plan['target_image']
        config['Image']=target_image
        # Docker may inherit labels from the committed image. Explicit empty
        # values neutralize old orchestration labels rather than rejoin a live stack.
        archived_labels=config.get('Labels') or {}
        image_labels=(read_json(root/'image-snapshot.json').get('Config') or {}).get('Labels') or {}
        invalid={k:'' for k in set(archived_labels)|set(image_labels) if k.startswith(('com.docker.compose.','com.docker.swarm.','cbu.internal.','cbu.project.'))}
        config['Labels']=clean_labels(archived_labels)|invalid|{'cbu.restore.job':j['id']}
        config['Labels']['cbu.original.image']=plan['image']
        if stack:
            config['Labels'].update(stacks.identity_labels(stack,group_id,identity))
            from .projects import service_name,labels
            service=service_name(src)
            dependencies=labels(src).get('com.docker.compose.depends_on') or labels(src).get('cbu.project.depends_on') or ''
            if shared is None:
                # This is a partial stack: do not claim absent dependencies.
                config['Labels']['cbu.project.original_depends_on']=dependencies or labels(src).get('cbu.project.original_depends_on') or ''
            # Expose the restored group to Portainer/Compose-aware inventory.
            # Only identity labels are restored; stale source paths, config hashes,
            # Swarm metadata and other inherited orchestration labels stay masked.
            config['Labels'].update({'com.docker.compose.project':stack,
                                     'com.docker.compose.service':service,
                                     'cbu.project.name':stack,'cbu.project.service':service,
                                     'cbu.project.depends_on':dependencies if shared is not None else ''})
        hc={k:copy.deepcopy(v) for k,v in source_host.items() if k in HOST_KEYS and v is not None}
        if pid_target_id is not None:hc['PidMode']='container:'+pid_target_id
        hc['Mounts']=mounts;hc['AutoRemove']=False
        bindings={}
        for p in plan['ports']:
            bindings.setdefault(p['key'],[]).append({'HostIp':p['host_ip'],'HostPort':p['host_port'] if p['host_port']!='0' else ''})
        hc['PortBindings']=bindings
        endpoint_config={};original_eps=(src.get('NetworkSettings') or {}).get('Networks') or {}
        for n in plan['networks']:
            e=original_eps.get(n['source']) or {};end={}
            if n['name'] not in BUILTIN:
                if e.get('Aliases'):end['Aliases']=list(e['Aliases'])
                if stack:
                    from .projects import service_name
                    end['Aliases']=list(dict.fromkeys((end.get('Aliases') or [])+[service_name(src),plan['original_name']]))
                if n['ipv4'] or n['ipv6']:
                    end['IPAMConfig']={}
                    if n['ipv4']:end['IPAMConfig']['IPv4Address']=n['ipv4']
                    if n['ipv6']:end['IPAMConfig']['IPv6Address']=n['ipv6']
            endpoint_config[n['name']]=end
        network_mode=source_host.get('NetworkMode') or 'default'
        if network_mode not in ('default','bridge','host','none'):
            matched=next((n for n in plan['networks'] if n['source']==network_mode or original_eps.get(n['source'],{}).get('NetworkID')==network_mode),None)
            if matched:network_mode=matched['name']
            elif plan['networks']:network_mode=plan['networks'][0]['name']
            else:raise RestoreError('Original network mode cannot be mapped.')
        hc['NetworkMode']=network_mode
        config['HostConfig']=hc
        if endpoint_config and network_mode not in ('host','none'):
            config['NetworkingConfig']={'EndpointsConfig':endpoint_config}
        self.update(j,'Creating container',80)
        if stack:check_stack()
        for nr in plan['networks']:
            if nr['reuse']:
                actual=self.engine.inspect_network(nr['name'])
                stacks.verify_resource(self,actual,stack,group_id,'network:'+nr['source'],nr['source_id'],require_completed=True)
                if actual.get('Id')!=nr['target_id'] or actual.get('Driver')!=nr['driver']:
                    raise RestoreError('Shared restored network changed: '+nr['name'])
                j['resources'].setdefault('reused_networks',[]).append(nr['name'])
        for row in plan['mounts']:
            if row['reuse']:
                stacks.verify_resource(self,self.engine.inspect_volume(row['target']),stack,group_id,row['key'],'',require_completed=True)
        self.write_job(j)
        if self.engine.inspect_image(target_image).get('Id')!=image_id:
            raise RestoreError('Restored image tag changed before container creation.')
        if shared is not None and 'compose' in shared:
            shared['compose'].add(plan,config)
        elif management is not None:
            if not stack:
                from .projects import occupied_project_names
                if management.document['name'] in occupied_project_names(self.engine):
                    raise RestoreError('Compose management project name became occupied.')
            management.add({**plan,'service':plan['source_export']['management_service'],'index':0,'dependencies':[]},config)
        cid=self.engine.create_container(plan['name'],config)
        if shared is None:
            j['container_id']=cid;j['resources']['container']=plan['name']
        else:
            j['resources'].setdefault('containers',[]).append({'id':cid,'name':plan['name']})
        self.write_job(j)
        created=self.engine.inspect_container(cid)
        if pid_target_id is not None and (created.get('HostConfig') or {}).get('PidMode')!='container:'+pid_target_id:
            raise RestoreError('Created container PID namespace does not reference the restored project owner; it was not started.')
        if created.get('Image')!=image_id:
            raise RestoreError('Created container does not reference the verified snapshot image; it was not started.')
        if not preexisting_snapshot:
            try:
                if self.engine.inspect_image(tag).get('Id')==image_id and self.engine.inspect_image(target_image).get('Id')==image_id:
                    self.engine.remove_image(tag)
            except DockerError:
                j['warnings'].append('Temporary snapshot tag could not be removed: '+tag)
                self.write_job(j)
        if shared is None and plan['start']:
            self.update(j,'Starting restored container',90)
            self.engine.start_container(cid)
        return cid

    def run(self,j,plan):
        try:
            root=self.import_path(j['import_id'])
            from .compose_management import prepare_layout
            from .projects import occupied_project_names
            chosen=plan['source_export']
            project=chosen['management_project_name']
            service=chosen['management_service']
            if chosen['management_enabled'] and not plan['stack_name'] and project in occupied_project_names(self.engine):
                raise RestoreError('Compose management project name became occupied.')
            management=prepare_layout(self,j,root,chosen,read_json(root/'manifest.json').get('source_files'),
                                      {'name':project,'members':[{'index':0,'service':service}]})
            cid=self.materialize(j,plan,root,management=management)
            result=self.engine.inspect_container(cid)
            state=result.get('State') or {}
            ns=result.get('NetworkSettings') or {}
            j['actual_ports']=ns.get('Ports') or {}
            j['runtime_networks']={name:{'ipv4':n.get('IPAddress') or '','ipv6':n.get('GlobalIPv6Address') or ''} for name,n in (ns.get('Networks') or {}).items()}
            j['runtime_state']=state.get('Status');j['health']=(state.get('Health') or {}).get('Status')
            if plan['start'] and not state.get('Running'):
                raise RestoreError('Restored container was created but is not running. Check its Docker logs.')
            if management is not None:
                self.update(j,'Writing private Compose management file',98)
                management.resolve_ports([{'service':service,'ports':j['actual_ports']}])
                management.write()
                j['resources']['project_files'].update(management_status='completed',
                    management_file=management.host_file,project_name=project)
                j['warnings'].extend(management.warnings)
            j.update(status='completed',stage='Completed',progress=100,finished_at=now())
            self.write_job(j)
        except Exception as exc:
            project_files=j['resources'].get('project_files') or {}
            if project_files.get('status')=='running':project_files['status']='failed'
            if project_files.get('management_status')=='pending':
                project_files['management_status']='failed'
                j['warnings'].append('Compose management file was not completed; manage retained containers directly.')
            LOG.error('Restore failed: %s (%s)',j['id'],type(exc).__name__)
            try:self.remove_helper(j)
            except Exception:j['warnings'].append('Restore helper cleanup failed.')
            j.update(status='failed',stage='Failed',error=str(exc) if isinstance(exc,(RestoreError,DockerError,StorageFull)) else 'Restore failed. Check CBU and Docker logs.',finished_at=now())
            j['warnings'].append('Newly created containers, networks, images or volumes are retained for review. No existing resources are deleted.')
            self.write_job(j)
