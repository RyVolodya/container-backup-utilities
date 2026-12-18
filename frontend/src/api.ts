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
export interface Dashboard {version:string;docker:Record<string,string|number|null>;counts:Record<string,number>;states:Record<string,number>;recent:Container[];warnings:string[]}
export interface Detail extends Record<string,unknown>{name:string;state:string;env_names:string[];label_names:string[];networks:Record<string,unknown>[];mounts:Record<string,unknown>[];port_bindings:Record<string,unknown>;active_ports:Record<string,unknown>}
