import json
import socket
import pytest
import socketserver
import threading
from http.server import BaseHTTPRequestHandler
from cbu.docker_api import DockerEngine


def test_unix_socket_api(tmp_path):
    try:
        probe=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        probe.close()
    except PermissionError:
        pytest.skip('Execution environment forbids Unix sockets')
    seen=[]
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            result={'ApiVersion':'1.48'} if self.path=='/version' else [{'Id':'test'}]
            data=json.dumps(result).encode()
            self.send_response(200); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
        def log_message(self,*args): pass
    path=str(tmp_path/'docker.sock')
    with socketserver.UnixStreamServer(path,Handler) as server:
        worker=threading.Thread(target=server.serve_forever,daemon=True); worker.start()
        try:
            assert DockerEngine(path).containers()==[{'Id':'test'}]
            assert seen==['/version','/v1.48/containers/json?all=1']
        finally:
            server.shutdown(); worker.join()


def test_backup_requests_and_image_stream(monkeypatch):
    import io
    from urllib.parse import urlsplit,parse_qs
    from cbu import docker_api

    captured=[]
    class Response:
        def __init__(self,status,content):
            self.status=status;self.buffer=io.BytesIO(content);self.length=len(content)
        def read(self,n=-1):
            data=self.buffer.read(n);self.length-=len(data);return data
    class Connection:
        def __init__(self,path,timeout=10):self.path=path
        def request(self,method,url,body=None,headers=None):
            captured.append((method,url,body,headers));self.url=url
        def getresponse(self):
            if self.url=='/version':return Response(200,b'{"ApiVersion":"1.48"}')
            if '/commit?' in self.url:return Response(201,b'{"Id":"sha256:committed"}')
            if '/images/get?' in self.url:return Response(200,b'image-data')
            return Response(204,b'')
        def close(self):pass
    monkeypatch.setattr(docker_api,'UnixConnection',Connection)
    engine=docker_api.DockerEngine('/mock.sock')
    assert engine.commit_container('source','cbu-snapshot:abc',True)=='sha256:committed'
    out=io.BytesIO()
    assert engine.save_image('cbu-snapshot:abc',out)==10
    assert out.getvalue()==b'image-data'
    engine.stop_container('source');engine.start_container('source')
    req=[r for r in captured if r[1]!='/version']
    assert req[0][0]=='POST' and parse_qs(urlsplit(req[0][1]).query)=={'container':['source'],'repo':['cbu-snapshot'],'tag':['abc'],'pause':['true']}
    assert req[1][0]=='GET' and parse_qs(urlsplit(req[1][1]).query)=={'names':['cbu-snapshot:abc']}
    assert req[2][1]=='/v1.48/containers/source/stop?t=90'
    assert req[3][1]=='/v1.48/containers/source/start'


def test_not_found_does_not_disclose_daemon_body_or_query(monkeypatch):
    from cbu import docker_api
    class Response:
        status=404
        def read(self,*args):
            raise AssertionError('Do not read untrusted error bodies')
    class Connection:
        def __init__(self,*args,**kwargs):pass
        def request(self,*args,**kwargs):pass
        def getresponse(self):return Response()
        def close(self):pass
    engine=DockerEngine('/mock.sock')
    monkeypatch.setattr(docker_api,'UnixConnection',Connection)
    monkeypatch.setattr(engine,'version',lambda:{'ApiVersion':'1.48'})
    with pytest.raises(docker_api.DockerNotFound,match=r'GET /v1.48/images/missing/json returned HTTP 404'):
        engine.inspect_image('missing')
    with pytest.raises(docker_api.DockerNotFound) as error:
        engine.request('POST','/containers/create?secret=do-not-log',body={'Env':['PASSWORD=do-not-log']})
    assert 'POST /containers/create returned HTTP 404' in str(error.value)
    assert 'do-not-log' not in str(error.value)


def test_helper_image_fallback_is_identity_checked():
    from cbu.docker_api import helper_image_reference,create_cbu_helper,DockerError,DockerNotFound
    running={'Image':'sha256:original','Config':{'Image':'cbu:latest'}}
    class Engine:
        tag_id='sha256:original'
        created_id='sha256:original'
        removed=[]
        def inspect_image(self,ref):
            if ref=='sha256:original':raise DockerNotFound('missing')
            assert ref=='cbu:latest'
            return {'Id':self.tag_id}
        def create_helper(self,name,config):
            assert config['Image']=='cbu:latest'
            return name
        def inspect_container(self,cid):return {'Image':self.created_id}
        def remove_helper(self,cid):self.removed.append(cid)
    engine=Engine()
    assert helper_image_reference(engine,running)=='cbu:latest'
    assert create_cbu_helper(engine,'helper',{},running)=='helper'
    engine.created_id='sha256:moved'
    with pytest.raises(DockerError,match='image changed'):
        create_cbu_helper(engine,'raced-helper',{},running)
    assert engine.removed==['raced-helper']
    engine.tag_id='sha256:new'
    with pytest.raises(DockerError,match='recreate the CBU container'):
        helper_image_reference(engine,running)
