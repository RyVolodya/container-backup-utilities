"""Classic Docker image IDs and containerd/OCI manifest/index IDs."""
import hashlib
import json
import copy
import tarfile
from pathlib import Path
import pytest
from cbu.restore_archive import validate_image,RestoreError
from cbu.restore import RestoreManager
from cbu.backup import BackupManager
from cbu.projects import start_backup
from test_backup import Engine as BEngine,wait
from test_restore import Engine as REngine, TAG, IMAGE, tar_bytes, json_bytes, make_archive
from test_projects import SourceEngine,TargetEngine,project
from cbu.project_restore import plan_project,start_project
from test_restore import options

OCI_MANIFEST='application/vnd.oci.image.manifest.v1+json'
OCI_INDEX='application/vnd.oci.image.index.v1+json'
CONFIG='application/vnd.oci.image.config.v1+json'
LAYER='application/vnd.oci.image.layer.v1.tar'

def digest(value):
    return 'sha256:'+hashlib.sha256(value).hexdigest()

def make_oci(tag=TAG,config=b'{}',layer=b'fixture',nested=False,extra_annotation=False):
    files={}
    def blob(data,media):
        d=digest(data);files['blobs/sha256/'+d[7:]]=data
        return {'mediaType':media,'digest':d,'size':len(data)}
    cfg=blob(config,CONFIG);lay=blob(layer,LAYER)
    manifest=blob(json_bytes({'schemaVersion':2,'mediaType':OCI_MANIFEST,'config':cfg,'layers':[lay]}),OCI_MANIFEST)
    node=manifest
    if nested:
        node=blob(json_bytes({'schemaVersion':2,'mediaType':OCI_INDEX,'manifests':[manifest]}),OCI_INDEX)
    named={**node,'annotations':{'io.containerd.image.name':'docker.io/library/'+tag,'org.opencontainers.image.ref.name':tag.rsplit(':',1)[1]}}
    index={'schemaVersion':2,'mediaType':OCI_INDEX,'manifests':[named,copy.deepcopy(node)]}
    if extra_annotation:index['manifests'][1]['annotations']={'org.opencontainers.image.ref.name':'other:tag'}
    files['index.json']=json_bytes(index)
    files['oci-layout']=json_bytes({'imageLayoutVersion':'1.0.0'})
    files['manifest.json']=json_bytes([{'Config':'blobs/sha256/'+cfg['digest'][7:],'RepoTags':[tag],'Layers':['blobs/sha256/'+lay['digest'][7:]]}])
    return files,cfg['digest'],manifest['digest'],node['digest'],lay['digest']


@pytest.mark.parametrize('nested',[False,True])
def test_oci_descriptor_ids(tmp_path,nested):
    files,config,manifest,index,layer=make_oci(nested=nested)
    p=tmp_path/'image.tar';p.write_bytes(tar_bytes(files))
    for ident in {config,manifest,index}:
        checked=validate_image(p,TAG,ident)
        assert checked['config_digest']==config
        assert {config,manifest,index}<=checked['identities']
    with pytest.raises(RestoreError,match='Image ID'):
        validate_image(p,TAG,layer)
    with pytest.raises(RestoreError,match='Image ID'):
        validate_image(p,TAG,'sha256:'+'0'*64)


def test_unrelated_manifest_and_bad_content(tmp_path):
    files,cfg,manifest,index,layer=make_oci()
    p=tmp_path/'image.tar'
    # A second valid but unreferenced blob is not an acceptable Engine image ID.
    ignored=json_bytes({'schemaVersion':2,'config':{'digest':cfg},'layers':[]})
    unused=digest(ignored);files['blobs/sha256/'+unused[7:]]=ignored
    p.write_bytes(tar_bytes(files))
    with pytest.raises(RestoreError,match='Image ID'):validate_image(p,TAG,unused)
    # Blob path alone is not evidence: verify actual blob bytes.
    files['blobs/sha256/'+layer[7:]]=b'corrupt'
    p.write_bytes(tar_bytes(files))
    with pytest.raises(RestoreError,match='OCI blob digest'):validate_image(p,TAG,manifest)


def test_reject_other_tags_and_wrong_config(tmp_path):
    p=tmp_path/'image.tar'
    files,cfg,manifest,_,_=make_oci(extra_annotation=True)
    p.write_bytes(tar_bytes(files))
    with pytest.raises(RestoreError,match='unrelated OCI tag'):validate_image(p,TAG,manifest)
    files,cfg,manifest,_,_=make_oci()
    p.write_bytes(tar_bytes(files))
    with pytest.raises(RestoreError,match='verified backup config'):validate_image(p,TAG,manifest,'sha256:'+'f'*64)


def test_target_reexport_cross_store(tmp_path):
    class Target(REngine):
        def __init__(self,root):
            super().__init__(root);self.loads=0;self.saves=0;self.other=False
        def load_image(self,path):
            self.loads+=1
            _,_,new_id,_,_=make_oci()
            self.images[TAG]={'Id':new_id}
        def save_image(self,tag,out):
            self.saves+=1
            files,_,_,_,_=make_oci(config=b'{"changed":true}' if self.other else b'{}')
            out.write(tar_bytes(files))
    e=Target(tmp_path);r=RestoreManager(e,tmp_path,'self');r.initialize()
    path=tmp_path/'classic.cbu';make_archive(path);record=r.ingest(path,path.name)
    root=r.import_path(record['id'])
    from cbu.restore_archive import read_json
    image=read_json(root/'manifest.json')['image']
    assert r.ensure_image(root,image)==TAG
    assert e.loads==1 and e.saves==1
    assert not list(r.uploads.glob('image-check-*'))
    # Matching existing tag is reused without reloading.
    assert r.ensure_image(root,image)==TAG
    assert e.loads==1 and e.saves==2
    # A different config under an existing tag must not be overwritten.
    e.other=True
    _,_,otherid,_,_=make_oci(config=b'{"changed":true}')
    e.images[TAG]={'Id':otherid}
    with pytest.raises(RestoreError,match='No image was overwritten'):
        r.ensure_image(root,image)
    assert e.loads==1


def test_oci_source_classic_target(tmp_path):
    e=REngine(tmp_path);r=RestoreManager(e,tmp_path,'self');r.initialize()
    root=tmp_path/'staged';root.mkdir()
    files,cfg,ident,_,_=make_oci()
    (root/'image.tar').write_bytes(tar_bytes(files))
    img={'tag':TAG,'archive':'image.tar','id':ident,'config_digest':cfg}
    assert r.ensure_image(root,img)==TAG
    assert e.images[TAG]['Id']==cfg


def test_project_backup_containerd_identity(tmp_path):
    class OCIProjectEngine(SourceEngine):
        def commit_container(self,id,tag,pause):
            super().commit_container(id,tag,pause)
            self.files,_,self.ident,_,_=make_oci(tag)
            return self.ident
        def save_image(self,tag,out):
            out.write(tar_bytes(self.files))
    source=tmp_path/'source';source.mkdir()
    e=OCIProjectEngine(source);b=BackupManager(e,source/'backups','self');b.initialize()
    start_backup(b,'demo',True);job=wait(b)
    assert job['status']=='completed',job
    target=tmp_path/'target';target.mkdir()
    engine=TargetEngine(target);restore=RestoreManager(engine,target,'self');restore.initialize()
    path,name=b.download(job['id'])
    record=restore.ingest(path,name)
    plan=plan_project(restore,record['id'])
    assert not plan['errors'],plan
    payload={'name':plan['name'],'members':[{'index':m['index'],**options(m)} for m in plan['members']]}
    start_project(restore,record['id'],payload,True);restore.worker.join(10)
    assert restore.list()['jobs'][0]['status']=='completed'
