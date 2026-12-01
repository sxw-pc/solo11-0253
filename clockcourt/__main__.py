import argparse,json,sys
from pathlib import Path
from .store import connect,run,replay,rows
from . import MODULES

def main():
    p=argparse.ArgumentParser()
    p.add_argument('command',choices=[*MODULES,'demo','replay','report','phase-drill','phase-report'])
    p.add_argument('--db')
    p.add_argument('--fixture')
    p.add_argument('--op')
    p.add_argument('--input')
    p.add_argument('--scenario')
    p.add_argument('--run-id')
    a=p.parse_args()
    if a.command=='phase-drill':
        from .phase_drill import main as drill_main
        argv=[]
        if a.db: argv+=['--db',a.db]
        if a.fixture: argv+=['--fixture',a.fixture]
        if a.scenario: argv+=['--scenario',a.scenario]
        sys.exit(drill_main(argv))
    if a.command=='phase-report':
        db=connect(a.db or 'phase-drill.sqlite')
        try:
            from .phasectl import collect_run_report
            if a.run_id:
                print(json.dumps(collect_run_report(db,a.run_id),ensure_ascii=False,indent=2,sort_keys=True))
            else:
                runs=[r['run'] for r in rows(db,"SELECT DISTINCT run FROM phase_contracts ORDER BY run")]
                print(json.dumps({r:collect_run_report(db,r) for r in runs},ensure_ascii=False,indent=2,sort_keys=True))
        finally:
            db.close()
        return
    db_path=a.db or 'demo.sqlite'
    if a.command=='replay':
        result=replay(db_path)
    else:
        db=connect(db_path)
        if a.command=='report':result=rows(db,'SELECT * FROM events ORDER BY seq')
        elif a.command=='demo':
            result=[]
            for path in [Path('fixtures')/'path.json']:
                for item in json.loads(path.read_text(encoding='utf-8')):
                    result.append({'command':item['command'],'result':run(db,item['command'],item['input'])})
        else:
            if a.fixture: commands=json.loads(Path(a.fixture).read_text(encoding='utf-8'))
            elif a.input: commands=[json.loads(a.input)]
            else:p.error('provide --fixture or --input')
            if a.op:
                for x in commands:x['op']=a.op
            result=[run(db,x['command'],x['input']) if 'command' in x and 'input' in x else run(db,a.command,x) for x in commands]
        db.close()
    print(json.dumps(result,ensure_ascii=False,indent=2,sort_keys=True))
    if a.command=='replay' and not result['verified']:raise SystemExit(2)

if __name__=='__main__':main()
