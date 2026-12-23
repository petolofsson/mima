"""Simulate lock contention, competing replacements and process loss on scratch copies."""
from pathlib import Path
import json
import sqlite3
import subprocess
import tempfile
import time
import sys

root = Path(__file__).resolve().parents[1]
binary = root/'target/release/mima-rs'
with tempfile.TemporaryDirectory(dir=root/'target/tmp') as folder:
    repo = Path(folder)
    path = repo/'test.db'
    cmd = [binary, '--db', path]
    def run(*args, db=path):
        return json.loads(subprocess.check_output([binary,'--db',db,*args], cwd=repo))
    run('init')
    add = cmd + ['decision','add','--project','shop','--input','-']
    def write(n, parent=None):
        data = dict(choice=f'Journal: policy {n}', rationale='durability', supersedes=parent)
        p = subprocess.Popen(add, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, cwd=repo)
        p.stdin.write(json.dumps(data).encode())
        p.stdin.close()
        return p
    seed = write(0)
    assert seed.wait()==0
    key = json.loads(seed.stdout.read())['decision_id']
    run('library','backup','prior.db')
    c = sqlite3.connect(path)
    c.execute('BEGIN IMMEDIATE')
    rivals = [write(i,key) for i in range(1,9)]
    time.sleep(.15)
    assert run('read',key,'--project','shop')['status']=='active'
    c.rollback()
    codes = [p.wait(timeout=10) for p in rivals]
    assert codes.count(0)==1, codes
    def rows():
        return c.execute('SELECT id,status FROM decisions ORDER BY id').fetchall()
    after = rows()
    assert len(after)==2 and (key,'superseded') in after
    assert sum(s=='active' for _,s in after)==1
    run('check')
    run('library','restore','prior.db','--yes', db=repo/'rollback.db')
    assert run('read',key,'--project','shop',db=repo/'rollback.db')['status']=='active'
    assert after==rows()
    # Hold a real Rust writer at COMMIT with a rollback-journal reader lock.
    assert c.execute('PRAGMA journal_mode=delete').fetchone()[0]=='delete'
    c.execute('BEGIN')
    active = next(k for k,s in rows() if s=='active')
    p = write(10,active)
    # Use a separate process because SQLite shares file locks per process.
    try:
        subprocess.run([sys.executable,'-c',"""
import sqlite3,sys,time
observer = sqlite3.connect(sys.argv[1],timeout=0)
until = time.monotonic()+3
while time.monotonic()<until:
    try:
        observer.execute('SELECT * FROM decisions').fetchall()
    except sqlite3.OperationalError as e:
        assert 'locked' in str(e)
        break
    time.sleep(.005)
else:
    raise AssertionError('writer did not reach exclusive lock attempt')
""",path],check=True)
        assert p.poll() is None
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
        c.rollback()
    c.close()
    c=sqlite3.connect(path)
    assert rows()==after
    c.close()
    run('check')
    assert run('search','journal','--project','shop','--choices')['items'][0]['id']==active
    print('1/8 writers won, prior snapshot restored, interrupted commit rolled back, search intact')
