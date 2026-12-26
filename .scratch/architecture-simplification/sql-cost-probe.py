"""Count SQL per operation and the share spent on reader problems.

Run from a checkout of the measured version, with a disposable PostgreSQL 18:
OKO_TEST_POSTGRES_URL=... python .scratch/architecture-simplification/sql-cost-probe.py
"""
import sys,pathlib,tempfile,collections,time,json
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[2]))
from oko.storage.transaction import transaction
from oko.domain.job import Job
from tests.support.storage import Store
from tests.support.job_claim import claim_job,retry_job
P={'problems.py','incomplete_group_draft.py','source_groups.py','reservation_timers.py','reservation_ids.py','subtitle_problems.py','youtube_fetch_problems.py','youtube_admission.py','youtube_admission_jobs.py','fetch_job_problems.py','individual_job_problems.py','media_job_problems.py','processing_job_problems.py','problem_links.py','incomplete_index.py'}
log=[]
def trace(q):
    f=sys._getframe(1); names=[]
    while f:
        n=pathlib.Path(f.f_code.co_filename).name; names.append((n,f.f_code.co_name)); f=f.f_back
    prob=any(n in P for n,_ in names) or 'reader_problems' in q or 'oko_incomplete' in q or 'youtube_admission' in q
    log.append((prob,q))
def run(name,fn):
    log.clear(); t=time.perf_counter(); r=fn(); d=(time.perf_counter()-t)*1000
    tot=len(log); p=sum(a for a,_ in log)
    print(f'{name:58} sql={tot:4} problems={p:4} ({p*100//max(1,tot)}%) {d:.0f}ms',flush=True)
    return r
def seed(s,feeds,n,kind='rss'):
    with s.db:
        s.db.execute("INSERT INTO folders(id,title,position) VALUES ('fo','F',0) ON CONFLICT DO NOTHING")
        for f in feeds:
            s.db.execute("INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES (%s,%s,%s,'fo',%s,%s,'connected',ARRAY[]::text[])",(f,f,f,kind,kind))
        for i in range(n):
            s.db.execute("INSERT INTO publications(id,platform,external_id,feed_id,content,status) VALUES (%s,%s,%s,%s,%s::jsonb,'ready')",(f'p{i}',kind if kind!='rss' else 'other_web',f'p{i}',feeds[i%len(feeds)],json.dumps({'blocks':[{'type':'text','role':'body','text':'hello '+str(i)}],'extra':{}})))
for kind in ('rss','youtube'):
    print('== feed kind',kind)
    s=Store(pathlib.Path(tempfile.mkdtemp()),lambda _:None)
    seed(s,['f1','f2'],50,kind)
    s.db._trace=trace
    s.read_versions.advance()
    run('idle tick: read_versions.advance() (every 250 ms)',s.read_versions.advance)
    s.db._trace=None
    with s.db: jid=s.db.execute("INSERT INTO jobs(kind,item,status) VALUES ('fetch','p0','pending') RETURNING id").fetchone()[0]
    s.db._trace=trace
    j=run('claim fetch job',lambda:claim_job(s,1e12,feeds=['f1']))
    def fin():
        with transaction(s.db): s.jobs.finish(j)
    run('finish successful fetch, nothing was wrong',fin)
    s.db._trace=None
    with s.db: s.db.execute("UPDATE jobs SET status='running',generation=5 WHERE id=%s",(jid,))
    s.db._trace=trace
    run('fail fetch -> retry later',lambda:retry_job(s,Job(jid,'fetch','p0',5),1,'boom',code='article-limit'))
    def view(ids):
        with transaction(s.db): assert s.viewed_set(ids)
    run('mark 1 publication viewed',lambda:view(['p1']))
    run('mark 20 publications viewed',lambda:view([f'p{i}' for i in range(2,22)]))
    from oko.subscriptions.subscriptions import Overrides
    s.db._trace=None; s.db.close()
print('== two subscribers of one channel')
s=Store(pathlib.Path(tempfile.mkdtemp()),lambda _:None); seed(s,['alice','bob'],0)
from oko.storage import memberships
with transaction(s.db):
    s.db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('same','telegram','ch/1')")
    print('alice:',memberships.add(s.db,'alice','same',newly_created=True))
try:
    with transaction(s.db): memberships.add(s.db,'bob','same')
except Exception as e: print('bob  :',type(e).__name__,e)
from oko.subscriptions.subscriptions import AddFeed
def add(folder):
    with transaction(s.db): return s.subscriptions.add_feed(AddFeed(url='https://fixture.test/x',title='X',folder=folder,verification='v'))
a=add('Alice folder'); b=add('Bob folder'); print('same feed id returned to both:',a['id']==b['id'],'| folder kept from first:',a['folder_id']==b['folder_id'])
s.db.close()
from tests.support.storage import cleanup; cleanup()
