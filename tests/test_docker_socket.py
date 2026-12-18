import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler
from cbu.docker_api import DockerEngine


def test_unix_socket_api(tmp_path):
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
