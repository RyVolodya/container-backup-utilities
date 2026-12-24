"""Generate a private Compose management file from *restored* Engine settings.

Original source files are never executed or edited. The generated JSON is YAML
compatible; Compose interpolation is escaped, including in runtime environment
values. CBU's hash is an inventory marker, not Compose's native config hash.
"""
import secrets
import json
import os
import re
from pathlib import Path
from .storage import GuardedWriter

PROJECT_NAME = re.compile(r'[a-z0-9][a-z0-9_-]*')
SERVICE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*')
MANAGEMENT_WARNING = (
    'Run docker compose commands in the restored directory (compose.yaml). '
    'For up, use --no-recreate --pull never --no-build. CBU labels are not native Compose config hashes; '
    'plain up may recreate containers. Review settings before recreating any service.'
)


def eligibility(plan):
    services = [p['service'] for p in plan['members']]
    if not PROJECT_NAME.fullmatch(plan['name']):
        return 'The restored project name is not a valid Compose project name.'
    if any(not isinstance(s, str) or not SERVICE_NAME.fullmatch(s) for s in services):
        return 'One or more service names cannot be represented in Compose.'
    if len(set(services)) != len(services):
        return 'Replicated services cannot be safely represented with distinct restored container names.'
    return None


def escape(value):
    """Compose interpolates values, not mapping keys."""
    if isinstance(value, str):
        return value.replace('$', '$$')
    if isinstance(value, list):
        return [escape(v) for v in value]
    if isinstance(value, dict):
        return {k: escape(v) for k, v in value.items()}
    return value


# Docker API fields that have a direct Compose equivalent.
CONFIG = {
    'Hostname':'hostname','Domainname':'domainname','User':'user',
    'WorkingDir':'working_dir','Entrypoint':'entrypoint','Cmd':'command',
    'Tty':'tty','OpenStdin':'stdin_open','StopSignal':'stop_signal',
    'MacAddress':'mac_address',
}
HOST = {
    'Privileged':'privileged','ReadonlyRootfs':'read_only','CapAdd':'cap_add',
    'CapDrop':'cap_drop','SecurityOpt':'security_opt','Init':'init',
    'IpcMode':'ipc','UTSMode':'uts','UsernsMode':'userns_mode',
    'Dns':'dns','DNS':'dns','DnsSearch':'dns_search','DnsOptions':'dns_opt',
    'ExtraHosts':'extra_hosts','GroupAdd':'group_add','Sysctls':'sysctls',
    'ShmSize':'shm_size','Memory':'mem_limit','MemoryReservation':'mem_reservation',
    'MemorySwap':'memswap_limit','CpuShares':'cpu_shares','CpuPeriod':'cpu_period',
    'CpuQuota':'cpu_quota','CpusetCpus':'cpuset','PidsLimit':'pids_limit',
    'OomKillDisable':'oom_kill_disable','OomScoreAdj':'oom_score_adj',
    'Runtime':'runtime','CgroupParent':'cgroup_parent','CgroupnsMode':'cgroup',
    'DeviceCgroupRules':'device_cgroup_rules','StorageOpt':'storage_opt',
    'Isolation':'isolation','CpuCount':'cpu_count','CpuPercent':'cpu_percent',
    'CpuRealtimePeriod':'cpu_rt_period','CpuRealtimeRuntime':'cpu_rt_runtime',
    'MemorySwappiness':'mem_swappiness',
}
# Engine-only metadata, or explicitly handled below. Other nonempty fields
# are reported without values, since they may contain sensitive information.
CONFIG_HANDLED = set(CONFIG) | {
    'Image','Env','Labels','ExposedPorts','Healthcheck','StopTimeout','HostConfig',
    'NetworkingConfig','AttachStdin','AttachStdout','AttachStderr','StdinOnce',
    'Volumes','OnBuild','Shell','ArgsEscaped',
}
HOST_HANDLED = set(HOST) | {
    'Mounts','AutoRemove','PortBindings','NetworkMode','PidMode','RestartPolicy',
    'NanoCpus','Ulimits','Devices','LogConfig','Tmpfs',
}


class Management:
    def __init__(self, plan, directory, host_directory):
        self.directory = Path(directory)
        self.host_directory = host_directory
        # The management directory is new and contains only the generated
        # default file and, optionally, the untouched original-source tree.
        self.filename = 'compose.yaml'
        filename = self.filename
        self.host_file = str(Path(host_directory) / filename)
        self.document = {'name':plan['name'],'services':{}}
        self.services = {p['index']:p['service'] for p in plan['members']}
        self.warnings = []
        self.dynamic_ports = {}

    def external(self, section, target):
        definitions = self.document.setdefault(section, {})
        for key, definition in definitions.items():
            if definition['name'] == target:
                return key
        key = ('volume' if section == 'volumes' else 'network') + f'_{len(definitions)+1:03}'
        definitions[key] = {'external':True, 'name':target}
        return key

    def warn(self, service, fields):
        if fields:
            self.warnings.append(f'{service}: management file may not reproduce settings: '+', '.join(sorted(fields))+'. Review before recreation.')

    def add(self, plan, config):
        service = plan['service']
        hc = config['HostConfig']
        s = {'container_name':plan['name'],'image':config['Image'],'pull_policy':'never'}
        for key, target in CONFIG.items():
            if key in config and config[key] is not None and (config[key] != '' or key in ('Cmd','Entrypoint')):
                s[target] = config[key]
        for key, target in HOST.items():
            value = hc.get(key)
            # Zero/default numeric limits are normally omitted by Compose.
            if value not in (None, '', [], {}, 0, False) or (key in ('MemorySwappiness','OomKillDisable','Init','ReadonlyRootfs','Privileged') and value is not None):
                s[target] = value
        if config.get('StopTimeout') is not None:
            s['stop_grace_period'] = f"{config['StopTimeout']}s"
        if config.get('Env'):
            s['environment'] = [env if '=' in env else env+'=' for env in config['Env']]
        labels = {k:v for k,v in config.get('Labels',{}).items()
                  if not k.startswith(('com.docker.compose.','com.docker.swarm.','cbu.'))}
        if labels:
            # List form interpolates the entire label, including its key.
            s['labels'] = [f'{k}={v}' for k,v in labels.items()]
        if config.get('ExposedPorts'):
            s['expose'] = list(config['ExposedPorts'])
        health = config.get('Healthcheck') or {}
        if health.get('Test'):
            if health['Test'] == ['NONE']:
                s['healthcheck'] = {'disable':True}
            else:
                h = {'test':health['Test']}
                for key, target in [('Interval','interval'),('Timeout','timeout'),
                                    ('StartPeriod','start_period'),('StartInterval','start_interval')]:
                    if health.get(key):
                        h[target] = f"{health[key]}ns"
                if health.get('Retries'):
                    h['retries'] = health['Retries']
                s['healthcheck'] = h
        restart = hc.get('RestartPolicy') or {}
        if restart.get('Name'):
            s['restart'] = restart['Name']
            if restart['Name']=='on-failure' and restart.get('MaximumRetryCount'):
                s['restart'] += ':'+str(restart['MaximumRetryCount'])
        if hc.get('NanoCpus'):
            s['cpus'] = hc['NanoCpus']/1_000_000_000
        if hc.get('Ulimits'):
            s['ulimits'] = {u['Name']:{'soft':u['Soft'],'hard':u['Hard']} for u in hc['Ulimits']}
        if hc.get('Devices'):
            s['devices'] = [f"{d['PathOnHost']}:{d['PathInContainer']}:{d['CgroupPermissions']}" for d in hc['Devices']]
        logging = hc.get('LogConfig') or {}
        if logging.get('Type'):
            s['logging'] = {'driver':logging['Type'],'options':logging.get('Config') or {}}
        mounts = []
        unsupported = set()
        for m in hc.get('Mounts') or []:
            kind = m['Type']
            row = {'type':kind,'target':m['Target'],'read_only':bool(m.get('ReadOnly'))}
            if kind=='volume':
                row['source'] = self.external('volumes',m['Source'])
                row['volume'] = {'nocopy':True}
            elif kind=='bind':
                row['source'] = m['Source']
                row['bind'] = {'create_host_path':False}
                options = m.get('BindOptions') or {}
                if options.get('Propagation'):
                    row['bind']['propagation'] = options['Propagation']
                unsupported.update('BindOptions.'+k for k,v in options.items() if k!='Propagation' and v)
            elif kind=='tmpfs':
                o = m.get('TmpfsOptions') or {}
                if o:
                    row['tmpfs'] = {}
                    if o.get('SizeBytes'): row['tmpfs']['size'] = o['SizeBytes']
                    if o.get('Mode'): row['tmpfs']['mode'] = o['Mode']
            else:
                unsupported.add('Mounts.'+kind)
                continue
            mounts.append(row)
        if mounts:
            s['volumes'] = mounts
        if hc.get('Tmpfs'):
            s['tmpfs'] = [f'{k}:{v}' if v else k for k,v in hc['Tmpfs'].items()]
        ports = []
        dynamic = []
        for key, bindings in (hc.get('PortBindings') or {}).items():
            target, proto = key.split('/')
            for b in bindings:
                row = {'target':int(target),'protocol':proto}
                if b.get('HostIp'):
                    row['host_ip'] = b['HostIp']
                if b.get('HostPort') not in ('', '0', None):
                    row['published'] = str(b['HostPort'])
                else:
                    dynamic.append((len(ports),key,b.get('HostIp','')))
                ports.append(row)
        if ports:
            s['ports'] = ports
        self.dynamic_ports[service] = dynamic
        endpoints = (config.get('NetworkingConfig') or {}).get('EndpointsConfig') or {}
        mode = hc.get('NetworkMode','default')
        if mode in ('host','none','bridge','default') and not any(n not in ('host','none','bridge') for n in endpoints):
            s['network_mode'] = 'bridge' if mode=='default' else mode
        else:
            networks = {}
            for name, endpoint in endpoints.items():
                alias = self.external('networks',name)
                n = {}
                if endpoint.get('Aliases'): n['aliases'] = endpoint['Aliases']
                ipam = endpoint.get('IPAMConfig') or {}
                if ipam.get('IPv4Address'): n['ipv4_address'] = ipam['IPv4Address']
                if ipam.get('IPv6Address'): n['ipv6_address'] = ipam['IPv6Address']
                networks[alias] = n
            if networks:
                s['networks'] = networks
            else:
                unsupported.add('NetworkMode')
        if plan.get('pid_target_index') is not None:
            s['pid'] = 'service:'+self.services[plan['pid_target_index']]
        elif hc.get('PidMode'):
            s['pid'] = hc['PidMode']
        dependencies = {}
        for d in plan.get('dependencies',[]):
            key = self.services[d['index']]
            prior = dependencies.get(key)
            # A PID owner may have both a health dependency and an implicit
            # started dependency. Do not lose the stricter condition.
            condition = d['condition']
            if prior and condition=='service_started':
                condition = prior['condition']
            dependencies[key] = {'condition':condition,
                                 'required':bool(d['required'] or (prior and prior['required']))}
        if dependencies:
            s['depends_on'] = dependencies
        unsupported.update(k for k,v in config.items() if k not in CONFIG_HANDLED and v)
        unsupported.update(k for k,v in hc.items() if k not in HOST_HANDLED and v)
        if hc.get('PublishAllPorts'):
            unsupported.add('PublishAllPorts')
        self.warn(service,unsupported)
        self.document['services'][service] = s
        digest = secrets.token_hex(32)  # discovery marker, never a hash of secret configuration
        config['Labels'].update({
            'com.docker.compose.project':self.document['name'],
            'com.docker.compose.service':service,
            'com.docker.compose.project.working_dir':self.host_directory,
            'com.docker.compose.project.config_files':self.host_file,
            'com.docker.compose.config-hash':digest,
            'com.docker.compose.container-number':'1',
            'com.docker.compose.oneoff':'False',
            'com.docker.compose.depends_on':','.join(f"{key}:{dep['condition']}:false"+('' if dep['required'] else ':false') for key,dep in dependencies.items()),
            'cbu.project.management':'generated',
        })

    def resolve_ports(self, members):
        for entry in members:
            service = entry['service']
            ports = self.document['services'][service].get('ports',[])
            used = set()
            for index,key,ip in self.dynamic_ports.get(service,[]):
                # If Docker binds both IPv4 and IPv6 wildcard addresses to the
                # same port, keep a wildcard binding rather than creating two.
                matches = [(i,b) for i,b in enumerate((entry.get('ports') or {}).get(key) or [])
                           if (key,i) not in used and (not ip or ip==b.get('HostIp')) and b.get('HostPort')]
                if matches:
                    i,b = matches[0]
                    ports[index]['published'] = b['HostPort']
                    used.update((key,j) for j,other in matches if other['HostPort']==b['HostPort'])
                else:
                    self.warn(service,{'dynamic port allocation not available'})

    def write(self):
        target = self.directory / self.filename
        # Never overwrite existing files, including a previous generated file.
        # Keep a complete write private, then publish it without replacement.
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix='.cbu-compose-',dir=self.directory)
        try:
            with os.fdopen(fd,'wb') as out:
                data = (json.dumps(escape(self.document),indent=2,ensure_ascii=False)+'\n').encode()
                GuardedWriter(out,self.directory).write(data)
                out.flush()
                os.fsync(out.fileno())
            os.link(tmp,target)
            dfd = os.open(self.directory,os.O_DIRECTORY|os.O_NOFOLLOW)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        finally:
            os.unlink(tmp)


def layout_plan(options, entry, folder, project, management_error, warnings, errors):
    """Plan a new host directory for source export and/or Compose management.

    A legacy API client that requests only source export retains its previous
    automatic-management behavior. The GUI can explicitly select management
    even for a runtime-only archive.
    """
    from .project_files import DEST,export_target
    from .restore_archive import RestoreError
    enabled=bool(entry) if options is None else bool(options.get('restore_source_files'))
    available=management_error is None
    requested=None if options is None else options.get('generate_compose')
    auto=available and (enabled or (options is None and DEST.is_dir()))
    management=auto if requested is None else bool(requested)
    result={'enabled':enabled,'folder':(options or {}).get('source_folder') or folder,
            'destination':None,'management_available':available,'management_enabled':management,
            'management_project_name':project if available else None}
    if enabled and not entry:
        errors.append('This archive does not contain original Compose source files.')
    if management and not available:
        errors.append(management_error)
    if enabled or management:
        try:result['destination']=export_target(result['folder'])
        except RestoreError as exc:errors.append(str(exc))
    if management and available:
        warnings.append(MANAGEMENT_WARNING)
    elif enabled and management_error:
        warnings.append('Original files only: '+management_error)
    return result


def prepare_layout(manager,job,root,chosen,entry,plan):
    """Create an isolated management directory without executing archived YAML."""
    from .project_files import DEST,BUNDLE,export,export_target
    from .restore_archive import RestoreError
    enabled=chosen.get('enabled')
    manage=chosen.get('management_enabled')
    if not (enabled or manage):
        return None
    destination=export_target(chosen['folder'])
    directory=DEST/chosen['folder']
    job['resources']['project_files']={'status':'running','directory':destination}
    manager.update(job,'Preparing restored Compose directory',1)
    if enabled:
        result=export(root/BUNDLE,entry,chosen['folder'],{},managed=manage)
    else:
        try:directory.mkdir(mode=0o700)
        except FileExistsError:raise RestoreError('Destination folder already exists. Choose a new folder.') from None
        result={'folder':destination,'files':0}
    resources=job['resources']['project_files']
    resources.update(status='completed',directory=result['folder'],file_count=result['files'],
                     compose_files=entry['compose_files'] if enabled else [],
                     management_status='pending' if manage else 'unavailable')
    if 'original_directory' in result:resources['original_directory']=result['original_directory']
    manager.write_job(job)
    if manage:return Management(plan,directory,destination)
    return None
