"""Persistent upload review queue. Findings are provisional; originals/coverage stay intact."""
import base64,hashlib,json,re,threading,time,uuid
from collections import Counter
from contextlib import closing
from datetime import datetime,timedelta
from flask import request,jsonify,redirect,g
from logbook_handwriting import available,page_images,read_page,drafts,ReadingError,PROVIDER_LOCK
from logbook_rules import audit_logs,dates,day,normalize_records

def safe_box(value):
    if isinstance(value,list) and len(value)==4 and all(type(v) in (int,float) and 0<=v<=1 for v in value) and value[2]-value[0]>=.01 and value[3]-value[1]>=.01:return value
    return None

def automatic_findings(document,results,history=()):
    """HOS is calculated locally from read periods, never delegated to the model."""
    records=[];issues=[];dated=[]
    def add(page,value,code,message,box=None,record_id='automatic'):
        row=dict(upload_id=document['id'],record_id=record_id,date=value or 'Unknown date',page=page,box=safe_box(box),code=code,
                 message=message,start=None,end=None,original_name=document['original_name'],source_revision=document['revision'],review_note='')
        row['key']=hashlib.sha256(json.dumps(row,sort_keys=True).encode()).hexdigest();issues.append(row)
    for result in results:
        n=result['page'];source_records=result['raw'].get('records',[]);transcribed=result['draft']['records']
        records.extend(transcribed)
        for warning in result['draft'].get('warnings',[]):add(n,None,'READING_REVIEW',str(warning)[:700])
        if not transcribed:add(n,None,'READING_REVIEW','No reliable dated record was read on this page. Enter or verify the date and duty graph before approval.')
        for source in source_records:
            value=source.get('date');boxes=source.get('field_boxes') or {}
            if not isinstance(boxes,dict):boxes={}
            try:value=day(value).isoformat()
            except ValueError:continue
            matched=[r for r in transcribed if r['start']==value]
            if not matched:continue
            r=matched[0];dated.append((value,n,boxes.get('date')))
            events=r['events']
            if r['kind']=='off_range':events=[dict(status='off',start=0,end=1440)]
            totals={s:sum(e['end']-e['start'] for e in events if e['status']==s)/60 for s in ('off','sleeper','driving','on')}
            full=sum(totals.values())==24 and all(a['end']==b['start'] for a,b in zip(events,events[1:])) and bool(events) and events[0]['start']==0 and events[-1]['end']==1440
            carrier=str(source.get('carrier') or '').strip();written_name=str(source.get('driver_name') or '').strip()
            canonical=lambda s:re.sub(r'\W','',s.casefold())
            if not carrier:add(n,value,'FIELD_REVIEW','Carrier name is blank or unreadable. Confirm the actual motor carrier.',boxes.get('carrier'))
            elif written_name and canonical(carrier)==canonical(written_name):add(n,value,'CARRIER_REVIEW','The carrier-name field contains the driver name. Verify and enter the actual motor carrier on a corrected log.',boxes.get('carrier'))
            if source.get('miles') is None:add(n,value,'FIELD_REVIEW','Daily miles are blank or unreadable. If no driving occurred, confirm and enter 0; otherwise verify actual miles.',boxes.get('miles'))
            if not source.get('office_address'):add(n,value,'FIELD_REVIEW','Carrier office address is blank or unreadable; verify it against the original.')
            if totals['driving'] and not source.get('shipping_document'):add(n,value,'FIELD_REVIEW','Shipping document number or shipper/commodity was not readable. Check the source before treating it as missing.')
            if source.get('signature_visible') is not True:add(n,value,'FIELD_REVIEW','Driver signature was not clearly visible. Confirm certification against the original.',boxes.get('signature'))
            written=source.get('daily_totals')
            if full and isinstance(written,dict):
                bad=[s for s,h in written.items() if s in totals and type(h) in (int,float) and abs(h-totals[s])>.01]
                if bad:add(n,value,'TOTALS_REVIEW','Written daily totals disagree with the drawn graph for: '+', '.join(bad)+'. Verify the graph and correct the totals to reflect actual duty.',boxes.get('totals'))
                if any(written.get(s) is None for s in totals if totals[s]):add(n,value,'TOTALS_REVIEW','One or more nonzero daily duty totals were blank or unreadable. Verify the totals column.',boxes.get('totals'))
            elif full:add(n,value,'TOTALS_REVIEW','Daily totals could not be read. Verify each status total and that all statuses sum to 24 hours.',boxes.get('totals'))
            recap=source.get('recap_today_hours')
            if full and type(recap) in (int,float) and abs(recap-totals['driving']-totals['on'])>.01:
                add(n,value,'RECAP_REVIEW',f"Recap 'On-duty hours today' reads {recap:g}, but the graph totals {totals['driving']+totals['on']:g} duty hours (driving plus other duty). Recalculate the recap; this alone is not a 70-hour violation.",boxes.get('recap'))
    counts=Counter(value for value,_,_ in dated)
    for value,n,box in dated:
        if counts[value]>1:add(n,value,'DATE_REVIEW','More than one detected record has this date. Confirm the handwritten dates; never infer a replacement date from page order.',box)
    # Prior reviewed logs are evidence. Pending uploads never supply assumed rest.
    candidate=dict(document,state='reviewed',records_json=json.dumps([dict(r,certified=True,fields_complete=True) for r in records]),excluded_days_json='[]')
    docs=[]
    if records:
        lower=(day(min(r['start'] for r in records))-timedelta(days=8)).isoformat();upper=max(r['end'] for r in records)
        for d in history:
            if d['id']==document['id'] or d['state']!='reviewed':continue
            prior=[dict(r,start=max(lower,r['start']),end=min(upper,r['end'])) for r in json.loads(d['records_json']) if r['start']<=upper and r['end']>=lower]
            docs.append(dict(d,records_json=json.dumps(prior)))
    docs.append(candidate)
    _,hos=audit_logs(docs)
    for row in hos:
        if row['upload_id']==document['id']:
            row['review_note']='';row['message']='Provisional scan reading: '+row['message'];issues.append(row)
    return records,issues


def register_automatic(app,db,query,query_one,execute,normalize_sql,postgres):
    execute('''CREATE TABLE IF NOT EXISTS logbook_automatic(upload_id TEXT PRIMARY KEY,source_revision INTEGER NOT NULL,applied_revision INTEGER,state TEXT NOT NULL,page_no INTEGER NOT NULL,results_json TEXT NOT NULL,error TEXT NOT NULL,claim_token TEXT,updated_at BIGINT NOT NULL,created_at BIGINT NOT NULL)''')
    worker_lock=threading.Lock()
    def run(conn,sql,args=()):
        cur=conn.cursor();cur.execute(normalize_sql(sql) if postgres else sql,args);return cur
    def get(ident):return query_one('SELECT * FROM logbook_automatic WHERE upload_id=?',(ident,))
    def valid(job,doc):return doc and doc['state']!='void' and doc['revision'] in (job['source_revision'],job['applied_revision'])
    def findings(ident):
        job=get(ident);doc=query_one('SELECT * FROM logbook_uploads WHERE id=?',(ident,))
        if not job or not valid(job,doc):return [],[]
        history=query("SELECT id,state,original_name,records_json,excluded_days_json,revision FROM logbook_uploads WHERE driver_id=? AND id!=? AND state='reviewed'",(doc['driver_id'],ident))
        results=json.loads(job['results_json']);records,issues=automatic_findings(dict(doc),results,history)
        if job['state']!='done':
            completed={r['page'] for r in results};total=len(json.loads(doc['pages_json']))
            for n in range(total):
                if n in completed:continue
                issue=dict(upload_id=ident,record_id='unread',date='Unknown date',page=n,box=None,code='READING_REVIEW',
                    message=f"Automatic review is {job['state']} ({len(completed)} of {total} pages read). This source page has not been read; its dates, duty periods and DOT findings have not been checked. "+job['error'],
                    start=None,end=None,original_name=doc['original_name'],source_revision=doc['revision'],review_note='')
                issue['key']=hashlib.sha256(json.dumps(issue,sort_keys=True).encode()).hexdigest();issues.append(issue)
        return records,issues
    def process(job):
        ident=job['upload_id'];token=job['claim_token'];results=json.loads(job['results_json'])
        def update(state,n,error=''):
            execute('UPDATE logbook_automatic SET state=?,page_no=?,results_json=?,error=?,updated_at=? WHERE upload_id=? AND claim_token=?',(state,n,json.dumps(results),error,int(time.time()),ident,token))
        try:
            doc=query_one('SELECT * FROM logbook_uploads WHERE id=?',(ident,))
            if not valid(job,doc):update('stale',job['page_no'],'The log changed. Existing edits were kept; start a new automatic review.');return
            person=query_one('SELECT name FROM drivers WHERE id=?',(doc['driver_id'],))
            count=len(json.loads(doc['pages_json']))
            for n in range(job['page_no'],count):
                current=query_one('SELECT revision,state FROM logbook_uploads WHERE id=?',(ident,))
                if not current or current['revision']!=job['source_revision'] or current['state']=='void':update('stale',n,'The log changed or was removed. Existing edits were kept.');return
                update('reading',n)
                # All PDFium entry points share a lock; HTTPS alone runs concurrently with UI requests.
                with PROVIDER_LOCK:
                    images=page_images(doc,n);raw=read_page(images,n,person['name'])
                result=drafts(raw,n,count,person['name']);results.append(dict(page=n,raw=raw,draft=result));update('reading',n+1)
            records,_=automatic_findings(dict(doc),results)
            if records:
                records=normalize_records(records,count)
                if (day(max(r['end'] for r in records))-day(min(r['start'] for r in records))).days>400:raise ReadingError('Detected dates span more than 400 days. Verify the dates before applying this reading.')
            with closing(db()) as conn:
                try:
                    if not postgres:conn.execute('BEGIN IMMEDIATE')
                    latest=run(conn,'SELECT * FROM logbook_uploads WHERE id=?'+(' FOR UPDATE' if postgres else ''),(ident,)).fetchone()
                    active=run(conn,'SELECT claim_token FROM logbook_automatic WHERE upload_id=?',(ident,)).fetchone()
                    if not active or active['claim_token']!=token:conn.rollback();return
                    if latest['revision']!=job['source_revision'] or latest['state']=='void':
                        run(conn,"UPDATE logbook_automatic SET state='stale',error=? WHERE upload_id=?",('The log changed. Existing edits were kept.',ident))
                    else:
                        applied=None
                        if records and latest['state']=='pending' and not json.loads(latest['records_json']):
                            run(conn,'UPDATE logbook_uploads SET records_json=?,revision=revision+1 WHERE id=?',(json.dumps(records),ident));applied=latest['revision']+1
                            run(conn,'INSERT INTO logbook_events VALUES (?,?,?,?,?)',(uuid.uuid4().hex,ident,'automatic draft saved',json.dumps(dict(records=len(records),coverage_confirmed=False)),datetime.now().isoformat()))
                        run(conn,"UPDATE logbook_automatic SET state='done',applied_revision=?,error='',updated_at=? WHERE upload_id=?",(applied,int(time.time()),ident))
                    conn.commit()
                except Exception:conn.rollback();raise
        except Exception as exc:
            update('failed',len(results),str(exc) if isinstance(exc,ReadingError) else 'Automatic reading stopped. Completed pages were kept. Review the source and resume explicitly; no calendar coverage was approved.')
            if not isinstance(exc,ReadingError):app.logger.exception('Automatic log review stopped')
    def drain():
        if not worker_lock.acquire(blocking=False):return
        try:
            while available():
                with closing(db()) as conn:
                    try:
                        if not postgres:conn.execute('BEGIN IMMEDIATE')
                        job=run(conn,"SELECT * FROM logbook_automatic WHERE state='queued' ORDER BY created_at,upload_id LIMIT 1"+(' FOR UPDATE SKIP LOCKED' if postgres else '')).fetchone()
                        if not job:conn.commit();break
                        job=dict(job);job['claim_token']=uuid.uuid4().hex
                        run(conn,"UPDATE logbook_automatic SET state='reading',claim_token=?,updated_at=? WHERE upload_id=?",(job['claim_token'],int(time.time()),job['upload_id']));conn.commit()
                    except Exception:conn.rollback();raise
                process(job)
        finally:worker_lock.release()
    def kick():
        # A restart never silently repeats a possibly charged in-flight page.
        execute("UPDATE logbook_automatic SET state='interrupted',error=? WHERE state='reading' AND updated_at<?",('The service restarted or reading stopped. Completed pages were kept. Resume explicitly; an earlier page may have incurred usage.',int(time.time())-240))
        if available() and not app.config.get('TESTING') and not worker_lock.locked():threading.Thread(target=drain,daemon=True).start()
    def enqueue(ident,resume=False):
        doc=query_one('SELECT revision,state FROM logbook_uploads WHERE id=?',(ident,))
        if not doc or doc['state']=='void':raise ValueError('Choose an active uploaded log.')
        prior=get(ident)
        if prior and prior['state'] in ('queued','reading'):return
        if prior and not resume:return
        results=prior['results_json'] if prior and prior['source_revision']==doc['revision'] and prior['state'] in ('failed','interrupted') else '[]'
        n=len(json.loads(results));now=int(time.time())
        execute('''INSERT INTO logbook_automatic(upload_id,source_revision,applied_revision,state,page_no,results_json,error,updated_at,created_at)
            VALUES (?,?,NULL,'queued',?,?,'',?,?) ON CONFLICT(upload_id) DO UPDATE SET source_revision=excluded.source_revision,applied_revision=NULL,state='queued',page_no=excluded.page_no,results_json=excluded.results_json,error='',claim_token=NULL,updated_at=excluded.updated_at''',(ident,doc['revision'],n,results,now,now))
        kick()
    @app.before_request
    def automatic_recovery():
        if request.path.startswith('/log-books') and (not app.config.get('AUTH_ENABLED') or getattr(g,'auth_user',None)):kick()
    @app.get('/log-books/<ident>/automatic-status')
    def automatic_status(ident):
        doc=query_one('SELECT revision,state,pages_json FROM logbook_uploads WHERE id=?',(ident,));job=get(ident)
        if not doc:return jsonify(error='Log not found.'),404
        if not job:return jsonify(state='not_started')
        return jsonify(state=job['state'] if valid(job,doc) else 'stale',completed=job['page_no'],total=len(json.loads(doc['pages_json'])),error=job['error'],revision=doc['revision'],applied=job['applied_revision'] is not None)
    @app.post('/log-books/<ident>/automatic-start')
    def automatic_start(ident):
        if not available():return jsonify(error='The AI reader needs administrator setup.'),503
        if request.form.get('confirmed')!='yes':return jsonify(error='Confirm automatic OpenAI reading before starting.'),400
        doc=query_one('SELECT revision FROM logbook_uploads WHERE id=?',(ident,))
        if not doc:return jsonify(error='Log not found.'),404
        if request.form.get('expected_revision')!=str(doc['revision']):return jsonify(error='The log changed. Reopen it before starting.'),409
        try:enqueue(ident,True)
        except ValueError as exc:return jsonify(error=str(exc)),400
        return redirect('/log-books/'+ident)
    app.extensions['logbook_automatic']=dict(enqueue=enqueue,get=get,findings=findings,drain=drain,valid=valid)
    return app.extensions['logbook_automatic']


def automatic_panel(ident,job,document,total,issues,esc,enabled):
    current=bool(job and document['state']!='void' and document['revision'] in (job['source_revision'],job['applied_revision']))
    state=job['state'] if current else 'not started / saved log changed'
    rows=''.join(f"<tr><td>{esc(i['date'])}<br>Page {i['page']+1}</td><td>{esc(i['message'])}</td></tr>" for i in issues)
    progress=f" - {job['page_no']} of {total} pages read" if current else ''
    button='Resume Automatic DOT Check' if current and state in ('failed','interrupted') else 'Run Automatic DOT Check'
    disabled=not enabled or document['state']=='void' or current and state in ('queued','reading')
    return f"""<div class='card'><h2>Automatic DOT Check</h2><p id='log-auto-progress' role='status'>Status: {esc(state+progress)}.</p>
      <p>Checks handwritten duty graphs, 11-hour driving, 14-hour window, 30-minute breaks, 70/8 totals, missing history, dates, carrier fields, miles, daily totals and recap discrepancies. Verify scan readings before approving; this is not a DOT clearance.</p>
      {f"<p role='alert'>{esc(job['error'])}</p>" if current and job['error'] else ''}
      <p><a href='/log-books/{ident}/automatic-report.pdf' target='_blank' rel='noopener'>Open Automatic DOT Report</a> · <a href='/log-books/{ident}/annotated.pdf' target='_blank' rel='noopener'>Open Highlighted Log</a></p>
      <form method='post' action='/log-books/{ident}/automatic-start'><input type='hidden' name='expected_revision' value='{document['revision']}'>
      <label><input type='checkbox' name='confirmed' value='yes' required style='width:auto;'> Read all source pages with OpenAI and run automatic checks. Usage charges apply; a failed in-flight page may be charged again when resumed. Existing saved edits are kept.</label>
      <button {'disabled' if disabled else ''}>{button}</button></form>
      <div style='overflow:auto;'><table><tr><th>Date / source page</th><th>Automatic finding - verify against source</th></tr>{rows or '<tr><td colspan="2">No current automatic findings. Reading may still be in progress.</td></tr>'}</table></div></div>"""
