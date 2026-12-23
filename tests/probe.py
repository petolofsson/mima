"""Additional generated response probes. Report missing and unexpected pointers independently."""
import json, tempfile, subprocess, random
from pathlib import Path
from unittest.mock import patch
from differential import root, fixture
from mima import graph,lookup
with tempfile.TemporaryDirectory(dir=root/'target/tmp') as d:
    path=Path(d)/'probe.db'
    c,vocab,_=fixture(path)
    c.execute("INSERT OR REPLACE INTO meta VALUES('embedding_provider','off')")
    c.commit()
    rng=random.Random(938713)
    cases=[];refs=[]
    for i in range(240):
        request=dict(choices=True,query=' '.join(rng.choices(vocab+['the','when','how'],k=rng.randint(1,11))),
                     project=rng.choice(['alpha','beta']),limit=rng.choice([1,3,5,10,20]))
        vector=None if i<120 else dict(model='fixture',values=[rng.uniform(-1,1) for _ in range(16)])
        with patch.object(graph,'embed_for',return_value=('fixture',[graph.pack_vec(vector['values'])]) if vector else None):
            refs.append(lookup.search(c,**request))
        cases.append(json.dumps(dict(request=request,vector=vector)))
    c.close()
    rust=subprocess.run([root/'target/debug/examples/rank',path,'--response'],input='\n'.join(cases),text=True,capture_output=True,check=True)
    results=list(map(json.loads,rust.stdout.splitlines()))
    assert len(results)==240
    for start in [0,120]:
        same=missing=extra=primary=0
        for expected,got in zip(refs[start:start+120],results[start:start+120],strict=True):
            def ids(obj):return [v['id'] for v in obj.get('decision_matches',[])]
            primary+=expected['items']==got['items'] and expected.get('superseded')==got.get('superseded')
            missing+=len(set(ids(expected))-set(ids(got)))
            extra+=len(set(ids(got))-set(ids(expected)))
            same+=ids(expected)==ids(got)
        print('hybrid' if start else 'keyword','of 120, same primary choices and history',primary,'same ordered leads',same,'missing',missing,'extra',extra)
        assert primary==same==120 and missing==extra==0
