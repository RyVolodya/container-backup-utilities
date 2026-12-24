"""Single-file backup envelope with bounded, non-secret catalog metadata.

The payload remains the authenticated CBUENC stream. Its hash and byte count
are checked separately; only the decrypted, authenticated TAR is authoritative
for restoration. No sidecar is needed for remote discovery.
"""
import hashlib
import json
import re
import struct
from contextlib import contextmanager

MAGIC=b'CBUFILE\x01'
MAX_HEADER=16384
ID=re.compile(r'[0-9a-f]{32}')
SHA=re.compile(r'[0-9a-f]{64}')
NAME=re.compile(r'[A-Za-z0-9_.-]{1,190}\.(?:cbu|cbp)')
FIELDS=('id','filename','kind','target','created_at','origin','schedule_id')

class ArchiveFileError(ValueError):pass

def valid_filename(value):
    return isinstance(value,str) and NAME.fullmatch(value) is not None and not value.startswith('.')

def metadata(job,origin):
    return {'id':job['id'],'filename':job['filename'],'kind':job.get('kind') or 'container',
            'target':job['container_name'],'created_at':job['created_at'],'origin':origin,
            'schedule_id':job.get('schedule_id')}

def _validate(m):
    if not isinstance(m,dict) or set(m)!=set(FIELDS)|{'sha256','size'}:
        raise ArchiveFileError('Invalid single-file archive metadata.')
    if not all(isinstance(m[k],str) for k in ('id','filename','kind','target','created_at','origin','sha256','size')):
        raise ArchiveFileError('Invalid single-file archive metadata.')
    if not (ID.fullmatch(m['id']) and ID.fullmatch(m['origin']) and SHA.fullmatch(m['sha256']) and
            re.fullmatch(r'[0-9]{20}',m['size']) and int(m['size'])>0 and valid_filename(m['filename']) and
            m['kind'] in ('container','project') and m['filename'].endswith('.cbp' if m['kind']=='project' else '.cbu') and
            0<len(m['target'])<=128 and 0<len(m['created_at'])<=64 and
            (m['schedule_id'] is None or isinstance(m['schedule_id'],str) and ID.fullmatch(m['schedule_id']))):
        raise ArchiveFileError('Invalid single-file archive metadata.')

def _encode(m):
    data=json.dumps(m,ensure_ascii=True,separators=(',',':'),sort_keys=True).encode('ascii')
    if len(data)>MAX_HEADER:raise ArchiveFileError('Archive metadata exceeds limit.')
    return MAGIC+struct.pack('>I',len(data))+data

def read_header(f,with_bytes=False):
    prefix=f.read(len(MAGIC))
    if prefix!=MAGIC:raise ArchiveFileError('Not a single-file CBU archive.')
    length=f.read(4)
    if len(length)!=4:raise ArchiveFileError('Truncated archive metadata.')
    n=struct.unpack('>I',length)[0]
    if not 0<n<=MAX_HEADER:raise ArchiveFileError('Invalid archive metadata length.')
    data=f.read(n)
    if len(data)!=n:raise ArchiveFileError('Truncated archive metadata.')
    try:m=json.loads(data);_validate(m)
    except (ValueError,TypeError,KeyError) as exc:raise ArchiveFileError('Invalid single-file archive metadata.') from None
    result=({**m,'size':int(m['size'])},len(MAGIC)+4+n)
    return (*result,prefix+length+data) if with_bytes else result

class DigestWriter:
    def __init__(self,raw):
        self.raw=raw;self.digest=hashlib.sha256();self.size=0
    def write(self,data):
        n=self.raw.write(data)
        if n!=len(data):raise OSError('Incomplete archive write.')
        self.digest.update(data);self.size+=n;return n
    def flush(self):self.raw.flush()

class DigestReader:
    def __init__(self,raw):
        self.raw=raw;self.digest=hashlib.sha256();self.size=0
    def read(self,n=-1):
        data=self.raw.read(n);self.digest.update(data);self.size+=len(data);return data
    def verify(self,m):
        if self.size!=m['size'] or self.digest.hexdigest()!=m['sha256']:
            raise ArchiveFileError('Archive payload checksum or size mismatch.')

@contextmanager
def output(raw,meta):
    # Fixed-width fields permit an in-place commit after the encrypted stream
    # is finalized; never publish the .part file or expose it via the API.
    header={**meta,'size':'0'*20,'sha256':'0'*64}
    before=_encode(header);raw.write(before)
    writer=DigestWriter(raw)
    yield writer
    end=raw.tell()
    header.update(size=f'{writer.size:020d}',sha256=writer.digest.hexdigest())
    _validate(header);after=_encode(header)
    if len(before)!=len(after):raise ArchiveFileError('Archive header size changed.')
    raw.seek(0);raw.write(after);raw.seek(end)
