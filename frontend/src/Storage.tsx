import {HistoryDelete} from './HistoryDelete';
import {ArchivePasswordDialog,type ArchiveProgress} from './ArchivePasswordDialog';
import {useEffect,useState,type FormEvent} from 'react';
import {api,ApiError,type BackupJob,type BackupList} from './api';

type Protocol='sftp'|'smb'|'nfs'|'s3';
type Dialect='auto'|'2.1'|'3.0'|'3.0.2'|'3.1.1';
type SFTPAuth='password'|'key';
type HostKey={host:string;port:number;fingerprint:string;algorithm:string};
type Profile={id:string;name:string;kind:Protocol;host?:string;port?:number;username?:string;fingerprint?:string;sftp_auth?:SFTPAuth;password_configured?:boolean;private_key_configured?:boolean;folder:string;share?:string;encrypt?:boolean;require_signing?:boolean;smb_dialect?:Dialect;endpoint?:string;bucket?:string;region?:string;path_style?:boolean;credentials_configured:boolean};
type Draft={name:string;kind:Protocol;host:string;port:number;username:string;password:string;private_key:string;passphrase:string;fingerprint:string;sftp_auth:SFTPAuth;folder:string;share:string;encrypt:boolean;require_signing:boolean;smb_dialect:Dialect;endpoint:string;bucket:string;region:string;access_key:string;secret_key:string;session_token:string;path_style:boolean;clear_secrets:boolean};
type Archive={id:string;encrypted?:boolean;filename:string;target:string;kind:'container'|'project';size:number;created_at:string;sha256:string};
type ImportJob={id:string;storage_id:string;archive_id:string;created_at:string;status:string;phase:string;progress:number;speed?:number;filename?:string;kind?:string;import_id?:string;error?:string};
type State={profiles:Profile[];uploads:BackupJob[];imports:ImportJob[]};
type Catalog={items:Archive[];invalid:number;space:{total:number;free:number}|null};
const init=(kind:Protocol='sftp'):Draft=>({name:'',kind,host:'',port:kind==='smb'?445:22,username:'',password:'',private_key:'',passphrase:'',fingerprint:'',sftp_auth:'password',folder:kind==='sftp'?'/':'',share:'',encrypt:true,require_signing:true,smb_dialect:'auto',endpoint:'',bucket:'',region:'us-east-1',access_key:'',secret_key:'',session_token:'',path_style:true,clear_secrets:false});
const size=(v?:number)=>v==null?'—':v>=1024**3?(v/1024**3).toFixed(2)+' GiB':v>=1024**2?(v/1024**2).toFixed(1)+' MiB':v>=1024?(v/1024).toFixed(1)+' KiB':v+' B';
const date=(v:string)=>new Date(v).toLocaleString();
const active=(s?:string)=>s==='pending'||s==='running';
function label(p:Profile){return p.kind==='sftp'?p.host+':'+p.port+p.folder:p.kind==='smb'?'//'+p.host+'/'+p.share+'/'+p.folder:p.kind==='nfs'?'/remote-storage/'+p.folder:'s3://'+p.bucket+'/'+p.folder;}
function Status({value}:{value:string}){return <span className={'badge '+(value==='completed'?'good':value==='failed'?'warn':'neutral')}><span className="dot"/>{value}</span>}

export function StorageSelect({value,onChange,onExpired,disabled=false}:{value:string;onChange:(v:string)=>void;onExpired:()=>void;disabled?:boolean}){
  const [profiles,setProfiles]=useState<Profile[]>([]),[error,setError]=useState('');
  useEffect(()=>{const c=new AbortController();api<State>('/storage',undefined,c.signal).then(x=>setProfiles(x.profiles)).catch(e=>{if(c.signal.aborted)return;if(e instanceof ApiError&&e.status===401)onExpired();else setError('Cannot load remote storage profiles.');});return()=>c.abort();},[]);
  return <label>Backup destination<select value={value} disabled={disabled||!!error} onChange={e=>onChange(e.target.value)}><option value="">Local only</option>{profiles.map(p=><option key={p.id} value={p.id}>Local + {p.name} ({p.kind.toUpperCase()})</option>)}{value&&!profiles.some(p=>p.id===value)&&<option value={value}>Saved remote profile</option>}</select><small className="muted">{error||(!profiles.length?'Configure remote destinations in Storage.':'Remote copies are uploaded and verified after the local backup completes.')}</small></label>;
}

export function RemoteStatus({job:j}:{job:BackupJob}){
  if(!j.remote_storage_id)return null;
  return <div className="remote-status"><div className="job-stage"><strong>Remote copy</strong><Status value={j.remote_status||'pending'}/></div><div className="muted">{j.remote_phase||'Waiting'}{active(j.remote_status)&&j.remote_speed? ' · '+size(j.remote_speed)+'/s':''}</div>
  {active(j.remote_status)&&<progress value={j.remote_progress||0} max={100}/>}
  {j.remote_error&&<p className="backup-warning">{j.remote_error} {j.status==='completed'?'Local copy is retained; retry in Storage.':'Fix the local backup error and create a new backup.'}</p>}
  {j.remote_warning&&<p className="backup-warning">{j.remote_warning}</p>}</div>;
}

export function Storage({onExpired}:{onExpired:()=>void}){
  const [passwordTarget,setPasswordTarget]=useState<{storageId:string;archive:Archive}|null>(null);
  const [hostKey,setHostKey]=useState<HostKey|null>(null);
  const [state,setState]=useState<State|null>(null),[draft,setDraft]=useState<Draft|null>(null),[editing,setEditing]=useState<string|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[success,setSuccess]=useState(''),[selected,setSelected]=useState(''),[catalog,setCatalog]=useState<Catalog|null>(null);
  const [local,setLocal]=useState<BackupJob[]>([]),[copyId,setCopyId]=useState(''),[copyStorage,setCopyStorage]=useState(''),[del,setDel]=useState<string|null>(null);
  const [deleteArchive,setDeleteArchive]=useState<Archive|null>(null);
  const [tests,setTests]=useState<Record<string,string>>({});
  const fail=(e:unknown)=>{if(e instanceof ApiError&&e.status===401)onExpired();else setError(e instanceof Error?e.message:'Unexpected error.');};
  async function refresh(){const [s,b]=await Promise.all([api<State>('/storage'),api<BackupList>('/backups')]);setState(s);setLocal(b.items.filter(j=>j.status==='completed'));}
  useEffect(()=>{let mounted=true,loading=false;const c=new AbortController();async function poll(){if(loading)return;loading=true;try{const [s,b]=await Promise.all([api<State>('/storage',undefined,c.signal),api<BackupList>('/backups',undefined,c.signal)]);if(mounted){setState(s);setLocal(b.items.filter(j=>j.status==='completed'));}}catch(e){if(mounted)fail(e);}finally{loading=false;}}void poll();const timer=setInterval(poll,3000);return()=>{mounted=false;c.abort();clearInterval(timer);};},[]);
  async function act(fn:()=>Promise<void>,message:string){setBusy(true);setError('');setSuccess('');try{await fn();await refresh();setSuccess(message);}catch(e){fail(e);}finally{setBusy(false);}}
  function field(x:Partial<Draft>){if(x.host!==undefined||x.port!==undefined||x.kind!==undefined)setHostKey(null);setDraft(d=>d?{...d,...x}:d);}
  function edit(p:Profile){setHostKey(null);setEditing(p.id);setDraft({...init(p.kind),...p,password:'',private_key:'',passphrase:'',access_key:'',secret_key:'',session_token:'',clear_secrets:false});}
  function create(){setHostKey(null);setEditing(null);setDraft(init());}
  async function discoverHostKey(){
    if(!draft||draft.kind!=='sftp'||!draft.host.trim())return;
    const host=draft.host.trim(),port=draft.port;
    setBusy(true);setError('');setSuccess('');setHostKey(null);
    try{
      // This API gets only the public SSH host key; credentials are not sent.
      setHostKey(await api<HostKey>('/storage/sftp/host-key',{host,port}));
    }catch(e){fail(e);}finally{setBusy(false);}
  }
  async function testConnection(p:Profile){
    setTests(t=>({...t,[p.id]:'Testing…'}));
    await act(async()=>{
      try{
        const r=await api<{space:{free:number;total:number}|null;smb?:{dialect:string;session_encrypted:boolean;signing_required:boolean}}>('/storage/'+p.id+'/test',{});
        const smb=r.smb?' · SMB '+r.smb.dialect+' · '+(r.smb.session_encrypted?'Encrypted session':r.smb.signing_required?'Signing required':'Server signing policy'):'';
        setTests(t=>({...t,[p.id]:'Connected'+smb+(r.space?' · '+size(r.space.free)+' free':'')}));
      }catch(e){setTests(t=>({...t,[p.id]:'Test failed'}));throw e;}
    },'Remote file transfer, read and delete test passed.');
  }
  async function save(e:FormEvent){e.preventDefault();if(!draft)return;await act(async()=>{await api(editing?'/storage/'+editing+'/update':'/storage',draft);if(editing)setTests(t=>({...t,[editing]:'Not tested'}));setDraft(null);setEditing(null);},'Storage profile saved. Use Test connection before backing up.');}
  async function browse(id:string){setSelected(id);setCatalog(null);setDeleteArchive(null);if(!id)return;await act(async()=>{setCatalog(await api<Catalog>('/storage/'+id+'/archives'));},'Repository loaded.');}
  async function importRemote(password:string,progress:(value:ArchiveProgress)=>void,signal:AbortSignal){
    if(!passwordTarget)return;
    const {storageId,archive}=passwordTarget;
    const queued=await api<ImportJob>('/storage/'+storageId+'/archives/'+archive.id+'/import',{archive_password:password},signal);
    // Remote transfers are asynchronous. Keep the dialog open until that
    // specific job succeeds or fails, so a wrong password is shown here.
    // After queueing the user can also close the dialog and use history.
    progress({text:'Queued for remote import…',background:true});
    while(!signal.aborted){
      const current=await api<State>('/storage',undefined,signal);
      setState(current);
      const job=current.imports.find(r=>r.id===queued.id);
      if(!job)throw new Error('Remote import is no longer in recent history. Check Remote import history before retrying.');
      if(job.status==='failed')throw new Error(job.error||'Remote archive import failed.');
      if(job.status==='completed'){
        setSuccess('Remote archive verified. Ready in Restore.');
        return;
      }
      progress({text:job.phase+(job.speed?' · '+size(job.speed)+'/s':''),percent:job.progress,background:true});
      await new Promise(resolve=>setTimeout(resolve,1500));
    }
  }
  const p=state?.profiles.find(p=>p.id===selected);
  const currentProfile=state?.profiles.find(p=>p.id===editing);
  const candidate=hostKey&&draft?.kind==='sftp'&&hostKey.host===draft.host.trim()&&hostKey.port===draft.port?hostKey:null;
  const dest=(id?:string)=>state?.profiles.find(p=>p.id===id)?.name||'Removed profile';
  const job=local.find(j=>j.id===copyId);
  return <>
    {passwordTarget&&<ArchivePasswordDialog filename={passwordTarget.archive.filename} required={!!passwordTarget.archive.encrypted}
      action="Import for restore" onClose={()=>setPasswordTarget(null)} onExpired={onExpired} onSubmit={importRemote}/>}
    {error&&<div className="alert" role="alert">{error} <button className="text-button" onClick={()=>setError('')}>Dismiss</button></div>}
    {success&&<p className="muted" role="status">{success}</p>}
    <section className="panel">
      <div className="section-heading"><h2>Remote storage</h2><button className="primary" disabled={busy} onClick={create}>+ Add storage</button></div>
      <p className="muted">Connect SFTP, SMB, NFS or S3 repositories. Backups remain local and are copied to the chosen destination with SHA-256 verification.</p>
      {!state?<p className="muted">Loading…</p>:!state.profiles.length?<div className="empty">No remote storage profiles. Add your first destination.</div>:<div className="table-wrap"><table><thead><tr><th>Name</th><th>Protocol</th><th>Repository</th><th>Connection</th><th>Actions</th></tr></thead><tbody>{state.profiles.map(p=><tr key={p.id}><td><strong>{p.name}</strong></td><td>{p.kind.toUpperCase()}</td><td className="remote-path">{label(p)}</td><td>{tests[p.id]||'Not tested'}</td><td><div className="toolbar"><button disabled={busy} onClick={()=>void testConnection(p)}>Test</button><button disabled={busy} onClick={()=>void browse(p.id)}>Browse</button><button disabled={busy} onClick={()=>edit(p)}>Edit</button><button disabled={busy} onClick={()=>setDel(p.id)}>Remove</button></div></td></tr>)}</tbody></table></div>}
      {del&&<div className="backup-warning"><p>Remove this profile from CBU? Remote files will not be deleted. Schedules using the profile must be removed first.</p><div className="toolbar"><button disabled={busy} onClick={()=>void act(async()=>{await api('/storage/'+del+'/delete',{});if(selected===del){setSelected('');setCatalog(null);}setDel(null);},'Profile removed. Remote files preserved.')}>Remove profile</button><button onClick={()=>setDel(null)}>Cancel</button></div></div>}
    </section>
    {draft&&<section className="panel"><h2>{editing?'Edit storage':'New storage'}</h2><form className="backup-form" onSubmit={save}>
      <div className="form-grid">
        <label>Storage name<input required maxLength={80} value={draft.name} onChange={e=>field({name:e.target.value})}/></label>
        <label>Protocol<select disabled={!!editing} value={draft.kind} onChange={e=>{setHostKey(null);setDraft({...init(e.target.value as Protocol),name:draft.name});}}><option value="sftp">SFTP</option><option value="smb">SMB</option><option value="nfs">NFS</option><option value="s3">S3 / S3-compatible</option></select></label>
        {(draft.kind==='sftp'||draft.kind==='smb')&&<>
          <label>Server IP or hostname<input required disabled={!!editing} value={draft.host} onChange={e=>field({host:e.target.value})}/></label>
          <label>Port<input type="number" required disabled={!!editing} min={1} max={65535} value={draft.port} onChange={e=>field({port:Number(e.target.value)})}/></label>
          <label>Username<input required value={draft.username} onChange={e=>field({username:e.target.value})}/></label>
          {draft.kind==='sftp'&&<label>Authentication<select value={draft.sftp_auth} onChange={e=>field({sftp_auth:e.target.value as SFTPAuth,password:'',private_key:'',passphrase:''})}><option value="password">Password</option><option value="key">SSH private key</option></select></label>}
          {(draft.kind==='smb'||draft.sftp_auth==='password')&&<label>Password<input type="password" autoComplete="new-password" required={!editing||draft.clear_secrets||(draft.kind==='sftp'&&!currentProfile?.password_configured)} value={draft.password} placeholder={editing?'Leave blank to retain saved password':''} onChange={e=>field({password:e.target.value})}/></label>}
        </>}
                {draft.kind==='sftp'&&<>
          {draft.sftp_auth==='password'?<p className="muted">Password login uses no client SSH key.</p>:<>
            <label>SSH private key<textarea rows={4} required={!editing||draft.clear_secrets||!currentProfile?.private_key_configured} value={draft.private_key} autoComplete="off" placeholder={editing?'Leave blank to retain saved key':'OpenSSH / PEM private key'} onChange={e=>field({private_key:e.target.value})}/></label>
            <label>Key passphrase (optional)<input type="password" autoComplete="new-password" value={draft.passphrase} onChange={e=>field({passphrase:e.target.value})}/></label>
          </>}
          <label>Server identity fingerprint<input required value={draft.fingerprint} placeholder="SHA256:..." onChange={e=>field({fingerprint:e.target.value})}/><small className="muted">This identifies the SSH server, not your authentication key.</small></label>
          <div className="backup-form"><button type="button" disabled={busy||!draft.host.trim()||draft.port<1||draft.port>65535} onClick={()=>void discoverHostKey()}>Get server fingerprint</button><small className="muted">Retrieves the public host key without sending login credentials. Verify it before use.</small></div>
          {candidate&&<div className="backup-warning"><strong>{candidate.algorithm}</strong><code className="checksum">{candidate.fingerprint}</code>{draft.fingerprint&&draft.fingerprint!==candidate.fingerprint&&<p>The presented key differs from the currently entered fingerprint. Do not trust a changed key until you have independently verified it.</p>}<p>Compare the fingerprint with the trusted SSH server or your existing SSH known-hosts entry.</p><button type="button" disabled={busy} onClick={()=>{field({fingerprint:candidate.fingerprint});setHostKey(null);}}>Use verified fingerprint</button></div>}
        </>}
        {draft.kind==='smb'&&<>
          <label>Share name<input disabled={!!editing} required value={draft.share} placeholder="backup" onChange={e=>field({share:e.target.value})}/><small className="muted">For //192.168.0.1/backup/, enter backup; leave Remote folder empty.</small></label>
          <label>SMB dialect<select value={draft.smb_dialect} onChange={e=>field({smb_dialect:e.target.value as Dialect})}><option value="auto">Auto (SMB 2/3)</option><option value="3.1.1">SMB 3.1.1</option><option value="3.0.2">SMB 3.0.2</option><option value="3.0">SMB 3.0</option><option value="2.1" disabled={draft.encrypt}>SMB 2.1</option></select><small className="muted">For RouterOS or older NAS, try SMB 3.0 or SMB 2.1 if Auto fails.</small></label>
          <label className="check-row"><input type="checkbox" checked={draft.encrypt} disabled={draft.smb_dialect==='2.1'} onChange={e=>field({encrypt:e.target.checked})}/>Require SMB 3 encryption (recommended)</label>
          <label className="check-row"><input type="checkbox" checked={draft.require_signing} onChange={e=>field({require_signing:e.target.checked})}/>Require SMB signing (recommended)</label>
        </>}
        {draft.kind==='smb'&&!draft.encrypt&&!draft.require_signing&&<div className="backup-warning">Compatibility mode: encryption and signing are not forced, but server-required protection is respected. Backup contents may be exposed or modified in transit. Only use a trusted isolated network. Guest access and SMB1 remain disabled.</div>}
        {draft.kind==='s3'&&<>
          <label>HTTPS endpoint (optional for AWS)<input disabled={!!editing} value={draft.endpoint} placeholder="https://s3.example.com" onChange={e=>field({endpoint:e.target.value})}/></label>
          <label>Bucket<input required disabled={!!editing} value={draft.bucket} onChange={e=>field({bucket:e.target.value})}/></label>
          <label>Region<input disabled={!!editing} required value={draft.region} onChange={e=>field({region:e.target.value})}/></label>
          <label>Access key ID<input autoComplete="off" value={draft.access_key} onChange={e=>field({access_key:e.target.value})}/></label>
          <label>Secret access key<input type="password" autoComplete="new-password" value={draft.secret_key} onChange={e=>field({secret_key:e.target.value})}/></label>
          <label>Session token (optional)<input type="password" value={draft.session_token} onChange={e=>field({session_token:e.target.value})}/></label>
          <label className="check-row"><input type="checkbox" checked={draft.path_style} onChange={e=>field({path_style:e.target.checked})}/>Path-style addressing (MinIO and compatible services)</label>
        </>}
        <label>{draft.kind==='nfs'?'Mounted NFS subdirectory':draft.kind==='s3'?'Object prefix (optional)':'Remote folder'}<input required={draft.kind==='sftp'||draft.kind==='nfs'} disabled={!!editing} value={draft.folder} placeholder={draft.kind==='nfs'?'nas/backups':draft.kind==='sftp'?'/backups':draft.kind==='smb'?'Leave blank for share root':'backups'} onChange={e=>field({folder:e.target.value})}/></label>
      </div>
      {draft.kind==='nfs'&&<div className="backup-warning">Mount the NFS export beneath the Docker host's CBU_REMOTE_MOUNTS_DIR before starting CBU. The path must be on an actual NFS filesystem; a local directory is rejected.</div>}
      {editing&&draft.kind!=='nfs'&&<label className="check-row"><input type="checkbox" checked={draft.clear_secrets} onChange={e=>field({clear_secrets:e.target.checked})}/>Replace all saved credentials (enter new values above)</label>}
      {editing&&<p className="muted">The repository location is fixed. Create a new profile to change its server, share, bucket or folder.</p>}
      <div className="toolbar"><button className="primary" disabled={busy}>Save storage</button><button type="button" onClick={()=>setDraft(null)}>Cancel</button></div>
    </form></section>}
    <section className="panel"><h2>Remote archives</h2>{deleteArchive&&<div className="backup-warning"><p> Permanently delete {deleteArchive.filename} from this remote repository? Local backups are unaffected.</p><div className="toolbar"><button disabled={busy} onClick={()=>void act(async()=>{await api('/storage/'+selected+'/archives/'+deleteArchive.id+'/delete',{confirmed:true});setDeleteArchive(null);setCatalog(await api<Catalog>('/storage/'+selected+'/archives'));},'Remote archive deleted.')}>Delete remote archive</button><button onClick={()=>setDeleteArchive(null)}>Cancel</button></div></div>}<div className="toolbar"><select value={selected} disabled={busy} onChange={e=>void browse(e.target.value)}><option value="">Choose a storage repository</option>{state?.profiles.map(p=><option key={p.id} value={p.id}>{p.name} · {p.kind.toUpperCase()}</option>)}</select><button disabled={!selected||busy} onClick={()=>void browse(selected)}>Refresh archives</button></div>
      {catalog&&<>{catalog.space&&<p className="muted">{size(catalog.space.free)} free of {size(catalog.space.total)}</p>}{catalog.invalid>0&&<p className="backup-warning">{catalog.invalid} invalid or incomplete archive(s) hidden.</p>}
      {!catalog.items.length?<div className="empty">No completed archives in {p?.name}.</div>:<div className="table-wrap"><table><thead><tr><th>Archive</th><th>Created</th><th>Size</th><th>Action</th></tr></thead><tbody>{catalog.items.map(a=><tr key={a.id}><td><strong>{a.target}</strong><small className="muted block">{a.kind} · {a.encrypted?'Encrypted':'Legacy / unencrypted'} · {a.filename}</small></td><td>{date(a.created_at)}</td><td>{size(a.size)}</td><td><button disabled={busy||!!state?.imports.some(r=>r.archive_id===a.id&&active(r.status))} onClick={()=>{setError('');setSuccess('');setPasswordTarget({storageId:selected,archive:a});}}>Import for restore</button><button disabled={busy} onClick={()=>setDeleteArchive(a)}>Delete</button></td></tr>)}</tbody></table></div>}</>}
    </section>
    <section className="panel"><h2>Copy an existing local backup</h2><p className="muted">Only encrypted archives can be copied. For an older archive, select Encrypt copy in Backups first.</p><form className="backup-form" onSubmit={e=>{e.preventDefault();void act(async()=>{await api('/backups/'+copyId+'/remote-copy',{storage_id:copyStorage});setCopyId('');setCopyStorage('');},'Remote copy queued.');}}>
      <div className="form-grid"><label>Local archive<select required value={copyId} onChange={e=>{setCopyId(e.target.value);setCopyStorage(local.find(j=>j.id===e.target.value)?.remote_storage_id||'');}}><option value="">Choose completed backup</option>{local.filter(j=>j.encrypted&&!active(j.remote_status)&&j.remote_status!=='completed').map(j=><option key={j.id} value={j.id}>{j.container_name} · {j.filename}</option>)}</select></label><label>Destination<select required disabled={!!job?.remote_storage_id} value={copyStorage} onChange={e=>setCopyStorage(e.target.value)}><option value="">Choose remote storage</option>{state?.profiles.map(p=><option key={p.id} value={p.id}>{p.name}</option>)}</select></label></div><button className="primary" disabled={busy||!copyId||!copyStorage}>Copy to remote storage</button></form></section>
    <section className="panel"><h2>Remote copy history</h2>{!state?.uploads.length&&<p className="muted">No remote copies yet.</p>}{state?.uploads.map(j=><article className="backup-job" key={j.id}><div className="section-heading"><strong>{j.container_name} → {dest(j.remote_storage_id)}</strong><small className="muted">{date(j.created_at)}</small></div><RemoteStatus job={j}/>{j.remote_status==='failed'&&j.status==='completed'&&j.encrypted&&<button disabled={busy} onClick={()=>void act(async()=>{await api('/backups/'+j.id+'/remote-copy',{storage_id:j.remote_storage_id});},'Remote copy queued again.')}>Retry copy</button>}{['completed','failed'].includes(j.remote_status||'')&&['completed','failed'].includes(j.status)&&<HistoryDelete disabled={busy} onDelete={()=>act(async()=>{await api('/storage/history/copies/'+j.id+'/delete',{confirmed:true});},'Remote copy history deleted. Archives retained.')}/>}</article>)}</section>
    <section className="panel"><h2>Remote import history</h2>{!state?.imports.length&&<p className="muted">No remote imports yet.</p>}{state?.imports.map(r=><article className="backup-job" key={r.id}><div className="section-heading"><strong>{r.filename||r.archive_id.slice(0,8)} · {dest(r.storage_id)}</strong><Status value={r.status}/></div><p>{r.phase}{r.speed&&active(r.status)?' · '+size(r.speed)+'/s':''}</p>{active(r.status)&&<progress value={r.progress} max={100}/>} {r.error&&<p className="alert">{r.error}</p>}{r.status==='completed'&&<p className="muted">Ready in Restore. No Docker resources have been changed yet.</p>}{['completed','failed'].includes(r.status)&&<HistoryDelete disabled={busy} onDelete={()=>act(async()=>{await api('/storage/history/imports/'+r.id+'/delete',{confirmed:true});},'Remote import history deleted. Imported archive retained.')}/>}</article>)}</section>
  </>;
}
