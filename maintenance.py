#!/usr/bin/env python3
"""Conservative Docker and log maintenance with a small, safe result record."""
import json
import datetime
import glob
import os
import re
import subprocess
import sys
import time

RESULT_DIR = '/var/lib/vps-monitor-maintenance'


def run(args, timeout=1200):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('%s exited %d' % (args[0], result.returncode))
    return result.stdout


def human_bytes(value):
    size = float(value)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if size < 1000 or unit == 'TB':
            return ('%.1f %s' % (size, unit)) if size < 10 and unit != 'B' else ('%d %s' % (round(size), unit))
        size /= 1000


def reclaimed(output):
    match = re.search(r'(?:Total reclaimed space|Total):\s*([\d.]+)\s*([kMGT]?B)', output, re.I)
    if not match:
        return 0
    units = {'b': 1, 'kb': 1000, 'mb': 1000000, 'gb': 1000000000, 'tb': 1000000000000}
    return int(float(match.group(1)) * units[match.group(2).lower()])


def journal_size():
    result = subprocess.run(['du', '-s', '-B1', '/var/log/journal'], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, universal_newlines=True)
    return int(result.stdout.split()[0]) if result.returncode == 0 else 0


def container_log_size():
    total = 0
    for path in glob.glob('/var/lib/docker/containers/*/*-json.log*'):
        try:
            total += os.path.getsize(path)
        except OSError:
            pass
    return total


def docker_cleanup():
    cache = reclaimed(run(['docker', 'builder', 'prune', '--force', '--filter', 'until=24h']))
    cutoff = (datetime.datetime.utcnow() - datetime.timedelta(hours=24)).strftime('%Y-%m-%dT%H:%M:%SZ')
    images = reclaimed(run(['docker', 'image', 'prune', '--force', '--filter', 'until=' + cutoff]))
    return '清理超过 24 小时的构建缓存与悬空镜像：缓存释放 %s；镜像释放 %s；保留容器、卷和已标记镜像' % (human_bytes(cache), human_bytes(images))


def logs_cleanup():
    run(['/usr/sbin/logrotate', '/etc/logrotate.conf'], timeout=300)
    before = journal_size()
    run(['journalctl', '--rotate', '--vacuum-time=30d', '--vacuum-size=1G'], timeout=300)
    after = journal_size()
    return '系统日志轮转完成；journal 释放 %s，现占 %s；Docker 容器日志占 %s' % (
        human_bytes(max(0, before - after)), human_bytes(after), human_bytes(container_log_size()))


def write_result(mode, status, detail, started_at):
    os.makedirs(RESULT_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(RESULT_DIR, mode + '.json')
    temporary = path + '.tmp'
    with open(temporary, 'w') as f:
        json.dump({'startedAt': started_at, 'finishedAt': time.time(), 'status': status,
                   'detail': detail[:180]}, f, ensure_ascii=False)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    print(detail, flush=True)


if __name__ == '__main__':
    mode = sys.argv[1] if len(sys.argv) == 2 else ''
    if mode not in ('docker', 'logs'):
        sys.exit('usage: maintenance.py docker|logs')
    started_at = time.time()
    try:
        detail = docker_cleanup() if mode == 'docker' else logs_cleanup()
        write_result(mode, 'success', detail, started_at)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        write_result(mode, 'failed', '%s 清理失败：%s' % (mode, str(error)), started_at)
        sys.exit(1)
