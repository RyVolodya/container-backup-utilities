import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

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
from .restore import RestoreManager
from .restore_archive import RestoreError
from .storage import ensure_space, GuardedWriter, StorageFull
from . import projects, project_restore
from .docker_api import (DockerEngine, DockerError, DockerNotFound, container_summary,
                         container_detail, network_summary, volume_summary)

COOKIE = 'cbu_session'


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
    name: str = Field(min_length=1,max_length=128)
    ports: list[RestorePort] = Field(max_length=2000)
    networks: list[RestoreNetwork] = Field(max_length=200)
    mounts: list[RestoreMount] = Field(max_length=1000)
    start: bool = True
    confirmed: bool = False


class ProjectBackupRequest(BaseModel):
    name: str = Field(min_length=1,max_length=128)
    confirmed: bool = False


class ProjectMemberRequest(RestoreRequest):
    index: int = Field(ge=0,lt=64)


class ProjectRestoreRequest(BaseModel):
    name: str = Field(min_length=1,max_length=128)
    members: list[ProjectMemberRequest] = Field(min_length=1,max_length=64)
    confirmed: bool = False


def create_app(engine=None, store=None, static_dir=None, backups=None, restores=None):
    engine = engine or DockerEngine()
    store = store or AuthStore(Path(os.getenv('CBU_DATA_DIR', '/data')) / 'cbu.sqlite3')
    backups = backups or BackupManager(engine, store.filename.parent / 'backups')
    restores = restores or RestoreManager(engine, store.filename.parent, backups.self_reference)
    operations = threading.RLock()
    import_guard = threading.Lock()
    secure_cookie = os.getenv('CBU_SECURE_COOKIE', 'false').lower() == 'true'
    static = Path(static_dir or os.getenv('CBU_STATIC_DIR', '/app/static'))

    @asynccontextmanager
    async def lifespan(app):
        store.init()
        backups.initialize()
        restores.initialize()
        try:
            yield
        finally:
            backups.close()
            restores.close()

    app = FastAPI(title='Container Backup Utilities', version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def security_headers(request, call_next):
        response = await call_next(request)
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
                'recent': [container_summary(c) for c in sorted(containers, key=lambda x: x.get('Created', 0), reverse=True)[:8]],
                'warnings': warnings, 'backups': backups.list()}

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
        return {'items': sorted([volume_summary(v, containers) for v in values], key=lambda v: v['name'].lower()), 'warnings': warnings}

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
            return backups.start(payload.container_id, payload.mode, payload.confirmed)

    @app.get('/api/backups/{jid}/download', dependencies=[Depends(require_user)])
    def backup_download(jid: str):
        path, filename = backups.download(jid)
        return FileResponse(path, filename=filename, media_type='application/octet-stream',
                            headers={'Cache-Control':'no-store'})

    @app.post('/api/backups/{jid}/delete', dependencies=[Depends(require_user), Depends(csrf)])
    def backup_delete(jid: str):
        backups.delete(jid)
        return {'status':'ok'}

    @app.post('/api/backups/{jid}/recover', dependencies=[Depends(require_user), Depends(csrf)])
    def backup_recover(jid: str):
        with operations:
            if restores.active():
                raise BackupError("Wait for the restore operation to finish.")
            return backups.retry_recovery(jid)

    @app.get('/api/restores', dependencies=[Depends(require_user)])
    def restore_list():
        return restores.list()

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
            return await run_in_threadpool(restores.ingest,tmp,filename)
        finally:
            tmp.unlink(missing_ok=True)
            import_guard.release()

    @app.post('/api/restores/imports/from-backup/{jid}',status_code=201,dependencies=[Depends(require_user),Depends(csrf)])
    def restore_local_import(jid:str):
        if not import_guard.acquire(blocking=False):
            raise RestoreError('Another archive is being imported.')
        try:
            path,name=backups.download(jid)
            return restores.ingest(path,name)
        finally:import_guard.release()

    def plan_view(plan):
        return {k:v for k,v in plan.items() if k!='network_definitions'}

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
    def project_backup_plan(name:str):
        return projects.backup_plan(backups,name)[0]

    @app.post('/api/projects/backups',status_code=202,dependencies=[Depends(require_user),Depends(csrf)])
    def project_backup_create(payload:ProjectBackupRequest):
        with operations:
            if restores.active():raise BackupError('Wait for the restore operation to finish.')
            return projects.start_backup(backups,payload.name,payload.confirmed)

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
