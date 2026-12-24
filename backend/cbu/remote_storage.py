"""Remote archive repositories. All network operations are initiated by an administrator."""
import base64
import hashlib
import hmac
import io
import json
import os
import posixpath
import re
import shutil
import socket
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .backup import BackupError
from .storage import StorageFull

ID=re.compile(r'^[0-9a-f]{32}$')
KEY=re.compile(r'^(?:cbu-[0-9a-f]{32}\.json|[A-Za-z0-9_-][A-Za-z0-9_.-]{0,189}\.(?:cbu|cbp))(?:\.part-[0-9a-f]{32})?$')
FINGERPRINT=re.compile(r'^SHA256:[A-Za-z0-9+/]{43}$')
NAME=re.compile(r'^[A-Za-z0-9_. -]{1,80}$')
HOST=re.compile(r'^[A-Za-z0-9_.:\-]{1,253}$')
BUCKET=re.compile(r'^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$')
SHA=re.compile(r'^[0-9a-f]{64}$')
NFS_ROOT=Path('/remote-storage')
BLOCK=1024*1024
MAX_META=16*1024
MAX_LIST=10000
SECRET_FIELDS={'password','private_key','passphrase','access_key','secret_key','session_token'}

class RemoteError(BackupError):pass


def clean_path(value,absolute=False):
    if not isinstance(value,str) or len(value)>1024 or '\\' in value or any(ord(c)<32 for c in value):
        raise RemoteError('Invalid storage folder.')
    if absolute and not value.startswith('/'):raise RemoteError('SFTP folder must be absolute.')
    if not absolute and value.startswith('/'):raise RemoteError('Enter a relative folder.')
    parts=[p for p in value.split('/') if p]
    if any(p in ('.','..') for p in parts):raise RemoteError('Folder must not contain . or .. segments.')
    return ('/' if absolute else '')+'/'.join(parts)


def validated(data,old=None):
    kind=data.get('kind')
    if kind not in ('sftp','smb','nfs','s3'):raise RemoteError('Select a supported storage protocol.')
    name=data.get('name','').strip()
    if not NAME.fullmatch(name):raise RemoteError('Enter a storage name (1–80 characters).')
    c={'name':name,'kind':kind}
    def string(key,default='',limit=1024):
        v=data.get(key,default)
        if not isinstance(v,str) or len(v)>limit or '\x00' in v:raise RemoteError('Invalid storage configuration.')
        return v
    def secret(key,limit=16384):
        value=string(key,limit=limit)
        if not value and old and not data.get('clear_secrets'):value=old.get(key,'')
        return value
    if kind in ('sftp','smb'):
        host=string('host').strip()
        if not HOST.fullmatch(host):raise RemoteError('Enter a server DNS name or IP address without a URL.')
        port=data.get('port') or (22 if kind=='sftp' else 445)
        if type(port) is not int or not 1<=port<=65535:raise RemoteError('Invalid port.')
        user=string('username').strip()
        if not user:raise RemoteError('Username is required.')
        c.update(host=host,port=port,username=user,password=secret('password'))
        if kind=='sftp':
            fingerprint=string('fingerprint').strip().rstrip('=')
            if not FINGERPRINT.fullmatch(fingerprint):raise RemoteError('Enter the verified SSH host key fingerprint (SHA256:...).')
            private_key=secret('private_key')
            auth=data.get('sftp_auth') or (old or {}).get('sftp_auth') or ('key' if private_key else 'password')
            if auth not in ('password','key'):raise RemoteError('Select password or private key authentication.')
            c.update(folder=clean_path(string('folder','/'),True),fingerprint=fingerprint,sftp_auth=auth)
            if auth=='password':
                if not c['password']:raise RemoteError('SFTP password is required for password authentication.')
                c.update(private_key='',passphrase='')
            else:
                if not private_key:raise RemoteError('SFTP private key is required for key authentication.')
                c.update(password='',private_key=private_key,passphrase=secret('passphrase'))
        else:
            # Accept the usual share name with an optional trailing slash and a
            # share-relative Windows or POSIX folder (including / for share root).
            share=string('share').strip().rstrip('/\\')
            if not share or any(x in share for x in '/\\:') or share in ('.','..'):raise RemoteError('Enter a single SMB share name.')
            if not c['password']:raise RemoteError('SMB password is required.')
            folder=clean_path(string('folder').replace(chr(92),'/').strip('/'))
            encrypt=bool(data.get('encrypt',True))
            signing=bool(data.get('require_signing',True))
            dialect=string('smb_dialect','auto')
            if dialect not in ('auto','2.1','3.0','3.0.2','3.1.1'):raise RemoteError('Select a supported SMB 2/3 dialect.')
            if encrypt and dialect=='2.1':raise RemoteError('SMB 2.1 does not support encryption. Choose Auto/SMB 3 or disable forced encryption.')
            c.update(share=share,folder=folder,encrypt=encrypt,require_signing=signing,smb_dialect=dialect)
    elif kind=='nfs':
        folder=clean_path(string('folder'))
        if not folder:raise RemoteError('Enter a mounted NFS subdirectory under /remote-storage.')
        c['folder']=folder
    else:
        bucket=string('bucket').strip()
        if not BUCKET.fullmatch(bucket):raise RemoteError('Invalid S3 bucket name.')
        endpoint=string('endpoint').strip().rstrip('/')
        if endpoint:
            try:
                parsed=urlsplit(endpoint)
                valid=parsed.scheme=='https' and parsed.hostname and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment and parsed.path in ('','/')
                _=parsed.port
            except ValueError:valid=False
            if not valid:raise RemoteError('S3 endpoint must be a verified HTTPS URL without a path or credentials.')
        region=string('region','us-east-1').strip()
        if not re.fullmatch(r'[a-zA-Z0-9-]{1,64}',region):raise RemoteError('Invalid S3 region.')
        c.update(bucket=bucket,endpoint=endpoint,region=region,folder=clean_path(string('folder')),
                 access_key=secret('access_key'),secret_key=secret('secret_key'),session_token=secret('session_token'),
                 path_style=bool(data.get('path_style',True)))
        if not c['access_key'] or not c['secret_key']:raise RemoteError('S3 access key and secret key are required.')
    if old:
        # A profile is a repository identity, not a mutable pointer to another repository.
        identity=('kind','host','port','folder','share','bucket','endpoint','region')
        if any(c.get(k)!=old.get(k) for k in identity):raise RemoteError('Create a new storage profile to change its location.')
    return c


def public(config):
    # An allowlist makes newly added credential fields private by default.
    fields=('id','name','kind','host','port','username','folder','fingerprint','sftp_auth',
            'share','encrypt','require_signing','smb_dialect','bucket','endpoint','region','path_style','created_at','updated_at')
    result={k:config[k] for k in fields if k in config}
    result['credentials_configured']=any(bool(config.get(k)) for k in SECRET_FIELDS)
    if config['kind']=='sftp':
        # Existing v0.6.0/v0.6.1 profiles keep their original runtime behavior
        # until explicitly edited; present the appropriate authentication mode.
        result['sftp_auth']=config.get('sftp_auth') or ('key' if config.get('private_key') else 'password')
        result['password_configured']=bool(config.get('password'))
        result['private_key_configured']=bool(config.get('private_key'))
    return result


def mount_type(path):
    """Check the deepest covering mount in this container; reject accidental local fallback."""
    matches=[]
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left,right=line.split(' - ',1)
        mount=re.sub(r'\\([0-7]{3})',lambda m:chr(int(m[1],8)),left.split()[4])
        if str(path)==mount or str(path).startswith(mount.rstrip('/')+'/'):
            matches.append((len(mount),right.split()[0]))
    return max(matches,default=(0,''))[1]


class FileRepository:
    def __init__(self):self.root=None
    def path(self,key):
        if not KEY.fullmatch(key):raise RemoteError('Invalid remote object name.')
        return self.root.rstrip('/')+'/'+key
    def write_stream(self,key,source,callback=lambda n:None):
        with self.open_write(key) as out:
            while chunk:=source.read(BLOCK):
                out.write(chunk);callback(len(chunk))
    def put_file(self,key,source,callback):
        temp=key+'.part-'+uuid.uuid4().hex
        try:
            with source.open('rb') as f:self.write_stream(temp,f,callback)
            self.rename(temp,key)
        finally:
            try:self.remove(temp)
            except Exception:pass
    def put_marker(self,key,data):
        temp=key+'.part-'+uuid.uuid4().hex
        try:
            self.write_stream(temp,io.BytesIO(data))
            self.rename(temp,key)
        finally:
            try:self.remove(temp)
            except Exception:pass


class NFSRepository(FileRepository):
    def __init__(self,c):
        base=NFS_ROOT.resolve()
        root=(base/c['folder']).resolve()
        if not root.is_relative_to(base) or not root.is_dir() or mount_type(root) not in ('nfs','nfs4'):
            raise RemoteError('NFS folder is not a mounted NFS filesystem. Mount it on the Docker host before starting CBU.')
        self.root=str(root)
    def checked(self,key):
        if mount_type(Path(self.root)) not in ('nfs','nfs4'):raise RemoteError('NFS mount is no longer available.')
        return self.path(key)
    def list(self):
        if mount_type(Path(self.root)) not in ('nfs','nfs4'):raise RemoteError('NFS mount is no longer available.')
        return os.listdir(self.root)
    def exists(self,key):
        try:return stat.S_ISREG(os.lstat(self.checked(key)).st_mode)
        except FileNotFoundError:return False
    def size(self,key):return os.stat(self.checked(key),follow_symlinks=False).st_size
    def open_read(self,key):return os.fdopen(os.open(self.checked(key),os.O_RDONLY|os.O_NOFOLLOW),'rb')
    @contextmanager
    def open_write(self,key):
        with os.fdopen(os.open(self.checked(key),os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb') as f:
            yield f;f.flush();os.fsync(f.fileno())
    def rename(self,a,b):
        if os.path.lexists(self.checked(b)):raise RemoteError('Remote archive already exists.')
        os.rename(self.checked(a),self.checked(b))
    def remove(self,key):os.unlink(self.checked(key))
    def space(self):
        d=shutil.disk_usage(self.root);return {'total':d.total,'free':d.free}
    def close(self):pass


def ssh_fingerprint(key):
    return 'SHA256:'+base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')


def discover_sftp_host_key(host,port):
    """Obtain an untrusted host key candidate during SSH key exchange only.

    Do not authenticate or silently accept it. The administrator must compare
    the fingerprint with a trusted source and explicitly save the value.
    """
    import paramiko
    if not isinstance(host,str) or not HOST.fullmatch(host.strip()):
        raise RemoteError('Enter a server DNS name or IP address without a URL.')
    if type(port) is not int or not 1<=port<=65535:raise RemoteError('Invalid SFTP port.')
    sock=None;transport=None
    try:
        sock=socket.create_connection((host.strip(),port),timeout=10)
        transport=paramiko.Transport(sock)
        transport.banner_timeout=10
        transport.handshake_timeout=10
        transport.start_client(timeout=10)
        key=transport.get_remote_server_key()
        return {'host':host.strip(),'port':port,'fingerprint':ssh_fingerprint(key),'algorithm':key.get_name()}
    except (OSError,paramiko.SSHException,EOFError):
        raise RemoteError('Unable to obtain the SFTP server fingerprint. Check the host, SSH port, network and SSH service.') from None
    finally:
        if transport:
            try:transport.close()
            except Exception:pass
        if sock:
            try:sock.close()
            except OSError:pass


class SFTPRepository(FileRepository):
    def __init__(self,c):
        import paramiko
        expected=c['fingerprint']
        class Pin(paramiko.MissingHostKeyPolicy):
            def missing_host_key(self,client,hostname,key):
                actual=ssh_fingerprint(key)
                if not hmac.compare_digest(actual,expected):raise RemoteError('SSH host key fingerprint does not match.')
        self.client=paramiko.SSHClient();self.client.set_missing_host_key_policy(Pin())
        pkey=None
        auth=c.get('sftp_auth') # Legacy profiles may have both credentials.
        try:
            if auth!='password' and c.get('private_key'):
                for cls in (paramiko.Ed25519Key,paramiko.RSAKey,paramiko.ECDSAKey):
                    try:pkey=cls.from_private_key(io.StringIO(c['private_key']),password=c.get('passphrase') or None);break
                    except (paramiko.SSHException,ValueError):continue
                if pkey is None:raise RemoteError('Cannot read the SSH private key. Check key format and passphrase.')
            password=(c.get('password') or None) if auth!='key' else None
            self.client.connect(c['host'],port=c['port'],username=c['username'],password=password,pkey=pkey,
                                timeout=15,banner_timeout=15,auth_timeout=15,allow_agent=False,look_for_keys=False)
            self.sftp=self.client.open_sftp();self.sftp.get_channel().settimeout(60)
            self.root=c['folder'].rstrip('/') or '/'
            if not stat.S_ISDIR(self.sftp.stat(self.root).st_mode):raise RemoteError('Remote SFTP folder is not a directory.')
        except paramiko.AuthenticationException:
            self.client.close()
            message='SFTP password authentication rejected. Check credentials and whether password login is allowed on the SSH server.' if auth=='password' else 'SFTP authentication rejected. Check the configured key or account and SSH server authentication settings.'
            raise RemoteError(message) from None
        except Exception:
            self.client.close();raise
    def list(self):return self.sftp.listdir(self.root)
    def exists(self,key):
        try:self.sftp.stat(self.path(key));return True
        except FileNotFoundError:return False
    def size(self,key):return self.sftp.stat(self.path(key)).st_size
    def open_read(self,key):return self.sftp.open(self.path(key),'rb')
    def open_write(self,key):return self.sftp.open(self.path(key),'wx')
    def rename(self,a,b):self.sftp.rename(self.path(a),self.path(b))
    def remove(self,key):self.sftp.remove(self.path(key))
    def space(self):return None
    def close(self):self.client.close()


def smb_status(exc):
    """Return only numeric, non-sensitive SMB status codes, never raw error text."""
    from smbprotocol.exceptions import SMBOSError,SMBResponseException
    if isinstance(exc,SMBOSError):return exc.ntstatus
    if isinstance(exc,SMBResponseException):return exc.status
    return None


def smb_error(exc,stage):
    # Restrict diagnostic details to known categories/constant strings. The
    # underlying exception can include host paths, user names or auth details.
    if isinstance(exc,(RemoteError,StorageFull)):return exc
    from smbprotocol.exceptions import SMBAuthenticationError
    from smbprotocol.header import NtStatus
    status=smb_status(exc)
    message=str(exc).lower()
    suffix=f' (NTSTATUS 0x{status:08X})' if isinstance(status,int) else ''
    prefix=f'SMB {stage} failed: '
    if 'encryption or signing was required but session was authenticated as a guest' in message or 'guest' in message and 'session' in message:
        detail='The server mapped this login to guest. Use a named SMB account with access to the share; guest access is not supported.'
    elif 'encryption is required but' in message or 'does not support encryption' in message:
        detail='The server or negotiated dialect cannot use required encryption. Try SMB 3, or disable forced encryption on a trusted network.'
    elif 'signature' in message or 'signing' in message:
        detail='SMB signing negotiation or signature verification failed. Try another SMB dialect. Only on a trusted isolated network, try compatibility mode without mandatory signing.'
    elif isinstance(exc,SMBAuthenticationError) or status in (NtStatus.STATUS_LOGON_FAILURE,NtStatus.STATUS_WRONG_PASSWORD,NtStatus.STATUS_PASSWORD_EXPIRED):
        detail='Authentication rejected. Check username, password, workgroup/domain (for example MSHOME\\user), and that the account is enabled.'
    elif status in (NtStatus.STATUS_ACCESS_DENIED,NtStatus.STATUS_PRIVILEGE_NOT_HELD):
        detail='Access denied. Check share permissions and user read/write rights, including create, rename and delete.'
    elif status==NtStatus.STATUS_BAD_NETWORK_NAME:
        detail='Share not found. Enter the SMB share name, not a filesystem path.'
    elif status in (NtStatus.STATUS_OBJECT_NAME_NOT_FOUND,NtStatus.STATUS_OBJECT_PATH_NOT_FOUND,NtStatus.STATUS_NO_SUCH_FILE):
        detail='The selected share folder or file was not found.'
    elif status==NtStatus.STATUS_DISK_FULL:
        detail='The destination disk is full.'
    elif status in (NtStatus.STATUS_INVALID_PARAMETER,NtStatus.STATUS_NOT_SUPPORTED):
        detail='The server rejected an operation. Try SMB 2.1 or SMB 3.0 (matching the server) or check firmware compatibility.'
    elif isinstance(exc,(TimeoutError,ConnectionError)) or any(word in message for word in ('timed out','connection refused','no route to host','failed to connect','name or service not known')):
        detail='Cannot reach the SMB service. Check server address, TCP port, firewall and network routing.'
    elif isinstance(exc,PermissionError):
        detail='Permission denied. Check the SMB account and share permissions.'
    else:
        detail=f'Server/client protocol error ({type(exc).__name__}). Check server firmware, share settings and negotiated SMB dialect. Try SMB 2.1 or SMB 3.0 with signing retained first.'
    return RemoteError(prefix+detail+suffix)


class SMBRepository(FileRepository):
    def __init__(self,c):
        import smbclient
        from smbprotocol.connection import Connection,Dialects
        self.smb=smbclient;self.cache={}
        # None means do not force encryption: unlike False, it will NOT try to
        # disable encryption on a session where the server requires it.
        self.args=dict(username=c['username'],password=c['password'],port=c['port'],encrypt=True if c.get('encrypt',True) else None,
                       connection_timeout=15,connection_cache=self.cache,require_signing=c.get('require_signing',True),auth_protocol='ntlm')
        self.root=chr(92)*2+c['host']+chr(92)+c['share']+(chr(92)+c['folder'].replace('/',chr(92)) if c['folder'] else '')
        connection=None
        try:
            dialect=c.get('smb_dialect','auto')
            if dialect!='auto':
                dialects={'2.1':Dialects.SMB_2_1_0,'3.0':Dialects.SMB_3_0_0,'3.0.2':Dialects.SMB_3_0_2,'3.1.1':Dialects.SMB_3_1_1}
                connection=Connection(uuid.uuid4(),c['host'],c['port'],require_signing=self.args['require_signing'])
                connection.connect(dialect=dialects[dialect],timeout=15)
                self.cache[f"{c['host'].lower()}:{c['port']}"]=connection
            self.session=self.smb.register_session(c['host'],**self.args)
            if not self.session.session_key:
                raise RemoteError('SMB server mapped this login to guest or anonymous access; a named authenticated account is required.')
        except Exception as exc:
            self.close()
            if connection:
                try:connection.disconnect(close=True,timeout=3)
                except Exception:pass
            raise smb_error(exc,'connection/authentication') from None

    def connection_info(self):
        dialects={0x0202:'2.0.2',0x0210:'2.1',0x0300:'3.0',0x0302:'3.0.2',0x0311:'3.1.1'}
        return {'dialect':dialects.get(self.session.connection.dialect,'Unknown'),
                'session_encrypted':bool(self.session.encrypt_data),
                'signing_required':bool(self.session.signing_required)}

    def _call(self,stage,fn,*args,**kwargs):
        try:return fn(*args,**kwargs)
        except Exception as exc:raise smb_error(exc,stage) from None

    def path(self,key):
        if not KEY.fullmatch(key):raise RemoteError('Invalid remote object name.')
        return self.root+chr(92)+key
    def list(self):
        # Directory listing directly tests access to the share. Do not require
        # a separate root-directory stat, which some SMB servers reject.
        return self._call('share listing',self.smb.listdir,self.root,**self.args)
    def exists(self,key):
        from smbprotocol.header import NtStatus
        try:self.smb.stat(self.path(key),**self.args);return True
        except FileNotFoundError:return False
        except Exception as exc:
            # smbprotocol uses SMBOSError (not Python FileNotFoundError) for a
            # missing remote object; do not confuse absence with failed auth,
            # an unavailable share, or a missing parent directory.
            status=smb_status(exc)
            if status in (NtStatus.STATUS_OBJECT_NAME_NOT_FOUND,NtStatus.STATUS_NO_SUCH_FILE,NtStatus.STATUS_NOT_FOUND):return False
            if status in (NtStatus.STATUS_OBJECT_PATH_NOT_FOUND,NtStatus.STATUS_INVALID_PARAMETER,NtStatus.STATUS_NOT_SUPPORTED):
                # Some embedded SMB servers report an unsupported stat or
                # missing path for a missing leaf. Prove the parent exists via
                # a successful listing and check the exact case-insensitive name.
                return any(name.casefold()==key.casefold() for name in self.list())
            raise smb_error(exc,'file lookup') from None
    def size(self,key):
        try:return self.smb.stat(self.path(key),**self.args).st_size
        except Exception:
            with self.open_read(key) as f:return f.seek(0,os.SEEK_END)
    @contextmanager
    def open_read(self,key):
        try:
            with self.smb.open_file(self.path(key),mode='rb',**self.args) as f:yield f
        except Exception as exc:raise smb_error(exc,'read') from None
    @contextmanager
    def open_write(self,key):
        try:
            with self.smb.open_file(self.path(key),mode='xb',**self.args) as f:yield f
        except Exception as exc:raise smb_error(exc,'write') from None
    def rename(self,a,b):
        from smbprotocol.header import NtStatus
        try:return self.smb.rename(self.path(a),self.path(b),**self.args)
        except Exception as exc:
            # Embedded SMB implementations sometimes reject FileRenameInformation
            # even for a valid same-directory rename. The remote catalog is a
            # separate verified commit marker, so an exclusive copy is safe
            # only when the original still exists and destination is absent.
            if smb_status(exc) not in (NtStatus.STATUS_NO_SUCH_FILE,NtStatus.STATUS_NOT_SUPPORTED,
                                        NtStatus.STATUS_INVALID_PARAMETER,NtStatus.STATUS_OBJECT_NAME_NOT_FOUND):
                raise smb_error(exc,'rename') from None
            if not self.exists(a) or self.exists(b):raise smb_error(exc,'rename') from None
            created=False
            try:
                with self.open_read(a) as src:
                    with self.open_write(b) as dst:
                        created=True
                        while chunk:=src.read(BLOCK):dst.write(chunk)
            except Exception:
                if created:
                    try:self.remove(b)
                    except Exception:pass
                raise
            # FileRepository removes the temporary source in its finally block;
            # the manager verifies the final archive before publishing metadata.

    def remove(self,key):return self._call('delete',self.smb.remove,self.path(key),**self.args)
    def space(self):return None
    def close(self):
        try:self.smb.reset_connection_cache(connection_cache=self.cache,fail_on_error=False)
        except Exception:pass


class S3Repository:
    def __init__(self,c):
        import boto3
        from botocore.config import Config
        from boto3.s3.transfer import TransferConfig
        self.bucket=c['bucket'];self.prefix=c['folder'].rstrip('/')+'/' if c['folder'] else ''
        self.client=boto3.client('s3',endpoint_url=c['endpoint'] or None,region_name=c['region'],
            aws_access_key_id=c['access_key'],aws_secret_access_key=c['secret_key'],aws_session_token=c['session_token'] or None,
            config=Config(connect_timeout=15,read_timeout=60,retries={'max_attempts':2,'mode':'standard'},
                          s3={'addressing_style':'path' if c['path_style'] else 'virtual'}))
        self.transfer=TransferConfig(multipart_threshold=16*1024*1024,multipart_chunksize=16*1024*1024,max_concurrency=1,use_threads=False)
    def path(self,key):
        if not KEY.fullmatch(key):raise RemoteError('Invalid remote object name.')
        return self.prefix+key
    def list(self):
        result=[]
        for page in self.client.get_paginator('list_objects_v2').paginate(Bucket=self.bucket,Prefix=self.prefix,Delimiter='/'):
            result.extend(x['Key'][len(self.prefix):] for x in page.get('Contents',[]))
            if len(result)>MAX_LIST:raise RemoteError('Repository is too large. Use separate storage folders.')
        return result
    def exists(self,key):
        from botocore.exceptions import ClientError
        try:self.client.head_object(Bucket=self.bucket,Key=self.path(key));return True
        except ClientError as exc:
            if str(exc.response.get('Error',{}).get('Code')) in ('404','NoSuchKey','NotFound'):return False
            raise
    def put_file(self,key,source,callback):
        self.client.upload_file(str(source),self.bucket,self.path(key),Callback=callback,Config=self.transfer)
    def put_marker(self,key,data):self.client.put_object(Bucket=self.bucket,Key=self.path(key),Body=data,ContentType='application/json')
    def size(self,key):return self.client.head_object(Bucket=self.bucket,Key=self.path(key))['ContentLength']
    def open_read(self,key):return self.client.get_object(Bucket=self.bucket,Key=self.path(key))['Body']
    def remove(self,key):self.client.delete_object(Bucket=self.bucket,Key=self.path(key))
    def space(self):return None
    def close(self):self.client.close()


@contextmanager
def repository(config):
    """Translate protocol errors without leaking credentials, URLs or raw SDK exceptions."""
    repo=None
    try:
        repo={'sftp':SFTPRepository,'smb':SMBRepository,'nfs':NFSRepository,'s3':S3Repository}[config['kind']](config)
        yield repo
    except (RemoteError,StorageFull):raise
    except Exception as exc:
        raise RemoteError(f"{config['kind'].upper()} operation failed ({type(exc).__name__}). Check connection, credentials, permissions and available space.") from None
    finally:
        if repo:
            try:repo.close()
            except Exception:pass


def read_marker(repo,key):
    with repo.open_read(key) as f:data=f.read(MAX_META+1)
    if len(data)>MAX_META:raise RemoteError('Remote archive metadata is too large.')
    try:
        m=json.loads(data)
        if not (isinstance(m,dict) and m['format']==1 and ID.fullmatch(m['id'])):raise ValueError()
        if not (key=='cbu-'+m['id']+'.json' and SHA.fullmatch(m['sha256'])):raise ValueError()
        if not (type(m['size']) is int and m['size']>0 and m['kind'] in ('container','project')):raise ValueError()
        ext='.cbp' if m['kind']=='project' else '.cbu'
        if m['object']!='cbu-'+m['id']+ext:raise ValueError()
        if not (isinstance(m['filename'],str) and len(m['filename'])<=200 and m['filename'].endswith(ext) and '/' not in m['filename'] and chr(92) not in m['filename']):raise ValueError()
        if not (isinstance(m['created_at'],str) and len(m['created_at'])<=64 and isinstance(m['target'],str) and len(m['target'])<=128):raise ValueError()
        if 'encrypted' in m and type(m['encrypted']) is not bool:raise ValueError()
        if not (ID.fullmatch(m['origin']) and (m.get('schedule_id') is None or ID.fullmatch(m['schedule_id']))):raise ValueError()
    except (AssertionError,ValueError,KeyError,TypeError):raise RemoteError('Invalid remote archive metadata.') from None
    return {**{k:m.get(k) for k in ('format','id','object','filename','sha256','size','kind','created_at','target','origin','schedule_id')},'encrypted':m.get('encrypted',False)}


def named_marker(header,offset):
    return {'format':2,'id':header['id'],'object':header['filename'],'filename':header['filename'],
            'sha256':header['sha256'],'size':header['size']+offset,'payload_size':header['size'],
            'kind':header['kind'],'created_at':header['created_at'],'target':header['target'],
            'origin':header['origin'],'schedule_id':header['schedule_id'],'encrypted':True}

def read_named(repo,key):
    from .archive_file import read_header,ArchiveFileError
    try:
        with repo.open_read(key) as f:
            header,offset=read_header(f)
            if not hasattr(repo,'size'):size=f.seek(0,os.SEEK_END)
        if hasattr(repo,'size'):size=repo.size(key)
        marker=named_marker(header,offset)
        if marker['object']!=key or marker['size']!=size:raise RemoteError('Incomplete single-file archive or filename mismatch.')
        return marker
    except (ArchiveFileError,OSError,ValueError) as exc:raise RemoteError('Invalid or incomplete single-file archive.') from None

def catalog(repo):
    from .archive_file import valid_filename
    keys=repo.list()
    if len(keys)>MAX_LIST:raise RemoteError('Repository is too large. Use separate storage folders.')
    result=[];invalid=0;legacy_objects=set()
    for key in keys:
        if not re.fullmatch(r'cbu-[0-9a-f]{32}\.json',key):continue
        try:
            marker=read_marker(repo,key)
            legacy_objects.add(marker['object'])
            if not repo.exists(marker['object']):raise RemoteError('Remote archive is missing.')
            result.append(marker)
        except RemoteError:invalid+=1
    for key in keys:
        if key in legacy_objects or not valid_filename(key) or not KEY.fullmatch(key):continue
        # The old opaque data objects have no independent catalog metadata.
        if re.fullmatch(r'cbu-[0-9a-f]{32}\.(?:cbu|cbp)',key):continue
        try:result.append(read_named(repo,key))
        except RemoteError:invalid+=1
    counts={}
    for m in result:counts[m['id']]=counts.get(m['id'],0)+1
    invalid+=sum(1 for m in result if counts[m['id']]>1)
    return {'items':sorted((m for m in result if counts[m['id']]==1),key=lambda m:m['created_at'],reverse=True),'invalid':invalid,'space':repo.space()}

def find_archive(repo,aid):
    matches=[m for m in catalog(repo)['items'] if m['id']==aid]
    if len(matches)!=1:raise RemoteError('Remote archive not found or is incomplete.')
    return matches[0]

def verify_stream(repo,marker,write=None,progress=lambda n:None,expected_sha=None):
    """Check all bytes. For a single-file envelope verify its embedded payload
    hash and compare the entire object against the local archive on upload."""
    from .archive_file import read_header,ArchiveFileError
    digest=hashlib.sha256();whole=hashlib.sha256();total=0
    with repo.open_read(marker['object']) as f:
        if marker['format']==2:
            try:header,offset,raw=read_header(f,with_bytes=True)
            except ArchiveFileError:raise RemoteError('Invalid single-file archive metadata.') from None
            if named_marker(header,offset)!=marker:raise RemoteError('Remote archive metadata changed.')
            whole.update(raw);total+=len(raw)
            if write:write(raw)
            progress(len(raw))
        while chunk:=f.read(BLOCK):
            total+=len(chunk)
            if total>marker['size']:raise RemoteError('Remote archive size does not match its metadata.')
            digest.update(chunk);whole.update(chunk)
            if write:write(chunk)
            progress(len(chunk))
    if total!=marker['size'] or not hmac.compare_digest(digest.hexdigest(),marker['sha256']) or (expected_sha and not hmac.compare_digest(whole.hexdigest(),expected_sha)):
        raise RemoteError('Remote archive SHA-256 or size verification failed.')
    return whole.hexdigest()
