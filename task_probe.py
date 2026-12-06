#!/usr/bin/env python3
"""Read local schedules and execution metadata; never export cron commands or logs."""
import glob
import hashlib
import json
import os
import pwd
import re
import subprocess
import time

OUTPUT = '/run/vps-monitor-agent/tasks.json'
TIMER_RE = re.compile(r'(\S+\.timer)\s+(\S+\.service)\s*$')
CRON_CMD_RE = re.compile(r'\bCMD \((.*)\)')
SYSTEM_CRON = {'0hourly', 'raid-check', 'update-motd', 'certbot', 'e2scrub_all', 'sysstat'}
ALIASES = {'@hourly': '0 * * * *', '@daily': '0 0 * * *', '@midnight': '0 0 * * *',
           '@weekly': '0 0 * * 0', '@monthly': '0 0 1 * *', '@yearly': '0 0 1 1 *', '@annually': '0 0 1 1 *'}


def run(args, timeout=6):
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True, timeout=timeout)
        return p.stdout if p.returncode == 0 else ''
    except (OSError, subprocess.TimeoutExpired):
        return ''


def properties(unit, names):
    result = run(['systemctl', 'show', unit, '--no-pager'] + ['-p' + name for name in names])
    return dict(line.split('=', 1) for line in result.splitlines() if '=' in line)


def epoch(value):
    if not value or value in ('n/a', '0', '0us'):
        return None
    raw = run(['date', '-d', value, '+%s'], timeout=2).strip()
    try:
        return int(raw)
    except ValueError:
        return None


def timer_schedule(unit):
    raw = run(['systemctl', 'cat', unit, '--no-pager'])
    values = []
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith(('OnCalendar=', 'OnBootSec=', 'OnUnitActiveSec=', 'OnUnitInactiveSec=')):
            values.append(line.split('=', 1)[1][:80])
    return ', '.join(values[:3])[:120] or 'systemd timer'


def maintenance_result(service):
    backup = service in ('vps-backup@amd1.service', 'vps-backup@amd2.service')
    if not backup and service not in ('vps-maintenance@docker.service', 'vps-maintenance@logs.service'):
        return None
    mode = 'docker' if '@docker' in service else 'logs'
    path = '/var/lib/vps-backup/result.json' if backup else '/var/lib/vps-monitor-maintenance/' + mode + '.json'
    try:
        with open(path) as f:
            result = json.load(f)
        if result.get('status') in ('success', 'failed') and isinstance(result.get('finishedAt'), (int, float)):
            return result
    except (OSError, ValueError, TypeError):
        pass
    return None


def systemd_tasks():
    tasks = []
    raw = run(['systemctl', 'list-timers', '--all', '--no-legend', '--no-pager'], timeout=10)
    for line in raw.splitlines():
        match = TIMER_RE.search(line)
        if not match:
            continue
        timer, service = match.groups()
        if timer == 'vps-monitor-tasks.timer':
            continue
        columns = re.split(r'\s{2,}', line.strip())
        t = properties(timer, ['Unit', 'ActiveState', 'UnitFileState', 'FragmentPath',
                               'NextElapseUSecRealtime', 'LastTriggerUSec'])
        s = properties(service, ['Result', 'ExecMainStatus', 'ActiveState',
                                 'ExecMainStartTimestamp', 'ExecMainStartTimestampMonotonic',
                                 'ExecMainExitTimestampMonotonic'])
        last_run = epoch(s.get('ExecMainStartTimestamp')) or epoch(t.get('LastTriggerUSec'))
        next_run = epoch(t.get('NextElapseUSecRealtime')) or epoch(columns[0] if len(columns) >= 5 else '')
        status = 'never' if not last_run else 'success'
        if t.get('ActiveState') != 'active':
            status = 'inactive'
        elif s.get('ActiveState') in ('active', 'activating'):
            status = 'running'
        elif last_run and s.get('Result') not in ('success', ''):
            status = 'failed'
        start_mono = int(s.get('ExecMainStartTimestampMonotonic') or 0)
        exit_mono = int(s.get('ExecMainExitTimestampMonotonic') or 0)
        duration = round((exit_mono - start_mono) / 1000000.0, 1) if exit_mono > start_mono > 0 else None
        detail = ''
        result = maintenance_result(service)
        if result:
            finished = result['finishedAt']
            started = result.get('startedAt', finished)
            if not isinstance(started, (int, float)) or not 0 < started <= finished:
                started = finished
            last_run = int(started)
            duration = round(finished - started, 1)
            status = result['status']
            detail = str(result.get('detail', ''))[:180]
            exit_code = 0 if status == 'success' else 1
        else:
            exit_code = int(s['ExecMainStatus']) if s.get('ExecMainStatus', '').isdigit() and last_run else None
        triggered = epoch(t.get('LastTriggerUSec'))
        tracked = service in ('vps-maintenance@docker.service', 'vps-maintenance@logs.service',
                              'vps-backup@amd1.service', 'vps-backup@amd2.service')
        if tracked and triggered and (not result or triggered > result['finishedAt'] + 5):
            status = 'running' if time.time() - triggered < 1200 else 'failed'
            last_run = triggered
            detail = '定时器已触发，尚未收到本次执行结果'
            exit_code = None
        fragment = t.get('FragmentPath', '')
        tasks.append({'id': timer, 'name': timer[:-6], 'kind': 'systemd',
                      'category': 'custom' if fragment.startswith('/etc/systemd/system/') else 'system',
                      'schedule': timer_schedule(timer), 'status': status,
                      'lastRun': last_run, 'nextRun': next_run, 'duration': duration,
                      'exitCode': exit_code,
                      'source': service, 'owner': 'systemd', 'detail': detail})
    return tasks


def cron_field(value, lo, hi, names=None):
    names = names or {}
    allowed = set()
    for part in value.lower().split(','):
        if '/' in part:
            base, step = part.split('/', 1)
            if not step.isdigit() or int(step) < 1:
                return None
            step = int(step)
        else:
            base, step = part, 1
        if base == '*':
            first, last = lo, hi
        elif '-' in base:
            left, right = base.split('-', 1)
            first, last = names.get(left, left), names.get(right, right)
        else:
            first = names.get(base, base)
            last = hi if step > 1 else first
        try:
            first, last = int(first), int(last)
        except ValueError:
            return None
        if first < lo or last > hi or first > last:
            return None
        allowed.update(range(first, last + 1, step))
    return allowed


def next_cron(schedule, now=None):
    schedule = ALIASES.get(schedule, schedule)
    fields = schedule.split()
    if len(fields) != 5:
        return None
    month_names = dict((m, i + 1) for i, m in enumerate(('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')))
    day_names = dict((d, i) for i, d in enumerate(('sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat')))
    sets = [cron_field(fields[0], 0, 59), cron_field(fields[1], 0, 23),
            cron_field(fields[2], 1, 31), cron_field(fields[3], 1, 12, month_names),
            cron_field(fields[4], 0, 7, day_names)]
    if any(x is None for x in sets):
        return None
    sets[4] = set(0 if x == 7 else x for x in sets[4])
    start = (int(now if now is not None else time.time()) // 60 + 1) * 60
    for stamp in range(start, start + 366 * 86400, 60):
        local = time.localtime(stamp)
        if local.tm_min not in sets[0] or local.tm_hour not in sets[1] or local.tm_mon not in sets[3]:
            continue
        dom = local.tm_mday in sets[2]
        dow = (local.tm_wday + 1) % 7 in sets[4]
        day_ok = (dom or dow) if not fields[2].startswith('*') and not fields[4].startswith('*') else (dom and dow)
        if day_ok:
            return stamp
    return None


def cron_events():
    raw = run(['journalctl', '-u', 'cron', '-u', 'crond', '--since', '8 days ago',
               '-n', '3000', '--no-pager', '-o', 'json'], timeout=15)
    events = {}
    for line in raw.splitlines():
        try:
            row = json.loads(line)
            match = CRON_CMD_RE.search(row.get('MESSAGE', ''))
            if match:
                events[match.group(1)] = int(row['__REALTIME_TIMESTAMP']) / 1000000.0
        except (ValueError, KeyError, TypeError):
            pass
    return events


def cron_tasks():
    tasks = []
    sources = [('/etc/crontab', None)]
    sources += [(p, None) for p in sorted(glob.glob('/etc/cron.d/*')) if os.path.isfile(p)]
    sources += [(p, os.path.basename(p)) for p in sorted(glob.glob('/var/spool/cron/*')) if os.path.isfile(p)]
    sources += [(p, os.path.basename(p)) for p in sorted(glob.glob('/var/spool/cron/crontabs/*')) if os.path.isfile(p)]
    events = cron_events()
    for path, spool_owner in sources:
        try:
            with open(path) as f:
                lines = f.readlines()
        except (OSError, UnicodeError):
            continue
        count = 0
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith('#') or re.match(r'^[A-Za-z_][A-Za-z_0-9]*=', line):
                continue
            if line.startswith('@'):
                parts = line.split(None, 2 if spool_owner is None else 1)
                needed = 3 if spool_owner is None else 2
                if len(parts) < needed:
                    continue
                schedule, owner, command = (parts[0], parts[1], parts[2]) if spool_owner is None else (parts[0], spool_owner, parts[1])
            else:
                parts = line.split(None, 6 if spool_owner is None else 5)
                needed = 7 if spool_owner is None else 6
                if len(parts) < needed:
                    continue
                schedule = ' '.join(parts[:5])
                owner, command = (parts[5], parts[6]) if spool_owner is None else (spool_owner, parts[5])
            count += 1
            source = ('用户 crontab' if spool_owner else os.path.basename(path))
            task_id = hashlib.sha256((path + '\n' + owner + '\n' + schedule + '\n' + command).encode()).hexdigest()[:20]
            last = events.get(command)
            tasks.append({'id': 'cron-' + task_id, 'name': source + ' #' + str(count), 'kind': 'cron',
                          'category': 'custom' if spool_owner or (path != '/etc/crontab' and os.path.basename(path) not in SYSTEM_CRON) else 'system',
                          'schedule': schedule[:120], 'status': 'triggered' if last else 'never',
                          'lastRun': last, 'nextRun': next_cron(schedule), 'duration': None,
                          'exitCode': None, 'source': source[:120], 'owner': owner[:60], 'detail': ''})
    return tasks


def main():
    tasks = systemd_tasks() + cron_tasks()
    tasks.sort(key=lambda task: (task['category'] != 'custom', task['kind'], task['name']))
    data = json.dumps({'collectedAt': time.time(), 'tasks': tasks}, ensure_ascii=False).encode()
    if len(data) > 64000:
        raise ValueError('task snapshot too large')
    directory = os.path.dirname(OUTPUT)
    if not os.path.isdir(directory):
        os.makedirs(directory, 0o755)
    temporary = OUTPUT + '.tmp'
    with open(temporary, 'wb') as f:
        f.write(data)
    account = pwd.getpwnam('vpsmonitor')
    os.chown(temporary, account.pw_uid, account.pw_gid)
    os.chmod(temporary, 0o600)
    os.replace(temporary, OUTPUT)
    print('collected %d timer/cron tasks' % len(tasks), flush=True)


if __name__ == '__main__':
    main()
