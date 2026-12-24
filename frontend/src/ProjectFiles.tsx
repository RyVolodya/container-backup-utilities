import {useEffect,useState} from 'react';
import {api,ApiError} from './api';

type FileInfo={path:string;size:number;editable:boolean};
type SourceInfo={files:FileInfo[];compose_files:string[];destination:string};
export function ProjectFiles({id,name,disabled,onExpired}:{id:string;name:string;disabled:boolean;onExpired:()=>void}){
  const [data,setData]=useState<SourceInfo|null>(null),[folder,setFolder]=useState(name),[selected,setSelected]=useState(''),[content,setContent]=useState(''),[edits,setEdits]=useState<Record<string,string>>({}),[error,setError]=useState(''),[result,setResult]=useState(''),[busy,setBusy]=useState(false),[confirmed,setConfirmed]=useState(false);
  const base='/projects/imports/'+id+'/files';
  function fail(e:unknown){if(e instanceof ApiError&&e.status===401)onExpired();else setError(e instanceof Error?e.message:'Project file operation failed.');}
  useEffect(()=>{const abort=new AbortController();api<SourceInfo>(base,undefined,abort.signal).then(setData).catch(e=>{if(!abort.signal.aborted)fail(e);});return()=>abort.abort();},[id]);
  function select(path:string){setError('');setSelected(path);setContent(edits[path]??'');}
  async function save(){setError('');setResult('');setBusy(true);try{
    const r=await api<{folder:string;files:number}>(base+'/export',{folder,edits,confirmed});setResult(r.files+' files restored to '+r.folder);setConfirmed(false);setEdits({});setContent('');setSelected('');
  }catch(e){fail(e);}finally{setBusy(false);}}
  return <section className="panel"><h2>Compose project files</h2>
    <p className="muted">Restore the original files unchanged to a new folder. For security, original contents (including .env and Compose YAML) are never sent to the browser. You may optionally supply a complete replacement for a text file. Replacements affect exported files only, not the Docker runtime restore.</p>
    {error&&<div className="alert" role="alert">{error}</div>}
    {!data?<p className="muted">Loading original source files…</p>:<div className="backup-form">
      <p>{data.files.length} files · Original Compose: {data.compose_files.join(', ')}</p>
      <details><summary>Source file list</summary><ul>{data.files.map(f=><li key={f.path}>{f.path} · {f.size} bytes</li>)}</ul></details>
      <label>Replace a text file (optional)<select value={selected} disabled={busy||disabled} onChange={e=>select(e.target.value)}><option value="">Keep original files</option>{data.files.filter(f=>f.editable).map(f=><option key={f.path} value={f.path}>{f.path}{Object.hasOwn(edits,f.path)?' · replacement staged':''}</option>)}</select></label>
      {selected&&<><p className="backup-warning">Enter the entire replacement file. The original contents are hidden; staging an empty replacement will clear this file on export.</p><label>New contents<textarea rows={12} value={content} disabled={busy||disabled} autoComplete="off" spellCheck={false} onChange={e=>{setContent(e.target.value);setConfirmed(false);}}/></label><div className="toolbar"><button disabled={busy||disabled} onClick={()=>{setEdits(old=>({...old,[selected]:content}));setConfirmed(false);setSelected('');setContent('');}}>Stage replacement</button><button disabled={busy||disabled} onClick={()=>{setEdits(old=>{const next={...old};delete next[selected];return next;});setSelected('');setContent('');setConfirmed(false);}}>Keep original</button></div></>}
      {Object.keys(edits).length>0&&<p className="muted">Staged replacements: {Object.keys(edits).join(', ')}</p>}
      <label>New folder under {data.destination}<input value={folder} disabled={busy||disabled} onChange={e=>{setFolder(e.target.value);setConfirmed(false);}} maxLength={128}/></label>
      <label className="check-row"><input type="checkbox" checked={confirmed} disabled={busy||disabled} onChange={e=>setConfirmed(e.target.checked)}/>I understand these restored files may contain passwords and must be protected.</label>
      <button className="primary" disabled={!folder||!confirmed||busy||disabled||!!selected} onClick={()=>void save()}>Restore source files</button>
      {result&&<div className="backup-summary">{result}</div>}
    </div>}
  </section>;
}
