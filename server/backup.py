#!/usr/bin/env python3
"""Hourly: copy new logs and the database to S3, and drop S3 copies of logs
that were deleted in Flight Review. The bucket keeps deleted or replaced
objects for 30 days, so a mistake here can be undone."""
import datetime
import json
import os
import sqlite3
import subprocess

DATA = '/opt/flight_review_data'
BUCKET = os.environ.get('BACKUP_BUCKET', '')


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def deleted_keys(objects, known, now):
    """S3 keys of logs that are no longer in the database.

    Leaves anything under a day old alone (its database row may not be in the
    copy yet), and does nothing if the database is empty: that means something
    is wrong, not that every log was deleted.
    """
    if not known:
        return []
    keys = []
    for item in objects:
        name = item['Key'].rsplit('/', 1)[1]
        age = now - datetime.datetime.fromisoformat(item['LastModified'].replace('Z', '+00:00'))
        if name.endswith('.ulg') and name[:-4] not in known and age > datetime.timedelta(days=1):
            keys.append(item['Key'])
    return keys


def main():
    run('docker', 'exec', 'flight_review_app', 'sqlite3', '/opt/data/logs.sqlite',
        ".backup '/opt/data/logs.sqlite.bak'")
    run('aws', 's3', 'sync', DATA, 's3://%s/data' % BUCKET, '--exclude', '*',
        '--include', 'log_files/*.ulg', '--include', 'logs.sqlite.bak', '--no-follow-symlinks', '--only-show-errors')
    con = sqlite3.connect('file:%s/logs.sqlite.bak?mode=ro&immutable=1' % DATA, uri=True)
    known = {row[0] for row in con.execute('select Id from Logs')}
    con.close()
    listing = run('aws', 's3api', 'list-objects-v2', '--bucket', BUCKET,
                  '--prefix', 'data/log_files/', '--output', 'json')
    objects = json.loads(listing or '{}').get('Contents') or []
    for key in deleted_keys(objects, known, datetime.datetime.now(datetime.timezone.utc)):
        run('aws', 's3', 'rm', 's3://%s/%s' % (BUCKET, key), '--only-show-errors')
        print('removed deleted log', key)


if __name__ == '__main__':
    main()
