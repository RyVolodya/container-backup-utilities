import {formatSize} from './Backups';
import type {Dashboard,BackupList} from './api';

type Tone='running'|'stopped'|'error'|'other'|'used'|'free';
type Segment={label:string;value:number;tone:Tone;detail?:string};

function Donut({label,segments,format=String,storage=false}:{label:string;segments:Segment[];format?:(number:number)=>string;storage?:boolean}){
  const total=segments.reduce((sum,s)=>sum+s.value,0);
  let offset=0;
  return <div className="donut-chart">
    <div className={'donut-figure'+(storage?' donut-storage':'')}>
      <svg viewBox="0 0 120 120" className="donut-svg" aria-hidden="true">
        <circle className="donut-track" cx="60" cy="60" r="48" strokeWidth="15" fill="none"/>
        {segments.map(s=>{
          if(!s.value||!total)return null;
          const percent=100*s.value/total;
          const dashOffset=-offset;
          offset+=percent;
          return <circle key={s.tone} className={'donut-segment chart-'+s.tone} cx="60" cy="60" r="48" strokeWidth="15" fill="none"
            pathLength="100" strokeDasharray={percent+' '+Math.max(0,100-percent)} strokeDashoffset={dashOffset} transform="rotate(-90 60 60)">
            <title>{`${s.label}: ${format(s.value)} (${percent.toFixed(1)}%)`}</title>
          </circle>;
        })}
      </svg>
      <div className="donut-center">
        <strong>{format(total)}</strong>
        <small>Total</small>
      </div>
    </div>
    <ul className="donut-legend" aria-label={label}>
      {segments.map(s=><li key={s.tone}><span className={'donut-swatch chart-'+s.tone} aria-hidden="true"/><span title={s.detail}>{s.label}</span><strong>{format(s.value)}</strong>{total>0&&<small>{(100*s.value/total).toFixed(1)}%</small>}</li>)}
    </ul>
  </div>;
}

export function ContainerStatesChart({states}:{states:Dashboard['container_states']}){
  const segments:Segment[]=[
    {label:'Running',value:states.running,tone:'running',detail:'Running containers that are not reported unhealthy.'},
    {label:'Stopped',value:states.stopped,tone:'stopped',detail:'Created or exited normally, including graceful SIGTERM (143).'},
    {label:'Error',value:states.error,tone:'error',detail:'Dead, restarting, unhealthy, or abnormal exit code.'},
  ];
  if(states.other>0)segments.push({label:'Other / paused',value:states.other,tone:'other',detail:'Paused, transitional or unknown Docker state.'});
  return <Donut label="Container status distribution" segments={segments}/>;
}

export function BackupStorageChart({backups}:{backups:BackupList}){
  const total=Math.max(0,backups.storage.total);
  const free=Math.max(0,Math.min(total,backups.storage.free));
  const used=total-free;
  return <>
    <Donut label="Backup filesystem capacity" segments={[{label:'Used',value:used,tone:'used'},{label:'Free',value:free,tone:'free'}]} format={formatSize} storage/>
    <div className="donut-footnote">
      <span>Backup archives: <strong>{formatSize(backups.storage.used)}</strong></span>
      <span className="muted">{backups.items.filter(j=>j.status==='completed').length} completed · Filesystem usage includes other files and reserved space.</span>
    </div>
  </>;
}
