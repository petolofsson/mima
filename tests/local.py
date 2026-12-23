"""Offline cross-runtime numerical check on generated inputs."""
import os,subprocess,json
from reference import root
from mima.providers import _embed_local
from mima.graph import unpack_vec
assert os.environ['HF_HUB_OFFLINE']=='1'
texts=['','hello world','What determines whether a payment retry is safe?', 'Café 東京 _ID_22','a '*620,'time out after thirty seconds','Customer retention']
p=subprocess.run([root/'target/debug/examples/embed'],input='\n'.join(texts)+'\n',text=True,capture_output=True,check=True)
worst=0
for text,line in zip(texts,p.stdout.splitlines(),strict=True):
    model,(blob,)=_embed_local([text])
    a,b=unpack_vec(blob),json.loads(line)
    assert len(a)==len(b)==384
    worst=max(worst,max(abs(x-y) for x,y in zip(a,b)))
print(len(texts),'vectors, maximum absolute difference',worst)
assert worst<1e-5

# Compare end-to-end ordering with the same stored Python vectors.
from differential import fixture
import tempfile
from mima import graph,index
from unittest.mock import patch
with tempfile.TemporaryDirectory(dir=root/'target/tmp') as d:
    path=root/d/'semantic.db'
    c,vocab,rng=fixture(path)
    rows=c.execute("SELECT item_key,title FROM search_items WHERE item_type='active_decision'").fetchall()
    _,vecs=_embed_local([title for key,title in rows])
    with c:
        c.executemany("UPDATE graph_nodes SET embed_model=?,vec=? WHERE node_key=?",[(model,v,k) for (k,_),v in zip(rows,vecs,strict=True)])
    queries=[' '.join(rng.sample(vocab,4)) for i in range(32)]
    raw=subprocess.run([root/'target/debug/examples/embed'],input='\n'.join(queries)+'\n',text=True,capture_output=True,check=True)
    cases=[];refs=[]
    for q,line in zip(queries,raw.stdout.splitlines(),strict=True):
        s=dict(query=q,project='alpha',types=['decision'],limit=10)
        cases.append(json.dumps(dict(request=s,vector=dict(model=model,values=json.loads(line)))))
        with patch.object(graph,'embed_for',return_value=_embed_local([q])):
            refs.append([r['id'] for r in index.search(c,**s)])
    c.close()
    rust=subprocess.run([root/'target/debug/examples/rank',path],input='\n'.join(cases),text=True,capture_output=True,check=True)
    results=[[h['id'] for h in json.loads(line)] for line in rust.stdout.splitlines()]
    print(sum(a==b for a,b in zip(results,refs,strict=True)),'of',len(refs),'identical top-ten rankings')
    assert results==refs
