export class ApiError extends Error { constructor(public status:number, message:string){super(message);} }
export async function api<T>(path:string, body?:unknown, signal?:AbortSignal):Promise<T>{
  const res=await fetch('/api'+path,{credentials:'same-origin',signal,...(body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-CBU-Request':'1'},body:JSON.stringify(body)})});
  let data; try{data=await res.json();}catch{throw new ApiError(res.status,'Invalid server response.');}
  if(!res.ok) throw new ApiError(res.status,typeof data.detail==='string'?data.detail:`Request failed (${res.status}).`);
  return data as T;
}
export interface User {username:string;role:string}
export interface Port {IP?:string;PrivatePort:number;PublicPort?:number;Type:string}
export interface Container {id:string;name:string;image:string;state:string;status:string;created:number;stack?:string;ports:Port[];networks:{name:string;ipv4:string;ipv6:string}[];mount_count:number}
export interface Network {id:string;name:string;driver:string;scope:string;ipv6:boolean;internal:boolean;attachable:boolean;ipam:{Subnet?:string;Gateway?:string;IPRange?:string}[];created?:string;stack?:string}
export interface Volume {name:string;driver:string;scope:string;mountpoint:string;created?:string;stack?:string;containers:string[]}
export interface Dashboard {version:string;docker:Record<string,string|number|null>;counts:Record<string,number>;states:Record<string,number>;container_states:{running:number;stopped:number;error:number;other:number};warnings:string[];backups:BackupList}
export interface Detail extends Record<string,unknown>{name:string;state:string;env_names:string[];label_names:string[];networks:Record<string,unknown>[];mounts:Record<string,unknown>[];port_bindings:Record<string,unknown>;active_ports:Record<string,unknown>}
export type BackupMode='consistent'|'live';
export interface BackupJob {id:string;encrypted?:boolean;source_files_included?:boolean;kind?:'project'|'container';member_count?:number;container_id:string;container_name:string;mode:BackupMode;status:'queued'|'running'|'completed'|'failed';progress:number;stage:string;failed_stage?:string;created_at:string;finished_at?:string;filename:string;size?:number;sha256?:string;error?:string;warnings:string[];recovery_needed:boolean;schedule_id?:string;schedule_run_id?:string;scheduled_for?:string;remote_storage_id?:string;remote_status?:string;remote_phase?:string;remote_progress?:number;remote_bytes?:number;remote_speed?:number;remote_error?:string;remote_warning?:string;remote_finished_at?:string}
export interface BackupList {items:BackupJob[];storage:{used:number;free:number;total:number}}
export interface BackupPlan {source_files?:ProjectSourcePreview|null;id:string;name:string;running:boolean;mounts:{type:string;source:string;destination:string;external:boolean}[];warnings:string[];consistent_available:boolean;free_bytes:number}
export interface RestoreImport {id:string;encrypted?:boolean;password_check_available?:boolean;kind?:'project'|'container';member_count?:number;filename:string;container_name:string;created_at:string;backup_created_at:string;version:string;mode:string;archive_sha256:string;size:number}
export interface RestorePort {key:string;index:number;original_host_ip:string;original_host_port:string;host_ip:string;host_port:string}
export interface RestoreNetwork {source:string;name:string;driver:string;create:boolean;reuse:boolean;ipv4:string;ipv6:string;original_ipv4:string;original_ipv6:string;subnets:string[];parent:string}
export interface RestoreMount {key:string;type:string;kind:string;original:string;destinations:string[];target:string;editable:boolean;reuse:boolean}
export interface RestoreLayout {enabled:boolean;folder:string;destination:string|null;management_available?:boolean;management_enabled?:boolean;management_project_name?:string|null}
export interface RestorePlan {source_files?:{file_count:number;compose_files:string[]}|null;source_export?:RestoreLayout|null;id:string;name:string;original_name:string;image:string;target_image:string;original_stack:string;stack_name:string;service:string;join_stack:boolean;join_requires_confirmation:boolean;allow_unverified_stack:boolean;stack_candidates:string[];start:boolean;ports:RestorePort[];networks:RestoreNetwork[];mounts:RestoreMount[];warnings:string[];errors:string[]}
export interface RestoreJob {id:string;kind?:'project'|'container';members?:ProjectRuntimeMember[];import_id:string;name:string;status:'queued'|'running'|'completed'|'failed';stage:string;progress:number;created_at:string;error?:string;warnings:string[];resources:Record<string,unknown>;container_id?:string;runtime_state?:string;health?:string;actual_ports?:Record<string,{HostIp:string;HostPort:string}[]|null>;runtime_networks?:Record<string,{ipv4:string;ipv6:string}>}
export interface RestoreList {imports:RestoreImport[];jobs:RestoreJob[]}
export interface ProjectInfo {name:string;managed:boolean;members:{id:string;name:string;service:string;state:string;image:string}[]}
export interface ProjectSourcePreview {method?:'isolated-helper';available:boolean;directory:string|null;compose_files:string[];files:{path:string;kind:string;size:number}[];total_bytes:number;skipped:number;warning:string|null}
export interface ProjectBackupPlan {source_files?:ProjectSourcePreview;name:string;members:{id:string;name:string;service:string;running:boolean}[];startup_order:string[];errors:string[];warnings:string[];free_bytes:number}
export interface ProjectMemberPlan extends RestorePlan {index:number;service:string;dependencies:{index:number;service:string;condition:string;required:boolean}[]}
export interface ProjectPlan {source_export?:RestoreLayout;id:string;source_files?:{file_count:number;compose_files:string[]}|null;kind:'project';name:string;original_name:string;members:ProjectMemberPlan[];warnings:string[];errors:string[]}
export interface ProjectRuntimeMember {index:number;name:string;service:string;state:string;id?:string;health?:string;exit_code?:number;ports?:Record<string,{HostIp:string;HostPort:string}[]|null>;networks?:Record<string,{ipv4:string;ipv6:string}>}
