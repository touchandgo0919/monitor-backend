#!/usr/bin/env python3
import json
import os
import platform
import time
import urllib.request

URL = os.environ['MONITOR_URL']
NODE = os.environ['MONITOR_NODE']
TOKEN = os.environ['MONITOR_TOKEN']

def os_name():
    try:
        vals = {}
        with open('/etc/os-release') as f:
            for line in f:
                if '=' in line:
                    key, value = line.strip().split('=', 1)
                    vals[key] = value.strip('"')
        return vals.get('PRETTY_NAME', platform.system())
    except OSError:
        return platform.system()

def cpu_ticks():
    with open('/proc/stat') as f:
        vals = [int(x) for x in f.readline().split()[1:]]
    return sum(vals), vals[3] + (vals[4] if len(vals) > 4 else 0)

def memory():
    with open('/proc/meminfo') as f:
        vals = {k: int(v.split()[0]) * 1024 for k, v in (line.split(':', 1) for line in f)}
    total = vals['MemTotal']
    return 100 * (total - vals.get('MemAvailable', vals['MemFree'])) / total, total

def default_interface():
    try:
        with open('/proc/net/route') as f:
            for line in f.readlines()[1:]:
                fields = line.split()
                if fields[1] == '00000000' and int(fields[3], 16) & 1:
                    return fields[0]
    except OSError:
        pass
    return None

def network(iface):
    with open('/proc/net/dev') as f:
        for line in f:
            if ':' in line:
                name, values = line.split(':', 1)
                if name.strip() == iface:
                    fields = values.split()
                    return int(fields[8]), int(fields[0])
    return 0, 0

def sample(prev):
    now = time.monotonic()
    ticks = cpu_ticks()
    iface = default_interface()
    net = network(iface)
    mem_pct, mem_total = memory()
    disk = os.statvfs('/')
    disk_total = disk.f_blocks * disk.f_frsize
    disk_used = (disk.f_blocks - disk.f_bfree) * disk.f_frsize
    with open('/proc/uptime') as f:
        uptime = float(f.read().split()[0])
    elapsed = now - prev[0] if prev else 1
    cpu = 100 * ((ticks[0] - prev[1][0]) - (ticks[1] - prev[1][1])) / max(1, ticks[0] - prev[1][0]) if prev else 0
    upload = max(0, (net[0] - prev[2][0]) / elapsed) if prev else 0
    download = max(0, (net[1] - prev[2][1]) / elapsed) if prev else 0
    data = dict(cpu=round(max(0, min(cpu, 100)), 1), memory=round(mem_pct, 1), memoryTotal=mem_total,
                disk=round(100 * disk_used / disk_total, 1), diskTotal=disk_total, upload=round(upload),
                download=round(download), uptime=round(uptime), os=os_name(), arch=platform.machine(), cores=os.cpu_count() or 1)
    return data, (now, ticks, net)

def send(data):
    req = urllib.request.Request(URL, data=json.dumps(data).encode(), headers={
        'Content-Type': 'application/json', 'Authorization': 'Bearer ' + TOKEN, 'X-Node-Id': NODE}, method='POST')
    with urllib.request.urlopen(req, timeout=8) as res:
        if res.status != 200:
            raise RuntimeError('HTTP %s' % res.status)

def task_snapshot():
    try:
        with open('/run/vps-monitor-agent/tasks.json') as f:
            data = json.load(f)
        if time.time() - data['collectedAt'] < 600 and isinstance(data['tasks'], list):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None

if __name__ == '__main__':
    previous = None
    last_tasks = 0
    while True:
        try:
            data, previous = sample(previous)
            if time.monotonic() - last_tasks > 60:
                snapshot = task_snapshot()
                if snapshot:
                    data['taskSnapshot'] = snapshot
            send(data)
            if 'taskSnapshot' in data:
                last_tasks = time.monotonic()
        except Exception as exc:
            print('%s: %s' % (type(exc).__name__, exc), flush=True)
        time.sleep(10)
