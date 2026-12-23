"""Generate a pinned inventory and schema from an isolated Python archive."""
import json,sys,os
from pathlib import Path
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root/'target/reference/src'))
os.environ["MIMA_DB"]=str(root/'target/tmp/inventory.db')
from mima import db,mcp,cli
import click

def describe(cmd):
    ctx=click.Context(cmd)
    result={'params':[p.to_info_dict() for p in cmd.params]}
    if isinstance(cmd,click.Group):
        result['commands']={k:describe(v) for k,v in cmd.commands.items()}
    return result

def write(path,obj):
    (root/path).write_text(json.dumps(obj,indent=2,default=str)+'\n')

if __name__=='__main__':
    write('docs/cli.json',describe(cli.cli))
    write('crates/mima-mcp/src/tools.json',mcp.TOOLS)
    (root/'crates/mima-core/src/schema.sql').write_text(db.SCHEMA_SQL.strip()+'\n')
