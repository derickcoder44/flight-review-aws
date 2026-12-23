#!/usr/bin/env python3
"""Keeps Flight Review's logs within the disk, with S3 behind it.

The disk is a first-in, first-out cache: when free space drops below
MIN_FREE_MB, the logs that arrived longest ago are moved to S3. When Flight
Review opens a log that was moved, it asks over a unix socket and the log is
downloaded again (and counts as newly arrived).

A log is only removed from disk after S3 reports a copy of the same size, and
only logs still in Flight Review's database are ever brought back.
"""
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time

DATA = '/opt/flight_review_data'
LOGS = DATA + '/log_files'
TMP = DATA + '/tmp'
SOCKET = '/opt/flight_review/sock/keeper.sock'
BUCKET = os.environ.get('BACKUP_BUCKET', '')
MIN_FREE = int(os.environ.get('MIN_FREE_MB', '1500')) * 1024 * 1024
MIN_AGE = 120  # seconds; never move a log that has only just arrived
LOG_ID = re.compile(r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
lock = threading.Lock()


def aws(*args):
    return subprocess.run(['aws', *args], capture_output=True, text=True, timeout=1800)


def key(log_id):
    return 'data/log_files/%s.ulg' % log_id


def s3_size(log_id):
    result = aws('s3api', 'head-object', '--bucket', BUCKET, '--key', key(log_id), '--output', 'json')
    return json.loads(result.stdout)['ContentLength'] if result.returncode == 0 else None


def known(log_id):
    con = sqlite3.connect('file:%s/logs.sqlite?mode=ro' % DATA, uri=True, timeout=10)
    try:
        return con.execute('select 1 from Logs where Id = ?', (log_id,)).fetchone() is not None
    finally:
        con.close()


def free():
    return shutil.disk_usage(DATA).free


def make_room(needed):
    """Move the oldest arrivals to S3 until `needed` bytes are free."""
    if free() >= needed:
        return
    entries = []
    for entry in os.scandir(LOGS):
        if entry.name.endswith('.ulg') and LOG_ID.match(entry.name[:-4]) and entry.is_file(follow_symlinks=False):
            entries.append((entry.stat().st_ctime, entry.name[:-4], entry.path))
    for arrived, log_id, path in sorted(entries):
        if free() >= needed:
            return
        if time.time() - arrived < MIN_AGE:
            break
        size = os.path.getsize(path)
        if s3_size(log_id) != size:
            aws('s3', 'cp', path, 's3://%s/%s' % (BUCKET, key(log_id)), '--only-show-errors')
            if s3_size(log_id) != size:
                print('could not copy', log_id, 'to S3; keeping it on disk', flush=True)
                continue
        os.unlink(path)
        print('moved', log_id, 'to S3 (%d MB)' % (size // 1048576), flush=True)
    if free() < needed:
        print('disk is low (%d MB free) and nothing more can be moved' % (free() // 1048576), flush=True)


def restore(log_id):
    path = '%s/%s.ulg' % (LOGS, log_id)
    if os.path.exists(path):
        return 'ok'
    if not LOG_ID.match(log_id) or not known(log_id):
        return 'missing'
    size = s3_size(log_id)
    if size is None:
        return 'missing'
    make_room(size + MIN_FREE // 3)
    partial = '%s/restore-%s' % (TMP, log_id)
    started = time.time()
    result = aws('s3', 'cp', 's3://%s/%s' % (BUCKET, key(log_id)), partial, '--only-show-errors')
    if result.returncode != 0 or os.path.getsize(partial) != size:
        if os.path.exists(partial):
            os.unlink(partial)
        print('restore of', log_id, 'failed:', result.stderr.strip()[:300], flush=True)
        return 'failed'
    os.replace(partial, path)
    print('restored', log_id, '(%d MB in %.1f s)' % (size // 1048576, time.time() - started), flush=True)
    return 'ok'


def watch():
    while True:
        try:
            with lock:
                make_room(MIN_FREE)
            for entry in os.scandir(TMP):  # abandoned uploads
                if entry.is_file(follow_symlinks=False) and time.time() - entry.stat().st_mtime > 86400:
                    os.unlink(entry.path)
        except Exception as error:  # keep watching whatever happens
            print('watch:', repr(error), flush=True)
        time.sleep(20)


def main():
    for folder in (LOGS, TMP, os.path.dirname(SOCKET)):
        os.makedirs(folder, exist_ok=True)
    if os.path.exists(SOCKET):
        os.unlink(SOCKET)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(SOCKET)
    server.listen(16)
    threading.Thread(target=watch, daemon=True).start()
    print('log keeper ready; moving logs below %d MB free' % (MIN_FREE // 1048576), flush=True)
    while True:
        conn, _ = server.accept()
        with conn:
            try:
                conn.settimeout(10)
                log_id = conn.makefile().readline(100).strip()
                with lock:
                    reply = restore(log_id)
            except Exception as error:
                print('request:', repr(error), flush=True)
                reply = 'failed'
            try:
                conn.sendall(reply.encode() + b'\n')
            except OSError:
                pass


if __name__ == '__main__':
    main()
