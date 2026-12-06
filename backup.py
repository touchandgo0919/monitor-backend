#!/usr/bin/env python3
"""Create encrypted, application-consistent Oracle VPS backups.

Only a public age recipient lives on the VPS. The private identity must be kept
outside Oracle. Optional R2 settings are read from root-only files under
/etc/vps-backup; a missing remote is reported as an incomplete backup.
"""

import datetime
from contextlib import closing
import gzip
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time


STATE = Path('/var/lib/vps-backup')
ARCHIVES = STATE / 'archives'
RESULT = STATE / 'result.json'
RECIPIENT = Path('/etc/vps-backup/recipient.txt')
RCLONE_CONFIG = Path('/etc/vps-backup/rclone.conf')
TARGET = Path('/etc/vps-backup/target.json')
MAX_LOCAL_ARCHIVES = 7
MAX_REMOTE_BYTES = 2_000_000_000
MAX_ARCHIVE_BYTES = 250_000_000


class BackupError(Exception):
    pass


def command(args, label, timeout=900):
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BackupError('%s 未完成：%s' % (label, type(error).__name__)) from error
    if result.returncode:
        raise BackupError('%s 失败，退出码 %d' % (label, result.returncode))
    return result.stdout


def destination(root, name):
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def copy_file(root, source, name=None, required=False):
    path = Path(source)
    if not path.is_file():
        if required:
            raise BackupError('%s 不存在' % source)
        return
    shutil.copy2(path, destination(root, name or ('files' + str(path))))


def copy_tree(root, source, required=False):
    path = Path(source)
    if not path.is_dir():
        if required:
            raise BackupError('%s 不存在' % source)
        return
    target = root / ('files' + str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(path, target, symlinks=True)


def sqlite_snapshot(root, source):
    path = Path(source)
    if not path.is_file():
        raise BackupError('%s 不存在' % source)
    target = destination(root, 'databases' + str(path))
    try:
        with closing(sqlite3.connect('file:%s?mode=ro' % path, uri=True, timeout=30)) as src:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
                if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise BackupError('%s 完整性检查失败' % source)
                dst.commit()
    except sqlite3.Error as error:
        raise BackupError('%s SQLite 快照失败：%s' % (source, type(error).__name__)) from error


def postgres_dump(root, container):
    target = destination(root, 'databases/%s.sql.gz' % container)
    args = ['docker', 'exec', '-u', 'postgres', container, 'sh', '-c',
            'exec pg_dumpall -U "$POSTGRES_USER" -l "$POSTGRES_DB"']
    try:
        with target.open('wb') as file, gzip.GzipFile(fileobj=file, mode='wb') as zipped:
            process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            assert process.stdout is not None
            while True:
                block = process.stdout.read(1024 * 1024)
                if not block:
                    break
                zipped.write(block)
            process.stdout.close()
            process.wait(timeout=900)
    except (OSError, subprocess.TimeoutExpired) as error:
        if 'process' in locals():
            process.kill()
            process.wait()
        raise BackupError('%s 数据库导出未完成：%s' % (container, type(error).__name__)) from error
    if process.returncode:
        raise BackupError('%s 数据库导出失败，退出码 %d' % (container, process.returncode))
    if target.stat().st_size < 100:
        raise BackupError('%s 数据库导出为空' % container)


def collect_amd1(root):
    sqlite_snapshot(root, '/etc/x-ui/x-ui.db')
    for source in ('/usr/local/x-ui/bin/config.json', '/etc/x-ui/update-status.json',
                   '/etc/systemd/system/x-ui.service', '/etc/vps-monitor-agent.env'):
        copy_file(root, source)
    copy_tree(root, '/etc/letsencrypt')


def collect_amd2(root):
    for container in ('shared-postgres', 'approve-postgres-1'):
        postgres_dump(root, container)
    sqlite_snapshot(root, '/srv/home-data/home.sqlite')
    sqlite_snapshot(root, '/var/lib/vps-monitor/metrics.db')
    command(['docker', 'exec', 'shared-redis', 'redis-cli', 'SAVE'], 'Redis 快照', timeout=120)
    copy_file(root, '/opt/shared-services/redis_data/dump.rdb', required=True)
    for source in ('/srv/home-data/backups', '/srv/approve/backend/backups',
                   '/opt/easycrm/docker/data/minio', '/opt/dujiao-next/data/uploads',
                   '/opt/easycrm/docker/secrets', '/etc/nginx/sites-available'):
        copy_tree(root, source)
    for source in ('/srv/home-data/secrets.env', '/srv/home-api/compose.yml',
                   '/srv/approve/backend/.env', '/srv/approve/backend/compose.yml',
                   '/opt/easycrm/docker/.env', '/opt/easycrm/docker/docker-compose.yml',
                   '/opt/dujiao-next/.env', '/opt/dujiao-next/compose.yml',
                   '/opt/dujiao-next/config/config.yml', '/opt/cloudflared-amd2/.env',
                   '/opt/cloudflared-amd2/compose.yml', '/opt/shared-services/compose.yml',
                   '/etc/vps-monitor/config.json', '/etc/vps-monitor-agent.env'):
        copy_file(root, source)


def encrypted_archive(node, source, work):
    if not RECIPIENT.is_file():
        raise BackupError('加密公钥未配置')
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    plain = work / 'backup.tar.gz'
    with tarfile.open(plain, mode='w:gz') as tar:
        tar.add(source, arcname=node, recursive=True)
    ARCHIVES.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = ARCHIVES / ('%s-%s.tar.gz.age' % (node, stamp))
    temporary = work / 'backup.tar.gz.age'
    command(['age', '-R', str(RECIPIENT), '-o', str(temporary), str(plain)], '加密', timeout=300)
    if temporary.stat().st_size < 100:
        raise BackupError('加密归档为空')
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)
    return target


def upload(archive, node):
    if not RCLONE_CONFIG.is_file() or not TARGET.is_file():
        return None
    with TARGET.open() as file:
        target = json.load(file)
    remote = target.get('remote', '')
    if not isinstance(remote, str) or not remote.startswith('r2:') or not remote.endswith('/'):
        raise BackupError('R2 目标配置无效')
    size = archive.stat().st_size
    if size > MAX_ARCHIVE_BYTES:
        raise BackupError('单份备份超过 250 MB 门槛；已停止 R2 上传')
    try:
        usage = json.loads(command(['rclone', '--config', str(RCLONE_CONFIG), 'size',
                                    remote, '--json'], 'R2 容量查询', timeout=300))
        used = usage['bytes']
    except (KeyError, TypeError, ValueError) as error:
        raise BackupError('R2 容量结果无效') from error
    if not isinstance(used, int) or used < 0:
        raise BackupError('R2 容量结果无效')
    if used + size > MAX_REMOTE_BYTES:
        raise BackupError('R2 备份桶将超过 2 GB 门槛；已停止上传')
    command(['rclone', '--config', str(RCLONE_CONFIG), 'copyto', str(archive),
             remote + node + '/' + archive.name], 'R2 上传', timeout=1200)
    return used + size


def prune_local(node):
    items = sorted(ARCHIVES.glob('%s-*.tar.gz.age' % node), reverse=True)
    for item in items[MAX_LOCAL_ARCHIVES:]:
        item.unlink()


def write_result(started, status, detail, size=0, offsite=False):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = STATE / 'result.json.tmp'
    with temporary.open('w') as file:
        json.dump({'startedAt': started, 'finishedAt': time.time(), 'status': status,
                   'detail': detail[:180], 'sizeBytes': size, 'offsite': offsite}, file,
                  ensure_ascii=False)
    os.chmod(temporary, 0o600)
    os.replace(temporary, RESULT)
    print(detail, flush=True)


def main(node):
    started = time.time()
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix='work-', dir=STATE) as directory:
            work = Path(directory)
            snapshot = work / 'snapshot'
            snapshot.mkdir()
            if node == 'amd1':
                collect_amd1(snapshot)
            else:
                collect_amd2(snapshot)
            with destination(snapshot, 'manifest.json').open('w') as file:
                json.dump({'node': node, 'createdAt': time.time(), 'format': 1}, file)
            archive = encrypted_archive(node, snapshot, work)
        prune_local(node)
        remote_bytes = upload(archive, node)
        size = archive.stat().st_size
        if remote_bytes is not None:
            write_result(started, 'success', '已上传 R2，单份 %d KB；备份桶约 %d MB / 2000 MB' %
                         ((size + 1023) // 1024, (remote_bytes + 999999) // 1000000), size, True)
            return 0
        write_result(started, 'failed', '本地加密备份完成，%d KB；R2 尚未配置，异地备份未完成' %
                     ((size + 1023) // 1024), size)
        return 2
    except (BackupError, OSError, sqlite3.Error, json.JSONDecodeError) as error:
        size = archive.stat().st_size if 'archive' in locals() and archive.is_file() else 0
        write_result(started, 'failed', '备份失败：%s' % error, size)
        return 1


if __name__ == '__main__':
    if len(sys.argv) != 2 or sys.argv[1] not in ('amd1', 'amd2'):
        sys.exit('usage: backup.py amd1|amd2')
    sys.exit(main(sys.argv[1]))
