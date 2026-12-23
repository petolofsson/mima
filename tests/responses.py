"""Compare complete choice projections including supplemental leads."""
import json, tempfile, subprocess
from pathlib import Path
from unittest.mock import patch
from differential import root, fixture
from mima import graph,lookup
with tempfile.TemporaryDirectory(dir=root/'target/tmp') as d:
    path=Path(d)/'choices.db'
    c,words,rng=fixture(path)
    c.execute("INSERT OR REPLACE INTO meta VALUES('embedding_provider','off')")
    c.commit()
    queries=[' '.join(rng.sample(words,rng.randint(1,7))) for _ in range(100)]
    counts={k:0 for k in ['items','superseded','decision_matches']}
    missing=0
    with patch.object(graph,'embed_for',return_value=None):
        for i,q in enumerate(queries):
            p='alpha' if i%2 else 'beta'
            expected=lookup.search(c,q,project=p,choices=True)
            out=json.loads(subprocess.check_output([root/'target/release/mima-rs','--db',path,'search',q,'--project',p,'--choices'],cwd=d))
            for k in counts:
                if out.get(k)==expected.get(k):counts[k]+=1
            missing+=len({v['id'] for v in expected.get('decision_matches',[])}-{v['id'] for v in out.get('decision_matches',[])})
            assert [v['id'] for v in out['items']]==[v['id'] for v in expected['items']]
    print('100 choice searches, identical primary IDs. Equal fields:',counts,'missing leads:',missing)
    c.close()
    assert all(v==100 for v in counts.values()) and missing==0
