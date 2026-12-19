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
import uuid
from pathlib import Path
from .backup import now,write_json,sha256,JOB_ID
from .docker_api import DockerError,DockerNotFound
from .restore_archive import RestoreError,read_json,stage_archive
from .storage import ensure_space,StorageFull

LOG=logging.getLogger(__name__)
NAME=re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$')
BUILTIN={'bridge','host','none'}
HOST_KEYS=set('CapAdd CapDrop Cgroup CgroupParent CgroupnsMode CpuCount CpuPercent CpuPeriod CpuQuota CpuRealtimePeriod CpuRealtimeRuntime CpuShares CpusetCpus CpusetMems NanoCpus Memory MemoryReservation MemorySwap MemorySwappiness OomKillDisable OomScoreAdj PidsLimit BlkioWeight BlkioWeightDevice BlkioDeviceReadBps BlkioDeviceWriteBps BlkioDeviceReadIOps BlkioDeviceWriteIOps DNS Dns DnsOptions DnsSearch ExtraHosts GroupAdd IpcMode PidMode UTSMode UsernsMode Privileged ReadonlyRootfs RestartPolicy Runtime SecurityOpt ShmSize Sysctls Ulimits Init LogConfig StorageOpt Devices DeviceRequests DeviceCgroupRules MaskedPaths ReadonlyPaths Isolation VolumeDriver PublishAllPorts Tmpfs ConsoleSize'.split())
CONFIG_KEYS=set('Hostname Domainname User AttachStdin AttachStdout AttachStderr ExposedPorts Tty OpenStdin StdinOnce Env Cmd Healthcheck ArgsEscaped Volumes WorkingDir Entrypoint NetworkDisabled MacAddress OnBuild Labels StopSignal StopTimeout Shell'.split())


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
    # Standalone restore must not pretend to be a member of an existing Compose/Swarm stack.
    return {k:v for k,v in (labels or {}).items() if not k.startswith(('com.docker.compose.','com.docker.swarm.','cbu.internal.'))}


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

    def initialize(self):
        for p in (self.root,self.imports,self.jobs,self.uploads,self.binds):
            p.mkdir(mode=0o700,parents=True,exist_ok=True)
            p.chmod(0o700)
        for p in self.uploads.glob('*.part'):
            p.unlink(missing_ok=True)
        for p in self.imports.iterdir():
            if p.is_dir() and not (p/'import.json').is_file():
                shutil.rmtree(p,ignore_errors=True)
        for p in self.jobs.glob('*.json'):
            j=read_json(p)
            if j['status'] in ('queued','running') or j.get('helper'):
                j.update(status='failed',stage='Interrupted restore',error='CBU restarted. Check the created resources before retrying.',finished_at=now())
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

    def ingest(self,path,filename):
        iid=uuid.uuid4().hex
        target=self.imports/iid
        ensure_space(self.root)
        manifest=stage_archive(path,target)
        record={'id':iid,'filename':Path(filename).name[:200],'container_name':manifest.get('container_name'),
                'created_at':now(),'backup_created_at':manifest.get('created_at'),'version':manifest.get('cbu_version'),
                'archive_sha256':sha256(path),'size':path.stat().st_size,'mode':manifest.get('mode')}
        write_json(target/'import.json',record)
        return record

    def list(self):
        imports=[read_json(p) for p in self.imports.glob('*/import.json')]
        jobs=[self.public(read_json(p)) for p in self.jobs.glob('*.json')]
        return {'imports':sorted(imports,key=lambda x:x['created_at'],reverse=True),'jobs':sorted(jobs,key=lambda x:x['created_at'],reverse=True)}

    def delete_import(self,iid):
        with self.lock:
            if self.active():
                raise RestoreError('Wait for the restore operation before deleting imports.')
            shutil.rmtree(self.import_path(iid))

    def write_job(self,j):
        write_json(self.jobs/(j['id']+'.json'),j)

    @staticmethod
    def public(j):
        return {k:j.get(k) for k in ('id','import_id','name','status','stage','progress','created_at','finished_at','error','warnings','resources','container_id','runtime_state','health','actual_ports','runtime_networks')}

    def self_mount(self):
        me=self.engine.inspect_container(self.self_reference)
        mount=next((m for m in me.get('Mounts') or [] if m.get('Destination')==str(self.data)),None)
        if not mount or not mount.get('Source') or mount.get('RW') is False:
            raise RestoreError('CBU requires a writable /data mount.')
        for other in me.get('Mounts') or []:
            destination=other.get('Destination','')
            if destination.startswith(str(self.data)+'/') and any(destination==str(p) or str(p).startswith(destination+'/') or destination.startswith(str(p)+'/') for p in (self.root,self.binds)):
                raise RestoreError('Nested CBU restore storage mounts are unsupported; use the single /data mount.')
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
            cid=self.engine.create_helper(name,cfg)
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
            cid=self.engine.create_helper(name,cfg)
            self.engine.start_container(cid)
            return self.engine.wait_container(cid).get('StatusCode')==0
        except DockerError:
            return False
        finally:
            if cid:
                try:self.engine.remove_helper(cid)
                except DockerError:LOG.warning('External bind probe cleanup failed: %s',name)

    def plan(self,iid,options=None,probe=True):
        root=self.import_path(iid)
        mf=read_json(root/'manifest.json');src=read_json(root/'container.json')
        image=read_json(root/'image-snapshot.json')
        host=src['HostConfig']
        me,data_mount=self.self_mount()
        self.bind_storage_mount(me,data_mount)
        info=self.engine.info()
        errors=[];warnings=list(mf.get('warnings') or [])
        if image.get('Os','linux')!='linux' or arch(image.get('Architecture'))!=arch(info.get('Architecture')):
            errors.append('Image CPU architecture or OS is incompatible with this Docker host.')
        if any(str(host.get(k,'')).startswith('container:') for k in ('NetworkMode','IpcMode','PidMode')) or host.get('VolumesFrom') or host.get('Links'):
            errors.append('Container namespace sharing, links or VolumesFrom require the referenced containers. Restore those dependencies separately.')
        if host.get('Devices') or host.get('DeviceRequests') or host.get('Privileged'):
            warnings.append('Original privileged/device settings will be preserved. Device paths and permissions must exist on this host.')
        if host.get('NetworkMode')=='host':
            warnings.append('Host networking is preserved; application-level listening ports cannot be preflighted.')
        if (src['Config'].get('Labels') or {}).get('com.docker.compose.project'):
            warnings.append('Restored as a standalone container; Compose orchestration labels are omitted. Other services are not restored.')
        if host.get('PublishAllPorts'):
            warnings.append('PublishAllPorts is retained. Docker can assign additional dynamic host ports.')
        if host.get('StorageOpt'):
            warnings.append('Host-specific storage-driver options must be supported by the target Engine.')
        if options is not None:
            for key in ('ports','networks','mounts'):
                if not isinstance(options.get(key),list):
                    raise RestoreError('Restore options are incomplete.')
        names={n.lstrip('/') for c in self.engine.containers() for n in c.get('Names',[])}
        original=valid_name(mf.get('container_name'))
        name=suggest(original,names) if options is None else valid_name(options.get('name'))
        if name in names:errors.append('Container name is already in use: '+name)
        if name!=original:warnings.append('Container name changed: '+original+' → '+name)
        mounts=[];used_volumes=set(v['Name'] for v in self.engine.volumes()[0])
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
        for index,(key,group) in enumerate(groups.items()):
            entry=group['entry'];m=entry['mount'];kind=entry['kind']
            row={'key':key,'type':m['Type'],'kind':kind,'original':m.get('Name') or m.get('Source'),'destinations':group['destinations'],'target':'','editable':True}
            if kind=='external':
                row['target']=m['Source']
            elif m['Type']=='volume':
                row['target']=suggest(valid_name(m['Name']),used_volumes)
            else:
                row['target']='CBU-managed bind storage (new path)'
                row['editable']=False
            if options is not None:
                edited=options['mounts'][index]
                if edited.get('key')!=key:raise RestoreError('Invalid mount mapping.')
                if row['editable']:row['target']=edited.get('target')
            if kind=='external':
                if not isinstance(row['target'],str) or not row['target'].startswith('/') or '\x00' in row['target'] or '..' in row['target'].split('/'):
                    errors.append('External bind source must be an absolute host path.')
                elif probe and not self.verify_external(row['target'],me):
                    errors.append('External host path is missing or cannot be mounted: '+row['target'])
                warnings.append('External bind '+str(row['original'])+' → '+str(row['target'])+' must exist on the destination. No contents were copied.')
            elif m['Type']=='volume':
                valid_name(row['target'])
                if row['target'] in used_volumes:errors.append('Volume already exists or is repeated: '+row['target'])
                used_volumes.add(row['target'])
                if row['target']!=row['original']:warnings.append('Volume renamed: '+str(row['original'])+' → '+row['target'])
            else:
                warnings.append('Bind data for '+str(row['original'])+' will be stored in a new CBU-managed host path; the in-container destination is unchanged.')
            mounts.append(row)

        port_rows=[];used_ports=set()
        for c in self.engine.containers():
            for p in c.get('Ports') or []:
                if p.get('PublicPort'):used_ports.add((p.get('Type','tcp'),int(p['PublicPort'])))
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

        source_nets=read_json(root/'networks.json')
        endpoints=(src.get('NetworkSettings') or {}).get('Networks') or {}
        targets={n['Name']:n for n in self.engine.networks()}
        allocated=[s for n in targets.values() for s in subnet_list(n)]
        network_rows=[];definitions={};used_network_names=set()
        if options is not None and len(options['networks'])!=len(endpoints):
            raise RestoreError('Network mappings no longer match the backup.')
        for index,(source_name,endpoint) in enumerate(endpoints.items()):
            original_net=source_nets.get(source_name) or {}
            driver=original_net.get('Driver','bridge')
            target=source_name
            if source_name not in BUILTIN and target in targets and targets[target].get('Driver')!=driver:
                target=suggest(valid_name(source_name),set(targets)|used_network_names)
            ipam=endpoint.get('IPAMConfig') or {}
            ip4=ipam.get('IPv4Address') or '';ip6=ipam.get('IPv6Address') or ''
            if options is not None:
                selected=options['networks'][index]
                if selected.get('source')!=source_name:raise RestoreError('Invalid network mapping.')
                target=valid_name(selected.get('name'));ip4=selected.get('ipv4') or '';ip6=selected.get('ipv6') or ''
            if source_name in BUILTIN and target!=source_name:
                errors.append('Built-in network mode cannot be changed.')
            if target in used_network_names:
                errors.append('Multiple source networks cannot map to the same target network.')
            used_network_names.add(target)
            if target in targets:
                actual=self.engine.inspect_network(target)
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
                definitions[target]=actual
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
            network_rows.append({'source':source_name,'name':target,'driver':driver,'create':create,'ipv4':ip4,'ipv6':ip6,
                                 'original_ipv4':endpoint.get('IPAddress') or '', 'original_ipv6':endpoint.get('GlobalIPv6Address') or '',
                                 'subnets':[str(n) for n in subnet_list(actual)],'parent':(actual.get('Options') or {}).get('parent','')})
        return {'id':iid,'name':name,'original_name':original,'image':(src['Config'].get('Image') or mf['image']['tag']),
                'start':bool(src.get('State',{}).get('Running')) if options is None else bool(options.get('start')),
                'ports':port_rows,'mounts':mounts,'networks':network_rows,'network_definitions':definitions,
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
            cid=self.engine.create_helper(name,cfg)
            self.engine.start_container(cid)
            result=self.engine.wait_container(cid)
            if result.get('StatusCode')!=0 or result.get('Error'):
                raise RestoreError('Mount extraction failed. No existing volume was overwritten; check newly created resources.')
        finally:self.remove_helper(j)

    def run(self,j,plan):
        try:
            root=self.import_path(j['import_id']);mf=read_json(root/'manifest.json');src=read_json(root/'container.json')
            me,dm=self.self_mount()
            bind_storage=self.bind_storage_mount(me,dm)
            self.update(j,'Importing Docker image',10)
            tag=mf['image']['tag'];image_id=mf['image']['id']
            try:
                existing=self.engine.inspect_image(tag)
                if existing['Id']!=image_id:
                    raise RestoreError('Snapshot tag exists with a different image. No image was overwritten.')
            except DockerNotFound:
                self.engine.load_image(root/mf['image']['archive'])
            if self.engine.inspect_image(tag)['Id']!=image_id:
                raise RestoreError('Loaded image identity does not match backup.')
            j['resources']['image']=tag;self.write_job(j)
            for n,definition in plan['network_definitions'].items():
                self.update(j,'Creating network '+n,20)
                try:self.engine.inspect_network(n)
                except DockerNotFound:pass
                else:raise RestoreError('Network name became occupied: '+n)
                response=self.engine.create_network({**definition,'CheckDuplicate':True})
                j['resources']['networks'].append(n);self.write_job(j)
            rows={r['key']:r for r in plan['mounts']}
            restored={};mounts=[]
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
                    elif m['Type']=='volume':
                        name=row['target']
                        try:self.engine.inspect_volume(name)
                        except DockerNotFound:pass
                        else:raise RestoreError('Volume name became occupied: '+name)
                        old=volume_configs.get(m['Name']) or {}
                        # Always use a new local volume; reusing NFS/plugin options could overwrite remote data.
                        self.engine.create_volume({'Name':name,'Driver':'local','Labels':clean_labels(old.get('Labels'))|{'cbu.restore.job':j['id']}})
                        if (self.engine.inspect_volume(name).get('Labels') or {}).get('cbu.restore.job')!=j['id']:
                            raise RestoreError('Restore volume ownership could not be verified. No data written.')
                        j['resources']['volumes'].append(name);self.write_job(j)
                        target={'Type':'volume','Source':name,'Target':'/cbu-target','VolumeOptions':{'NoCopy':True}}
                        self.restore_mount(j,root,entry,me,dm,target,i)
                        restored[key]=name
                        if old.get('Driver') not in (None,'local') or old.get('Options'):
                            j['warnings'].append('Source volume '+m['Name']+' restored to a fresh local volume; original storage driver/options recorded in archive.')
                    else:
                        dest=self.binds/j['id']/str(i).zfill(3)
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
            config['Image']=tag
            config['Labels']=clean_labels(config.get('Labels'))|{'cbu.restore.job':j['id']}
            hc={k:copy.deepcopy(v) for k,v in source_host.items() if k in HOST_KEYS and v is not None}
            hc['Mounts']=mounts;hc['AutoRemove']=False
            bindings={}
            for p in plan['ports']:
                bindings.setdefault(p['key'],[]).append({'HostIp':p['host_ip'],'HostPort':p['host_port'] if p['host_port']!='0' else ''})
            hc['PortBindings']=bindings
            endpoint_config={};original_eps=(src.get('NetworkSettings') or {}).get('Networks') or {}
            for n in plan['networks']:
                e=original_eps.get(n['source']) or {};end={}
                if n['name'] not in BUILTIN:
                    if e.get('Aliases'):end['Aliases']=e['Aliases']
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
            cid=self.engine.create_container(plan['name'],config)
            j['container_id']=cid;j['resources']['container']=plan['name'];self.write_job(j)
            if plan['start']:
                self.update(j,'Starting restored container',90)
                self.engine.start_container(cid)
            result=self.engine.inspect_container(cid)
            state=result.get('State') or {}
            ns=result.get('NetworkSettings') or {}
            j['actual_ports']=ns.get('Ports') or {}
            j['runtime_networks']={name:{'ipv4':n.get('IPAddress') or '','ipv6':n.get('GlobalIPv6Address') or ''} for name,n in (ns.get('Networks') or {}).items()}
            j['runtime_state']=state.get('Status');j['health']=(state.get('Health') or {}).get('Status')
            if plan['start'] and not state.get('Running'):
                raise RestoreError('Restored container was created but is not running. Check its Docker logs.')
            j.update(status='completed',stage='Completed',progress=100,finished_at=now())
            self.write_job(j)
        except Exception as exc:
            LOG.exception('Restore failed: %s',j['id'])
            try:self.remove_helper(j)
            except Exception:j['warnings'].append('Restore helper cleanup failed.')
            j.update(status='failed',stage='Failed',error=str(exc) if isinstance(exc,(RestoreError,DockerError,StorageFull)) else 'Restore failed. Check CBU and Docker logs.',finished_at=now())
            j['warnings'].append('Newly created containers, networks, images or volumes are retained for review. No existing resources are deleted.')
            self.write_job(j)
