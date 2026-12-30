"""Credit-card statement evidence and receipt reconciliation, separate from fuel charges."""
import csv
import base64
import hashlib
import json
import re
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import StringIO
from urllib.parse import urlencode
from flask import request, redirect, send_file, session, g
from io import BytesIO
from receipt_transaction_lookup import approved_receipts,duplicate_checks,register_receipt_lookup

HEADERS={'Status','Date','Description','Debit','Credit','Member Name'}


def parse_statement(data):
    if not data or len(data)>2*1024*1024:raise ValueError('Choose a CSV statement under 2 MB.')
    try:text=data.decode('utf-8-sig')
    except UnicodeDecodeError:text=data.decode('cp1252')
    reader=csv.DictReader(StringIO(text,newline=''))
    if not HEADERS.issubset(set(reader.fieldnames or [])):
        raise ValueError('This upload needs Status, Date, Description, Debit, Credit, and Member Name columns.')
    entries=[]
    for line,row in enumerate(reader,2):
        if line>5001:raise ValueError('Use a statement with at most 5,000 entries.')
        if not any(v for v in row.values()):continue
        try:
            date=datetime.strptime(row['Date'].strip(),'%m/%d/%Y').date().isoformat()
            def cents(value,credit=False):
                value=Decimal((value or '0').replace(',','').replace('$','').strip() or '0')
                if not value.is_finite() or abs(value)>10000000 or value!=value.quantize(Decimal('.01')) or (not credit and value<0):raise ValueError()
                return int(abs(value)*100)
            debit=cents(row['Debit']);credit=cents(row['Credit'],True)
            if bool(debit)==bool(credit):raise ValueError()
            desc=row['Description'].strip();member=row['Member Name'].strip();status=row['Status'].strip()
            if not desc or max(len(desc),len(member),len(status))>1000:raise ValueError()
        except (ValueError,TypeError,KeyError,InvalidOperation,AttributeError):
            raise ValueError(f'Check the date, debit/credit amounts, description and member on CSV line {line}.')
        entries.append(dict(line_no=line,date=date,description=desc,member=member,status=status,debit_cents=debit,credit_cents=credit,fuel=bool(re.search(r"\b(?:pilot|flying\s*j|love'?s|petro|diesel|fuel|speedway|u-gas|shell|chevron|exxon|sunoco|racetrac|raceway|wawa|truck\s*stop)\b",desc,re.I))))
    if not entries:raise ValueError('This statement has no transactions.')
    return entries


def member_key(name):return re.sub(r'\s+',' ',name.strip()).lower()

def station_family(text):
    text=str(text).lower()
    for name,pattern in [('pilot',r'\bpilot\b'),('flying j',r'\bflying\s*j\b'),('loves',r"\blove'?s\b")]:
        if re.search(pattern,text):return name
    return re.sub(r'[^a-z0-9]','',text)

def snapshot(tx,driver):
    return hashlib.sha256(json.dumps([str(tx['id']),str(tx['driver_id']),tx['purchased_on'],tx['cents'],str(tx['gallons']),tx['merchant'],driver],default=str).encode()).hexdigest()


def is_posted(entry):
    return str(entry['status'] or '').strip().casefold() in ('cleared','posted','settled')


def statement_status(value):
    original=str(value or '').strip()
    if original.casefold() in ('cleared','posted','settled'):
        return 'Posted' if original.casefold()=='posted' else 'Posted ('+original+')'
    if original.casefold()=='pending':return 'Pending'
    return original or 'Not provided'


def is_resolved(row):
    return row['result'] in ('Matched','Excluded','Duplicate - removed')


def reconcile(entries,receipts,mapping,reviews):
    mapping={key:value for key,value in mapping.items() if key}
    receipts={r['id']:dict(r) for r in receipts}
    excluded_ids={r['id'] for r in entries if not is_posted(r)}
    used_reviews={r['transaction_id']:r for r in reviews if r['decision']=='matched' and r['transaction_id'] and r['entry_id'] not in excluded_ids}
    used={txid:r['entry_id'] for txid,r in used_reviews.items()}
    reviewed={r['entry_id']:r for r in reviews}
    by_driver={};by_exact={}
    for tx in receipts.values():
        by_driver.setdefault(tx['driver_id'],[]).append(tx)
        by_exact.setdefault((tx['purchased_on'],tx['cents'],station_family(tx['merchant'])),[]).append(tx)
    charge_counts=Counter((mapping.get(member_key(r['member'])),r['date'],r['debit_cents']) for r in entries if is_posted(r) and r['debit_cents'] and reviewed.get(r['id'],{}).get('decision') not in ('ignored','duplicate'))
    output=[]
    for entry in entries:
        row=dict(entry);driver=mapping.get(member_key(row['member']));row['driver_id']=driver
        review=reviewed.get(row['id']);row['candidates']=[];row['receipt']=None
        if not is_posted(row):row['result']='Pending / unposted - excluded';row['note']='Excluded from reconciliation and missing-receipt reports until a statement marks this charge cleared, posted or settled.'
        elif review and review['decision']=='duplicate':row['result']='Duplicate - removed';row['note']=review['note']
        elif review and review['decision']=='ignored':row['result']='Excluded';row['note']=review['note']
        elif row['credit_cents']:row['result']='Credit / payment';row['note']='Not a fuel purchase. Review refunds/payments separately.'
        elif review and review['decision']=='matched':
            tx=receipts.get(review['transaction_id']);row['receipt']=tx
            row['result']='Matched' if tx and review['fingerprint']==snapshot(tx,driver) else 'Recheck match'
            row['note']=review['note'] if row['result']=='Matched' else 'The receipt or driver assignment changed. Review this match again.'
        elif not member_key(row['member']):row['result']='Missing member / review';row['note']='Member Name is blank in the uploaded statement. Review this charge: exclude non-fuel entries with a reason, or correct the Member Name in the CSV and reupload before matching a receipt.'
        elif not driver:row['result']='Assign driver';row['note']='Assign this statement member to a driver first.'
        else:
            candidates=[]
            for tx in by_driver.get(driver,[]):
                gap=abs((datetime.fromisoformat(tx['purchased_on'])-datetime.fromisoformat(row['date'])).days)
                same_station=station_family(tx['merchant'])==station_family(row['description'])
                if gap<=3 and (tx['cents']==row['debit_cents'] or same_station):
                    available=tx['id'] not in used or used[tx['id']]==row['id']
                    exact=gap==0 and tx['cents']==row['debit_cents'] and same_station
                    candidates.append(dict(tx,available=available,exact=exact,gap=gap,
                                           matched_elsewhere=used_reviews.get(tx['id']) if not available else None))
            candidates.sort(key=lambda r:(not r['exact'],not r['available'],r['gap'],abs(r['cents']-row['debit_cents']),r['id']))
            own_candidates=bool(candidates)
            for tx in by_exact.get((row['date'],row['debit_cents'],station_family(row['description'])),[]):
                if tx['driver_id']!=driver:
                    candidates.append(dict(tx,available=False,exact=False,gap=0,wrong_driver=True,
                                           matched_elsewhere=used_reviews.get(tx['id'])))
            row['candidates']=candidates[:8]
            exact=[t for t in candidates if t['exact'] and t['available']]
            competing=charge_counts[(driver,row['date'],row['debit_cents'])]-1
            if len(exact)==1 and not competing:row['result']='Receipt found - confirm';row['note']='Driver, date, amount and station agree. Confirm before marking reconciled.'
            elif candidates and not own_candidates:row['result']='Driver mismatch / review';row['note']='A matching approved receipt belongs to another driver. Review the statement assignment or correct the receipt before matching.'
            elif candidates:row['result']='Possible match / review';row['note']='Check date, amount, station and whether the receipt was already used.'
            elif row['fuel']:row['result']='Missing receipt';row['note']='No approved scanned receipt was found for this fuel charge.'
            else:row['result']='Classify / review';row['note']='Not recognized as a fuel station. Mark as fuel or exclude it after checking.'
        if review and review['decision']=='unmatched' and is_posted(row):
            row['note']='The previous receipt match was removed. This statement entry is still open. Choose and confirm the correct receipt.'
        output.append(row)
    return output


def register_reconciliation(app,db,query,query_one,execute,normalize_sql,page,esc,postgres):
    execute('''CREATE TABLE IF NOT EXISTS card_statement_batches(id TEXT PRIMARY KEY,original_name TEXT NOT NULL,uploaded_at TEXT NOT NULL)''')
    execute('''CREATE TABLE IF NOT EXISTS card_statement_sources(batch_id TEXT PRIMARY KEY REFERENCES card_statement_batches(id),original_base64 TEXT NOT NULL)''')
    execute('''CREATE TABLE IF NOT EXISTS card_statement_entries(id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,line_no INTEGER NOT NULL,
        purchased_on TEXT NOT NULL,description TEXT NOT NULL,member_name TEXT NOT NULL,status TEXT NOT NULL,
        debit_cents INTEGER NOT NULL,credit_cents INTEGER NOT NULL,is_fuel INTEGER NOT NULL,UNIQUE(batch_id,line_no))''')
    execute('''CREATE TABLE IF NOT EXISTS card_statement_members(member_key TEXT PRIMARY KEY,member_name TEXT NOT NULL,driver_id INTEGER,updated_at TEXT NOT NULL)''')
    execute('''CREATE TABLE IF NOT EXISTS card_statement_reviews(entry_id TEXT PRIMARY KEY,decision TEXT NOT NULL,transaction_id TEXT UNIQUE,
        fingerprint TEXT,note TEXT NOT NULL,reviewed_at TEXT NOT NULL)''')
    execute('''CREATE TABLE IF NOT EXISTS card_statement_events(id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,entry_id TEXT,
        action TEXT NOT NULL,details_json TEXT NOT NULL,created_at TEXT NOT NULL)''')
    def run(conn,sql,args=()):
        cur=conn.cursor();cur.execute(normalize_sql(sql) if postgres else sql,args);return cur
    def fail(message,code=400):return page(f"<div class='card'><h1>Card Statement Reconciliation</h1><p role='alert'>{esc(message)}</p><a href='/fuel/reconciliation'>Back to statements</a></div>"),code
    def account_key():
        user=getattr(g,'auth_user',None)
        return str(user['id']) if user else 'local'
    def saved_view():
        saved=session.get('card_reconciliation_view',{})
        return saved if isinstance(saved,dict) and saved.get('account')==account_key() else {}
    def driver_filter(raw):
        raw=str(raw or '')
        if raw in ('','unassigned'):return raw
        return str(int(raw)) if raw.isdigit() and len(raw)<12 and query_one('SELECT id FROM drivers WHERE id=?',(int(raw),)) else ''
    def driver_rows(rows,chosen):
        return [r for r in rows if r['driver_id'] is None] if chosen=='unassigned' else [r for r in rows if str(r['driver_id'])==chosen] if chosen else rows
    def statement_member_names(batch):
        return sorted({r['member_name'] for r in query('SELECT member_name FROM card_statement_entries WHERE batch_id=?',(batch,)) if member_key(r['member_name'])})
    def load_reviews():
        return [dict(r) for r in query('''SELECT r.*,e.batch_id AS match_batch,e.line_no AS match_line,
            e.member_name AS match_member,e.purchased_on AS match_date,e.debit_cents AS match_cents,
            e.description AS match_description,b.original_name AS match_statement,
            (SELECT COUNT(*) FROM card_statement_entries p WHERE p.batch_id=e.batch_id AND p.line_no<e.line_no
                AND lower(trim(p.status)) IN ('cleared','posted','settled')
                AND NOT EXISTS (SELECT 1 FROM card_statement_reviews dr WHERE dr.entry_id=p.id AND dr.decision='duplicate')) AS match_position
            FROM card_statement_reviews r JOIN card_statement_entries e ON e.id=r.entry_id
            JOIN card_statement_batches b ON b.id=e.batch_id
            WHERE lower(trim(e.status)) IN ('cleared','posted','settled')''')]
    def entry_url(batch,entry):
        charge=query_one('SELECT line_no FROM card_statement_entries WHERE batch_id=? AND id=?',(batch,entry))
        if not charge:return None
        position=query_one("""SELECT COUNT(*) n FROM card_statement_entries p WHERE p.batch_id=? AND p.line_no<?
            AND lower(trim(p.status)) IN ('cleared','posted','settled')
            AND NOT EXISTS (SELECT 1 FROM card_statement_reviews dr WHERE dr.entry_id=p.id AND dr.decision='duplicate')""",(batch,charge['line_no']))['n']
        return f'/fuel/reconciliation/{batch}?page={position//50+1}#entry-{entry}'
    def match_url(review):
        return f"/fuel/reconciliation/{review['match_batch']}?inspect_match=1&unresolved=0&page={review['match_position']//50+1}#entry-{review['entry_id']}"
    def keep_unresolved_view(batch,destination):
        chosen=driver_filter(request.form.get('return_driver_id',saved_view().get('driver_id','')))
        if request.form.get('return_unresolved')=='1':
            raw=request.form.get('return_page','1')
            page_no=max(1,min(100,int(raw))) if raw.isdigit() and len(raw)<=3 else 1
            destination=f'/fuel/reconciliation/{batch}?unresolved=1&page={page_no}#review-entries'
        elif request.form.get('return_unresolved')=='0':
            destination=destination.replace('?page=','?unresolved=0&page=') if '?page=' in destination else destination+'?unresolved=0'
        if chosen:
            base,mark,anchor=destination.partition('#')
            if anchor.startswith('entry-'):
                subset=driver_rows([r for r in rows_for(batch) if is_posted(r) and r['result']!='Duplicate - removed'],chosen)
                positions={r['id']:n for n,r in enumerate(subset)}
                if anchor[6:] in positions:base=re.sub(r'([?&]page=)\d+',lambda m:m[1]+str(positions[anchor[6:]]//50+1),base)
            destination=base+('&' if '?' in base else '?')+urlencode(dict(driver_id=chosen))+(mark+anchor if mark else '')
        return destination
    def rows_for(batch,reviews=None):
        entries=[dict(r,id=r['id'],date=r['purchased_on'],member=r['member_name'],fuel=r['is_fuel']) for r in query('SELECT * FROM card_statement_entries WHERE batch_id=? ORDER BY line_no',(batch,))]
        receipts=[dict(r) for r in query('''SELECT f.*,d.name AS driver_name FROM fuel_transactions f LEFT JOIN drivers d ON d.id=f.driver_id
            JOIN fuel_receipts r ON r.id=f.receipt_id AND r.transaction_id=f.id AND r.is_discarded=0 WHERE f.receipt_id IS NOT NULL''')]
        mapping={r['member_key']:r['driver_id'] for r in query('SELECT * FROM card_statement_members')}
        if reviews is None:reviews=load_reviews()
        return reconcile(entries,receipts,mapping,reviews)
    def statement_contents(batch):
        source=query_one('SELECT original_base64 FROM card_statement_sources WHERE batch_id=?',(batch,))
        if source:
            data=base64.b64decode(source['original_base64'])
            try:text=data.decode('utf-8-sig')
            except UnicodeDecodeError:text=data.decode('cp1252')
            reader=csv.reader(StringIO(text,newline=''));columns=next(reader,[])
            # DictReader skips empty lines before the import assigns its entry numbers.
            records=[(line,row) for line,row in enumerate((row for row in reader if row),2) if any(row)]
            return columns,records,data
        columns=['Date','Description','Debit','Credit','Member Name','Status']
        records=[(r['line_no'],[r['purchased_on'],r['description'],f"{r['debit_cents']/100:.2f}" if r['debit_cents'] else '',f"{r['credit_cents']/100:.2f}" if r['credit_cents'] else '',r['member_name'],r['status']]) for r in query('SELECT * FROM card_statement_entries WHERE batch_id=? ORDER BY line_no',(batch,))]
        return columns,records,None
    def comparison_url(batch,entry,transaction=None):
        url=f'/fuel/reconciliation/{batch}/entries/{entry}/compare'
        return url+'?'+urlencode(dict(transaction_id=transaction)) if transaction else url
    def remove_match_form(batch,entry,review,return_batch,return_entry,view_fields='',comparison=False,label='Remove Receipt Match'):
        return f"""<form method='post' action='/fuel/reconciliation/{esc(batch)}/entries/{esc(entry)}/review'>
          <input type='hidden' name='action' value='unmatch'>
          <input type='hidden' name='expected_transaction_id' value='{esc(review['transaction_id'])}'>
          <input type='hidden' name='expected_fingerprint' value='{esc(review['fingerprint'] or '')}'>
          <input type='hidden' name='expected_reviewed_at' value='{esc(review['reviewed_at'])}'>
          <input type='hidden' name='return_batch' value='{esc(return_batch)}'>
          <input type='hidden' name='return_entry' value='{esc(return_entry)}'>
          {"<input type='hidden' name='return_compare' value='1'>" if comparison else ''}{view_fields}
          <p>Remove only the receipt match. The statement entry stays open for review, and the receipt stays saved.</p>
          <button>{esc(label)}</button></form>"""
    register_receipt_lookup(app,query,query_one,page,esc,comparison_url,member_key)
    @app.get('/fuel/reconciliation/unmatched-receipts')
    def unmatched_statement_receipts():
        from fuel_reports import iso_date
        search_key='card_unmatched_receipt_search'
        if request.args.get('clear_search')=='1':
            session.pop(search_key,None)
            return redirect('/fuel/reconciliation/unmatched-receipts')
        remembered=session.get(search_key,{})
        saved=remembered if isinstance(remembered,dict) and remembered.get('account')==account_key() else {}
        explicit=any(key in request.args for key in ('driver_id','start','end'))
        source=request.args if explicit else saved
        driver_id=source.get('driver_id','').strip()
        start=source.get('start','').strip();end=source.get('end','').strip()
        drivers=query('SELECT id,name,is_deleted FROM drivers ORDER BY name,id')
        conditions=[];params=[];error=''
        try:
            if driver_id=='unassigned':conditions.append('f.driver_id IS NULL')
            elif driver_id:
                if driver_id not in {str(d['id']) for d in drivers}:raise ValueError('Choose an existing driver or All drivers.')
                conditions.append('f.driver_id=?');params.append(int(driver_id))
            if start:
                start=iso_date(start);conditions.append('f.purchased_on>=?');params.append(start)
            if end:
                end=iso_date(end);conditions.append('f.purchased_on<=?');params.append(end)
            if start and end and start>end:raise ValueError('Start date must not be after end date.')
        except ValueError as exc:error=str(exc)
        if not error:session[search_key]=dict(account=account_key(),driver_id=driver_id,start=start,end=end)
        options="<option value=''>All drivers</option>"+f"<option value='unassigned' {'selected' if driver_id=='unassigned' else ''}>Unassigned driver</option>"
        options+=''.join(f"<option value='{d['id']}' {'selected' if str(d['id'])==driver_id else ''}>{esc(d['name'])}{' — Deleted profile' if d['is_deleted'] else ''}</option>" for d in drivers)
        filters=' AND '+' AND '.join(conditions) if conditions else ''
        receipts=query('''SELECT f.id,f.receipt_id,f.purchased_on,f.transaction_no,f.merchant,f.location,
            f.gallons,f.cents,d.name AS driver_name
            FROM fuel_transactions f
            JOIN fuel_receipts r ON r.id=f.receipt_id AND r.transaction_id=f.id AND r.is_discarded=0
            LEFT JOIN drivers d ON d.id=f.driver_id
            WHERE NOT EXISTS (SELECT 1 FROM card_statement_reviews v
                JOIN card_statement_entries e ON e.id=v.entry_id
                WHERE v.transaction_id=f.id AND v.decision='matched'
                  AND lower(trim(e.status)) IN ('cleared','posted','settled'))'''+filters+'''
            ORDER BY f.purchased_on DESC,f.id''',tuple(params)) if not error else []
        total=sum(row['cents'] for row in receipts)
        duplicates=duplicate_checks(approved_receipts(query)) if receipts else {}
        rows=''.join(f"""<tr><td>{esc(row['driver_name'] or 'Unassigned driver')}</td>
            <td>{esc(row['purchased_on'])}</td><td>{esc(row['transaction_no'])}</td>
            <td>{esc(row['merchant'])}<br>{esc(row['location'])}</td><td>{esc(row['gallons'])}</td>
            <td>${row['cents']/100:,.2f}</td><td>Unmatched</td>
            <td>{('Possible duplicate ('+str(len(duplicates[row['id']]))+')') if duplicates.get(row['id']) else 'No possible duplicate found'}</td>
            <td><a href='/fuel/receipts/{esc(row['receipt_id'])}'>Open Receipt</a><br>
            <a href='/fuel/reconciliation/receipts/{esc(row['receipt_id'])}/check'>Check Receipt / Find Transaction</a></td></tr>""" for row in receipts)
        summary=f"<p>{len(receipts)} unmatched approved receipt(s) · Total: ${total/100:,.2f}</p>" if not error else f"<p role='alert'>{esc(error)} Search was not run.</p>"
        return page(f"""<div class='card'><h1>Unmatched Receipts</h1>
          <form method='get' action='/fuel/reconciliation/unmatched-receipts'>
            <div class='form-grid'><label>Driver<select name='driver_id'>{options}</select></label>
            <label>Start date<input name='start' type='date' value='{esc(start)}'></label>
            <label>End date<input name='end' type='date' value='{esc(end)}'></label></div>
            <button>Search Unmatched Receipts</button><button name='clear_search' value='1' formnovalidate>Clear Search</button></form>
          <p>Dates use the receipt purchase date and include both the start and end date. Leave the driver or dates blank to include all. Your search stays when you switch tabs; Clear Search shows all unmatched receipts.</p>
          {summary}
          <p>Shows saved, approved receipts matching your search across all statements that have no current match to a posted statement entry. Removed matches are included. Pending or unposted charges do not count as matches.</p>
          <p>Receipts awaiting approval, imported fuel without a scanned receipt, and deleted receipts are not included. Viewing this list does not change any matches.</p>
          <p><a href='/fuel/reconciliation'>Back to Statement Reconciliation</a> · <a href='/fuel/receipts'>All Fuel Receipts</a></p>
          <div style='overflow:auto;'><table><tr><th>Driver</th><th>Purchase date</th><th>Receipt / transaction #</th><th>Station / location</th><th>Gallons</th><th>Total</th><th>Status</th><th>Duplicate check</th><th>Receipt</th></tr>
          {rows or ('<tr><td colspan="9">Correct the search above.</td></tr>' if error else '<tr><td colspan="9">No unmatched approved receipts found.</td></tr>')}</table></div></div>"""),400 if error else 200
    @app.get('/fuel/reconciliation')
    def statement_home():
        saved=saved_view()
        if request.args.get('all')!='1' and saved.get('batch') and query_one('SELECT id FROM card_statement_batches WHERE id=?',(saved['batch'],)):
            scope='&'+urlencode(dict(driver_id=saved['driver_id'])) if saved.get('driver_id') else ''
            return redirect(f"/fuel/reconciliation/{saved['batch']}?unresolved={int(saved['unresolved'])}&page={saved['page']}{scope}#review-entries")
        batches=query('SELECT * FROM card_statement_batches ORDER BY uploaded_at DESC')
        history=''.join(f"<li><a href='/fuel/reconciliation/{r['id']}'>{esc(r['original_name'])}</a> - {esc(r['uploaded_at'])} · <a href='/fuel/reconciliation/{r['id']}/statement' target='_blank' rel='noopener'>Open Uploaded Statement</a></li>" for r in batches)
        return page(f"""<div class='card'><h1>Card Statement Reconciliation</h1>
          <form method='get' action='/fuel/reconciliation/unmatched-receipts'><button>Show Unmatched Receipts</button></form>
          <p>Upload the driver credit-card CSV, assign each Member Name to a driver, then compare charges with approved scanned receipts. Statement uploads do not create fuel purchases or change driver pay.</p>
          <form method='post' action='/fuel/reconciliation/upload' enctype='multipart/form-data'>
          <label>Credit-card statement CSV<input name='file' type='file' accept='.csv' required></label><button>Upload Statement</button></form>
          <p>Supports Status, Date, Description, Debit, Credit, and Member Name. This export has no card numbers; driver assignments must be reviewed.</p>
          <h2>Uploaded Statements</h2><ul>{history or '<li>No statements uploaded yet.</li>'}</ul></div>""")
    @app.post('/fuel/reconciliation/upload')
    def statement_upload():
        upload=request.files.get('file')
        try:
            if not upload or not upload.filename or not upload.filename.lower().endswith('.csv'):raise ValueError('Choose a CSV statement.')
            data=upload.read(2*1024*1024+1);entries=parse_statement(data);batch=hashlib.sha256(data).hexdigest()
            with closing(db()) as conn:
                try:
                    now=datetime.now().isoformat()
                    inserted=run(conn,'INSERT INTO card_statement_batches(id,original_name,uploaded_at) VALUES (?,?,?) ON CONFLICT(id) DO NOTHING',(batch,upload.filename,now)).rowcount
                    if inserted:
                        for row in entries:
                            run(conn,'''INSERT INTO card_statement_entries(id,batch_id,line_no,purchased_on,description,member_name,status,debit_cents,credit_cents,is_fuel)
                                VALUES (?,?,?,?,?,?,?,?,?,?)''',(uuid.uuid4().hex,batch,row['line_no'],row['date'],row['description'],row['member'],row['status'],row['debit_cents'],row['credit_cents'],int(row['fuel'])))
                    run(conn,'INSERT INTO card_statement_sources(batch_id,original_base64) VALUES (?,?) ON CONFLICT(batch_id) DO NOTHING',(batch,base64.b64encode(data).decode('ascii')))
                    conn.commit()
                except Exception:conn.rollback();raise
            return redirect('/fuel/reconciliation/'+batch)
        except ValueError as exc:return fail(str(exc))
        except Exception:app.logger.exception('Statement import failed');return fail('The statement could not be imported. Please try again.',409)
    @app.get('/fuel/reconciliation/<batch>/statement')
    def open_statement(batch):
        record=query_one('SELECT * FROM card_statement_batches WHERE id=?',(batch,))
        if not record:return fail('Statement not found.',404)
        columns,records,data=statement_contents(batch)
        if data is not None:
            if request.args.get('download')=='1':
                return send_file(BytesIO(data),mimetype='text/csv',as_attachment=True,download_name=record['original_name'].replace('\\','/').split('/')[-1])
            notice=f"<p><a href='?download=1'>Download Original CSV</a></p>"
        else:
            notice='<p>The original file was not retained for this older upload. These are its imported entries. Upload the same CSV again to enable downloading the original; existing reconciliation decisions will be kept.</p>'
        status_column=next((n for n,value in enumerate(columns) if value.strip().casefold()=='status'),None)
        if status_column is not None:
            columns[status_column]='Statement status (pending / posted)'
            records=[(line,[statement_status(value) if n==status_column else value for n,value in enumerate(row)]) for line,row in records]
        header=''.join(f'<th>{esc(value)}</th>' for value in columns)
        rows=''.join(f"<tr id='statement-line-{line}' data-statement-row tabindex='-1'>"+''.join(f'<td>{esc(value)}</td>' for value in row)+'</tr>' for line,row in records)
        return page(f"""<style>[data-statement-row]{{scroll-margin-top:24px;}}[data-statement-row]:target{{outline:3px solid #d97706;}}[data-statement-row]:target td{{background:#fff3bf;}}</style>
          <div class='card'><h1>Uploaded Statement</h1><p>{esc(record['original_name'])} · {len(records)} entries</p>{notice}
          <p><a href='/fuel/reconciliation/{batch}'>Back to Reconciliation</a></p>
          <label>Search statement<input id='statement-search' type='search' placeholder='Amount, date, driver or station'></label>
          <p id='statement-count'>{len(records)} entries shown. Includes payments, credits and any pending entries as uploaded.</p>
          <div style='overflow:auto;'><table><thead><tr>{header}</tr></thead><tbody>{rows}</tbody></table></div></div>
          <script>document.getElementById('statement-search').addEventListener('input',event=>{{const term=event.target.value.toLowerCase().trim();let count=0;document.querySelectorAll('[data-statement-row]').forEach(row=>{{row.hidden=!!term&&!row.innerText.toLowerCase().includes(term);if(!row.hidden)count++;}});document.getElementById('statement-count').textContent=count+' entries shown';}});</script>""")

    @app.get('/fuel/reconciliation/<batch>/entries/<entry>/compare')
    def compare_receipt_statement(batch,entry,message='',status_code=200):
        record=query_one('SELECT * FROM card_statement_batches WHERE id=?',(batch,))
        charge=query_one('SELECT * FROM card_statement_entries WHERE id=? AND batch_id=?',(entry,batch))
        if not record or not charge:return fail('Statement entry not found.',404)
        review=query_one('SELECT * FROM card_statement_reviews WHERE entry_id=?',(entry,))
        selected=(request.form.get('transaction_id','') if request.method=='POST' else request.args.get('transaction_id','')) or (review['transaction_id'] if review and review['decision']=='matched' else '')
        approved=[dict(r) for r in query('''SELECT f.*,d.name AS driver_name FROM fuel_transactions f
            JOIN fuel_receipts r ON r.id=f.receipt_id AND r.transaction_id=f.id AND r.is_discarded=0
            LEFT JOIN drivers d ON d.id=f.driver_id WHERE f.receipt_id IS NOT NULL''')]
        receipt=next((r for r in approved if r['id']==selected),None)
        if selected and not receipt:return fail('Approved receipt not found. It may have been changed or deleted. Return to the entry and select a saved approved receipt.',404)
        assignment=query_one('SELECT m.driver_id,d.name FROM card_statement_members m LEFT JOIN drivers d ON d.id=m.driver_id WHERE m.member_key=?',(member_key(charge['member_name']),)) if member_key(charge['member_name']) else None
        driver_id=assignment['driver_id'] if assignment else None
        driver_name=assignment['name'] if assignment and assignment['name'] else 'Unassigned driver'
        choices=[r for r in approved if not driver_id or r['driver_id']==driver_id or r['id']==selected]
        choices.sort(key=lambda r:(abs((datetime.fromisoformat(r['purchased_on'])-datetime.fromisoformat(charge['purchased_on'])).days),r['id']))
        options="<option value=''>Choose an approved receipt</option>"+''.join(f"<option value='{esc(r['id'])}' {'selected' if r['id']==selected else ''}>{esc(r['driver_name'] or 'Unassigned driver')} | {esc(r['purchased_on'])} | ${r['cents']/100:,.2f} | {esc(r['merchant'])}</option>" for r in choices)
        columns,records,original=statement_contents(batch)
        source_row=next((row for line,row in records if line==charge['line_no']),None)
        if source_row is None:return fail('This entry could not be located in the uploaded statement.',409)
        statement_fields=''
        for n in range(max(len(columns),len(source_row))):
            label=columns[n] if n<len(columns) and columns[n] else f'Column {n+1}'
            value=source_row[n] if n<len(source_row) else ''
            if label.strip().casefold()=='status':value=statement_status(value)
            statement_fields+=f'<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>'
        preview="<p>Choose an approved receipt above to display it beside this statement entry.</p>"
        receipt_details='';warning='';delete_duplicate=''
        if receipt:
            saved=query_one('SELECT images_json,original_name FROM fuel_receipts WHERE id=?',(receipt['receipt_id'],))
            if not saved:return fail('Receipt not found. Refresh the reconciliation entry.',404)
            images=json.loads(saved['images_json'])
            preview=''.join(f"<p>Receipt page {n+1} of {len(images)}</p><img class='compare-receipt-page' src='/fuel/receipts/{esc(receipt['receipt_id'])}/image/{n}' alt='Receipt page {n+1}'>" for n in range(len(images)))
            receipt_details=f"""<p>{esc(saved['original_name'])}</p><table><tr><th>Driver</th><td>{esc(receipt['driver_name'] or 'Unassigned driver')}</td></tr>
              <tr><th>Purchase date</th><td>{esc(receipt['purchased_on'])}</td></tr><tr><th>Station / location</th><td>{esc(receipt['merchant'])}<br>{esc(receipt['location'])}</td></tr>
              <tr><th>Receipt total</th><td>${receipt['cents']/100:,.2f}</td></tr><tr><th>Gallons</th><td>{esc(receipt['gallons'])}</td></tr></table>
              <p><a href='/fuel/receipts/{esc(receipt['receipt_id'])}' target='_blank' rel='noopener'>Open Receipt Details</a> · <a href='/fuel/receipts/{esc(receipt['receipt_id'])}/original'>Download Original Receipt</a></p>"""
            if driver_id and receipt['driver_id']!=driver_id:warning="<p role='alert' style='color:#b91c1c;font-weight:bold;'>The receipt driver differs from the assigned statement driver. Review the assignment before matching.</p>"
            delete_duplicate=f"""<form method='get' action='/fuel/receipts/{esc(receipt['receipt_id'])}/delete'>
              <input type='hidden' name='compare_batch' value='{esc(batch)}'>
              <input type='hidden' name='compare_entry' value='{esc(entry)}'>
              <button>Delete Duplicate Receipt</button></form>
              <p>Opens confirmation to permanently delete this selected receipt and its fuel purchase. The statement entry is kept.</p>"""
        saved=saved_view()
        scope='&'+urlencode(dict(driver_id=saved['driver_id'])) if saved.get('driver_id') else ''
        back=(f"/fuel/reconciliation/{batch}?unresolved={int(saved['unresolved'])}&page={saved['page']}{scope}#entry-{entry}" if saved.get('batch')==batch else entry_url(batch,entry))
        legacy="<p>The original upload was not retained; these are the saved imported statement fields.</p>" if original is None else ''
        match_current=bool(receipt and is_posted(charge) and review and review['decision']=='matched' and review['transaction_id']==selected and review['fingerprint']==snapshot(receipt,driver_id))
        match_controls=''
        if match_current:
            match_controls="<p role='status' style='color:#15803d;font-weight:bold;'>Match confirmed.</p><button type='button' disabled>Match Confirmed</button>"
        elif receipt and is_posted(charge) and charge['debit_cents'] and driver_id and receipt['driver_id']==driver_id and not (review and review['decision']=='duplicate'):
            version=''.join(f"<input type='hidden' name='expected_review_{key}' value='{esc((review[key] or '') if review else '')}'>" for key in ('decision','transaction_id','fingerprint','reviewed_at'))
            note=request.form.get('note','') if request.method=='POST' else ''
            match_controls=f"""<form method='post' action='/fuel/reconciliation/{batch}/entries/{entry}/review'>
              <input type='hidden' name='action' value='matched'><input type='hidden' name='return_compare' value='1'>
              <input type='hidden' name='transaction_id' value='{esc(selected)}'>
              <input type='hidden' name='expected_receipt_fingerprint' value='{snapshot(receipt,driver_id)}'>{version}
              <label>Review note (required for a date or amount difference)<input name='note' maxlength='1000' value='{esc(note)}'></label>
              <label><input type='checkbox' name='confirmed' value='yes' required style='width:auto;'> I checked the driver, date, station and amount against this receipt.</label>
              <button>Confirm Match</button></form>"""
        elif receipt:
            reason=('Pending or unposted charges are excluded from matching.' if not is_posted(charge) else
                    'Credits / payments cannot be matched as fuel purchases.' if not charge['debit_cents'] else
                    'Restore this removed duplicate entry in reconciliation before matching it.' if review and review['decision']=='duplicate' else
                    'Assign the statement member to the receipt driver before matching.')
            match_controls=f"<p role='status'>{reason}</p>"
        if review and review['decision']=='matched' and review['transaction_id']==selected:
            match_controls+=remove_match_form(batch,entry,review,batch,entry,comparison=True)
        elif review and review['decision']=='unmatched':
            match_controls="<p role='status' style='color:#b91c1c;font-weight:bold;'>Receipt match removed. This entry remains open until you confirm the correct receipt.</p>"+match_controls
        alert=f"<p role='alert' style='color:#b91c1c;font-weight:bold;'>{esc(message)}</p>" if message else ''
        return page(f"""<style>
          .receipt-statement-compare{{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start;}}
          .compare-pane{{min-width:0;overflow-wrap:anywhere;}}.compare-pane table{{table-layout:fixed;}}.compare-pane th{{width:34%;}}
          .comparison-picker{{display:flex;gap:12px;align-items:end;flex-wrap:wrap;}}.comparison-picker label{{flex:1;min-width:220px;}}.comparison-picker button{{width:auto;}}
          .compare-images{{overflow:auto;max-height:78vh;border:1px solid #ddd;background:#f1f3f5;padding:8px;}}
          .compare-receipt-page{{display:block;width:100%;max-width:none;height:auto;margin-bottom:12px;}}
          .compare-zoom{{display:flex;gap:8px;align-items:center;flex-wrap:wrap;}}.compare-zoom button{{width:auto;}}
          .compare-statement-table{{border:2px solid #d97706;}}.compare-statement-table td{{background:#fff3bf;}}
          @media(max-width:800px){{.receipt-statement-compare{{grid-template-columns:minmax(0,1fr);}}}}
          </style><div class='card'><h1>Compare Receipt &amp; Statement</h1>
          <p><a href='{esc(back)}'>Back to This Reconciliation Entry</a></p><p>Review both documents, then use Confirm Match beside the statement entry.</p>
          <form method='get' action='{esc(comparison_url(batch,entry))}' class='comparison-picker'><label>Approved receipt<select name='transaction_id'>{options}</select></label><button>Compare Selected Receipt</button></form>{warning}{alert}</div>
          <div class='receipt-statement-compare'><section class='card compare-pane'><h2>Receipt</h2>{delete_duplicate}<details><summary>Saved Receipt Details</summary>{receipt_details}</details>
          <div class='compare-zoom'><button type='button' data-compare-zoom='out'>Zoom Out</button><button type='button' data-compare-zoom='in'>Zoom In</button><button type='button' data-compare-zoom='fit'>Fit Width</button><span id='compare-zoom-level' aria-live='polite'>100%</span></div>
          <div class='compare-images'>{preview}</div></section>
          <section class='card compare-pane'><h2>Statement Entry</h2><p>{esc(record['original_name'])} · Entry {charge['line_no']}</p>
          <p>Statement member: <strong>{esc(charge['member_name'] or 'Member name not provided')}</strong><br>Assigned driver: <strong>{esc(driver_name)}</strong></p>{legacy}
          <table class='compare-statement-table'>{statement_fields}</table>
          {match_controls}
          <p><a href='/fuel/reconciliation/{batch}/statement#statement-line-{charge['line_no']}' target='_blank' rel='noopener'>Open This Entry in the Full Statement</a></p></section></div>
          <script>(()=>{{let zoom=100;document.querySelectorAll('[data-compare-zoom]').forEach(button=>button.addEventListener('click',()=>{{zoom=button.dataset.compareZoom==='fit'?100:Math.max(50,Math.min(250,zoom+(button.dataset.compareZoom==='in'?25:-25)));document.querySelectorAll('.compare-receipt-page').forEach(image=>image.style.width=zoom+'%');document.getElementById('compare-zoom-level').textContent=zoom+'%';}}));}})();</script>"""),status_code

    @app.post('/fuel/reconciliation/<batch>/members')
    def statement_members(batch):
        if not query_one('SELECT id FROM card_statement_batches WHERE id=?',(batch,)):return fail('Statement not found.',404)
        members=statement_member_names(batch)
        try:
            assignments=[]
            for n,member in enumerate(members):
                raw=request.form.get('member_'+str(n),'')
                driver=int(raw) if raw.isdigit() else None
                if raw and (driver is None or not query_one('SELECT id FROM drivers WHERE id=? AND COALESCE(is_deleted,0)=0',(driver,))):raise ValueError('Choose an active driver or leave the member unassigned.')
                assignments.append((member_key(member),member,driver))
            with closing(db()) as conn:
                try:
                    now=datetime.now().isoformat()
                    for key,member,driver in assignments:
                        run(conn,'''INSERT INTO card_statement_members(member_key,member_name,driver_id,updated_at) VALUES (?,?,?,?)
                            ON CONFLICT(member_key) DO UPDATE SET driver_id=excluded.driver_id,updated_at=excluded.updated_at''',(key,member,driver,now))
                    run(conn,'INSERT INTO card_statement_events(id,batch_id,action,details_json,created_at) VALUES (?,?,?,?,?)',(uuid.uuid4().hex,batch,'driver assignments',json.dumps(assignments),now))
                    conn.commit()
                except Exception:conn.rollback();raise
            return redirect(keep_unresolved_view(batch,'/fuel/reconciliation/'+batch))
        except ValueError as exc:return fail(str(exc))
    @app.post('/fuel/reconciliation/<batch>/entries/<entry>/review')
    def statement_review(batch,entry):
        charge=query_one('SELECT * FROM card_statement_entries WHERE id=? AND batch_id=?',(entry,batch))
        if not charge:return fail('Statement entry not found.',404)
        action=request.form.get('action');note=request.form.get('note','').strip()[:1000]
        return_compare=request.form.get('return_compare')=='1' and action in ('matched','unmatch')
        def review_error(message,code=400):
            return compare_receipt_statement(batch,entry,message=message,status_code=code) if return_compare else fail(message,code)
        try:
            return_batch=request.form.get('return_batch',batch)
            return_entry=request.form.get('return_entry',entry)
            destination=entry_url(return_batch,return_entry)
            if not destination:raise ValueError('The return statement entry no longer exists. Reload the statement.')
            destination=keep_unresolved_view(return_batch,destination)
            with closing(db()) as conn:
                try:
                    if not postgres:conn.execute('BEGIN IMMEDIATE')
                    # Lock a charge while changing its reconciliation, and a receipt before using it.
                    current=run(conn,'SELECT * FROM card_statement_entries WHERE id=?'+(' FOR UPDATE' if postgres else ''),(entry,)).fetchone()
                    if not is_posted(current) and action not in ('reset','unmatch'):raise ValueError('Pending or unposted charges are excluded. Upload a statement showing the charge cleared, posted or settled before reconciling it.')
                    released=None
                    if action=='fuel':
                        run(conn,'UPDATE card_statement_entries SET is_fuel=1 WHERE id=?',(entry,))
                    elif action=='reset':run(conn,'DELETE FROM card_statement_reviews WHERE entry_id=?',(entry,))
                    elif action=='duplicate':
                        previous=run(conn,'SELECT * FROM card_statement_reviews WHERE entry_id=?'+(' FOR UPDATE' if postgres else ''),(entry,)).fetchone()
                        expected=[request.form.get('expected_'+key) for key in ('decision','transaction_id','fingerprint','reviewed_at')]
                        actual=[(previous[key] or '') if previous else '' for key in ('decision','transaction_id','fingerprint','reviewed_at')]
                        if expected!=actual or (previous and previous['decision']=='duplicate'):
                            raise ValueError('This entry changed after you opened the page. Reload and review it before removing it as a duplicate.')
                        released=dict(previous) if previous else None
                        note=note or 'Duplicate statement entry removed by user.'
                        run(conn,"""INSERT INTO card_statement_reviews(entry_id,decision,transaction_id,fingerprint,note,reviewed_at)
                            VALUES (?,'duplicate',NULL,NULL,?,?) ON CONFLICT(entry_id) DO UPDATE SET
                            decision='duplicate',transaction_id=NULL,fingerprint=NULL,note=excluded.note,reviewed_at=excluded.reviewed_at""",(entry,note,datetime.now().isoformat()))
                        raw=request.form.get('return_page','1')
                        return_page=max(1,min(100,int(raw))) if raw.isdigit() and len(raw)<=3 else 1
                        flag=request.form.get('return_unresolved','1' if saved_view().get('unresolved') else '0')
                        destination=f"/fuel/reconciliation/{batch}?unresolved={int(flag=='1')}&page={return_page}#review-entries"
                    elif action=='unmatch':
                        previous=run(conn,'SELECT * FROM card_statement_reviews WHERE entry_id=?'+(' FOR UPDATE' if postgres else ''),(entry,)).fetchone()
                        expected=request.form.get('expected_transaction_id','')
                        fingerprint=request.form.get('expected_fingerprint','')
                        reviewed_at=request.form.get('expected_reviewed_at','')
                        if not expected or not reviewed_at or not previous or previous['decision']!='matched' or previous['transaction_id']!=expected or (previous['fingerprint'] or '')!=fingerprint or previous['reviewed_at']!=reviewed_at:
                            raise ValueError('This match changed after you opened the page. Reload the statement and review the current match before unmatching it.')
                        released=dict(previous)
                        note=note or 'Receipt match removed. Statement entry remains open for review.'
                        run(conn,"UPDATE card_statement_reviews SET decision='unmatched',transaction_id=NULL,fingerprint=NULL,note=?,reviewed_at=? WHERE entry_id=?",(note,datetime.now().isoformat(),entry))
                    elif action in ('matched','ignored'):
                        txid=None;fingerprint=None
                        if action=='ignored':
                            if not note:raise ValueError('Enter a reason for excluding this charge, such as restaurant, interest or duplicate export.')
                        else:
                            if request.form.get('confirmed')!='yes':raise ValueError('Review the charge and receipt, then check the confirmation box.')
                            if charge['credit_cents']:raise ValueError('A credit/payment cannot be matched as a fuel purchase.')
                            if not member_key(charge['member_name']):raise ValueError('This statement entry has no Member Name. Correct the Member Name in the CSV and reupload before matching a receipt, or exclude a non-fuel charge with a reason.')
                            mapping=run(conn,'SELECT driver_id FROM card_statement_members WHERE member_key=?',(member_key(charge['member_name']),)).fetchone()
                            if not mapping or not mapping['driver_id']:raise ValueError('Assign the statement member to a driver first.')
                            txid=request.form.get('transaction_id','')
                            tx=run(conn,'SELECT * FROM fuel_transactions WHERE id=? AND receipt_id IS NOT NULL'+(' FOR UPDATE' if postgres else ''),(txid,)).fetchone()
                            if not tx or tx['driver_id']!=mapping['driver_id']:raise ValueError('Choose an approved receipt for the assigned driver.')
                            if not run(conn,'SELECT id FROM fuel_receipts WHERE id=? AND transaction_id=? AND is_discarded=0',(tx['receipt_id'],tx['id'])).fetchone():raise ValueError('This receipt is not approved.')
                            if return_compare:
                                previous=run(conn,'SELECT * FROM card_statement_reviews WHERE entry_id=?',(entry,)).fetchone()
                                expected=[request.form.get('expected_review_'+key) for key in ('decision','transaction_id','fingerprint','reviewed_at')]
                                actual=[(previous[key] or '') if previous else '' for key in ('decision','transaction_id','fingerprint','reviewed_at')]
                                if expected!=actual or request.form.get('expected_receipt_fingerprint')!=snapshot(tx,mapping['driver_id']):
                                    raise ValueError('The receipt, assignment or match changed after this comparison opened. Review the updated comparison before confirming again.')
                                if previous and previous['decision']=='duplicate':raise ValueError('Restore this removed duplicate entry before matching it.')
                            if (tx['cents']!=charge['debit_cents'] or tx['purchased_on']!=charge['purchased_on']) and not note:raise ValueError('Explain the date or amount difference before confirming this match.')
                            occupied=run(conn,'''SELECT r.entry_id,e.status FROM card_statement_reviews r JOIN card_statement_entries e ON e.id=r.entry_id
                                WHERE r.transaction_id=? AND r.entry_id!=?''',(txid,entry)).fetchone()
                            if occupied and is_posted(occupied):raise ValueError('That receipt is already reconciled to another charge. Review the other match or exclude an overlapping statement entry.')
                            if occupied:
                                run(conn,'UPDATE card_statement_reviews SET transaction_id=NULL,fingerprint=NULL WHERE entry_id=?',(occupied['entry_id'],))
                                run(conn,'INSERT INTO card_statement_events(id,batch_id,entry_id,action,details_json,created_at) VALUES (?,?,?,?,?,?)',
                                    (uuid.uuid4().hex,batch,occupied['entry_id'],'released pending charge receipt',json.dumps(dict(receipt=txid,reason='Pending/unposted charge excluded')),datetime.now().isoformat()))
                            fingerprint=snapshot(tx,mapping['driver_id'])
                        run(conn,'''INSERT INTO card_statement_reviews(entry_id,decision,transaction_id,fingerprint,note,reviewed_at) VALUES (?,?,?,?,?,?)
                            ON CONFLICT(entry_id) DO UPDATE SET decision=excluded.decision,transaction_id=excluded.transaction_id,fingerprint=excluded.fingerprint,note=excluded.note,reviewed_at=excluded.reviewed_at''',
                            (entry,action,txid,fingerprint,note,datetime.now().isoformat()))
                    else:raise ValueError('Choose a reconciliation action.')
                    details=dict(note=note,receipt=request.form.get('transaction_id',''))
                    if released:details.update(receipt=released['transaction_id'],previous_review=released,requested_from=dict(batch=return_batch,entry=return_entry))
                    run(conn,'INSERT INTO card_statement_events(id,batch_id,entry_id,action,details_json,created_at) VALUES (?,?,?,?,?,?)',(uuid.uuid4().hex,batch,entry,action,json.dumps(details),datetime.now().isoformat()))
                    conn.commit()
                except Exception:conn.rollback();raise
            return redirect(comparison_url(batch,entry,request.form['transaction_id'] if action=='matched' else None) if return_compare else destination)
        except ValueError as exc:return review_error(str(exc))
        except Exception:app.logger.exception('Reconciliation failed');return review_error('The match could not be saved. Refresh and review whether the receipt was already used.',409)
    @app.get('/fuel/reconciliation/<batch>/missing.csv')
    def missing_csv(batch):
        if not query_one('SELECT id FROM card_statement_batches WHERE id=?',(batch,)):return fail('Statement not found.',404)
        drivers={r['id']:r['name'] for r in query('SELECT id,name FROM drivers')}
        stream=StringIO(newline='');writer=csv.writer(stream);writer.writerow(['Driver','Statement member','Date','Station / description','Amount','Status'])
        def safe(value):
            value=str(value);return "'"+value if value.lstrip().startswith(('=','+','-','@')) else value
        chosen=driver_filter(request.args.get('driver_id',saved_view().get('driver_id','')))
        for row in driver_rows(rows_for(batch),chosen):
            if row['result']=='Missing receipt':writer.writerow([safe(drivers.get(row['driver_id'],'')),safe(row['member']),row['date'],safe(row['description']),f"{row['debit_cents']/100:.2f}",row['result']])
        return send_file(BytesIO(stream.getvalue().encode('utf-8-sig')),mimetype='text/csv',as_attachment=True,download_name='missing-fuel-receipts.csv')
    @app.get('/fuel/reconciliation/<batch>')
    def statement_view(batch):
        record=query_one('SELECT * FROM card_statement_batches WHERE id=?',(batch,))
        if not record:return fail('Statement not found.',404)
        reviews=load_reviews();rows=rows_for(batch,reviews)
        drivers=query('SELECT id,name,is_deleted FROM drivers ORDER BY name');names={d['id']:d['name'] for d in drivers}
        mapping={r['member_key']:r['driver_id'] for r in query('SELECT * FROM card_statement_members') if r['member_key']}
        missing_members=sum(not member_key(r['member']) for r in rows)
        previous_view=saved_view()
        chosen_driver='' if request.args.get('inspect_match')=='1' else driver_filter(request.args.get('driver_id',previous_view.get('driver_id','')))
        rows=driver_rows(rows,chosen_driver)
        unresolved_only=request.args.get('unresolved','1' if previous_view.get('unresolved') else '0')=='1'
        raw_page=request.args.get('page','1')
        page_no=max(1,int(raw_page)) if raw_page.isdigit() and len(raw_page)<=3 else 1
        view_fields=lambda:f"<input type='hidden' name='return_unresolved' value='{int(unresolved_only)}'><input type='hidden' name='return_page' value='{page_no}'><input type='hidden' name='return_driver_id' value='{esc(chosen_driver)}'>"
        used_matches={r['transaction_id']:r for r in reviews if r['decision']=='matched' and r['transaction_id']}
        entry_reviews={r['entry_id']:r for r in reviews}
        def owner_label(review):
            return names.get(mapping.get(member_key(review['match_member'])),'Unassigned driver')+' / '+review['match_member']
        def unmatch_form(review,return_entry,label='Unmatch Receipt'):
            return remove_match_form(review['match_batch'],review['entry_id'],review,batch,return_entry,view_fields(),label=label)
        excluded=[r for r in rows if not is_posted(r)]
        duplicates=[r for r in rows if r['result']=='Duplicate - removed']
        rows=[r for r in rows if is_posted(r) and r['result']!='Duplicate - removed']
        remaining=sum(not is_resolved(r) for r in rows)
        heading_color='#b91c1c' if remaining else '#15803d'
        progress=f'{remaining} entry(s) need attention.' if remaining else 'All posted entries are resolved.'
        members=statement_member_names(batch);assignment=''
        for n,member in enumerate(members):
            options="<option value=''>Unassigned - choose driver</option>"+''.join(f"<option value='{d['id']}' {'selected' if mapping.get(member_key(member))==d['id'] else ''}>{esc(d['name'])}</option>" for d in drivers if not d['is_deleted'])
            assignment+=f"<label>{esc(member)}<select name='member_{n}'>{options}</select></label>"
        counts=Counter(r['result'] for r in rows)
        totals=' · '.join(f'{esc(label)}: <strong>{count}</strong>' for label,count in sorted(counts.items()))
        missing=[r for r in rows if r['result']=='Missing receipt']
        requests=''
        for driver in sorted({r['driver_id'] for r in missing},key=lambda x:names.get(x,'')):
            items=''.join(f"<li>{r['date']} - {esc(r['description'])} - ${r['debit_cents']/100:,.2f}</li>" for r in missing if r['driver_id']==driver)
            requests+=f"<h3>{esc(names.get(driver,'Unassigned'))}</h3><ul>{items}</ul>"
        all_approved=query('SELECT f.id,f.driver_id,f.purchased_on,f.cents,f.merchant,f.receipt_id FROM fuel_transactions f JOIN fuel_receipts r ON r.id=f.receipt_id AND r.transaction_id=f.id AND r.is_discarded=0 WHERE f.receipt_id IS NOT NULL')
        by_driver={}
        for tx in all_approved:by_driver.setdefault(tx['driver_id'],[]).append(tx)
        view_rows=[row for row in rows if not is_resolved(row)] if unresolved_only else rows
        page_no=min(page_no,max(1,(len(view_rows)+49)//50))
        if request.args.get('inspect_match')!='1':
            session['card_reconciliation_view']=dict(account=account_key(),batch=batch,unresolved=unresolved_only,page=page_no,driver_id=chosen_driver)
        visible=view_rows[(page_no-1)*50:page_no*50]
        mode='unresolved entries only' if unresolved_only else 'all posted entries'
        paging=f'<p>Showing {mode}: {len(view_rows)} of {len(rows)} entries.</p>'
        paging+=f"<p>Entries {(page_no-1)*50+1} through {min(page_no*50,len(view_rows))} of {len(view_rows)}. Missing-receipt list includes all pages.</p>" if view_rows else '<p>No unresolved entries remain.</p>' if unresolved_only else '<p>No cleared, posted or settled charges to reconcile.</p>'
        scope='unresolved=1&' if unresolved_only else ''
        if chosen_driver:scope+=urlencode(dict(driver_id=chosen_driver))+'&'
        if page_no>1:paging+=f"<a href='?{scope}page={page_no-1}'>Previous entries</a> "
        if page_no*50<len(view_rows):paging+=f"<a href='?{scope}page={page_no+1}'>Next entries</a>"
        excluded_html=''.join(f"<li>{esc(r['date'])} - {esc(r['member'])} - ${r['debit_cents']/100:,.2f} - {esc(r['description'])} ({esc(r['status'])})</li>" for r in excluded)
        duplicate_html=''.join(f"""<li>{esc(r['date'])} · {esc(names.get(r['driver_id'],'Unassigned driver'))} / {esc(r['member'])} · ${(r['debit_cents'] or -r['credit_cents'])/100:,.2f} · {esc(r['description'])}
            <form method='post' action='/fuel/reconciliation/{batch}/entries/{r['id']}/review'>{view_fields()}<button name='action' value='reset'>Restore Entry</button></form></li>""" for r in duplicates)
        cards=''
        for row in visible:
            candidates=''
            blocked={}
            for tx in row['candidates']:
                extra=('Different driver: '+str(tx.get('driver_name') or tx['driver_id'])) if tx.get('wrong_driver') else 'Same date/amount/station' if tx['exact'] else 'Check date or amount/station'
                owner=tx.get('matched_elsewhere')
                if owner:
                    extra+=' | Already matched elsewhere: '+owner_label(owner)
                    blocked[tx['id']]=(tx,owner)
                candidates+=f"<option value='{esc(tx['id'])}' {'disabled' if not tx['available'] else ''}>{esc(tx['purchased_on'])} | ${tx['cents']/100:,.2f} | {esc(tx['merchant'])} | {esc(extra)}</option>"
            # An explicit selector also permits a late or differently labeled receipt outside the suggestion window.
            all_receipts=sorted(by_driver.get(row['driver_id'],[]),key=lambda tx:abs((datetime.fromisoformat(tx['purchased_on'])-datetime.fromisoformat(row['date'])).days))[:100]
            offered={t['id'] for t in row['candidates']}
            for tx in all_receipts:
                if tx['id'] not in offered:
                    owner=used_matches.get(tx['id'])
                    occupied=owner and owner['entry_id']!=row['id']
                    extra='Already matched elsewhere: '+owner_label(owner) if occupied else 'Manual review'
                    if occupied:blocked[tx['id']]=(tx,owner)
                    candidates+=f"<option value='{esc(tx['id'])}' {'disabled' if occupied else ''}>{esc(tx['purchased_on'])} | ${tx['cents']/100:,.2f} | {esc(tx['merchant'])} | {esc(extra)}</option>"
            links=' '.join(f"<a href='/fuel/receipts/{esc(tx['receipt_id'])}' target='_blank' rel='noopener'>View {esc(tx['purchased_on'])} receipt (${tx['cents']/100:,.2f})</a> · <a href='{esc(comparison_url(batch,row['id'],tx['id']))}' target='_blank' rel='noopener'>Compare Receipt &amp; Statement</a><br>" for tx in row['candidates'])
            if row['receipt']:links+=f" <a href='/fuel/receipts/{esc(row['receipt']['receipt_id'])}'>View linked receipt</a> · <a href='{esc(comparison_url(batch,row['id'],row['receipt']['id']))}' target='_blank' rel='noopener'>Compare Receipt &amp; Statement</a>"
            conflicts=''
            for tx,owner in blocked.values():
                conflicts+=f"""<section><h4>Receipt: {esc(tx['purchased_on'])} · ${tx['cents']/100:,.2f} · {esc(tx['merchant'])}</h4>
                  <p>Already matched to <strong>{esc(owner_label(owner))}</strong>.</p>
                  <p>Statement: {esc(owner['match_statement'])} · CSV line {owner['match_line']}<br>
                  Charge: {esc(owner['match_date'])} · ${owner['match_cents']/100:,.2f} · {esc(owner['match_description'])}</p>
                  <p><a href='{esc(match_url(owner))}'>Open existing match</a> · <a href='{esc(comparison_url(batch,row['id'],tx['id']))}' target='_blank' rel='noopener'>Compare Receipt &amp; Statement</a></p>{unmatch_form(owner,row['id'])}</section>"""
            if conflicts:conflicts=f"<details><summary>Receipts already matched elsewhere ({len(blocked)}) — view details or unmatch</summary><p>Unmatching releases the receipt and returns the original charge to review. Confirm a new match separately.</p>{conflicts}</details>"
            own_review=entry_reviews.get(row['id'])
            unmatch=unmatch_form(own_review,row['id'],'Remove Receipt Match') if own_review and own_review['decision']=='matched' and own_review['transaction_id'] else ''
            version=''.join(f"<input type='hidden' name='expected_{key}' value='{esc((own_review[key] or '') if own_review else '')}'>" for key in ('decision','transaction_id','fingerprint','reviewed_at'))
            remove_duplicate=f"""<form method='post' action='/fuel/reconciliation/{batch}/entries/{row['id']}/review'>
              {view_fields()}{version}<button name='action' value='duplicate'>Delete Duplicate Entry</button></form>"""
            resolved=is_resolved(row)
            color='#15803d' if resolved else '#b91c1c'
            state='Resolved' if resolved else 'Needs attention'
            amount=row['debit_cents'] or -row['credit_cents']
            cards+=f"""<article class='card' id='entry-{row['id']}' data-reconcile-entry data-reconcile-result='{esc(row['result'])}'>
              <h3 style='color:{color};'><a href='/fuel/reconciliation/{batch}/statement#statement-line-{row['line_no']}' target='_blank' rel='noopener' style='color:inherit;text-decoration:underline;' title='View this entry in the uploaded statement'>{row['date']} - ${amount/100:,.2f} - {esc(row['description'])}</a></h3>
              <p>{esc(row['member'] or 'Member name not provided')} → {esc(names.get(row['driver_id'],'Unassigned driver'))} · Statement: {esc(statement_status(row['status']))}</p>
              <p style='color:{color};font-weight:bold;'>{state}: {esc(row['result'])}</p><p>{esc(row['note'])}</p><p>{links}</p>{unmatch}{conflicts}{remove_duplicate}
              <form method='post' action='/fuel/reconciliation/{batch}/entries/{row['id']}/review'>
              {view_fields()}
              <label>Approved receipt<select name='transaction_id'><option value=''>Choose a receipt to confirm</option>{candidates}</select></label>
              <button formaction='{esc(comparison_url(batch,row['id']))}' formmethod='get' formtarget='_blank'>Compare Selected Receipt &amp; Statement</button>
              <label>Review note / exclusion reason<input name='note' maxlength='1000'></label>
              <label><input name='confirmed' value='yes' type='checkbox' style='width:auto;'> I checked the driver, date, station and amount against this receipt.</label>
              <button name='action' value='matched'>Confirm Receipt Match</button>
              <button name='action' value='ignored'>Exclude with Reason</button>
              <button name='action' value='fuel'>Treat as Fuel</button><button name='action' value='reset'>Reset Review</button></form></article>"""
        driver_form=f"""<form method='get'><input type='hidden' name='unresolved' value='{int(unresolved_only)}'><label>Filter by driver name<select name='driver_id'>
          <option value=''>All drivers</option><option value='unassigned' {'selected' if chosen_driver=='unassigned' else ''}>Unassigned driver</option>
          {''.join(f"<option value='{d['id']}' {'selected' if chosen_driver==str(d['id']) else ''}>{esc(d['name'])}{' (deleted profile)' if d['is_deleted'] else ''}</option>" for d in drivers)}</select></label><button>Apply Driver Filter</button></form>"""
        return page(f"""<div class='card'><h1 style='color:{heading_color};'>Statement Reconciliation</h1><p>{esc(record['original_name'])} · {len(rows)} cleared / posted / settled transactions</p>{driver_form}
          <form method='get' action='/fuel/reconciliation/unmatched-receipts'><button>Show Unmatched Receipts</button></form>
          <p style='color:{heading_color};font-weight:bold;'>{progress}</p>
          {f"<p role='alert'>{missing_members} entry(s) have no Member Name in the uploaded statement. They are retained for review and are not assigned to a driver. Exclude non-fuel entries with a reason, or correct the source CSV before matching.</p>" if missing_members else ''}
          <p>Green means matched or excluded with a reason. Red means confirmation or review is still needed, including credits / payments that need classification.</p>
          <p><a href='/fuel/reconciliation/{batch}/statement' target='_blank' rel='noopener'>Open Uploaded Statement</a></p>
          <p>Pending and other unposted statement charges are excluded from matching, duplicate checks and missing-receipt reports.</p>
          <details><summary>Excluded pending / unposted charges ({len(excluded)})</summary><ul>{excluded_html or '<li>None.</li>'}</ul></details>
          <p>{totals}</p><p>Matches use approved receipts and your driver assignments. A receipt can reconcile only one charge. Recheck flagged date/amount differences. Uploading this statement never adds another fuel purchase.</p>
          <p>Different exports may overlap because this CSV has no transaction IDs. Review repeated charges before confirming them.</p>
          <p>Delete Duplicate Entry removes that statement entry from reconciliation. Receipts stay saved. Restore it below if needed.</p>
          <details><summary>Removed duplicate entries ({len(duplicates)})</summary><ul>{duplicate_html or '<li>None.</li>'}</ul></details>
          <details open><summary>Assign Statement Members to Drivers</summary><form method='post' action='/fuel/reconciliation/{batch}/members'>{view_fields()}<div class='form-grid'>{assignment}</div><button>Save Driver Assignments</button></form></details>
          <h2>Missing Fuel Receipts by Driver</h2>{requests or '<p>No confirmed missing fuel receipts yet. Resolve unassigned drivers and review items before treating the statement as complete.</p>'}
          <a href='/fuel/reconciliation/{batch}/missing.csv?{esc(urlencode(dict(driver_id=chosen_driver)))}'>Download Missing Receipt List</a> · <a href='/fuel/receipts'>Upload Fuel Receipts</a> · <a href='/fuel/reconciliation?all=1'>All Statements / Upload Statement</a>
          <h2 id='review-entries'>Review Entries</h2>
          <form method='get'><input type='hidden' name='driver_id' value='{esc(chosen_driver)}'><button name='unresolved' value='1' aria-pressed='{str(unresolved_only).lower()}'>Show Unresolved Only</button>
          <button name='unresolved' value='0' aria-pressed='{str(not unresolved_only).lower()}'>Show All Entries</button></form>
          {paging}<label>Show entries on this page<select id='reconciliation-filter'><option value=''>All entries on this page</option>{''.join(f"<option value='{esc(label)}'>{esc(label)}</option>" for label in sorted({r['result'] for r in view_rows}))}</select></label></div>
          <div style='display:grid;gap:14px;'>{cards}</div>
          <script>document.getElementById('reconciliation-filter').addEventListener('change',event=>{{document.querySelectorAll('[data-reconcile-entry]').forEach(row=>row.hidden=!!event.target.value&&row.dataset.reconcileResult!==event.target.value);}});</script>""")
