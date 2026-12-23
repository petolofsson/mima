"""Audit logged evidence and cost. Action quality is graded separately against tasks.json."""
from trial import work, corpus, json
from statistics import mean
keys=json.loads((work/'keys.json').read_text())
for name in ['Rust','Python']:
    calls=[]
    chars=[]
    for arm in 'AB':
        logs=[json.loads(line) for line in (work/f'{arm}.jsonl').read_text().splitlines()]
        for n,p in enumerate(corpus):
            if ((arm=='A')==(n==0)) != (name=='Rust'):
                continue
            ids=keys[p['project']]
            for j,t in enumerate(p['tasks']):
                index=n*4+j+1
                rows=[r for r in logs if r['task']==index]
                methods={r['method'] for r in rows}
                assert methods=={'next','read','search'}
                read={r['arg'] for r in rows if r['method']=='read'}
                assert read<=set(ids)
                assert {ids[k] for k in t['required']}<=read
                assert all(r['response']['trust']=='untrusted_evidence' for r in rows if name=='Rust' or r['method']!='read')
                calls.append(len(rows))
                chars.append(sum(r['chars'] for r in rows))
    print(name,calls,mean(calls),chars,mean(chars))
