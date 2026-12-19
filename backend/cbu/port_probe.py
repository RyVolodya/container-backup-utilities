"""Use a short-lived host-network helper to read bound TCP/UDP ports."""
import json
import socket
import ipaddress
from pathlib import Path

def collect():
    ports=set()
    for proto in ('tcp','udp'):
        for suffix in ('','6'):
            try:
                lines=Path('/proc/net/'+proto+suffix).read_text().splitlines()[1:]
            except OSError:
                continue
            for line in lines:
                parts=line.split()
                if len(parts)>3 and (proto=='udp' or parts[3]=='0A'):
                    port=int(parts[1].split(':')[1],16)
                    if port:
                        ports.add((proto,port))
    return sorted([list(x) for x in ports])

def unavailable_addresses(values):
    result=[]
    for value in values:
        try:
            addr=ipaddress.ip_address(value)
            with socket.socket(socket.AF_INET if addr.version==4 else socket.AF_INET6,socket.SOCK_STREAM) as sock:
                sock.bind((value,0))
        except (ValueError,OSError):
            result.append(value)
    return result


if __name__=='__main__':
    root=Path('/cbu-output')
    requested=json.loads((root/'ips.json').read_text())
    (root/'ports.json').write_text(json.dumps({'ports':collect(),'unavailable_ips':unavailable_addresses(requested)}))
