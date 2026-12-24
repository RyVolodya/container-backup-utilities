import {useEffect,useState,type FormEvent} from 'react';
import {api,ApiError,type RestoreImport,type RestorePlan,type RestoreList,type RestorePort,type RestoreNetwork,type RestoreMount,type BackupList,type BackupJob,type ProjectPlan,type ProjectMemberPlan,type RestoreJob,type RestoreLayout} from './api';
import {ProjectFiles} from './ProjectFiles';
import {HistoryDelete} from './HistoryDelete';
import {ArchivePasswordDialog,type ArchiveProgress} from './ArchivePasswordDialog';
import {formatSize} from './Backups';
type PasswordTarget={kind:'file';file:File;required:boolean}|{kind:'local';backup:BackupJob}|{kind:'verified';archive:RestoreImport};
const message=(e:unknown)=>e instanceof Error?e.message:'Unexpected error.';
const messages=(items:string[],mode:'error'|'warning')=>items.length>0&&<div className={mode==='error'?'alert':'project-warnings'}><strong>{mode==='error'?'Resolve before proceeding':'Review'}</strong><ul>{items.map((m,i)=><li key={i}>{m}</li>)}</ul></div>;
export function uploadArchive(file:File,onProgress:(p:number)=>void,password='',signal?:AbortSignal):Promise<RestoreImport>{
  return new Promise((resolve,reject)=>{
    const xhr=new XMLHttpRequest();
    xhr.open('POST','/api/restores/imports?filename='+encodeURIComponent(file.name));
    xhr.setRequestHeader('Content-Type','application/octet-stream');
    xhr.setRequestHeader('X-CBU-Request','1');
    if(password)xhr.setRequestHeader('X-CBU-Archive-Password',encodeURIComponent(password));
    xhr.upload.onprogress=e=>{if(e.lengthComputable)onProgress(Math.round(e.loaded/e.total*100));};
    const abort=()=>xhr.abort();
    if(signal?.aborted){reject(new DOMException('Aborted','AbortError'));return;}
    signal?.addEventListener('abort',abort,{once:true});
    xhr.onloadend=()=>signal?.removeEventListener('abort',abort);
    xhr.onabort=()=>reject(new DOMException('Aborted','AbortError'));
    xhr.onload=()=>{try{const data=JSON.parse(xhr.responseText);if(xhr.status>=200&&xhr.status<300)resolve(data);else reject(new ApiError(xhr.status,data.detail||'Import failed.'));}catch{reject(new ApiError(xhr.status,'Invalid import response.'));}};
    xhr.onerror=()=>reject(new Error('Archive upload failed. Check the connection.'));
    xhr.send(file);
  });
}
export function Restore({onExpired}:{onExpired:()=>void}){
  const [rp,setRp]=useState<ProjectPlan|null>(null),[selectedKind,setSelectedKind]=useState<'container'|'project'>('container'),[typeFilter,setTypeFilter]=useState<'all'|'container'|'project'>('all'),[planRefresh,setPlanRefresh]=useState(0);
  const [data,setData]=useState<RestoreList|null>(null),[backups,setBackups]=useState<BackupList|null>(null),[local,setLocal]=useState(''),[selected,setSelected]=useState(''),[plan,setPlan]=useState<RestorePlan|null>(null),[busy,setBusy]=useState(false),[loadingPlan,setLoadingPlan]=useState(false),[error,setError]=useState(''),[checked,setChecked]=useState(false),[confirmed,setConfirmed]=useState(false),[deleteId,setDeleteId]=useState<string|null>(null);
  const [passwordTarget,setPasswordTarget]=useState<PasswordTarget|null>(null);
  function fail(e:unknown){if(e instanceof ApiError&&e.status===401)onExpired();else setError(message(e));}
  async function reload(){const [r,b]=await Promise.all([api<RestoreList>('/restores'),api<BackupList>('/backups')]);setData(r);setBackups(b);}
  useEffect(()=>{let active=true;let loading=false;const controller=new AbortController();async function poll(){if(loading)return;loading=true;try{const [r,b]=await Promise.all([api<RestoreList>('/restores',undefined,controller.signal),api<BackupList>('/backups',undefined,controller.signal)]);if(active){setData(r);setBackups(b);}}catch(e){if(active)fail(e);}finally{loading=false;}}void poll();const timer=setInterval(()=>void poll(),2500);return()=>{active=false;controller.abort();clearInterval(timer);};},[]);
  useEffect(()=>{setPlan(null);setRp(null);setChecked(false);setConfirmed(false);if(!selected){setLoadingPlan(false);return;}let active=true;const ctrl=new AbortController();setLoadingPlan(true);(selectedKind==='project'?api<ProjectPlan>('/projects/imports/'+selected+'/plan',undefined,ctrl.signal).then(p=>{if(active){setRp(p);setChecked(true);}}):api<RestorePlan>('/restores/imports/'+selected+'/plan',undefined,ctrl.signal).then(p=>{if(active){setPlan(p);setChecked(true);}})).catch(e=>{if(active)fail(e);}).finally(()=>{if(active)setLoadingPlan(false);});return()=>{active=false;ctrl.abort();};},[selected,selectedKind,planRefresh]);
  const activeJob=data?.jobs.some(j=>j.status==='queued'||j.status==='running')??false;
  const blocked=activeJob||!!backups?.items.some(j=>j.status==='queued'||j.status==='running'||j.recovery_needed);
  const matches=(kind?:string|null)=>typeFilter==='all'||(kind||'container')===typeFilter;
  const imports=(data?.imports??[]).filter(i=>matches(i.kind));
  const history=(data?.jobs??[]).filter(j=>matches(j.kind));
  function prepare(i:RestoreImport){if(typeFilter!=='all'&&!matches(i.kind))setTypeFilter(i.kind==='project'?'project':'container');setPlan(null);setRp(null);setChecked(false);setConfirmed(false);setSelectedKind(i.kind==='project'?'project':'container');setSelected(i.id);setPlanRefresh(x=>x+1);}
  function edit(patch:Partial<RestorePlan>){setPlan(old=>old?{...old,...patch}:old);setChecked(false);setConfirmed(false);}
  function editPort(i:number,patch:Partial<RestorePort>){if(plan)edit({ports:plan.ports.map((p,n)=>i===n?{...p,...patch}:p)});}
  function editNetwork(i:number,patch:Partial<RestoreNetwork>){if(plan)edit({networks:plan.networks.map((p,n)=>i===n?{...p,...patch}:p)});}
  function editMount(i:number,patch:Partial<RestoreMount>){if(plan)edit({mounts:plan.mounts.map((p,n)=>i===n?{...p,...patch}:p)});}
  function payload(confirm:boolean){if(!plan)return {};return {name:plan.name,restore_source_files:plan.source_export?.enabled??false,generate_compose:plan.source_export?.management_enabled??false,source_folder:plan.source_export?.folder||null,target_image:plan.target_image,stack_name:plan.stack_name,allow_unverified_stack:plan.allow_unverified_stack,start:plan.start,ports:plan.ports.map(p=>({key:p.key,index:p.index,host_ip:p.host_ip,host_port:p.host_port})),networks:plan.networks.map(n=>({source:n.source,name:n.name,ipv4:n.ipv4,ipv6:n.ipv6,parent:n.parent})),mounts:plan.mounts.map(m=>({key:m.key,target:m.target})),confirmed:confirm};}
  function selectFile(file:File){
    // Read only the public eight-byte encryption marker. Never inspect contents.
    setError('');
    setPasswordTarget({kind:'file',file,required:false});
    void file.slice(0,8).arrayBuffer().then(buffer=>{
      const magic=new TextDecoder().decode(buffer);
      const required=magic==='CBUENC\x01\n'||magic==='CBUFILE\x01';
      setPasswordTarget(target=>target?.kind==='file'&&target.file===file?{...target,required}:target);
    }).catch(()=>{/* The server still validates all archive formats and passwords. */});
  }
  function selectLocal(){
    const backup=backups?.items.find(j=>j.id===local);
    if(backup){setError('');setPasswordTarget({kind:'local',backup});}
  }
  function requestPrepare(i:RestoreImport){
    setError('');
    if(i.encrypted&&i.password_check_available)setPasswordTarget({kind:'verified',archive:i});
    else prepare(i); // Previously verified legacy imports have no saved verifier.
  }
  async function submitPassword(password:string,progress:(value:ArchiveProgress)=>void,signal:AbortSignal){
    if(!passwordTarget)return;
    const target=passwordTarget;
    if(target.kind==='verified'){
      await api('/restores/imports/'+target.archive.id+'/verify-password',{archive_password:password},signal);
      if(!signal.aborted)prepare(target.archive);
      return;
    }
    const result=target.kind==='file'
      ?await uploadArchive(target.file,p=>progress({text:p<100?'Uploading '+p+'%':'Validating archive and checksums…',percent:p}),password,signal)
      :await api<RestoreImport>('/restores/imports/from-backup/'+target.backup.id,{archive_password:password},signal);
    if(signal.aborted)return;
    // The successful import is already persisted. Do not retry it if a list
    // refresh fails, which would otherwise create a duplicate import.
    if(target.kind==='local')setLocal('');
    prepare(result);
    await reload().catch(fail);
  }
  async function check(){if(!plan)return;setBusy(true);setError('');try{const result=await api<RestorePlan>('/restores/imports/'+selected+'/check',payload(false));setPlan(result);setChecked(true);setConfirmed(false);}catch(e){fail(e);}finally{setBusy(false);}}
  async function restore(e:FormEvent){e.preventDefault();if(!plan||!checked||!confirmed||plan.errors.length||blocked)return;setBusy(true);setError('');try{await api('/restores/imports/'+selected+'/start',payload(true));setConfirmed(false);await reload();}catch(e){fail(e);setChecked(false);}finally{setBusy(false);}}
  async function remove(id:string){setBusy(true);setError('');try{await api('/restores/imports/'+id+'/delete',{});if(id===selected){setSelected('');setPlan(null);setRp(null);}setDeleteId(null);await reload();}catch(e){fail(e);}finally{setBusy(false);}}
  function change(fn:(p:ProjectPlan)=>ProjectPlan){setRp(p=>p?fn(p):p);setChecked(false);setConfirmed(false);}
  function member(index:number,fn:(p:ProjectMemberPlan)=>ProjectMemberPlan){change(p=>({...p,members:p.members.map(m=>m.index===index?fn(m):m)}));}
  function mount(key:string,target:string){change(p=>({...p,members:p.members.map(m=>({...m,mounts:m.mounts.map(x=>x.key===key?{...x,target}:x)}))}));}
  function network(source:string,field:'name'|'parent',value:string){change(p=>({...p,members:p.members.map(m=>({...m,networks:m.networks.map(x=>x.source===source?{...x,[field]:value}:x)}))}));}
  function projectPayload(confirm:boolean){return rp?{name:rp.name,confirmed:confirm,restore_source_files:rp.source_export?.enabled??false,generate_compose:rp.source_export?.management_enabled??false,source_folder:rp.source_export?.folder||null,members:rp.members.map(m=>({index:m.index,name:m.name,target_image:m.target_image,start:m.start,ports:m.ports.map(({key,index,host_ip,host_port})=>({key,index,host_ip,host_port})),mounts:m.mounts.map(({key,target})=>({key,target})),networks:m.networks.map(({source,name,ipv4,ipv6,parent})=>({source,name,ipv4,ipv6,parent}))}))}:{};}
  async function checkProject(){setBusy(true);setError('');try{setRp(await api<ProjectPlan>('/projects/imports/'+selected+'/check',projectPayload(false)));setChecked(true);setConfirmed(false);}catch(e){fail(e);setChecked(false);}finally{setBusy(false);}}
  async function restoreProject(e:FormEvent){e.preventDefault();if(!rp||!checked||!confirmed||rp.errors.length||blocked)return;setBusy(true);setError('');try{await api('/projects/imports/'+selected+'/start',projectPayload(true));setConfirmed(false);await reload();}catch(e){fail(e);setChecked(false);}finally{setBusy(false);}}
  async function removeHistory(id:string){setBusy(true);setError('');try{await api('/restores/jobs/'+id+'/delete',{confirmed:true});await reload();}catch(e){fail(e);}finally{setBusy(false);}}
  const sharedMounts=rp?Array.from(new Map(rp.members.flatMap(m=>m.mounts).map(m=>[m.key,m])).values()):[];
  const sharedNetworks=rp?Array.from(new Map(rp.members.flatMap(m=>m.networks).map(n=>[n.source,n])).values()):[];
  return <>
    {passwordTarget&&<ArchivePasswordDialog
      filename={passwordTarget.kind==='file'?passwordTarget.file.name:passwordTarget.kind==='local'?passwordTarget.backup.filename:passwordTarget.archive.filename}
      required={passwordTarget.kind==='file'?passwordTarget.required:passwordTarget.kind==='local'?!!passwordTarget.backup.encrypted:true}
      action={passwordTarget.kind==='verified'?'Prepare restore':'Import archive'}
      onClose={()=>setPasswordTarget(null)} onExpired={onExpired} onSubmit={submitPassword}/>}
    {error&&<div className="alert" role="alert">{error} <button className="text-button" onClick={()=>setError('')}>Dismiss</button></div>}
    <section className="panel"><h2>Import a backup</h2><p className="muted">Upload a trusted container (.cbu) or project (.cbp) archive, or select a local backup.</p>
      <div className="toolbar"><label>Restore type<select value={typeFilter} disabled={busy||loadingPlan} onChange={e=>{setTypeFilter(e.target.value as 'all'|'container'|'project');setLocal('');setSelected('');setPlan(null);setRp(null);setConfirmed(false);setChecked(false);}}><option value="all">All archive types</option><option value="container">Single container (.cbu)</option><option value="project">Project / Docker Compose (.cbp)</option></select></label></div>
      <div className="toolbar"><input type="file" accept={typeFilter==='project'?'.cbp':typeFilter==='container'?'.cbu':'.cbu,.cbp'} aria-label="Choose CBU archive" onChange={e=>{const file=e.target.files?.[0];e.target.value='';if(file)selectFile(file);}} disabled={busy||loadingPlan}/></div>
      <div className="toolbar"><select aria-label="Local completed backup" value={local} onChange={e=>setLocal(e.target.value)} disabled={busy}><option value="">Select local completed backup</option>{backups?.items.filter(j=>j.status==='completed'&&matches(j.kind)).map(j=><option key={j.id} value={j.id}>{j.kind==='project'?'Project':'Container'} · {j.filename}</option>)}</select><button disabled={!local||busy||loadingPlan} onClick={selectLocal}>Import local backup</button></div>
      <h2>Verified imports</h2>
      {!imports.length?<div className="empty">No imported archives.</div>:<div className="table-wrap"><table><thead><tr><th>Source</th><th>Archive</th><th>Size</th><th>Action</th></tr></thead><tbody>{imports.map(i=><tr key={i.id}><td><strong>{i.container_name}</strong><small className="muted block">{i.kind==='project'?'Project (Compose) · '+(i.member_count??0)+' containers':'Single container'}</small><small className="muted block">CBU {i.version} · {i.mode}</small></td><td>{i.filename}<details><summary>SHA-256</summary><code className="checksum">{i.archive_sha256}</code></details></td><td>{formatSize(i.size)}</td><td><div className="job-actions"><button className={selected===i.id?'primary':''} disabled={busy||loadingPlan} onClick={()=>requestPrepare(i)}>Prepare restore</button>{deleteId===i.id?<><button disabled={busy||activeJob} className="danger-button" onClick={()=>void remove(i.id)}>Confirm delete import</button><button onClick={()=>setDeleteId(null)}>Cancel</button></>:<button disabled={busy||activeJob} onClick={()=>setDeleteId(i.id)}>Delete</button>}</div></td></tr>)}</tbody></table></div>}
    </section>
    {loadingPlan&&<section className="panel"><div className="empty">Checking project, container, stack and image names, host ports, networks and external paths…</div></section>}
    {plan?.source_files&&<ProjectFiles key={selected} id={selected} name={plan.name} disabled={busy||blocked} onExpired={onExpired}/>}
    {plan&&<section className="panel"><div className="section-heading"><h2>Container restore configuration</h2><span className={'badge '+(checked&&!plan.errors.length?'good':'warn')}>{checked&&!plan.errors.length?'Preflight passed':'Review required'}</span></div>
      <form className="backup-form" onSubmit={restore}>
        <div className="backup-summary"><strong>{plan.image}</strong><span className="muted">Original container: {plan.original_name}</span></div>
        <label>Target image tag<input value={plan.target_image} onChange={e=>edit({target_image:e.target.value})} required disabled={busy}/></label>
        {plan.original_stack&&<><label>Stack name<input value={plan.stack_name} onChange={e=>edit({stack_name:e.target.value,allow_unverified_stack:false})} disabled={busy} placeholder="No stack"/></label><p className="muted">Clear the stack name and check configuration to manage this container in an independent Compose project without joining other restored services.</p><p className="muted">Original stack: {plan.original_stack} · Service: {plan.service}. {plan.join_stack?'Join existing restored stack.':'Create a new stack.'}</p>{plan.stack_candidates.length>0&&<p className="muted">Available restored stacks: {plan.stack_candidates.join(', ')}</p>}{plan.join_requires_confirmation&&<label className="confirm-row"><input type="checkbox" checked={plan.allow_unverified_stack} onChange={e=>edit({allow_unverified_stack:e.target.checked})} disabled={busy}/> I confirm the legacy backup belongs to the selected restored stack.</label>}</>}
        <label>Container name<input value={plan.name} onChange={e=>edit({name:e.target.value})} required disabled={busy}/></label>
        {plan.source_export&&(plan.source_files||plan.source_export.management_available)&&<RestoreLayoutOptions value={plan.source_export} hasSources={!!plan.source_files} busy={busy} onChange={source_export=>edit({source_export})}/>}
        <h3>Published ports</h3>
        {!plan.ports.length?<p className="muted">No explicit host port bindings.</p>:<div className="table-wrap"><table><thead><tr><th>Container port</th><th>Original host binding</th><th>Target host IP</th><th>Host port</th></tr></thead><tbody>{plan.ports.map((p,i)=><tr key={i}><td>{p.key}</td><td>{p.original_host_ip||'*'}:{p.original_host_port||'auto'}</td><td><input aria-label={'Host IP for '+p.key} placeholder="All interfaces" value={p.host_ip} onChange={e=>editPort(i,{host_ip:e.target.value})} disabled={busy}/></td><td><input aria-label={'Host port for '+p.key} placeholder="Auto" value={p.host_port} onChange={e=>editPort(i,{host_port:e.target.value})} disabled={busy}/></td></tr>)}</tbody></table></div>}
        <p className="muted">Leave host port blank or enter 0 to let Docker choose an available port. The container port does not change.</p>
        <h3>Network and IP configuration</h3>
        {!plan.networks.length?<p className="muted">No explicit network attachment.</p>:<div className="table-wrap"><table><thead><tr><th>Source network</th><th>Destination network</th><th>Subnet(s)</th><th>IPv4</th><th>IPv6</th></tr></thead><tbody>{plan.networks.map((n,i)=><tr key={n.source}><td>{n.source}<small className="muted block">{n.driver} · {n.reuse?'Reuse restored network':n.create?'Create new':'Use existing'}</small></td><td><input aria-label={'Destination network '+n.source} value={n.name} onChange={e=>editNetwork(i,{name:e.target.value})} disabled={busy||n.reuse||['host','none','bridge'].includes(n.source)}/>{['macvlan','ipvlan'].includes(n.driver)&&<label>Parent<input value={n.parent} onChange={e=>editNetwork(i,{parent:e.target.value})} disabled={busy||!n.create}/></label>}</td><td>{n.subnets.join(', ')||'—'}</td><td><small className="muted block">Original: {n.original_ipv4||'—'}</small><input aria-label={'IPv4 for '+n.source} value={n.ipv4} placeholder="Auto" onChange={e=>editNetwork(i,{ipv4:e.target.value})} disabled={busy||['host','none','bridge'].includes(n.source)}/></td><td><small className="muted block">Original: {n.original_ipv6||'—'}</small><input aria-label={'IPv6 for '+n.source} value={n.ipv6} placeholder="Auto" onChange={e=>editNetwork(i,{ipv6:e.target.value})} disabled={busy||['host','none','bridge'].includes(n.source)}/></td></tr>)}</tbody></table></div>}
        <h3>Volumes and bind mounts</h3>
        {!plan.mounts.length?<p className="muted">No persistent or external mounts.</p>:<div className="table-wrap"><table><thead><tr><th>Source</th><th>Container destination</th><th>Storage mode</th><th>Target</th></tr></thead><tbody>{plan.mounts.map((m,i)=><tr key={m.key}><td>{m.original}</td><td>{m.destinations.join(', ')}</td><td>{m.kind==='external'?'External reference':m.type==='volume'?(m.reuse?'Reuse restored volume':'New local volume'):'Copy bind data'}</td><td>{m.editable?<input aria-label={'Target '+m.original} value={m.target} onChange={e=>editMount(i,{target:e.target.value})} disabled={busy}/>:m.target}</td></tr>)}</tbody></table></div>}
        {plan.errors.map((e,i)=><div className="alert" key={i}>{e}</div>)}
        {plan.warnings.map((w,i)=><p className="backup-warning" key={i}>{w}</p>)}
        <label className="confirm-row"><input type="checkbox" checked={plan.start} onChange={e=>edit({start:e.target.checked})} disabled={busy}/> Start restored container</label>
        <label className="confirm-row"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)} disabled={busy||!checked||plan.errors.length>0}/> I trust this archive and accept its configuration, host access and the destination changes shown above.</label>
        <div className="toolbar"><button type="button" disabled={busy} onClick={()=>void check()}>Check configuration</button><button className="primary" disabled={busy||blocked||!checked||!confirmed||plan.errors.length>0}>Restore container</button></div>
      </form>
    </section>}
      {rp?.source_files&&<ProjectFiles key={selected} id={selected} name={rp.name} disabled={busy||blocked} onExpired={onExpired}/>}
      {rp&&<section className="panel"><div className="section-heading"><h2>Project restore configuration</h2><span className={'badge '+(checked&&!rp.errors.length?'good':'warn')}>{checked&&!rp.errors.length?'Preflight passed':'Review required'}</span></div>
        <form className="backup-form" onSubmit={restoreProject}>
          <label>New project name<input required disabled={busy} value={rp.name} onChange={e=>change(p=>({...p,name:e.target.value}))}/></label>
          {rp.source_export&&(rp.source_files||rp.source_export.management_available)&&<RestoreLayoutOptions value={rp.source_export} hasSources={!!rp.source_files} busy={busy} onChange={source_export=>change(p=>({...p,source_export}))}/>}
          <h3>Shared networks</h3><div className="table-wrap"><table><thead><tr><th>Source network</th><th>Target network</th><th>Target subnets</th><th>Parent interface</th></tr></thead><tbody>{sharedNetworks.map(n=><tr key={n.source}><td>{n.source}<small className="block muted">{n.driver}</small></td><td><input aria-label={'Network '+n.source} disabled={busy||['bridge','host','none'].includes(n.source)} value={n.name} onChange={e=>network(n.source,'name',e.target.value)}/></td><td>{n.subnets.join(', ')||'Automatic'}</td><td>{['macvlan','ipvlan'].includes(n.driver)?<input disabled={busy} value={n.parent} onChange={e=>network(n.source,'parent',e.target.value)}/>: '—'}</td></tr>)}</tbody></table></div>
          <h3>Shared storage</h3><div className="table-wrap"><table><thead><tr><th>Original</th><th>Kind</th><th>Target</th></tr></thead><tbody>{sharedMounts.map(m=><tr key={m.key}><td>{m.original}</td><td>{m.type} / {m.kind}</td><td>{m.editable?<input disabled={busy} aria-label={'Target '+m.original} value={m.target} onChange={e=>mount(m.key,e.target.value)}/>:m.target}</td></tr>)}</tbody></table></div>
          <h3>Containers in startup order</h3>{rp.members.map(m=><details key={m.index} className="project-member" open><summary><strong>{m.service}</strong> · {m.original_name}</summary><div className="project-member-body"><p className="muted">Original image: {m.image}</p><label>Target image tag<input disabled={busy} required value={m.target_image} onChange={e=>member(m.index,p=>({...p,target_image:e.target.value}))}/></label><label>Container name<input disabled={busy} required value={m.name} onChange={e=>member(m.index,p=>({...p,name:e.target.value}))}/></label><label className="check-row"><input type="checkbox" checked={m.start} disabled={busy} onChange={e=>member(m.index,p=>({...p,start:e.target.checked}))}/>Start after restore</label>
            {m.dependencies.length>0&&<p className="muted">Depends on: {m.dependencies.map(d=>d.service+' ('+d.condition+')').join(', ')}</p>}
            {m.ports.length>0&&<div className="table-wrap"><table><thead><tr><th>Container port</th><th>Original binding</th><th>Host IP</th><th>Host port</th></tr></thead><tbody>{m.ports.map((p,i)=><tr key={i}><td>{p.key}</td><td>{p.original_host_ip||'*'}:{p.original_host_port||'auto'}</td><td><input disabled={busy} value={p.host_ip} aria-label={'Host IP '+m.name+' '+p.key} onChange={e=>member(m.index,x=>({...x,ports:x.ports.map((r,j)=>j===i?{...r,host_ip:e.target.value}:r)}))}/></td><td><input disabled={busy} placeholder="Auto" value={p.host_port} aria-label={'Host port '+m.name+' '+p.key} onChange={e=>member(m.index,x=>({...x,ports:x.ports.map((r,j)=>j===i?{...r,host_port:e.target.value}:r)}))}/></td></tr>)}</tbody></table></div>}
            {m.networks.length>0&&<div className="table-wrap"><table><thead><tr><th>Network</th><th>IPv4 (blank = auto)</th><th>IPv6 (blank = auto)</th></tr></thead><tbody>{m.networks.map((n,i)=><tr key={i}><td>{n.name}</td><td><input disabled={busy||['bridge','host','none'].includes(n.source)} value={n.ipv4} aria-label={'IPv4 '+m.name+' '+n.source} onChange={e=>member(m.index,x=>({...x,networks:x.networks.map((r,j)=>j===i?{...r,ipv4:e.target.value}:r)}))}/></td><td><input disabled={busy||['bridge','host','none'].includes(n.source)} value={n.ipv6} aria-label={'IPv6 '+m.name+' '+n.source} onChange={e=>member(m.index,x=>({...x,networks:x.networks.map((r,j)=>j===i?{...r,ipv6:e.target.value}:r)}))}/></td></tr>)}</tbody></table></div>}
            {messages(m.warnings,'warning')}{messages(m.errors,'error')}</div></details>)}
          {messages(rp.errors,'error')}{messages(rp.warnings,'warning')}
          <div className="toolbar"><button type="button" disabled={busy} onClick={()=>void checkProject()}>Check configuration</button></div>
          <label className="check-row"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)} disabled={!checked||!!rp.errors.length||busy}/>I trust this archive and confirm the new project configuration.</label><button className="primary" disabled={!confirmed||!checked||busy||blocked||!!rp.errors.length}>Restore project</button>
        </form></section>}
    <section className="panel"><div className="section-heading"><h2>Restore history</h2><span className="muted">Refreshes automatically</span></div>
      {!history.length?<div className="empty">No restore operations.</div>:<div className="backup-jobs">{history.map(j=>j.kind==='project'?<ProjectJob key={j.id} job={j} busy={busy||activeJob} onDelete={()=>removeHistory(j.id)}/>:<article className="backup-job" key={j.id}><div className="job-top"><div><strong>{j.name}</strong><small className="muted block">Single container · {new Date(j.created_at).toLocaleString()}</small></div><span className={'badge '+(j.status==='completed'?'good':j.status==='failed'?'failed':'warn')}>{j.status}</span></div><div className="job-stage"><span>{j.stage}</span><span>{j.progress}%</span></div><progress value={j.progress} max={100}/><RestoredSourceFiles job={j}/>{j.error&&<div className="alert">{j.error}</div>}{j.container_id&&<p>Container: <code>{j.container_id.slice(0,12)}</code> · {j.runtime_state||'created'}{j.health?' · '+j.health:''}</p>}{j.actual_ports&&Object.entries(j.actual_ports).map(([port,bindings])=><p key={port}>{port}: {bindings?.map(b=>(b.HostIp||'*')+':'+b.HostPort).join(', ')||'Not published'}</p>)}{j.runtime_networks&&Object.entries(j.runtime_networks).map(([net,n])=><p key={net}>{net}: {[n.ipv4,n.ipv6].filter(Boolean).join(' / ')||'—'}</p>)}<details><summary>Resources and warnings</summary><pre className="checksum">{JSON.stringify(j.resources,null,2)}</pre>{j.warnings?.map((w,i)=><p className="muted" key={i}>{w}</p>)}</details>{['completed','failed'].includes(j.status)&&<HistoryDelete disabled={busy||activeJob} onDelete={()=>removeHistory(j.id)}/>}</article>)}</div>}
    </section>
  </>;
}

function ProjectJob({job:j,busy,onDelete}:{job:RestoreJob;busy:boolean;onDelete:()=>void|Promise<void>}){return <article className="backup-job project-job"><div className="section-heading"><div><strong>{j.name}</strong><small className="muted block">Project (Compose) · {j.members?.length??0} containers · {new Date(j.created_at).toLocaleString()}</small></div><span className={'badge '+(j.status==='completed'?'good':j.status==='failed'?'warn':'neutral')}>{j.status}</span></div><p>{j.stage}</p><progress value={j.progress} max={100}/><RestoredSourceFiles job={j}/>{j.error&&<div className="alert">{j.error}</div>}<div className="table-wrap"><table><thead><tr><th>Container</th><th>State</th><th>Health</th><th>Ports / IPs</th></tr></thead><tbody>{j.members?.map(m=><tr key={m.index}><td>{m.name}</td><td>{m.state}</td><td>{m.health||'—'}</td><td>{Object.entries(m.ports||{}).flatMap(([key,v])=>(v||[]).map(b=>b.HostIp+':'+b.HostPort+' → '+key)).map((p,i)=><div key={i}>{p}</div>)}{Object.entries(m.networks||{}).map(([n,v])=><div key={n}>{n}: {[v.ipv4,v.ipv6].filter(Boolean).join(', ')||'—'}</div>)}</td></tr>)}</tbody></table></div><details><summary>Resources and warnings</summary><pre className="checksum">{JSON.stringify(j.resources,null,2)}</pre>{messages(j.warnings||[],'warning')}</details>{['completed','failed'].includes(j.status)&&<HistoryDelete disabled={busy} onDelete={onDelete}/>}</article>;}

function RestoreLayoutOptions({value,hasSources,busy,onChange}:{value:RestoreLayout;hasSources:boolean;busy:boolean;onChange:(value:RestoreLayout)=>void}){
  const modify=(patch:Partial<RestoreLayout>)=>onChange({...value,...patch,destination:null});
  return <div className="backup-summary">
    {hasSources&&<label className="check-row"><input type="checkbox" checked={value.enabled} disabled={busy} onChange={e=>modify({enabled:e.target.checked})}/>Restore original Compose source files</label>}
    {value.management_available&&<label className="check-row"><input type="checkbox" checked={!!value.management_enabled} disabled={busy} onChange={e=>modify({management_enabled:e.target.checked})}/>Generate Compose project for standard Docker Compose commands</label>}
    {(value.enabled||value.management_enabled)&&<><label>New project folder<input required maxLength={128} value={value.folder} disabled={busy} onChange={e=>modify({folder:e.target.value})}/></label>
    {value.destination&&<small>Destination: {value.destination}</small>}
    {value.management_enabled&&<small className="muted">Project: {value.management_project_name} · Run docker compose ps, stop, start or down in this folder. {value.enabled?'Original files are preserved in original-source/. ':''}Use up with --no-recreate --pull never --no-build.</small>}
    {value.enabled&&!value.management_available&&<small className="muted">Original sources only. Use a complete project restore for coordinated Compose management.</small>}</>}
  </div>;
}

function RestoredSourceFiles({job:j}:{job:RestoreJob}){
  const source=j.resources?.project_files as {status:string;directory?:string;original_directory?:string;file_count?:number;management_status?:string;management_file?:string;project_name?:string}|undefined;
  if(!source)return null;
  const isDefault=source.management_file?.endsWith('/compose.yaml');
  return <div className="backup-summary"><strong>Restored project directory · {source.status}</strong>{source.directory&&<code className="checksum">{source.directory}</code>}
    {source.file_count!==undefined&&<small>{source.file_count} original files</small>}
    {source.original_directory&&<><small>Original source files</small><code className="checksum">{source.original_directory}</code></>}
    {source.management_status&&<small>Compose management · {source.management_status}</small>}
    {source.management_file&&<><code className="checksum">{source.management_file}</code><small>Project: {source.project_name} · {isDefault?'Run docker compose commands from the restored directory.':'Use this file with --env-file /dev/null and the restored project name.'} Use --no-recreate for up.</small></>}
  </div>;
}
