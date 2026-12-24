"""Authenticated streaming archive envelope, independent of the inner TAR format."""
import contextlib
import os
import secrets
import struct
from pathlib import Path
from nacl import bindings, pwhash
from nacl.exceptions import CryptoError
from .storage import GuardedWriter
from .restore_archive import RestoreError

MAGIC=b'CBUENC\x01\n'
CHUNK=1024*1024
SALT_BYTES=pwhash.argon2id.SALTBYTES
HEADER_BYTES=bindings.crypto_secretstream_xchacha20poly1305_HEADERBYTES
TAG_BYTES=bindings.crypto_secretstream_xchacha20poly1305_ABYTES
MESSAGE=bindings.crypto_secretstream_xchacha20poly1305_TAG_MESSAGE
FINAL=bindings.crypto_secretstream_xchacha20poly1305_TAG_FINAL

def password_bytes(password):
    if not isinstance(password,str) or not 16<=len(password)<=256 or len(password.encode('utf-8'))>1024:
        raise ValueError('Archive password must contain 16–256 characters (maximum 1024 UTF-8 bytes).')
    return password.encode('utf-8')

def load_password(root):
    """Keep the generated recovery secret separate from all archived data."""
    configured=os.getenv('CBU_ARCHIVE_PASSWORD','')
    if configured:
        password_bytes(configured)
        return configured
    path=Path(root)/'archive-password'
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    try:
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd,'w') as f:
            f.write(secrets.token_hex(32)+'\n');f.flush();os.fsync(f.fileno())
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'r') as f:
        os.fchmod(f.fileno(),0o600)
        value=f.read(1025).rstrip('\n')
    password_bytes(value)
    return value

def derive(password,salt):
    return pwhash.argon2id.kdf(bindings.crypto_secretstream_xchacha20poly1305_KEYBYTES,
        password_bytes(password),salt,opslimit=3,memlimit=64*1024*1024)

class EncryptedWriter:
    def __init__(self,writer,password):
        self.writer=writer;self.buffer=bytearray();self.state=bindings.crypto_secretstream_xchacha20poly1305_state()
        salt=secrets.token_bytes(SALT_BYTES)
        header=bindings.crypto_secretstream_xchacha20poly1305_init_push(self.state,derive(password,salt))
        self.header=MAGIC+salt+header;self.writer.write(self.header)
        self.finished=False

    def _record(self,data,tag):
        length=struct.pack('>I',len(data)+TAG_BYTES)
        cipher=bindings.crypto_secretstream_xchacha20poly1305_push(self.state,data,self.header+length,tag)
        self.writer.write(length);self.writer.write(cipher)

    def write(self,data):
        if self.finished:raise ValueError('Encryption stream is finalized.')
        self.buffer.extend(data)
        while len(self.buffer)>=CHUNK:
            self._record(bytes(self.buffer[:CHUNK]),MESSAGE);del self.buffer[:CHUNK]
        return len(data)

    def flush(self):
        self.writer.flush()

    def finish(self):
        if self.finished:raise ValueError('Encryption stream already finalized.')
        self._record(bytes(self.buffer),FINAL);self.buffer.clear();self.finished=True
        self.flush()

@contextlib.contextmanager
def archive_output(raw,storage,password,metadata=None):
    guarded=GuardedWriter(raw,storage)
    if not password:
        yield guarded
        return
    from .archive_file import output
    if metadata is not None:
        with output(guarded,metadata) as payload:
            encrypted=EncryptedWriter(payload,password)
            yield encrypted
            encrypted.finish()
    else:
        encrypted=EncryptedWriter(guarded,password)
        yield encrypted
        encrypted.finish()

def read_exact(f,n):
    value=f.read(n)
    if len(value)!=n:raise RestoreError('Encrypted archive is truncated.')
    return value

def is_encrypted(path):
    from .archive_file import MAGIC as FILE_MAGIC
    with open(path,'rb') as f:return f.read(len(MAGIC)) in (MAGIC,FILE_MAGIC)

def decrypt_stream(src,dst,password):
    if not password:raise RestoreError('Enter the original archive encryption password.')
    try:
        header=read_exact(src,len(MAGIC)+SALT_BYTES+HEADER_BYTES)
        if not header.startswith(MAGIC):raise RestoreError('Unsupported encrypted archive format.')
        salt=header[len(MAGIC):len(MAGIC)+SALT_BYTES]
        state=bindings.crypto_secretstream_xchacha20poly1305_state()
        bindings.crypto_secretstream_xchacha20poly1305_init_pull(state,header[-HEADER_BYTES:],derive(password,salt))
        while True:
            length=read_exact(src,4);n=struct.unpack('>I',length)[0]
            if not TAG_BYTES<=n<=CHUNK+TAG_BYTES:raise RestoreError('Invalid encrypted archive record.')
            content,tag=bindings.crypto_secretstream_xchacha20poly1305_pull(state,read_exact(src,n),header+length)
            if tag not in (MESSAGE,FINAL) or (tag==MESSAGE and len(content)!=CHUNK):
                raise RestoreError('Invalid encrypted archive record.')
            dst.write(content)
            if tag==FINAL:
                if src.read(1):raise RestoreError('Unexpected data after encrypted archive.')
                return
    except (CryptoError,ValueError) as exc:
        raise RestoreError('Cannot decrypt archive: incorrect archive password or damaged data.') from None

@contextlib.contextmanager
def decrypted_archive(path,work,password):
    if not is_encrypted(path):
        yield path
        return
    import tempfile
    fd,filename=tempfile.mkstemp(prefix='decrypt-',suffix='.part',dir=work)
    temp=Path(filename)
    try:
        with os.fdopen(fd,'wb') as out,open(path,'rb') as src:
            from .archive_file import MAGIC as FILE_MAGIC,read_header,DigestReader,ArchiveFileError
            try:
                prefix=src.read(len(MAGIC));src.seek(0)
                if prefix==FILE_MAGIC:
                    metadata,offset=read_header(src)
                    if os.fstat(src.fileno()).st_size!=offset+metadata['size']:
                        raise ArchiveFileError('Archive payload size mismatch.')
                    payload=DigestReader(src)
                    decrypt_stream(payload,GuardedWriter(out,work),password)
                    payload.verify(metadata)
                else:decrypt_stream(src,GuardedWriter(out,work),password)
            except ArchiveFileError as exc:raise RestoreError(str(exc)) from None
        # No TAR parser sees unauthenticated, truncated or appended data.
        yield temp
    finally:
        temp.unlink(missing_ok=True)
