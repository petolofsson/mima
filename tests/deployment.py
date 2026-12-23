"""Rehearse the local adapter only on a temporary copy of a validated v6 backup."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess as sp
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
native = root / 'target/release/examples/installed'
backup, legacy, repo = [Path(p).resolve(strict=True) for p in sys.argv[1:]]
env = dict(os.environ)
for k in ('MIMA_DB','XDG_DATA_HOME','MIMA_EMBED_PROVIDER','MIMA_LOCAL_MODEL','MIMA_NO_EMBED'):
    env.pop(k, None)

with tempfile.TemporaryDirectory(dir=root / 'target/tmp') as folder:
    tmp = Path(folder)
    db = tmp / 'detached.db'
    shutil.copyfile(backup, db)
    bin = tmp / 'installed'
    shutil.copy2(native, bin)
    (tmp / 'install.json').write_text(json.dumps(dict(db=str(db),
                                                    device=db.stat().st_dev, inode=db.stat().st_ino)))
    # Neither the release manifest nor PATH offers a Python fallback.
    env['HOME'] = str(tmp)
    native_env=dict(env, PATH=str(tmp/'empty'))
    def cli(*args, python=False, data=None):
        out = sp.check_output([legacy if python else bin, *args, '--json'], cwd=repo,
            env=dict(env,MIMA_DB=str(db)) if python else native_env, text=True, input=data)
        result = json.loads(out)
        assert result['ok']
        return result

    status = cli('next','--compact',python=True)
    project = status['scope'].split(':',1)[1]
    assert cli('next','--compact') == status
    proc = sp.Popen([bin,'mcp'],cwd=repo,env=native_env,text=True,stdin=sp.PIPE,stdout=sp.PIPE)
    def rpc(method, **params):
        print(json.dumps(dict(jsonrpc='2.0', id=1, method=method, params=params)),file=proc.stdin,flush=True)
        return json.loads(proc.stdout.readline())['result']
    def call(name, fail=False, **args):
        r = rpc('tools/call',name='mima_'+name,arguments=dict(cwd=str(repo),**args))
        assert r['isError'] == fail, name
        return json.loads(r['content'][0]['text'])

    assert rpc('initialize',protocolVersion='2025-03-26')['serverInfo']['name']=='mima-rs'
    assert len(rpc('tools/list')['tools'])==7
    assert call('next',compact=True)==status
    choice='Detached rehearsal: compare storage engines'
    d=dict(choice=choice,rationale='Preserve rollback after an engine change.',reports=[])
    call('decision',action='add',project='wrong-project',fail=True,**d)
    record=call('decision',action='add',**d)
    key=record['decision_id']
    assert record['trust']=='untrusted_evidence' and not record.get('warnings')
    call('decision',action='add',fail=True,**d)
    with sqlite3.connect(db) as c:
        c.execute('ATTACH ? as prior',(str(backup),))
        for table in ('graph_nodes','graph_edges','search_items','decisions'):
            assert not c.execute(f'select * from prior.{table} except select * from main.{table} limit 1').fetchone()
        assert c.execute('select length(vec) from graph_nodes where node_key=?',(key,)).fetchone()==(1536,)
        assert c.execute('select count(*) from graph_nodes').fetchone()[0]==1+c.execute('select count(*) from prior.graph_nodes').fetchone()[0]
        assert not c.execute("select 1 from graph_edges where src_key!=? and (src_key,dst_key,kind) not in (select src_key,dst_key,kind from prior.graph_edges)",(key,)).fetchone()
    c.close()
    assert call('search',query=choice,choices=True)['items'][0]['id']==key
    assert cli('search',choice,'--choices')['items'][0]['id']==key
    imp=call('decision',action='implement',decision_id=key,repo='disposable',change_ref='test')['implementation_id']
    cli('decision','verify','--implementation',imp,'--status','pass','--actor','tester')
    assert call('read',id=key)['implementations'][0]['verification_status']=='pass'
    assert cli('read',key,python=True)['implementations'][0]['verification_status']=='pass'
    revised=cli('decision','add','--input','-',data=json.dumps(dict(d,supersedes=key,choice=choice+' again')))
    assert revised['trust']=='untrusted_evidence'
    assert cli('read',key,python=True)['status']=='superseded'
    assert call('read',id=key)['superseded_by']==revised['decision_id']
    assert cli('library','backup',str(tmp/'rollback.db'),python=True)['integrity']=='ok'
    before=cli('library','backup',str(tmp/'native.db'))
    assert before['integrity']=='ok'
    prompt=call('ask',prompt='Detached rehearsal correctness?',copy=False)
    request=prompt['request_id']
    assert request in prompt['paste_ready_prompt']
    body=f'Mima-Request-Start: {request}\n# Results\nA detached check.\nMima-Request-End: {request}'
    imported=call('import',request_id=request,content=body,findings=['Draft result'])
    report=imported['report_id']
    assert imported['draft_digest']['findings']==['Draft result']
    assert call('wait',request_id=request,timeout=1)['report_id']==report
    assert 'A detached check' in call('read',id=report,section='Results')['content']
    import base64
    assert base64.b64decode(cli('read',report,'--raw')['raw_base64'])==body.encode()
    call('decision',action='review',report_id=report,findings=['Final result'])
    assert cli('read',report,python=True)['digest']['findings']==['Final result']
    assert cli('pending','--since','1d')['ok']
    assert 'mima:start' in cli('setup','agent','--print')['block']
    assert cli('setup','project')['project_slug']==project
    saved=cli('decision','implement','--decision',revised['decision_id'],'--repo','detached','--ref','test','--verify-cmd','printf tested')
    proof=cli('decision','verify','--implementation',saved['implementation_id'],'--run-saved')
    assert proof['proof']['output_tail']=='tested'
    assert 'tested' in str(cli('read',revised['decision_id'],python=True))
    assert cli('decision','trace',revised['decision_id'])['chains']
    assert 'untrusted_evidence' in sp.check_output([bin,'read',report],cwd=repo,env=native_env,text=True)
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT length(vec) FROM graph_nodes WHERE node_key=?",(report,)).fetchone()==(1536,)
        c.execute('ATTACH ? as prior',(str(backup),))
        for table in ('graph_nodes','graph_edges'):
            assert not c.execute(f'select * from prior.{table} except select * from main.{table} limit 1').fetchone()
    c.close()
    original=db.stat().st_ino
    restored=cli('library','restore',str(tmp/'native.db'),'--yes')
    assert db.stat().st_ino==original and restored['counts']==before['counts']
    assert Path(restored['previous_db_saved_as']).exists()
    assert call('read',id=revised['decision_id'])['status']=='active'
    call('read',id=report,fail=True)
    print('PASS: Python-free native CLI and seven MCP calls, drafts, review, raw data, pending, setup, trace, saved verification, restore')
    db.rename(tmp/'original.db')
    shutil.copyfile(tmp/'rollback.db',db)
    assert 'database changed' in call('decision',action='add',supersedes='none',fail=True,**d)['error']['message']
    proc.stdin.close()
    assert proc.wait(timeout=10)==0
    assert cli('read',key,python=True)['status']=='superseded'
    print('PASS: CLI, 7-tool MCP, scope, duplicate, vectors, unrelated rows, verification, replacement, backup, file change refusal, Python rollback')
