"""Prepare disposable trials. A/B cross over between projects. Run with target/env."""
from pathlib import Path
import json, os, sys, subprocess, shutil
root = Path(__file__).resolve().parents[2]
here = Path(__file__).parent
binary = root/'target/release/mima-rs'
suite=os.environ.get('MIMA_TRIAL','tasks')
assert suite in ('tasks','second')
work = root/'target/tmp'/('acceptance' if suite=='tasks' else 'second-trial')
corpus = json.loads((here/f'{suite}.json').read_text())
def invoke(db, rust, args, data=None):
    env=dict(os.environ,MIMA_DB=str(db),PYTHONPATH=str(root/'target/reference/src'),HF_HUB_OFFLINE='1')
    start=[binary,'--db',db] if rust else [sys.executable,'-m','mima']
    result=subprocess.check_output([*start,*args,'--json'],env=env,cwd=work,input=data,text=True)
    return json.loads(result)

def prepare():
    work.mkdir(parents=True,exist_ok=False)
    db=work/'fixture.db'
    invoke(db,True,['init'])
    ids={}
    for project in corpus:
        name=project['project']
        keys=ids[name]=[]
        for record in project['records']:
            d=dict(record)
            d['supersedes']=keys[d['supersedes']] if 'supersedes' in d else 'none'
            response=invoke(db,True,['decision','add','--project',name,'--input','-'],json.dumps(d))
            keys.append(response['decision_id'])
    (work/'keys.json').write_text(json.dumps(ids))
    invoke(db,True,['reindex','--all','--provider','local'])
    for arm in 'AB':
        shutil.copyfile(db,work/f'{arm}.db')
        tasks=[f"{n*4+j+1}. {p['project']} — {t['task']}" for n,p in enumerate(corpus) for j,t in enumerate(p['tasks'])]
        (work/f'{arm}.txt').write_text('\n'.join(tasks)+'\n')

def fetch(arm,index,method,arg):
    assert arm in ('A','B') and 1<=index<=8
    n=(index-1)//4
    project=corpus[n]['project']
    args={'search':['search',arg,'--choices'],'read':['read',arg],'next':['next','--compact']}[method]
    rust=(arm=='A')==(n==0)
    if method=='read':
        assert arg in json.loads((work/'keys.json').read_text())[project]
    if method!='read' or rust:
        args+=['--project',project]
    v=invoke(work/f'{arm}.db',rust,args)
    response=json.dumps(v,sort_keys=True,ensure_ascii=False,separators=(',',':'))
    with (work/f'{arm}.jsonl').open('a') as log:
        print(json.dumps(dict(task=index,method=method,arg=arg,response=v,chars=len(response))),file=log)
    print(response)
if __name__=='__main__':
    if sys.argv[1:] == ['prepare']:
        prepare()
    else:
        fetch(sys.argv[1],int(sys.argv[2]),sys.argv[3],sys.argv[4] if len(sys.argv)>4 else '')
