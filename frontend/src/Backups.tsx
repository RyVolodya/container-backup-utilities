import {StorageSelect,RemoteStatus} from './Storage';
import {useEffect,useState,type FormEvent} from 'react';
import {api,ApiError,type BackupJob,type BackupList,type BackupMode,type BackupPlan,type Container,type ProjectInfo,type ProjectBackupPlan,type RestoreList} from './api';

export function formatSize(value:number|undefined){if(value===undefined||value===null)return '—';if(value===0)return '0 B';const u=['B','KiB','MiB','GiB','TiB'];const i=Math.min(Math.floor(Math.log(value)/Math.log(1024)),4);return `${(value/1024**i).toFixed(i?1:0)} ${u[i]}`;}
const msg=(e:unknown)=>e instanceof Error?e.message:'Unexpected error.';
export function Backups({initialId,onExpired}:{initialId:string|null;onExpired:()=>void}){
  const [remote,setRemote]=useState('');
  const [sourceType,setSourceType]=useState<'container'|'project'>('container'),[projects,setProjects]=useState<ProjectInfo[]>([]),[projectPlan,setProjectPlan]=useState<ProjectBackupPlan|null>(null),[activeRestore,setActiveRestore]=useState(false),[kindFilter,setKindFilter]=useState('all');
  const [jobs,setJobs]=useState<BackupList|null>(null),[containers,setContainers]=useState<Container[]>([]),[selected,setSelected]=useState(initialId||''),[plan,setPlan]=useState<BackupPlan|null>(null),[mode,setMode]=useState<BackupMode>('consistent'),[confirmed,setConfirmed]=useState(false),[working,setWorking]=useState(false),[planning,setPlanning]=useState(false),[error,setError]=useState(''),[planError,setPlanError]=useState(''),[inventoryError,setInventoryError]=useState(''),[refresh,setRefresh]=useState(0),[search,setSearch]=useState(''),[filter,setFilter]=useState('all'),[deleting,setDeleting]=useState<string|null>(null);
  const expired=(e:unknown)=>{if(e instanceof ApiError&&e.status===401){onExpired();return true;}return false;};
  useEffect(()=>{let active=true;const controller=new AbortController();Promise.all([api<Container[]>('/containers',undefined,controller.signal),api<ProjectInfo[]>('/projects',undefined,controller.signal)]).then(([c,p])=>{if(active){setContainers(c);setProjects(p);setInventoryError('');}}).catch(e=>{if(active&&!expired(e))setInventoryError(msg(e));});return()=>{active=false;controller.abort();};},[refresh]);
  useEffect(()=>{let active=true;const controller=new AbortController();let loading=false;async function load(){if(loading)return;loading=true;try{const [b,r]=await Promise.all([api<BackupList>('/backups',undefined,controller.signal),api<RestoreList>('/restores',undefined,controller.signal)]);if(active){setJobs(b);setActiveRestore(r.jobs.some(j=>j.status==='queued'||j.status==='running'));}}catch(e){if(active&&!expired(e))setError(msg(e));}finally{loading=false;}}void load();const interval=setInterval(()=>void load(),2500);return()=>{active=false;controller.abort();clearInterval(interval);};},[]);
  useEffect(()=>{setPlan(null);setProjectPlan(null);setPlanError('');setConfirmed(false);if(!selected){setPlanning(false);return;}const controller=new AbortController();let active=true;setPlanning(true);(sourceType==='project'?api<ProjectBackupPlan>('/projects/preflight?name='+encodeURIComponent(selected),undefined,controller.signal).then(p=>{if(active)setProjectPlan(p);}):api<BackupPlan>('/backups/preflight/'+encodeURIComponent(selected),undefined,controller.signal).then(p=>{if(active)setPlan(p);})).catch(e=>{if(active&&!expired(e))setPlanError(msg(e));}).finally(()=>{if(active)setPlanning(false);});return()=>{active=false;controller.abort();};},[selected,refresh,sourceType]);
  const activeJob=activeRestore||(jobs?.items.some(j=>j.status==='running'||j.status==='queued'||j.recovery_needed)??false);
  async function update(){setJobs(await api<BackupList>('/backups'));}
  async function submit(e:FormEvent){e.preventDefault();if(!confirmed||activeJob||working||planning)return;if(sourceType==='project'&&(!projectPlan||projectPlan.errors.length))return;if(sourceType==='container'&&(!plan||(mode==='consistent'&&!plan.consistent_available)))return;setWorking(true);setError('');try{if(sourceType==='project'&&projectPlan)await api<BackupJob>('/projects/backups',{name:projectPlan.name,confirmed,remote_storage_id:remote||null});else if(plan)await api<BackupJob>('/backups',{container_id:plan.id,mode,confirmed,remote_storage_id:remote||null});setConfirmed(false);await update();}catch(e){if(!expired(e))setError(msg(e));}finally{setWorking(false);}}
  async function action(id:string,kind:'delete'|'recover'){setWorking(true);setError('');try{await api('/backups/'+id+'/'+kind,{});setDeleting(null);await update();setRefresh(x=>x+1);}catch(e){if(!expired(e))setError(msg(e));}finally{setWorking(false);}}
  const filtered=(jobs?.items??[]).filter(j=>(filter==='all'||j.status===filter)&&(kindFilter==='all'||(j.kind||'container')===kindFilter)&&[j.container_name,j.filename,j.mode].join(' ').toLowerCase().includes(search.toLowerCase()));
  return <>
    {error&&<div className="alert" role="alert">{error}<button className="text-button" onClick={()=>setError('')}> Dismiss</button></div>}
    <div className="stats">
      <div className="stat panel"><div><small>Completed backups</small><strong>{jobs?.items.filter(j=>j.status==='completed').length??'—'}</strong></div><span className="stat-icon">▧</span></div>
      <div className="stat panel"><div><small>Archive storage used</small><strong>{formatSize(jobs?.storage.used)}</strong></div><span className="stat-icon">▤</span></div>
      <div className="stat panel"><div><small>Storage free</small><strong>{formatSize(jobs?.storage.free)}</strong></div><span className="stat-icon running">▤</span></div>
    </div>
    <section className="panel"><div className="section-heading"><h2>Create full backup</h2><button onClick={()=>setRefresh(v=>v+1)} disabled={planning||working}>↻ Refresh sources</button></div>
      {inventoryError&&<div className="alert">{inventoryError}</div>}
      <form className="backup-form" onSubmit={submit}>
        <label>Backup type<select value={sourceType} disabled={working} onChange={e=>{setSourceType(e.target.value as 'container'|'project');setSelected('');setPlan(null);setProjectPlan(null);setConfirmed(false);}}><option value="container">Single container (.cbu)</option><option value="project">Project / Docker Compose (.cbp)</option></select></label>
        {sourceType==='project'?<label>Source project<select aria-label="Source project" value={selected} disabled={working} required onChange={e=>{setSelected(e.target.value);setProjectPlan(null);setConfirmed(false);}}><option value="">Select Docker Compose or CBU project</option>{projects.map(p=><option key={p.name} value={p.name}>{p.name} · {p.members.length} containers</option>)}</select></label>:<label>Source container<select value={selected} onChange={e=>{setSelected(e.target.value);setPlan(null);setConfirmed(false);}} required disabled={working}><option value="">Select a container</option>{containers.map(c=><option key={c.id} value={c.id}>{c.name} · {c.state}</option>)}</select></label>}
        {planning&&<p className="muted" role="status">Checking source and attached storage…</p>}
        {planError&&<div className="alert">{planError}</div>}
        {sourceType==='project'&&projectPlan&&<>
          <div className="backup-summary"><strong>{projectPlan.name}</strong><span className="muted">{projectPlan.members.length} containers · Consistent backup</span></div>
          <div className="table-wrap"><table><thead><tr><th>Container</th><th>Service</th><th>State</th></tr></thead><tbody>{projectPlan.members.map(m=><tr key={m.id}><td>{m.name}</td><td>{m.service}</td><td><span className={'badge '+(m.running?'good':'neutral')}>{m.running?'Running':'Stopped'}</span></td></tr>)}</tbody></table></div>
          <p className="muted">Restart order: {projectPlan.startup_order.join(' → ')}</p>
          {projectPlan.errors.length>0&&<div className="alert"><strong>Resolve before proceeding</strong><ul>{projectPlan.errors.map((e,i)=><li key={i}>{e}</li>)}</ul></div>}
          {projectPlan.warnings.map((w,i)=><p className="backup-warning" key={i}>{w}</p>)}
          <StorageSelect value={remote} onChange={v=>{setRemote(v);setConfirmed(false);}} disabled={working} onExpired={onExpired}/>
          <p className="muted">Archive format: .cbp. Contains all deployed containers and shared resources. Archives may contain secrets and are not encrypted.</p>
          <label className="confirm-row"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)} disabled={working||!!projectPlan.errors.length}/> I confirm temporary downtime for all running project containers.</label>
          {activeJob&&<p className="backup-warning">A backup, restore or recovery is in progress.</p>}
          <button className="primary create-backup" disabled={working||planning||activeJob||!confirmed||!!projectPlan.errors.length}>{working?'Submitting…':'Create project backup'}</button>
        </>}
        {sourceType==='container'&&plan&&<>
          <div className="backup-summary"><strong>{plan.name}</strong><span className="muted">{plan.running?'Running':'Stopped'} · {plan.mounts.length} persistent mount(s)</span><span className="muted">Includes image, writable layer, container and network configuration.</span></div>
          {plan.mounts.length>0&&<div className="table-wrap"><table><thead><tr><th>Type</th><th>Source</th><th>Destination</th></tr></thead><tbody>{plan.mounts.map((m,i)=><tr key={i}><td>{m.external?m.type+" (reference only)":m.type}</td><td>{m.source}</td><td>{m.destination}</td></tr>)}</tbody></table></div>}
          {plan.warnings.map((w,i)=><p className="backup-warning" key={i}>{w}</p>)}
          <StorageSelect value={remote} onChange={v=>{setRemote(v);setConfirmed(false);}} disabled={working} onExpired={onExpired}/>
          <fieldset className="backup-modes"><legend>Backup mode</legend>
            <label className="mode-card"><input type="radio" name="mode" value="consistent" checked={mode==='consistent'} disabled={!plan.consistent_available||working} onChange={()=>{setMode('consistent');setConfirmed(false);}}/><span><strong>Consistent backup</strong><small className="muted">Gracefully stop a running container, copy its persistent data, then restart it. Recommended for databases.</small></span></label>
            <label className="mode-card"><input type="radio" name="mode" value="live" checked={mode==='live'} disabled={working} onChange={()=>{setMode('live');setConfirmed(false);}}/><span><strong>Live backup</strong><small className="muted">No planned stop; Docker may briefly pause the container during image commit. Changing data may be inconsistent.</small></span></label>
          </fieldset>
          {!plan.consistent_available&&mode==='consistent'&&<p className="backup-warning">Stop the other writers manually, refresh, or select Live backup.</p>}
          <p className="muted">Archive format: .cbu (gzip-compressed tar). Backups contain passwords, keys and other secrets and are not encrypted. Sufficient free disk space for the staging files and compressed archive is required.</p>
          <label className="confirm-row"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)} disabled={working}/> I understand the selected mode, downtime and sensitive contents.</label>
          {activeJob&&<p className="backup-warning">A backup, restore or failed-job recovery is in progress.</p>}
          <button className="primary create-backup" disabled={working||!confirmed||activeJob||(mode==='consistent'&&!plan.consistent_available)}>{working?'Submitting…':'Create backup'}</button>
        </>}
      </form>
    </section>
    <section className="panel"><div className="section-heading"><h2>Backup history</h2><span className="muted">Refreshes automatically</span></div>
      <div className="toolbar"><input aria-label="Search backups" placeholder="Search container, project or backup…" value={search} onChange={e=>setSearch(e.target.value)}/><select aria-label="Filter backup type" value={kindFilter} onChange={e=>setKindFilter(e.target.value)}><option value="all">All types</option><option value="container">Container</option><option value="project">Project (Compose)</option></select><select aria-label="Filter backup status" value={filter} onChange={e=>setFilter(e.target.value)}>{['all','queued','running','completed','failed'].map(s=><option key={s} value={s}>{s==='all'?'All statuses':s}</option>)}</select></div>
      {!jobs?<div className="empty">Loading backups…</div>:!filtered.length?<div className="empty">No backups found.</div>:<div className="backup-jobs">{filtered.map(j=><article className="backup-job" key={j.id}>
        <div className="job-top"><div><strong>{j.container_name}</strong><small className="muted block">{j.kind==='project'?'Project (Compose) · '+(j.member_count??0)+' containers':'Single container'}</small><small className="muted block">{new Date(j.created_at).toLocaleString()} · {j.mode} · {j.schedule_id?'Scheduled':'Manual'}</small></div><span className={'badge '+(j.status==='completed'?'good':j.status==='failed'?'failed':'warn')}><span className="dot"/>{j.status}</span></div>
        <div className="job-stage"><span>{j.stage}</span><span>{j.progress}%</span></div><progress value={j.progress} max={100} aria-label={j.container_name+' backup progress'}/>
        <RemoteStatus job={j}/>{j.error&&<div className="alert">{j.error}</div>}
        {j.recovery_needed&&<p className="backup-warning">Source restart or temporary resource cleanup requires attention. Check the original container and retry recovery.</p>}
        {j.status==='completed'&&<div className="job-file"><code>{j.filename}</code><strong>{formatSize(j.size)}</strong></div>}
        {(j.sha256||j.warnings?.length>0)&&<details><summary>Details &amp; checksum</summary>{j.sha256&&<p className="checksum"><strong>SHA-256:</strong> <code>{j.sha256}</code></p>}{j.warnings?.map((w,i)=><p className="muted" key={i}>{w}</p>)}</details>}
        <div className="job-actions">{j.status==='completed'&&<a className="download-button" href={'/api/backups/'+j.id+'/download'}>↓ Download {j.kind==='project'?'.cbp':'.cbu'}</a>}
          {j.recovery_needed&&<button onClick={()=>void action(j.id,'recover')} disabled={working}>Retry recovery</button>}
          {(j.status==='completed'||j.status==='failed')&&!j.recovery_needed&&(deleting===j.id?<><span className="muted">{j.status==='completed'?'Delete the local archive and its history record? Remote copies are retained.':'Delete this failed backup history entry?'}</span><button className="danger-button" disabled={working} onClick={()=>void action(j.id,'delete')}>Confirm delete</button><button onClick={()=>setDeleting(null)}>Cancel</button></>:<button disabled={working||(j.status==='completed'&&['pending','running'].includes(j.remote_status||''))} onClick={()=>setDeleting(j.id)}>{j.status==='completed'?'Delete local archive':'Delete history'}</button>)}
        </div>
      </article>)}</div>}
    </section>
  </>;
}
