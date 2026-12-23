"""Exercise the actual Rust CLI and stdio server on disposable SQLite libraries."""
import json, os, sqlite3, subprocess, tempfile
from pathlib import Path
from reference import root
from mima import research,decisions,maintenance
binary=root/'target/debug/mima-rs'
with tempfile.TemporaryDirectory(dir=root/'target/tmp') as folder:
    repo=Path(folder)
    (repo/'.git').mkdir()
    db=repo/'scratch.db'
    def run(*args,body='',fail=False,path=db,env=None):
        data=body if isinstance(body,str) else json.dumps(body)
        result=subprocess.run([binary,'--db',path,*args],input=data,text=True,cwd=repo,capture_output=True,env=env)
        assert bool(result.returncode)==fail,(args,result)
        if not fail:
            return json.loads(result.stdout)
    run('init')
    run('setup','project','link','alpha')
    run('init',fail=True)
    req=run('ask','--prompt-file','-','--no-copy',body='When should we retry?')['request_id']
    assert run('next','--compact')['next']['id']==req
    body=f'Mima-Request-Start: {req}\n# Retry\nCafé 東京\n<!-- invisible -->\nMima-Tags: retry, payments\nMima-Request-End: {req}'
    args=['import','-','--request',req,'--yes']
    rep=run(*args,body=body)['report_id']
    assert run(*args,body=body)['duplicate']
    assert run('next')['next']['id']==rep
    page=run('read',rep,'--section','Retry')
    assert page['trust']=='untrusted_evidence' and 'invisible' not in page['content']
    run('decision','review',rep,'--input','-',body={'findings':['Use a stable payment key'],'uncertainties':[],'citations':[]})
    add=['decision','add','--input','-']
    d={'choice':'Checkout: retry once','rationale':'avoid duplicate orders','reports':[rep]}
    key=run(*add,body=d)['decision_id']
    run(*add,body=dict(d,supersedes=key,reports=['rep_missing']),fail=True)
    assert run('search','retry','--choices')['items'][0]['id']==key
    run('read',key,'--project','beta',fail=True)
    run(*add,'--project','beta',body=dict(d,supersedes=key),fail=True)
    assert run('read',key)['status']=='active'
    new=run(*add,body=dict(d,choice='Checkout: reuse the payment key',supersedes=key))['decision_id']
    assert run('read',key)['replaced_by']['id']==new
    imp=run('decision','implement','--decision',new,'--repo','shop','--ref','aabbcc')['implementation_id']
    assert run('next')['next']['id']==imp
    assert run('pending','--since','4h')['items'][0]['id']==imp
    for status in ['fail','pass']:
        run('decision','verify','--implementation',imp,'--status',status,'--notes','observed')
        assert bool(run('next','--compact')['alerts'])==(status=='fail')
    c=sqlite3.connect(db)
    c.row_factory=sqlite3.Row
    py=research.decision_record(c,new)
    rust=run('read',new)
    for k in ['choice','rationale','status','implementations','evidence','supersedes_decision_id']:
        assert py[k]==rust[k],(k,py[k],rust[k])
    assert not c.execute('PRAGMA foreign_key_check').fetchall()
    assert c.execute('SELECT raw_bytes FROM reports').fetchone()[0]==body.encode()
    maintenance.validate_library(c)
    c.commit()
    assert run('pending')['count']==0
    print('Python readback, scoped rollback, replacement, review, verification passed')
    run('reindex','--all','--provider','local',env=dict(os.environ,MIMA_NO_EMBED='1'),fail=True)
    assert c.execute("SELECT value FROM meta WHERE key='embedding_provider'").fetchone()[0]=='off'
    if os.environ.get('MIMA_RS_MODEL'):
        assert run('reindex','--all','--provider','local')['vectors']==4
        assert run('search','payment')['items'][0]['id']==new
        assert run('search','payment',env=dict(os.environ,MIMA_NO_EMBED='1'))['warnings']
        newer=run(*add,body={'choice':'Site logo: use blue','rationale':'contrast'})['decision_id']
        assert c.execute("SELECT length(vec) FROM graph_nodes WHERE node_key=?",(newer,)).fetchone()[0]==1536
        run('reindex','--provider','off')
    print('Provider rollback and fallback passed')
    run('library','backup','bak.db')
    run('library','backup','bak.db',fail=True)
    run('library','restore','bak.db','--yes',path=repo/'restore.db')
    assert run('read',new,path=repo/'restore.db')==rust
    run('check')
    messages=[{'jsonrpc':'2.0','id':1,'method':'initialize'},{'jsonrpc':'2.0','method':'notifications/initialized'},{'jsonrpc':'2.0','id':2,'method':'tools/list'}]
    for args in [{'query':'payment','choices':True},{'query':'payment','limit':-1},{'query':'payment','project':'beta','cwd':folder}]:
        messages.append({'jsonrpc':'2.0','id':len(messages),'method':'tools/call','params':{'name':'mima_search','arguments':args}})
    result=subprocess.run([binary,'--db',db,'mcp'],input='bad\n'+'\n'.join(map(json.dumps,messages))+'\n',text=True,cwd=repo,capture_output=True,check=True)
    err,init,tools,ok,bad,mismatch=map(json.loads,result.stdout.splitlines())
    assert err['error']['code']==-32700 and len(tools['result']['tools'])==7
    assert json.loads(ok['result']['content'][0]['text'])['items'][0]['id']==new
    assert bad['result']['isError'] and mismatch['result']['isError']
    created=decisions.decide(c,project='alpha',choice='Inventory: lock reservations',rationale='avoid races',reports=[],supersedes=None,actor='reference')
    assert run('read',created['decision_id'])['choice']==created['choice']
    assert run('search','reservations','--choices')['items'][0]['id']==created['decision_id']
    c.close()
    print('Backup, restore, stdio and scope rejection passed')
    context=[root/'target/debug/examples/task_context',db,repo]
    good=json.loads(subprocess.check_output([*context,'alpha','reservations']))
    assert good['project']=='alpha' and good['trust']=='untrusted_evidence'
    assert good['choices']['items'][0]['id']==created['decision_id']
    wrong=subprocess.run([*context,'beta','payment'],capture_output=True)
    assert wrong.returncode and not wrong.stdout and b'unexpected project' in wrong.stderr
    print('Native task context and project mismatch passed')
    general=run('import','-','--yes','--scope','general',body='# General\nGeneral research')['report_id']
    sequence=messages[:2]
    for tool,params in [
        ('mima_read',dict(id=general)),
        ('mima_read',dict(id=general,scope='general')),
        ('mima_decision',dict(action='review',report_id=general,scope='general',
                              findings=['General finding'],uncertainties=[],citations=[])),
        ('mima_read',dict(id=rep,scope='general')),
    ]:
        sequence.append(dict(jsonrpc='2.0',id=len(sequence),method='tools/call',
                             params=dict(name=tool,arguments=params)))
    output=subprocess.check_output([binary,'--db',db,'mcp'],cwd=repo,text=True,
                                   input=''.join(json.dumps(msg)+'\n' for msg in sequence))
    replies=[json.loads(line)['result'] for line in output.splitlines()[1:]]
    assert [r.get('isError',False) for r in replies]==[True,False,False,True], replies
    print('MCP general review and bidirectional scope checks passed')
