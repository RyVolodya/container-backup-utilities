import {useState} from 'react';

export function HistoryDelete({onDelete,disabled=false,message='Delete this history entry? Associated data and archives will be kept.'}:{onDelete:()=>void|Promise<void>;disabled?:boolean;message?:string}){
  const [confirm,setConfirm]=useState(false);
  return <div className="job-actions history-action">
    {confirm?<><small className="muted">{message}</small><button type="button" className="danger-button" disabled={disabled} onClick={()=>{setConfirm(false);void onDelete();}}>Confirm delete</button><button type="button" onClick={()=>setConfirm(false)}>Cancel</button></>:<button type="button" disabled={disabled} onClick={()=>setConfirm(true)}>Delete history</button>}
  </div>;
}
