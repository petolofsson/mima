"""Install as pytest plugin on the pinned Python tests. Never alter Python responses."""
import inspect
import sqlite3
import tempfile
import json
from pathlib import Path
import subprocess
from mima import lookup, graph
from unittest.mock import patch
import pytest

root=Path(__file__).resolve().parents[2]
original=lookup.search
native_scores=graph.vector_scores
results=[]
@pytest.fixture(autouse=True)
def compare(request,monkeypatch):
    def paired(*args,**kwargs):
        vector=None
        embed=graph.embed_for
        def capture(conn,texts):
            nonlocal vector
            result=embed(conn,texts)
            if result:
                vector=dict(model=result[0],values=list(graph.unpack_vec(result[1][0])))
            return result
        scorer=graph.vector_scores
        scores={}
        def capture_scores(*a,**kw):
            result=scorer(*a,**kw)
            scores.update(result)
            return result
        with patch.object(graph,"embed_for",capture),patch.object(graph,"vector_scores",capture_scores):
            expected=original(*args,**kwargs)
        bound=inspect.signature(original).bind(*args,**kwargs)
        bound.apply_defaults()
        fields=bound.arguments
        conn=fields.pop('conn')
        fields.pop('ask')
        fields.pop('cwd')
        for key in ('choices','compact','include_superseded'):
            fields[key]=bool(fields[key])
        fields['query']=fields['query'] or ''
        if expected.get('scope','').startswith('project:'):
            fields['project']=expected['scope'][8:]
        path=conn.execute('PRAGMA database_list').fetchone()[2]
        assert Path(path).resolve().is_relative_to(root/'target')
        with tempfile.TemporaryDirectory(dir=root/'target/tmp') as folder:
            if scorer is not native_scores:
                # The Python fixture supplies final weighted scores directly.
                # With unit scalar vectors, cosine=1 and weight gives that score.
                path=Path(folder)/'scores.db'
                copy=sqlite3.connect(path)
                conn.backup(copy)
                with copy:
                    copy.execute("UPDATE graph_nodes SET vec=NULL")
                    for key,score in scores.items():
                        copy.execute("UPDATE graph_nodes SET embed_model='mock',weight=?,vec=? WHERE node_key=?",
                                     (score,graph.pack_vec([1.]),key))
                copy.close()
                vector=dict(model='mock',values=[1.])
            p=subprocess.run([root/'target/debug/examples/rank',path,'--response'],
                             text=True,input=json.dumps(dict(request=fields,vector=vector))+'\n',capture_output=True)
        got=json.loads(p.stdout) if p.returncode==0 else {}
        diff={}
        for key in ['items','superseded','decision_matches','source_matches']:
            def ids(obj):
                return [x.get('id',x.get('report_id')) for x in obj.get(key,[])]
            if ids(expected)!=ids(got):
                diff[key]=[ids(expected),ids(got)]
        results.append(dict(mock_scores=graph.vector_scores is not native_scores,hybrid=bool(vector),test=request.node.name,query=fields['query'],error=p.stderr,diff=diff))
        return expected
    monkeypatch.setattr(lookup,'search',paired)

def pytest_sessionfinish(session,exitstatus):
    (root/'target/replay.json').write_text(json.dumps(results,indent=2))
    failures=[case for case in results if case['diff'] or case['error']]
    if failures or len(results)!=274:
        session.exitstatus=pytest.ExitCode.TESTS_FAILED
    print(f"\n{len(results)} paired searches, {len(failures)} differences")
