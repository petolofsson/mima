"""Generate disposable schema-6 databases. Never read an installed library."""
import json,sqlite3,random,tempfile,subprocess,hashlib,os
from reference import root
from mima import db,graph,index,query,ranking
from unittest.mock import patch
os.environ['MIMA_EMBED_PROVIDER']='off'
def fixture(path):
    c=sqlite3.connect(path)
    c.row_factory=sqlite3.Row
    db.ensure_schema(c)
    rng=random.Random(203)
    vocab="queue job broker service timeout rain host retry delivery stop rate scope block cache import export tags labels stage validate ID_2 café 東京".split()
    with c:
        for i in range(125):
            p='beta' if i%4==0 else 'alpha'
            key=f'dec_{i}'
            choice=' '.join(rng.sample(vocab,2))+': '+' '.join(rng.sample(vocab,3))
            rationale=' '.join(rng.sample(vocab,6))
            c.execute("INSERT INTO decisions(id,project_slug,choice,rationale,status,created_at,created_by) VALUES(?,?,?,?,?,?,?)",(key,p,choice,rationale,'active' if i%7 else 'superseded',str(i),'fixture'))
            index.index_decision(c,key)
        for i in range(18):
            p='alpha' if i%2 else None
            scope='project' if p else 'personal'
            key='rep_'+str(i)
            body=' '.join(rng.sample(vocab,10))
            c.execute("INSERT INTO reports(id,scope_type,project_slug,raw_bytes,content_sha256,imported_at,imported_by) VALUES(?,?,?,?,?,?,?)",(key,scope,p,body.encode(),hashlib.sha256(body.encode()).hexdigest(),str(i),'fixture'))
            index.index_report(c,key)
        for i,(key,) in enumerate(c.execute('SELECT node_key FROM graph_nodes').fetchall()):
            if i%5:
                vec=[rng.uniform(-1,1) for _ in range(16)]
                c.execute("UPDATE graph_nodes SET embed_model=?,vec=? WHERE node_key=?",('wrong' if i%9==0 else 'fixture',graph.pack_vec(vec),key))
    return c,vocab,rng

def compare(path):
    c,vocab,rng=fixture(path)
    cases=[];expected=[]
    for i in range(480):
        q=rng.choice(['the and','...','','job_id','a café','how to validate','queue OR host','東京','__','unknown']) if i%3==0 else ' '.join(rng.sample(vocab,rng.randint(1,7)))
        s=dict(query=q,limit=rng.choice([1,2,3,5,10,30,500]),types=rng.choice([[],['decision'],['report']]),include_superseded=bool(i%2),tags=[])
        if i%4<2:s['project']=rng.choice(['alpha','beta','missing'])
        else:s['scope']='general' if i%4==2 else 'all'
        v=None if i%5==0 else dict(model='fixture',values=[rng.uniform(-1,1) for _ in range(16)])
        cases.append(json.dumps(dict(request=s,vector=v)))
        with patch.object(graph,'embed_for',return_value=('fixture',[graph.pack_vec(v['values'])]) if v else None):
            where,args=query._filters(s.get('project'),s.get('scope'),s['types'],[],s['include_superseded'])
            rows,vec=ranking.rank(c,q,query.build_match_query(q),scope=s.get('scope'),project=s.get('project'),where=where,params=args,restrict_vectors=bool(s['types'] or not s['include_superseded']),limit=s['limit'],semantic=[],displaced=[])
        expected.append([(r['item_key'],r['tier'],bool(r['partial']),r['score'],vec.get(r['item_key'])) for r in rows])
    c.close()
    before=path.read_bytes()
    proc=subprocess.run([root/'target/debug/examples/rank',path],input='\n'.join(cases),text=True,capture_output=True)
    assert not proc.returncode,proc.stderr
    total=0
    for i,(line,want) in enumerate(zip(proc.stdout.splitlines(),expected,strict=True)):
        got=[(h['id'],h['tier'],h['partial'],h['score'],h['vector_score']) for h in json.loads(line)]
        assert [x[:3] for x in got]==[x[:3] for x in want],(i,cases[i],got[:3],want[:3])
        for a,b in zip(got,want):
            total+=1
            for x,y in zip(a[3:],b[3:]):assert x==y or abs(x-y)<1e-12,(i,x,y)
    assert before==path.read_bytes()
    print(len(expected),'ranked pages,',total,'hits, unchanged database')
if __name__=='__main__':
    with tempfile.TemporaryDirectory(dir=root/'target/tmp') as d:
        compare(root/d/'test.db')
