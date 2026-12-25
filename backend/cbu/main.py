import os
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit,unquote

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from typing import Literal

from . import __version__
from .auth import AuthStore, SESSION_SECONDS
from .backup import BackupManager, BackupError
from .restore import RestoreManager, public_restore_plan
from .restore_archive import RestoreError
from .storage import ensure_space, GuardedWriter, StorageFull
from . import projects, project_restore
from .schedules import ScheduleManager
from .remotes import RemoteManager
from .remote_storage import discover_sftp_host_key
from .docker_api import (DockerEngine, DockerError, DockerNotFound, container_summary,
                         container_detail, network_summary, volume_summary, container_dashboard_states)

COOKIE = 'cbu_session'
LOG=logging.getLogger(__name__)


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class PasswordChange(BaseModel):
    current: str = Field(min_length=1, max_length=256)
    new: str = Field(min_length=12, max_length=256)


class BackupRequest(BaseModel):
    container_id: str = Field(min_length=1, max_length=128)
    mode: Literal["consistent", "live"] = "consistent"
    confirmed: bool = False
    archive_password: str = Field(default='',max_length=256)
    remote_storage_id: str | None = Field(default=None,max_length=32)


class RestorePort(BaseModel):
    key: str
    index: int
    host_ip: str = Field(max_length=128)
    host_port: str = Field(max_length=16)


class RestoreNetwork(BaseModel):
    source: str
    name: str = Field(min_length=1,max_length=128)
    ipv4: str = Field(default='',max_length=128)
    ipv6: str = Field(default='',max_length=128)
    parent: str = Field(default='',max_length=128)


class RestoreMount(BaseModel):
    key: str
    target: str = Field(max_length=4096)


class RestoreRequest(BaseModel):
    restore_source_files: bool = False
    generate_compose: bool | None = None
    source_folder: str | None = Field(default=None,max_length=128)
    target_image: str | None = Field(default=None,max_length=384)
    stack_name: str | None = Field(default=None,max_length=128)
    allow_unverified_stack: bool = False
    name: str = Field(min_length=1,max_length=128)
    ports: list[RestorePort] = Field(max_length=2000)
    networks: list[RestoreNetwork] = Field(max_length=200)
    mounts: list[RestoreMount] = Field(max_length=1000)
    start: bool = True
    confirmed: bool = False


class SourceExportRequest(BaseModel):
    folder: str = Field(min_length=1,max_length=128)
    edits: dict[str,str] = Field(default_factory=dict,max_length=32)
    confirmed: bool = False


class ProjectBackupRequest(BaseModel):
    mode: Literal['consistent','live'] = 'consistent'
    name: str = Field(min_length=1,max_length=128)
    confirmed: bool = False
    archive_password: str = Field(default='',max_length=256)
    remote_storage_id: str | None = Field(default=None,max_length=32)


class ProjectMemberRequest(RestoreRequest):
    index: int = Field(ge=0,lt=64)


class ProjectRestoreRequest(BaseModel):
    restore_source_files: bool = False
    generate_compose: bool | None = None
    source_folder: str | None = Field(default=None,max_length=128)
    name: str = Field(min_length=1,max_length=128)
    members: list[ProjectMemberRequest] = Field(min_length=1,max_length=64)
    confirmed: bool = False


class ScheduleRequest(BaseModel):
    mode: Literal['consistent','live'] = 'consistent'
    remote_storage_id: str | None = Field(default=None,max_length=32)
    kind: Literal['container','project']
    target: str = Field(min_length=1,max_length=128)
    frequency: Literal['daily','weekly'] = 'daily'
    time: str = Field(min_length=5,max_length=5)
    weekday: int = Field(default=0,ge=0,le=6)
    timezone: str = Field(min_length=1,max_length=100)
    keep: int = Field(default=7,ge=0,le=365)
    enabled: bool = True
    confirmed: bool = False


class ImportPassword(BaseModel):
    archive_password: str = Field(default="",max_length=256)


class ConfirmRequest(BaseModel):
    confirmed: bool = False


class TelegramRequest(BaseModel):
    enabled: bool = False
    token: str = Field(default='',max_length=128)
    chat_id: str = Field(default='',max_length=64)
    clear_token: bool = False


class RemoteStorageRequest(BaseModel):
    name: str = Field(min_length=1,max_length=80)
    kind: Literal['sftp','smb','nfs','s3']
    host: str = Field(default='',max_length=253)
    port: int = Field(default=0,ge=0,le=65535)
    username: str = Field(default='',max_length=1024)
    password: str = Field(default='',max_length=16384)
    private_key: str = Field(default='',max_length=16384)
    passphrase: str = Field(default='',max_length=16384)
    fingerprint: str = Field(default='',max_length=128)
    sftp_auth: Literal['password','key'] | None = None
    folder: str = Field(default='',max_length=1024)
    share: str = Field(default='',max_length=255)
    encrypt: bool = True
    require_signing: bool = True
    smb_dialect: Literal["auto","2.1","3.0","3.0.2","3.1.1"] = "auto"
    endpoint: str = Field(default='',max_length=1024)
    bucket: str = Field(default='',max_length=63)
    region: str = Field(default='us-east-1',max_length=64)
    access_key: str = Field(default='',max_length=16384)
    secret_key: str = Field(default='',max_length=16384)
    session_token: str = Field(default='',max_length=16384)
    path_style: bool = True
    clear_secrets: bool = False


class SFTPHostKeyRequest(BaseModel):
    host: str = Field(min_length=1,max_length=253)
    port: int = Field(default=22,ge=1,le=65535)


class CopyRequest(BaseModel):
    storage_id: str = Field(min_length=32,max_length=32)


class LeasedFileResponse(FileResponse):
    """Keep archives pinned for the entire file response, including range requests."""
    def __init__(self,*args,release,**kwargs):
        super().__init__(*args,**kwargs)
        self.release=release

    async def __call__(self,scope,receive,send):
        try:await super().__call__(scope,receive,send)
        finally:self.release()


def create_app(engine=None, store=None, static_dir=None, backups=None, restores=None):
    engine = engine or DockerEngine()
    store = store or AuthStore(Path(os.getenv('CBU_DATA_DIR', '/data')) / 'cbu.sqlite3')
    backups = backups or BackupManager(engine, store.filename.parent / 'backups')
    restores = restores or RestoreManager(engine, store.filename.parent, backups.self_reference)
    operations = threading.RLock()
    import_guard = threading.Lock()
    remotes = RemoteManager(backups,restores,import_guard,store.filename.parent)
    schedules = ScheduleManager(engine,backups,restores,operations,import_guard,store.filename.parent,remotes=remotes)
    secure_cookie = os.getenv('CBU_SECURE_COOKIE', 'false').lower() == 'true'
    static = Path(static_dir or os.getenv('CBU_STATIC_DIR', '/app/static'))

    @asynccontextmanager
    async def lifespan(app):
        store.init()
        from .archive_crypto import load_password
        password=load_password(store.filename.parent)
        backups.archive_password=password
        backups.initialize()
        restores.initialize()
        remotes.initialize()
        schedules.initialize()
        try:
            yield
        finally:
            schedules.close()
            remotes.close()
            backups.close()
            restores.close()

    app = FastAPI(title='Container Backup Utilities', version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def security_headers(request, call_next):
        try:
            response = await call_next(request)
        except Exception as exc:
            # Unknown exceptions may include source text, credentials, or raw
            # SDK payloads. Keep diagnostics to the class, never the payload.
            LOG.error('Unhandled CBU request failure (%s)',type(exc).__name__)
            response=JSONResponse({'detail':'Internal CBU error. Check server configuration and logs.'},status_code=500)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        if request.url.path.startswith('/api') or request.url.path == '/':
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": "Invalid request fields or length."}, status_code=422)

    @app.exception_handler(RestoreError)
    @app.exception_handler(StorageFull)
    async def restore_error(request, exc):
        return JSONResponse({"detail":str(exc)},status_code=409)

    @app.exception_handler(BackupError)
    async def backup_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(DockerError)
    async def docker_error(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=404 if isinstance(exc, DockerNotFound) else 503)

    def csrf(request: Request):
        # A custom header cannot be submitted by an HTML form; cross-origin fetch is not allowed.
        if request.headers.get('x-cbu-request') != '1':
            raise HTTPException(403, 'Missing request verification header.')
        origin = request.headers.get('origin')
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme not in ('http', 'https') or parsed.netloc.lower() != request.headers.get('host', '').lower():
                raise HTTPException(403, 'Cross-origin request rejected.')

    def require_user(request: Request):
        user = store.user(request.cookies.get(COOKIE))
        if not user:
            raise HTTPException(401, 'Please sign in.')
        return user

    @app.get('/api/health')
    def health():
        return {'status': 'ok', 'version': __version__}

    @app.post('/api/auth/login', dependencies=[Depends(csrf)])
    def login(payload: Login, request: Request, response: Response):
        status, token = store.login(payload.username, payload.password, request.client.host if request.client else 'unknown')
        if status == 'limited':
            raise HTTPException(429, 'Too many login attempts. Try again in five minutes.', headers={'Retry-After': '300'})
        if status != 'ok':
            raise HTTPException(401, 'Invalid username or password.')
        store.logout(request.cookies.get(COOKIE))
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, secure=secure_cookie, samesite='strict', path='/')
        return {'username': payload.username, 'role': 'Administrator'}

    @app.get('/api/auth/me')
    def me(user=Depends(require_user)):
        return {'username': user, 'role': 'Administrator'}

    @app.post('/api/auth/logout', dependencies=[Depends(csrf)])
    def logout(request: Request, response: Response):
        store.logout(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path='/', secure=secure_cookie, httponly=True, samesite='strict')
        return {'status': 'ok'}

    @app.post('/api/auth/password', dependencies=[Depends(csrf)])
    def change_password(payload: PasswordChange, response: Response, user=Depends(require_user)):
        if not store.change_password(user, payload.current, payload.new):
            raise HTTPException(400, 'Current password is incorrect.')
        response.delete_cookie(COOKIE, path='/', secure=secure_cookie, httponly=True, samesite='strict')
        return {'status': 'ok'}

    @app.get('/api/dashboard', dependencies=[Depends(require_user)])
    def dashboard():
        info = engine.info(); ver = engine.version(); containers = engine.containers()
        networks = engine.networks(); volumes, warnings = engine.volumes(); images = engine.images()
        states = {}
        for c in containers:
            state = c.get('State', 'unknown'); states[state] = states.get(state, 0) + 1
        return {'version': __version__, 'docker': {'version': ver.get('Version'), 'api_version': ver.get('ApiVersion'),
                'name': info.get('Name'), 'os': info.get('OperatingSystem'), 'architecture': info.get('Architecture'),
                'cpus': info.get('NCPU'), 'memory': info.get('MemTotal'), 'storage_driver': info.get('Driver')},
                'counts': {'containers': len(containers), 'running': states.get('running', 0), 'stopped': states.get('exited', 0)+states.get('created', 0)+states.get('dead', 0),
                           'images': len(images), 'networks': len(networks), 'volumes': len(volumes)}, 'states': states,
                'container_states': container_dashboard_states(containers),
                # Keep the legacy API field for clients; the Dashboard no longer displays it.
                'recent': [container_summary(c) for c in sorted(containers, key=lambda x: x.get('Created', 0), reverse=True)[:8]],
                'warnings': ['Docker reported volume warnings. Check the Docker host.'] if warnings else [], 'backups': backups.list()}

    @app.get('/api/containers', dependencies=[Depends(require_user)])
    def containers():
        return sorted([container_summary(c) for c in engine.containers()], key=lambda c: c['name'].lower())

    @app.get('/api/containers/{resource}', dependencies=[Depends(require_user)])
    def inspect_container(resource: str):
        return container_detail(engine.inspect_container(resource))

    @app.get('/api/networks', dependencies=[Depends(require_user)])
    def networks():
        return sorted([network_summary(n) for n in engine.networks()], key=lambda n: (n['name'] or '').lower())

    @app.get('/api/networks/{resource}', dependencies=[Depends(require_user)])
    def inspect_network(resource: str):
        n = engine.inspect_network(resource)
        return {**network_summary(n), 'containers': [{'id': cid, 'name': e.get('Name'), 'ipv4': e.get('IPv4Address'),
                'ipv6': e.get('IPv6Address'), 'mac': e.get('MacAddress')} for cid, e in (n.get('Containers') or {}).items()]}

    @app.get('/api/volumes', dependencies=[Depends(require_user)])
    def volumes():
        values, warnings = engine.volumes(); containers = engine.containers()
        return {'items': sorted([volume_summary(v, containers) for v in values], key=lambda v: v['name'].lower()), 'warnings': ['Docker reported volume warnings. Check the Docker host.'] if warnings else []}

    @app.get('/api/volumes/{resource}', dependencies=[Depends(require_user)])
    def inspect_volume(resource: str):
        return volume_summary(engine.inspect_volume(resource), engine.containers())

    @app.get('/api/backups', dependencies=[Depends(require_user)])
    def backups_list():
        return backups.list()

    @app.get('/api/backups/preflight/{resource}', dependencies=[Depends(require_user)])
    def backup_preflight(resource: str):
        return backups.preflight(resource)

    @app.post('/api/backups', status_code=202, dependencies=[Depends(require_user), Depends(csrf)])
    def backup_create(payload: BackupRequest):
        with operations:
            if restores.active():
                raise BackupError("Wait for the restore operation to finish.")
            metadata=remotes.metadata(payload.remote_storage_id)
            return backups.start(payload.container_id, payload.mode, payload.confirmed, archive_password=payload.archive_password, **({'schedule':metadata} if metadata else {}))

    @app.get('/api/backups/{jid}/download', dependencies=[Depends(require_user)])
    def backup_download(jid: str):
        path, filename = backups.claim_protected_download(jid)
        return LeasedFileResponse(path, filename=filename, media_type='application/octet-stream',
                                  headers={'Cache-Control':'no-store'},release=lambda:backups.release_download(jid))

    @app.post('/api/backups/{jid}/protect',status_code=202,dependencies=[Depends(require_user),Depends(csrf)])
    def backup_protect(jid:str):
        with operations:
            if restores.active():raise BackupError('Wait for the restore operation to finish.')
            return backups.protect(jid)

    @app.post('/api/backups/{jid}/delete', dependencies=[Depends(require_user), Depends(csrf)])
    def backup_delete(jid: str):
        if not import_guard.acquire(blocking=False):raise BackupError('Wait for the archive import to finish.')
        try:backups.delete(jid)
        finally:import_guard.release()
        return {'status':'ok'}

    @app.post('/api/backups/{jid}/recover', dependencies=[Depends(require_user), Depends(csrf)])
    def backup_recover(jid: str):
        with operations:
            if restores.active():
                raise BackupError("Wait for the restore operation to finish.")
            return backups.retry_recovery(jid)

    @app.get('/api/storage',dependencies=[Depends(require_user)])
    def storage_list():return remotes.listing()

    @app.post('/api/storage',status_code=201,dependencies=[Depends(require_user),Depends(csrf)])
    def storage_create(payload:RemoteStorageRequest):return remotes.create(payload.model_dump())

    @app.post('/api/storage/sftp/host-key',dependencies=[Depends(require_user),Depends(csrf)])
    def storage_sftp_host_key(payload:SFTPHostKeyRequest):
        return discover_sftp_host_key(payload.host,payload.port)

    @app.post('/api/storage/{sid}/update',dependencies=[Depends(require_user),Depends(csrf)])
    def storage_update(sid:str,payload:RemoteStorageRequest):return remotes.update(sid,payload.model_dump())

    @app.post('/api/storage/{sid}/delete',dependencies=[Depends(require_user),Depends(csrf)])
    def storage_delete(sid:str):
        with operations,schedules.lock:
            if any(s.get('remote_storage_id')==sid for s in schedules.state['schedules'].values()):
                raise BackupError('Remove schedules using this storage profile first.')
            return remotes.delete(sid)

    @app.post('/api/storage/{sid}/test',dependencies=[Depends(require_user),Depends(csrf)])
    def storage_test(sid:str):return remotes.test(sid)

    @app.get('/api/storage/{sid}/archives',dependencies=[Depends(require_user)])
    def storage_archives(sid:str):return remotes.list_archives(sid)

    @app.post('/api/storage/{sid}/archives/{aid}/import',status_code=202,dependencies=[Depends(require_user),Depends(csrf)])
    def storage_import(sid:str,aid:str,payload:ImportPassword|None=None):
        with operations:return remotes.queue_import(sid,aid,payload.archive_password if payload else None)

    @app.post('/api/storage/{sid}/archives/{aid}/delete',dependencies=[Depends(require_user),Depends(csrf)])
    def storage_archive_delete(sid:str,aid:str,payload:ConfirmRequest):return remotes.delete_archive(sid,aid,payload.confirmed)

    @app.post('/api/backups/{jid}/remote-copy',status_code=202,dependencies=[Depends(require_user),Depends(csrf)])
    def storage_copy(jid:str,payload:CopyRequest):
        with operations:return remotes.queue_upload(jid,payload.storage_id)

    @app.post('/api/storage/history/copies/{jid}/delete',dependencies=[Depends(require_user),Depends(csrf)])
    def storage_copy_history_delete(jid:str,payload:ConfirmRequest):
        return remotes.delete_copy_history(jid,payload.confirmed)

    @app.post('/api/storage/history/imports/{rid}/delete',dependencies=[Depends(require_user),Depends(csrf)])
    def storage_import_history_delete(rid:str,payload:ConfirmRequest):
        return remotes.delete_import_history(rid,payload.confirmed)

    @app.get('/api/schedules', dependencies=[Depends(require_user)])
    def schedule_list():return schedules.listing()

    @app.get('/api/schedules/targets', dependencies=[Depends(require_user)])
    def schedule_targets():return schedules.targets()

    @app.post('/api/schedules', status_code=201, dependencies=[Depends(require_user),Depends(csrf)])
    def schedule_create(payload:ScheduleRequest):
        with operations:return schedules.create(payload.model_dump())

    @app.post('/api/schedules/{sid}/update', dependencies=[Depends(require_user),Depends(csrf)])
    def schedule_update(sid:str,payload:ScheduleRequest):
        with operations:return schedules.update(sid,payload.model_dump())

    @app.post('/api/schedules/{sid}/delete', dependencies=[Depends(require_user),Depends(csrf)])
    def schedule_delete(sid:str):return schedules.delete(sid)

    @app.post('/api/schedules/{sid}/run', status_code=202, dependencies=[Depends(require_user),Depends(csrf)])
    def schedule_run(sid:str,payload:ConfirmRequest):return schedules.run_now(sid,payload.confirmed)

    @app.post('/api/schedules/history/{rid}/delete',dependencies=[Depends(require_user),Depends(csrf)])
    def schedule_history_delete(rid:str,payload:ConfirmRequest):
        return schedules.delete_history(rid,payload.confirmed)

    @app.post('/api/schedules/telegram/settings', dependencies=[Depends(require_user),Depends(csrf)])
    def telegram_config(payload:TelegramRequest):return schedules.configure_telegram(payload.model_dump())

    @app.post('/api/schedules/telegram/test', dependencies=[Depends(require_user),Depends(csrf)])
    def telegram_test():return schedules.test_telegram()

    @app.get('/api/restores', dependencies=[Depends(require_user)])
    def restore_list():
        return restores.list()

    @app.post('/api/restores/jobs/{jid}/delete',dependencies=[Depends(require_user),Depends(csrf)])
    def restore_history_delete(jid:str,payload:ConfirmRequest):
        return restores.delete_history(jid,payload.confirmed)

    @app.post('/api/restores/imports', status_code=201, dependencies=[Depends(require_user), Depends(csrf)])
    async def restore_upload(request: Request, filename: str = 'backup.cbu'):
        if request.headers.get('content-type','').split(';')[0] != 'application/octet-stream':
            raise HTTPException(415,'Upload a .cbu or .cbp archive as application/octet-stream.')
        if not filename.lower().endswith(('.cbu','.cbp')):
            raise HTTPException(400,'Choose a .cbu container or .cbp project backup file.')
        if not import_guard.acquire(blocking=False):
            raise RestoreError('Another archive is being imported.')
        tmp=restores.upload_path()
        try:
            size=0
            with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as f:
                writer=GuardedWriter(f,restores.root)
                async for chunk in request.stream():
                    if chunk:
                        writer.write(chunk);size+=len(chunk)
            if not size:
                raise RestoreError('The uploaded file is empty.')
            try:password=unquote(request.headers.get("X-CBU-Archive-Password",""),errors="strict")
            except UnicodeError:raise RestoreError("Invalid archive password encoding.") from None
            if len(password)>256:raise RestoreError("Invalid archive password length.")
            return await run_in_threadpool(restores.ingest,tmp,filename,password)
        finally:
            tmp.unlink(missing_ok=True)
            import_guard.release()

    @app.post('/api/restores/imports/from-backup/{jid}',status_code=201,dependencies=[Depends(require_user),Depends(csrf)])
    def restore_local_import(jid:str,payload:ImportPassword|None=None):
        if not import_guard.acquire(blocking=False):
            raise RestoreError('Another archive is being imported.')
        try:
            path,name=backups.download(jid)
            return restores.ingest(path,name,payload.archive_password if payload else None)
        finally:import_guard.release()

    @app.post('/api/restores/imports/{iid}/verify-password',dependencies=[Depends(require_user),Depends(csrf)])
    def verify_restore_password(iid:str,payload:ImportPassword):
        return restores.verify_import_password(iid,payload.archive_password)

    def plan_view(plan):
        return public_restore_plan(plan)

    @app.get('/api/restores/imports/{iid}/plan',dependencies=[Depends(require_user)])
    def restore_plan(iid:str):
        with restores.lock:
            return plan_view(restores.plan(iid))

    @app.post('/api/restores/imports/{iid}/check',dependencies=[Depends(require_user),Depends(csrf)])
    def restore_check(iid:str,payload:RestoreRequest):
        with restores.lock:
            return plan_view(restores.plan(iid,payload.model_dump()))

    @app.post('/api/restores/imports/{iid}/start',status_code=202,dependencies=[Depends(require_user),Depends(csrf)])
    def restore_start(iid:str,payload:RestoreRequest):
        with operations:
            if any(j['status'] in ('queued','running') or j.get('recovery_needed') for j in backups.list()['items']):
                raise RestoreError('Wait for backup or source recovery to complete.')
            return restores.start(iid,payload.model_dump(),payload.confirmed)

    @app.post('/api/restores/imports/{iid}/delete',dependencies=[Depends(require_user),Depends(csrf)])
    def restore_delete(iid:str):
        restores.delete_import(iid)
        return {'status':'ok'}

    @app.get('/api/projects',dependencies=[Depends(require_user)])
    def projects_list():
        return projects.inventory(engine)

    @app.get('/api/projects/preflight',dependencies=[Depends(require_user)])
    def project_backup_plan(name:str,mode:Literal['consistent','live']='consistent'):
        return projects.backup_plan(backups,name,mode)[0]

    @app.post('/api/projects/backups',status_code=202,dependencies=[Depends(require_user),Depends(csrf)])
    def project_backup_create(payload:ProjectBackupRequest):
        with operations:
            if restores.active():raise BackupError('Wait for the restore operation to finish.')
            metadata=remotes.metadata(payload.remote_storage_id)
            return projects.start_backup(backups,payload.name,payload.confirmed, archive_password=payload.archive_password, mode=payload.mode, **({'schedule':metadata} if metadata else {}))

    def source_bundle(iid):
        from .project_files import BUNDLE
        from .restore_archive import read_json
        root=restores.import_path(iid)
        manifest=read_json(root/'manifest.json')
        if manifest.get('format') not in ('CBU','CBU-PROJECT') or not manifest.get('source_files'):
            raise RestoreError('No original Compose source files in this archive.')
        return root/BUNDLE,manifest['source_files']

    @app.get('/api/projects/imports/{iid}/files',dependencies=[Depends(require_user)])
    def project_files_list(iid:str):
        from .project_files import inspect_bundle,MAX_EDIT
        with restores.lock:
            path,entry=source_bundle(iid)
            files=inspect_bundle(path,entry)
            return {'files':[{'path':name,'size':m.size,'editable':m.size<=MAX_EDIT} for name,m in sorted(files.items()) if m.isreg()],
                    'compose_files':entry['compose_files'],'destination':os.getenv('CBU_RESTORED_PROJECTS_HOST_DIR','/restored-projects')}

    @app.post('/api/projects/imports/{iid}/files/read',dependencies=[Depends(require_user),Depends(csrf)])
    def project_files_read(iid:str):
        # Even administrators cannot retrieve original plaintext source files
        # through HTTP. Any file, not just .env, may contain credentials.
        raise HTTPException(403,'Original source contents are confidential. Restore the files to the configured host directory.')

    @app.post('/api/projects/imports/{iid}/files/export',dependencies=[Depends(require_user),Depends(csrf)])
    def project_files_export(iid:str,payload:SourceExportRequest):
        from .project_files import export
        if not payload.confirmed:raise RestoreError('Confirm export of confidential project files.')
        with restores.lock:
            if restores.active():raise RestoreError('Wait for the restore operation to finish.')
            path,entry=source_bundle(iid)
            return export(path,entry,payload.folder,payload.edits)

    @app.get('/api/projects/imports/{iid}/plan',dependencies=[Depends(require_user)])
    def project_restore_plan(iid:str):
        with restores.lock:return project_restore.public_plan(project_restore.plan_project(restores,iid))

    @app.post('/api/projects/imports/{iid}/check',dependencies=[Depends(require_user),Depends(csrf)])
    def project_restore_check(iid:str,payload:ProjectRestoreRequest):
        with restores.lock:return project_restore.public_plan(project_restore.plan_project(restores,iid,payload.model_dump()))

    @app.post('/api/projects/imports/{iid}/start',status_code=202,dependencies=[Depends(require_user),Depends(csrf)])
    def project_restore_start(iid:str,payload:ProjectRestoreRequest):
        with operations:
            if any(j['status'] in ('queued','running') or j.get('recovery_needed') for j in backups.list()['items']):
                raise RestoreError('Wait for backup or source recovery to complete.')
            return project_restore.start_project(restores,iid,payload.model_dump(),payload.confirmed)

    if (static / 'assets').is_dir():
        app.mount('/assets', StaticFiles(directory=static / 'assets'), name='assets')

    @app.get('/', include_in_schema=False)
    def index():
        if not (static / 'index.html').is_file():
            return JSONResponse({'detail': 'Frontend build not found.'}, status_code=503)
        return FileResponse(static / 'index.html')

    return app


app = create_app()
