"""Docker Engine HTTP API over a local Unix socket."""
import http.client
import json
import os
import re
import socket
from urllib.parse import quote, urlencode


class DockerError(Exception):
    pass


class DockerNotFound(DockerError):
    pass


def not_found(method, endpoint):
    # Include the operation and resource, but never daemon text, query strings,
    # request JSON (which can include environment values), or credentials.
    return DockerNotFound(f'Docker Engine {method} {endpoint.split("?")[0]} returned HTTP 404 (resource not found).')


def helper_image_reference(engine, running):
    """Use only the exact image of this running CBU instance.

    Some engines can still resolve the configured tag even if lookup by ID
    fails. Never run a newly pulled or otherwise different helper version.
    """
    expected = running['Image']
    try:
        if engine.inspect_image(expected).get('Id') == expected:
            return expected
    except DockerNotFound:
        pass
    reference = (running.get('Config') or {}).get('Image')
    if reference and reference != expected:
        try:
            if engine.inspect_image(reference).get('Id') == expected:
                return reference
        except DockerNotFound:
            pass
    raise DockerError(
        'The running CBU container image is unavailable by its original ID, '
        'and no matching original image reference was found. Pull or rebuild '
        'the CBU image and recreate the CBU container without deleting its /data volume.')


def create_cbu_helper(engine, name, config, running):
    """Recheck the helper image at creation and protect against a moved tag."""
    image = helper_image_reference(engine, running)
    cid = engine.create_helper(name, {**config, 'Image': image})
    if image != running['Image']:
        # A tag can move between inspect and create. Check the actual created
        # (not yet started) helper before executing any code from that image.
        try:
            if engine.inspect_container(cid).get('Image') != running['Image']:
                raise DockerError('CBU helper image changed before creation. Recreate CBU using its current image and retry.')
        except Exception:
            engine.remove_helper(cid)
            raise
    return cid


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=10):
        super().__init__('localhost', timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class DockerEngine:
    def __init__(self, path=None):
        self.path = path or os.getenv('CBU_DOCKER_SOCKET', '/var/run/docker.sock')

    def _get(self, endpoint):
        conn = UnixConnection(self.path)
        try:
            conn.request('GET', endpoint, headers={'Accept': 'application/json'})
            response = conn.getresponse()
            if response.status == 404:
                raise not_found('GET', endpoint)
            if response.status != 200:
                raise DockerError(f'Docker Engine returned HTTP {response.status}.')
            return json.loads(response.read())
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise DockerError('Cannot communicate with Docker Engine. Check the socket and daemon.') from exc
        finally:
            conn.close()

    def version(self):
        return self._get('/version')

    def get(self, endpoint):
        # Use the daemon's advertised version; this inventory uses stable GET endpoints.
        version = self.version().get('ApiVersion', '')
        if not version or not all(p.isdigit() for p in version.split('.')) or len(version.split('.')) != 2:
            raise DockerError('Docker Engine returned an invalid API version.')
        return self._get(f'/v{version}{endpoint}')

    def containers(self):
        return self.get('/containers/json?all=1')

    def inspect_container(self, resource):
        return self.get('/containers/' + quote(resource, safe='') + '/json')

    def networks(self):
        return self.get('/networks')

    def inspect_network(self, resource):
        return self.get('/networks/' + quote(resource, safe=''))

    def volumes(self):
        result = self.get('/volumes')
        return result.get('Volumes') or [], result.get('Warnings') or []

    def inspect_volume(self, resource):
        return self.get('/volumes/' + quote(resource, safe=''))

    def info(self):
        return self.get('/info')

    def images(self):
        return self.get('/images/json')

    def _versioned(self, endpoint):
        version = self.version().get('ApiVersion', '')
        if not version or len(version.split('.')) != 2 or not all(p.isdigit() for p in version.split('.')):
            raise DockerError('Docker Engine returned an invalid API version.')
        return f'/v{version}{endpoint}'

    def request(self, method, endpoint, body=None, timeout=60, output=None):
        url = self._versioned(endpoint)
        conn = UnixConnection(self.path, timeout=timeout)
        try:
            headers = {'Accept': 'application/json'}
            if body is not None:
                body = json.dumps(body).encode()
                headers['Content-Type'] = 'application/json'
            conn.request(method, url, body=body, headers=headers)
            response = conn.getresponse()
            if response.status == 404:
                raise not_found(method, endpoint)
            if response.status not in (200, 201, 204, 304):
                # Never surface arbitrary daemon bodies: they can contain secrets.
                raise DockerError(f'Docker Engine {method} {endpoint.split("?")[0]} returned HTTP {response.status}.')
            if output is not None:
                total = 0
                while chunk := response.read(1024 * 1024):
                    output.write(chunk)
                    total += len(chunk)
                if not total or (response.length is not None and response.length > 0):
                    raise DockerError('Docker Engine returned an empty or incomplete image archive.')
                return total
            data = response.read()
            return json.loads(data) if data else None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise DockerError('Docker Engine operation failed or timed out.') from exc
        finally:
            conn.close()

    def stop_container(self, cid, timeout_seconds=90):
        return self.request('POST', '/containers/' + quote(cid, safe='') + '/stop?t=' + str(timeout_seconds), timeout=timeout_seconds+30)

    def resume_container_process(self, cid):
        return self.request('POST', '/containers/' + quote(cid, safe='') + '/kill?signal=SIGCONT', timeout=30)

    def start_container(self, cid):
        return self.request('POST', '/containers/' + quote(cid, safe='') + '/start', timeout=120)

    def commit_container(self, cid, tag, pause):
        repo, version = tag.rsplit(':', 1)
        query = urlencode({'container': cid, 'repo': repo, 'tag': version, 'pause': str(pause).lower()})
        return self.request('POST', '/commit?' + query, body={}, timeout=3600)['Id']

    def save_image(self, tag, output):
        return self.request('GET', '/images/get?' + urlencode({'names': tag}), timeout=3600, output=output)

    def inspect_image(self, resource):
        return self.get('/images/' + quote(resource, safe='') + '/json')

    def tag_image(self, image_id, target):
        repo,tag=target.rsplit(':',1)
        return self.request('POST','/images/'+quote(image_id,safe='')+'/tag?'+urlencode({'repo':repo,'tag':tag}),timeout=120)

    def remove_image(self, tag):
        return self.request('DELETE', '/images/' + quote(tag, safe='') + '?noprune=1', timeout=120)

    def create_helper(self, name, config):
        return self.request('POST', '/containers/create?' + urlencode({'name': name}), body=config, timeout=120)['Id']

    def wait_container(self, cid):
        return self.request('POST', '/containers/' + quote(cid, safe='') + '/wait?condition=not-running', timeout=3600)

    def remove_helper(self, cid):
        return self.request('DELETE', '/containers/' + quote(cid, safe='') + '?force=1', timeout=120)

    def create_volume(self, config):
        return self.request('POST','/volumes/create',body=config,timeout=120)

    def create_network(self, config):
        return self.request('POST','/networks/create',body=config,timeout=120)

    def create_container(self, name, config):
        return self.create_helper(name,config)

    def load_image(self, path):
        conn=UnixConnection(self.path,timeout=3600)
        try:
            with open(path,'rb') as data:
                conn.request('POST',self._versioned('/images/load?quiet=1'),body=data,
                             headers={'Content-Type':'application/x-tar','Content-Length':str(os.stat(path).st_size)})
                response=conn.getresponse()
                if response.status != 200:
                    raise DockerError(f'Docker image load failed (HTTP {response.status}).')
                for line in response:
                    if not line.strip():
                        continue
                    event=json.loads(line)
                    if event.get('error') or event.get('errorDetail'):
                        raise DockerError('Docker rejected the saved image. Check daemon logs.')
        except (OSError,http.client.HTTPException,ValueError) as exc:
            raise DockerError('Image import failed or timed out.') from exc
        finally:
            conn.close()


def container_dashboard_states(containers):
    """Exclusive display groups for the dashboard; never double-count a container.

    Docker's list API provides the runtime state and a status description
    (including health and the last exit code), without per-container inspection.
    Exit 143 is SIGTERM and is common during an intentional graceful Docker stop.
    Paused/transitional/unknown states stay separate rather than imply failure.
    """
    result={'running':0,'stopped':0,'error':0,'other':0}
    for c in containers:
        state=str(c.get('State') or '').lower()
        status=str(c.get('Status') or '')
        exit_code=re.match(r'^Exited\s*\((-?\d+)\)',status,re.IGNORECASE) if state=='exited' else None
        if state in ('dead','restarting') or (state=='running' and re.search(r'\(unhealthy\)\s*$',status,re.IGNORECASE)):
            group='error'
        elif exit_code and int(exit_code[1]) not in (0,143):
            group='error'
        elif state=='running':
            group='running'
        elif state in ('exited','created'):
            group='stopped'
        else:
            group='other'
        result[group]+=1
    return result


def container_summary(c):
    labels = c.get('Labels') or {}
    networks = (c.get('NetworkSettings') or {}).get('Networks') or {}
    return {
        'id': c['Id'], 'name': (c.get('Names') or [c['Id'][:12]])[0].lstrip('/'),
        'image': c.get('Image', ''), 'state': c.get('State', 'unknown'),
        'status': c.get('Status', ''), 'created': c.get('Created'),
        'stack': labels.get('com.docker.compose.project') or labels.get('cbu.project.name'),
        'ports': c.get('Ports') or [],
        'networks': [{'name': name, 'ipv4': n.get('IPAddress', ''),
                      'ipv6': n.get('GlobalIPv6Address', '')} for name, n in networks.items()],
        'mount_count': len(c.get('Mounts') or []),
    }


def network_summary(n):
    return {'id': n['Id'], 'name': n.get('Name'), 'driver': n.get('Driver'),
            'scope': n.get('Scope'), 'ipv6': n.get('EnableIPv6', False),
            'internal': n.get('Internal', False), 'attachable': n.get('Attachable', False),
            'ipam': [{k:item[k] for k in ('Subnet','IPRange','Gateway','AuxiliaryAddresses') if k in item} for item in (n.get('IPAM') or {}).get('Config') or []], 'created': n.get('Created'),
            'stack': (n.get('Labels') or {}).get('com.docker.compose.project') or (n.get('Labels') or {}).get('cbu.project.name')}


def volume_summary(v, containers):
    users = [container_summary(c)['name'] for c in containers
             if any(m.get('Type') == 'volume' and m.get('Name') == v.get('Name')
                    for m in c.get('Mounts') or [])]
    return {'name': v['Name'], 'driver': v.get('Driver'), 'scope': v.get('Scope'),
            'mountpoint': v.get('Mountpoint'), 'created': v.get('CreatedAt'),
            'stack': (v.get('Labels') or {}).get('com.docker.compose.project') or (v.get('Labels') or {}).get('cbu.project.name'), 'containers': users}


def container_detail(c):
    config = c.get('Config') or {}; host = c.get('HostConfig') or {}
    state = c.get('State') or {}; ns = c.get('NetworkSettings') or {}
    labels = config.get('Labels') or {}
    return {
        'id': c['Id'], 'name': c.get('Name', '').lstrip('/'), 'image': config.get('Image'),
        'image_id': c.get('Image'), 'created': c.get('Created'), 'platform': c.get('Platform'),
        'state': state.get('Status'), 'running': state.get('Running', False),
        'started': state.get('StartedAt'), 'finished': state.get('FinishedAt'),
        'exit_code': state.get('ExitCode'), 'restart_count': c.get('RestartCount'),
        'health': (state.get('Health') or {}).get('Status'),
        'stack': labels.get('com.docker.compose.project') or labels.get('cbu.project.name'), 'service': labels.get('com.docker.compose.service') or labels.get('cbu.project.service'),
        'env_names': sorted({x.split('=', 1)[0] for x in config.get('Env') or []}),
        'label_names': sorted(labels), 'user': config.get('User'), 'hostname': config.get('Hostname'),
        'working_dir': config.get('WorkingDir'), 'entrypoint_configured': bool(config.get('Entrypoint')),
        'command_configured': bool(config.get('Cmd')),
        'restart_policy': host.get('RestartPolicy') or {}, 'network_mode': host.get('NetworkMode'),
        'privileged': host.get('Privileged', False), 'readonly_rootfs': host.get('ReadonlyRootfs', False),
        'memory': host.get('Memory', 0), 'nano_cpus': host.get('NanoCpus', 0),
        'cpu_shares': host.get('CpuShares', 0), 'cpu_quota': host.get('CpuQuota', 0),
        'cpu_period': host.get('CpuPeriod', 0), 'cpuset_cpus': host.get('CpusetCpus'),
        'dns': host.get('Dns') or [], 'dns_search': host.get('DnsSearch') or [],
        'cap_add': host.get('CapAdd') or [], 'cap_drop': host.get('CapDrop') or [],
        'port_bindings': host.get('PortBindings') or {}, 'active_ports': ns.get('Ports') or {},
        'mounts': [{k: m.get(k) for k in ('Type','Name','Source','Destination','Driver','Mode','RW','Propagation')}
                   for m in c.get('Mounts') or []],
        'networks': [{'name': name, 'id': n.get('NetworkID'), 'ipv4': n.get('IPAddress'),
                      'ipv6': n.get('GlobalIPv6Address'), 'gateway': n.get('Gateway'),
                      'ipv6_gateway': n.get('IPv6Gateway'), 'mac': n.get('MacAddress'),
                      'aliases': n.get('Aliases') or [], 'ipam': {k:v for k,v in (n.get('IPAMConfig') or {}).items() if k in ('IPv4Address','IPv6Address','LinkLocalIPs')}}
                     for name, n in (ns.get('Networks') or {}).items()]
    }
