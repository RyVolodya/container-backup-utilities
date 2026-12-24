import {useEffect,useId,useRef,useState,type FormEvent} from 'react';
import {ApiError} from './api';

export type ArchiveProgress={text:string;percent?:number;background?:boolean};
type Props={
  filename:string;
  required:boolean;
  action:string;
  onClose:()=>void;
  onExpired:()=>void;
  onSubmit:(password:string,progress:(value:ArchiveProgress)=>void,signal:AbortSignal)=>Promise<void>;
};

/** Native modal: keyboard focus stays inside, background is inert, and Escape cancels. */
export function ArchivePasswordDialog({filename,required,action,onClose,onExpired,onSubmit}:Props){
  const dialog=useRef<HTMLDialogElement>(null),input=useRef<HTMLInputElement>(null),running=useRef(false);
  const controller=useRef<AbortController|null>(null);
  const titleId=useId(),errorId=useId();
  const [password,setPassword]=useState(''),[error,setError]=useState(''),[busy,setBusy]=useState(false),[progress,setProgress]=useState<ArchiveProgress|null>(null);
  useEffect(()=>{
    const node=dialog.current;
    node?.showModal();
    input.current?.focus();
    return()=>{controller.current?.abort();node?.close();};
  },[]);
  const canClose=!busy||!!progress?.background;
  async function submit(e:FormEvent<HTMLFormElement>){
    e.preventDefault();
    if(running.current||(required&&!password))return;
    running.current=true;
    const c=new AbortController();controller.current=c;
    setError('');setBusy(true);setProgress({text:'Checking archive…'});
    try{
      await onSubmit(password,value=>{if(!c.signal.aborted)setProgress(value);},c.signal);
      if(!c.signal.aborted)onClose();
    }catch(e){
      if(c.signal.aborted)return;
      if(e instanceof ApiError&&e.status===401){onExpired();onClose();}
      else{
        setError(e instanceof Error?e.message:'Archive operation failed.');
        setPassword('');
      }
    }finally{
      if(!c.signal.aborted){running.current=false;setBusy(false);setProgress(null);}
    }
  }
  useEffect(()=>{if(!busy&&error)input.current?.focus();},[busy,error]);
  return <dialog ref={dialog} className="archive-password-dialog" aria-labelledby={titleId}
    onCancel={e=>{e.preventDefault();if(canClose)onClose();}}>
    <form onSubmit={submit}>
      <div className="section-heading"><h2 id={titleId}>Archive password</h2><button type="button" className="text-button dialog-close" aria-label="Close dialog" disabled={!canClose} onClick={onClose}>×</button></div>
      <p className="archive-dialog-filename">{filename}</p>
      <label>Password<input ref={input} type="password" autoComplete="off" maxLength={256} required={required}
        value={password} disabled={busy} placeholder="Original archive password"
        aria-invalid={!!error} aria-describedby={error?errorId:undefined}
        onChange={e=>{setPassword(e.target.value);setError('');}}/></label>
      {!required&&<small className="muted">Leave empty only for an unencrypted archive.</small>}
      {error&&<div id={errorId} className="alert" role="alert">{error}</div>}
      {progress&&<div className="archive-dialog-progress" role="status" aria-live="polite">
        <span>{progress.text}</span>{progress.percent!==undefined?<progress max={100} value={progress.percent}/>:<progress/>}
      </div>}
      <div className="toolbar dialog-actions">
        <button type="button" disabled={!canClose} onClick={onClose}>{progress?.background?'Run in background':'Cancel'}</button>
        <button className="primary" type="submit" disabled={busy||(required&&!password)}>{busy?'Please wait…':action}</button>
      </div>
    </form>
  </dialog>;
}
