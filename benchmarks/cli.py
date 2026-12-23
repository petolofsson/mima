"""Compare separate processes with a warm filesystem on a generated database."""
import json, os, sys, subprocess, tempfile, time, statistics
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tests'))
from differential import root, fixture
with tempfile.TemporaryDirectory(dir=root/'target/tmp') as d:
    path=Path(d)/'bench.db'
    conn,_,_=fixture(path)
    conn.execute("INSERT OR REPLACE INTO meta VALUES('embedding_provider','off')")
    conn.commit()
    conn.close()
    env=dict(os.environ,MIMA_DB=str(path),PYTHONPATH=str(root/'target/reference/src'),MIMA_NO_EMBED='1')
    commands={'python':[sys.executable,'-m','mima'],'rust':[root/'target/release/mima-rs','--db',path]}
    samples={name:[] for name in commands}
    same=0
    for i in range(21):
        query=['timeout','queue job','host stop rate','café','validate service'][i%5]
        args=['search',query,'--project','alpha','--choices','--json']
        ids=[]
        for name in list(commands)[::1 if i%2 else -1]:
            start=time.perf_counter()
            result=subprocess.run([*commands[name],*args],cwd=d,env=env,capture_output=True,text=True)
            elapsed=(time.perf_counter()-start)*1000
            assert not result.returncode,result.stderr
            if i:samples[name].append(elapsed)
            ids.append([v['id'] for v in json.loads(result.stdout)['items']])
        if i and ids[0]==ids[1]:same+=1
    print(same,'/20 matching primary ID lists')
    for name,ms in samples.items():
        print(name,'median ms',round(statistics.median(ms),2),'p95',round(sorted(ms)[18],2))
    assert same==20
