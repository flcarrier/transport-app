"""Driver fuel advances: paid Zelle evidence less explicitly selected fuel receipts."""
import csv,hashlib,json,re
from contextlib import closing
from datetime import datetime
from decimal import Decimal,InvalidOperation
from io import BytesIO,StringIO
from urllib.parse import urlencode
from flask import request,redirect,send_file

PAID={'paid','completed','posted','settled'}
TERMINAL={'canceled','cancelled','failed','rejected','returned'}
HEADERS={'Payment Type','From','To','Amount','Status','Effective Date','Confirmation or Transaction Number'}
PURPOSE_HEADERS={'memo','payment memo','note','notes','payment note','payment notes','message','payment message','description','payment description','purpose','payment purpose','details','payment details'}

def fuel_purpose(row,columns):
    text=' '.join(str(row.get(column) or '') for column in columns).casefold()
    return bool(re.search(r'\bfuel\b',text)) and not re.search(r'\b(?:not|non|no)\s*[-:]?\s*fuel\b',text)

def money_cents(value,signed=False):
    try:
        value=Decimal(str(value).replace('$','').replace(',','').strip())
        if not value.is_finite() or abs(value)>10000000 or (not signed and value<=0) or value!=value.quantize(Decimal('.01')):raise ValueError()
        return int(value*100)
    except (ValueError,InvalidOperation):raise ValueError('Enter a valid amount with up to two decimal places.')

def date_value(value):
    for fmt in ('%Y-%m-%d','%m.%d.%Y','%m/%d/%Y'):
        try:return datetime.strptime(str(value).strip(),fmt).date().isoformat()
        except ValueError:pass
    raise ValueError('Use a valid date.')

def name_key(value):return re.sub(r'\s+',' ',str(value).strip()).casefold()

def parse_zelle(data):
    if not data or len(data)>2*1024*1024:raise ValueError('Choose a bank CSV file under 2 MB.')
    try:text=data.decode('utf-8-sig')
    except UnicodeDecodeError:text=data.decode('cp1252')
    reader=csv.DictReader(StringIO(text,newline=''))
    if not HEADERS.issubset(set(reader.fieldnames or [])):raise ValueError('Use the Zelle CSV export with From, To, Amount, Status, Effective Date, and Confirmation or Transaction Number columns.')
    purpose_columns=[column for column in reader.fieldnames if name_key(column) in PURPOSE_HEADERS]
    if not purpose_columns:raise ValueError('Nothing imported. This CSV has no payment memo, notes or description column. Export the Zelle payment notes so only payments marked fuel can be imported. Driver names alone do not identify fuel advances.')
    rows=[];seen={}
    for line,row in enumerate(reader,2):
        if line>5001:raise ValueError('Upload no more than 5,000 statement rows.')
        if not str(row.get('Payment Type','')).strip().casefold().startswith('zelle'):continue
        if not fuel_purpose(row,purpose_columns):continue
        try:
            account=row['From'].strip();recipient=row['To'].strip();reference=row['Confirmation or Transaction Number'].strip();status=row['Status'].strip()
            date=date_value(row['Effective Date']);cents=money_cents(row['Amount'])
            if str(row.get('Additional Amount','')).strip() and money_cents(row['Additional Amount'],signed=True)!=0:raise ValueError('This row has an additional amount. Export the actual payment amounts without additional amounts.')
            if status.casefold() in PAID and str(row.get('Canceled Date or Failed Date','')).strip():raise ValueError('The paid row also has a cancellation/failure date. Review this bank record first.')
            if not all((account,recipient,reference,status)) or max(map(len,(account,recipient,reference,status)))>250:raise ValueError('Missing or oversized statement details.')
            key=hashlib.sha256(json.dumps([name_key(account),name_key(reference)],ensure_ascii=True).encode()).hexdigest()
            entry=dict(id=key,date=date,account=account,recipient=recipient,recipient_key=name_key(recipient),reference=reference,cents=cents,status=status,line=line)
            if key in seen:
                if seen[key]!=dict(entry,line=seen[key]['line']):raise ValueError('Conflicting rows use the same bank confirmation number.')
                continue
            seen[key]=entry;rows.append(entry)
        except (KeyError,AttributeError,TypeError,ValueError) as exc:raise ValueError(f'CSV line {line}: {exc}')
    if not rows:raise ValueError('Nothing imported. No Zelle payments marked fuel were found in the payment memo, notes or description. Other payments were excluded.')
    return rows

def receipt_fingerprint(row):
    return hashlib.sha256(json.dumps([row['id'],row['driver_id'],row['purchased_on'],row['cents'],row['card'],row['receipt_id']],default=str).encode()).hexdigest()

def build_ledger(account,payments,receipts,start,end):
    if start<account['start_date'] or end<start:raise ValueError('Use a report start on or after the account start, and an end on or after the report start.')
    movements=[dict(date=p['paid_on'],kind='Zelle advance',reference=p['reference_no'],cents=p['cents']) for p in payments if str(p['status']).strip().casefold() in PAID and p['review_state']=='fuel' and account['start_date']<=p['paid_on']<=end]
    movements += [dict(date=r['purchased_on'],kind='Fuel receipt',reference=r['transaction_no'],cents=-r['cents']) for r in receipts if account['start_date']<=r['purchased_on']<=end]
    movements.sort(key=lambda r:(r['date'],0 if r['kind']=='Zelle advance' else 1,r['reference']))
    opening=account['opening_cents']+sum(r['cents'] for r in movements if r['date']<start)
    current=[r for r in movements if r['date']>=start];balance=opening
    for row in current:balance+=row['cents'];row['balance']=balance
    return dict(opening=opening,advances=sum(r['cents'] for r in current if r['cents']>0),receipts=-sum(r['cents'] for r in current if r['cents']<0),closing=balance,rows=current)

def report_pdf(driver,start,end,result,warnings):
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib import colors
    from xml.sax.saxutils import escape
    stream=BytesIO();styles=getSampleStyleSheet();story=[]
    def p(text):return Paragraph(escape(str(text)),styles['BodyText'])
    story+=[Paragraph('Fuel Advance Reconciliation',styles['Title']),p(driver['name']),p(f'{start} through {end}'),Spacer(1,12)]
    def cash(n):return f'${n/100:,.2f}'
    summary=Table([[label,cash(result[key])] for label,key in [('Opening balance','opening'),('Paid Zelle fuel advances','advances'),('Selected approved fuel receipts','receipts'),('Closing balance','closing')]],colWidths=[360,160])
    summary.setStyle(TableStyle([('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#eef3ff')),('FONTNAME',(0,-1),(-1,-1),'Helvetica-Bold'),('BOTTOMPADDING',(0,0),(-1,-1),8)]));story+=[summary,Spacer(1,12)]
    story+=[p(warning) for warning in warnings]
    story+=[p('Positive balance: advance money not yet supported by selected receipts. Negative balance: selected receipts exceed advances. Only imported paid transfers and explicitly selected receipts are included. Company-card receipts are excluded.'),Spacer(1,12)]
    rows=[['Date','Type','Reference','In / Out','Balance']]+[[p(r['date']),p(r['kind']),p(r['reference']),p(cash(r['cents'])),p(cash(r['balance']))] for r in result['rows']]
    table=Table(rows,colWidths=[72,92,176,90,90],repeatRows=1,hAlign='LEFT');table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eef3ff')),('VALIGN',(0,0),(-1,-1),'TOP'),('BOTTOMPADDING',(0,0),(-1,-1),8),('LINEBELOW',(0,0),(-1,0),.5,colors.grey)]));story.append(table)
    SimpleDocTemplate(stream,pagesize=(612,792),leftMargin=46,rightMargin=46,topMargin=36,bottomMargin=36).build(story)
    return stream.getvalue()

def register_advances(app,db,query,query_one,execute,normalize_sql,page,esc,postgres):
    for sql in [
        '''CREATE TABLE IF NOT EXISTS fuel_advance_batches(id TEXT PRIMARY KEY,original_name TEXT NOT NULL,uploaded_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS fuel_advance_recipients(recipient_key TEXT PRIMARY KEY,recipient_name TEXT NOT NULL,driver_id INTEGER)''',
        '''CREATE TABLE IF NOT EXISTS fuel_advance_payments(id TEXT PRIMARY KEY,bank_account TEXT NOT NULL,reference_no TEXT NOT NULL,paid_on TEXT NOT NULL,recipient_key TEXT NOT NULL,recipient_name TEXT NOT NULL,cents INTEGER NOT NULL,status TEXT NOT NULL,driver_id INTEGER,review_state TEXT NOT NULL DEFAULT 'unreviewed')''',
        '''CREATE TABLE IF NOT EXISTS fuel_advance_batch_items(batch_id TEXT NOT NULL,payment_id TEXT NOT NULL,PRIMARY KEY(batch_id,payment_id))''',
        '''CREATE TABLE IF NOT EXISTS fuel_advance_payment_versions(batch_id TEXT NOT NULL,payment_id TEXT NOT NULL,payload_json TEXT NOT NULL,PRIMARY KEY(batch_id,payment_id))''',
        '''CREATE TABLE IF NOT EXISTS fuel_advance_accounts(driver_id INTEGER PRIMARY KEY,start_date TEXT NOT NULL,opening_cents INTEGER NOT NULL,updated_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS fuel_advance_receipts(transaction_id TEXT PRIMARY KEY REFERENCES fuel_transactions(id) ON DELETE CASCADE,driver_id INTEGER NOT NULL,funding TEXT NOT NULL,fingerprint TEXT NOT NULL,reviewed_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS fuel_advance_events(id TEXT PRIMARY KEY,action TEXT NOT NULL,details_json TEXT NOT NULL,created_at TEXT NOT NULL)''']:
        execute(sql)
    def run(conn,sql,args=()):
        cur=conn.cursor();cur.execute(normalize_sql(sql) if postgres else sql,args);return cur
    def begin(conn):
        if postgres:run(conn,'SELECT pg_advisory_xact_lock(73012604)')
        else:run(conn,'BEGIN IMMEDIATE')
    def event(conn,action,details):run(conn,'INSERT INTO fuel_advance_events VALUES (?,?,?,?)',(hashlib.sha256((datetime.now().isoformat()+action+json.dumps(details,sort_keys=True)).encode()).hexdigest(),action,json.dumps(details,sort_keys=True),datetime.now().isoformat()))
    def fail(message):return page(f"<div class='card'><h1>Fuel Advances</h1><p role='alert'>{esc(message)}</p><a href='/fuel/advances'>Back to Fuel Advances</a></div>"),400
    def active_driver(raw):
        if not str(raw).isdigit():raise ValueError('Choose an active driver.')
        driver=query_one('SELECT * FROM drivers WHERE id=? AND COALESCE(is_deleted,0)=0',(int(raw),))
        if not driver:raise ValueError('Choose an active driver.')
        return driver
    def receipt_rows(driver_id):
        return [dict(row) for row in query('''SELECT f.*,r.original_name,a.funding,a.driver_id AS assigned_driver,a.fingerprint FROM fuel_transactions f
            JOIN fuel_receipts r ON r.id=f.receipt_id AND r.transaction_id=f.id AND r.is_discarded=0
            LEFT JOIN fuel_advance_receipts a ON a.transaction_id=f.id WHERE f.driver_id=? ORDER BY f.purchased_on,f.id''',(driver_id,))]
    def context():
        driver=active_driver(request.args.get('driver_id',''));account=query_one('SELECT * FROM fuel_advance_accounts WHERE driver_id=?',(driver['id'],))
        if not account:raise ValueError('Set this driver\'s account start date and opening balance first.')
        start=date_value(request.args.get('start') or account['start_date']);end=date_value(request.args.get('end') or datetime.now().date().isoformat())
        receipts=receipt_rows(driver['id']);selected=[];unreviewed=stale=0
        for row in receipts:
            if not account['start_date']<=row['purchased_on']<=end:continue
            valid=row['assigned_driver']==driver['id'] and row['fingerprint']==receipt_fingerprint(row)
            if not valid:unreviewed+=1
            if row['funding'] and not valid:stale+=1
            if valid and row['funding']=='advance':selected.append(row)
        # Include reassigned receipts in the original driver's warning rather than silently losing them.
        moved=query_one('''SELECT COUNT(*) n FROM fuel_advance_receipts a JOIN fuel_transactions f ON f.id=a.transaction_id
            WHERE a.funding='advance' AND a.driver_id=? AND f.driver_id!=a.driver_id''',(driver['id'],))['n']
        payments=query('SELECT * FROM fuel_advance_payments WHERE driver_id=?',(driver['id'],))
        result=build_ledger(account,payments,selected,start,end)
        pending=sum(p['review_state']=='unreviewed' and p['status'].strip().casefold() in PAID and account['start_date']<=p['paid_on']<=end for p in payments)
        warnings=[]
        if unreviewed or pending or moved:warnings.append(f'Needs review: {unreviewed} receipt(s), {pending} paid transfer(s), {moved} receipt(s) moved to another driver. The balance excludes these items.')
        if stale:warnings.append('Previously reviewed receipts changed. Confirm their funding again before relying on the balance.')
        return driver,account,start,end,result,warnings,receipts

    @app.route('/fuel/advances/import',methods=['POST'])
    def import_advances():
        source=request.files.get('file')
        if not source or not source.filename:return fail('Choose a Zelle bank CSV file.')
        try:data=source.read(2*1024*1024+1);rows=parse_zelle(data)
        except ValueError as exc:return fail(str(exc))
        batch=hashlib.sha256(data).hexdigest()
        with closing(db()) as conn:
            try:
                begin(conn)
                run(conn,'INSERT INTO fuel_advance_batches VALUES (?,?,?) ON CONFLICT(id) DO NOTHING',(batch,source.filename[:200],datetime.now().isoformat()))
                for row in rows:
                    run(conn,'INSERT INTO fuel_advance_recipients(recipient_key,recipient_name) VALUES (?,?) ON CONFLICT(recipient_key) DO NOTHING',(row['recipient_key'],row['recipient']))
                    old=run(conn,'SELECT * FROM fuel_advance_payments WHERE id=?',(row['id'],)).fetchone()
                    if old:
                        was_paid=old['status'].strip().casefold() in PAID;now_paid=row['status'].casefold() in PAID
                        if was_paid and now_paid and (old['cents']!=row['cents'] or old['paid_on']!=row['date'] or old['recipient_key']!=row['recipient_key']):raise ValueError('A paid confirmation number has different details. Nothing was imported; review the bank export.')
                        rank=lambda status:3 if status.casefold() in TERMINAL else 2 if status.casefold() in PAID else 1
                        if rank(row['status'])>rank(old['status'].strip()):
                            mapping=run(conn,'SELECT driver_id FROM fuel_advance_recipients WHERE recipient_key=?',(row['recipient_key'],)).fetchone()
                            assigned=old['driver_id'] if old['recipient_key']==row['recipient_key'] else mapping['driver_id']
                            run(conn,"UPDATE fuel_advance_payments SET paid_on=?,cents=?,recipient_key=?,recipient_name=?,status=?,driver_id=?,review_state='unreviewed' WHERE id=?",(row['date'],row['cents'],row['recipient_key'],row['recipient'],row['status'],assigned,row['id']))
                    else:
                        mapping=run(conn,'SELECT driver_id FROM fuel_advance_recipients WHERE recipient_key=?',(row['recipient_key'],)).fetchone()
                        run(conn,'''INSERT INTO fuel_advance_payments(id,bank_account,reference_no,paid_on,recipient_key,recipient_name,cents,status,driver_id)
                            VALUES (?,?,?,?,?,?,?,?,?)''',(row['id'],row['account'],row['reference'],row['date'],row['recipient_key'],row['recipient'],row['cents'],row['status'],mapping['driver_id']))
                    run(conn,'INSERT INTO fuel_advance_batch_items VALUES (?,?) ON CONFLICT(batch_id,payment_id) DO NOTHING',(batch,row['id']))
                    run(conn,'INSERT INTO fuel_advance_payment_versions VALUES (?,?,?) ON CONFLICT(batch_id,payment_id) DO NOTHING',(batch,row['id'],json.dumps(row,sort_keys=True)))
                event(conn,'statement imported',dict(batch=batch,rows=len(rows)));conn.commit()
            except ValueError as exc:conn.rollback();return fail(str(exc))
            except Exception:conn.rollback();app.logger.exception('Zelle import failed');return fail('The file could not be saved. Nothing was imported; try again.')
        return redirect('/fuel/advances?batch='+batch)

    @app.route('/fuel/advances/recipient',methods=['POST'])
    def assign_recipient():
        try:driver=active_driver(request.form.get('driver_id'));key=request.form.get('recipient_key','')
        except ValueError as exc:return fail(str(exc))
        if not query_one('SELECT recipient_key FROM fuel_advance_recipients WHERE recipient_key=?',(key,)):return fail('Recipient not found.')
        with closing(db()) as conn:
            try:
                begin(conn);run(conn,'UPDATE fuel_advance_recipients SET driver_id=? WHERE recipient_key=?',(driver['id'],key))
                run(conn,"UPDATE fuel_advance_payments SET driver_id=? WHERE recipient_key=? AND review_state='unreviewed'",(driver['id'],key))
                event(conn,'recipient assigned',dict(recipient=key,driver=driver['id']));conn.commit()
            except Exception:conn.rollback();raise
        return redirect('/fuel/advances?driver_id='+str(driver['id']))

    @app.route('/fuel/advances/payments',methods=['POST'])
    def review_payments():
        ids=list(dict.fromkeys(request.form.getlist('payment_ids')));action=request.form.get('action')
        if not ids or len(ids)>5000 or action not in ('fuel','excluded','unreviewed'):return fail('Select payments and a review action.')
        try:driver=active_driver(request.form.get('driver_id')) if action=='fuel' else None
        except ValueError as exc:return fail(str(exc))
        with closing(db()) as conn:
            try:
                begin(conn)
                for id in ids:
                    row=run(conn,'SELECT * FROM fuel_advance_payments WHERE id=?',(id,)).fetchone()
                    if not row:raise ValueError('A selected payment no longer exists.')
                    if action=='fuel' and row['status'].strip().casefold() not in PAID:raise ValueError('Pending, canceled and failed payments cannot count as fuel advances.')
                    run(conn,'UPDATE fuel_advance_payments SET review_state=?,driver_id=? WHERE id=?',(action,driver['id'] if driver else row['driver_id'],id))
                event(conn,'payments reviewed',dict(ids=ids,action=action,driver=driver['id'] if driver else None));conn.commit()
            except ValueError as exc:conn.rollback();return fail(str(exc))
            except Exception:conn.rollback();raise
        return redirect('/fuel/advances?'+urlencode(dict(driver_id=driver['id'])) if driver else '/fuel/advances')

    @app.route('/fuel/advances/account',methods=['POST'])
    def account_settings():
        try:driver=active_driver(request.form.get('driver_id'));start=date_value(request.form.get('start_date'));opening=money_cents(request.form.get('opening_balance'),signed=True)
        except ValueError as exc:return fail(str(exc))
        with closing(db()) as conn:
            try:
                begin(conn);run(conn,'''INSERT INTO fuel_advance_accounts VALUES (?,?,?,?) ON CONFLICT(driver_id) DO UPDATE
                    SET start_date=excluded.start_date,opening_cents=excluded.opening_cents,updated_at=excluded.updated_at''',(driver['id'],start,opening,datetime.now().isoformat()))
                event(conn,'opening balance set',dict(driver=driver['id'],date=start,cents=opening));conn.commit()
            except Exception:conn.rollback();raise
        return redirect('/fuel/advances?driver_id='+str(driver['id']))

    @app.route('/fuel/advances/receipts',methods=['POST'])
    def classify_receipts():
        ids=list(dict.fromkeys(request.form.getlist('transaction_ids')));funding=request.form.get('funding')
        if not ids or len(ids)>5000 or funding not in ('advance','company_card','other','unreviewed'):return fail('Select receipts and how they were paid.')
        try:driver=active_driver(request.form.get('driver_id'))
        except ValueError as exc:return fail(str(exc))
        with closing(db()) as conn:
            try:
                begin(conn)
                for id in ids:
                    row=run(conn,'''SELECT f.* FROM fuel_transactions f JOIN fuel_receipts r ON r.id=f.receipt_id AND r.transaction_id=f.id
                        WHERE f.id=? AND f.driver_id=? AND r.is_discarded=0''',(id,driver['id'])).fetchone()
                    if not row:raise ValueError('A receipt is deleted, not approved, or belongs to another driver. Reload the list.')
                    if funding=='unreviewed':run(conn,'DELETE FROM fuel_advance_receipts WHERE transaction_id=?',(id,))
                    else:run(conn,'''INSERT INTO fuel_advance_receipts VALUES (?,?,?,?,?) ON CONFLICT(transaction_id) DO UPDATE
                        SET driver_id=excluded.driver_id,funding=excluded.funding,fingerprint=excluded.fingerprint,reviewed_at=excluded.reviewed_at''',(id,driver['id'],funding,receipt_fingerprint(row),datetime.now().isoformat()))
                event(conn,'receipt funding reviewed',dict(ids=ids,driver=driver['id'],funding=funding));conn.commit()
            except ValueError as exc:conn.rollback();return fail(str(exc))
            except Exception:conn.rollback();raise
        return redirect('/fuel/advances?driver_id='+str(driver['id']))

    @app.route('/fuel/advances/report.pdf')
    def advance_pdf():
        try:driver,account,start,end,result,warnings,receipts=context()
        except (ValueError,TypeError) as exc:return fail(str(exc))
        return send_file(BytesIO(report_pdf(driver,start,end,result,warnings)),mimetype='application/pdf',as_attachment=True,download_name=f'fuel_advances_driver_{driver["id"]}_{start}_to_{end}.pdf')

    @app.route('/fuel/advances')
    def advances_page():
        drivers=query('SELECT id,name FROM drivers WHERE COALESCE(is_deleted,0)=0 ORDER BY name')
        def options(chosen=''):
            return "<option value=''>Choose driver</option>"+''.join(f"<option value='{d['id']}' {'selected' if str(chosen)==str(d['id']) else ''}>{esc(d['name'])}</option>" for d in drivers)
        chosen=request.args.get('driver_id','');driver=None;account=None;report='';receipt_html='';setup=''
        def cash(value):return f'${value/100:,.2f}'
        if chosen:
            try:driver=active_driver(chosen)
            except ValueError as exc:return fail(str(exc))
            account=query_one('SELECT * FROM fuel_advance_accounts WHERE driver_id=?',(driver['id'],))
            first=query_one('SELECT MIN(paid_on) AS first_date FROM fuel_advance_payments WHERE driver_id=?',(driver['id'],))['first_date']
            setup=f"""<details class='card' {'open' if not account else ''}><summary>Account start / opening balance</summary>
              <p>Opening balance is money held immediately before the account start. Enter 0 only when there was no prior balance. Changing this updates every report for this driver.</p>
              <form method='post' action='/fuel/advances/account'><input type='hidden' name='driver_id' value='{driver['id']}'>
              <label>Account start date<input name='start_date' type='date' value='{esc(account['start_date'] if account else first or '')}' required></label>
              <label>Opening balance ($)<input name='opening_balance' type='number' step='0.01' value='{account['opening_cents']/100 if account else ''}' required></label><button>Save Opening Balance</button></form></details>"""
            if account:
                try:_,_,start,end,result,warnings,receipts=context()
                except (ValueError,TypeError) as exc:return fail(str(exc))
                warning_html=''.join(f"<p role='alert' style='color:#9a5b00;'>{esc(w)}</p>" for w in warnings)
                color='#166534' if result['closing']==0 and not warnings else '#b91c1c' if result['closing']<0 else '#9a5b00'
                entries=''.join(f"<tr><td>{r['date']}</td><td>{esc(r['kind'])}</td><td>{esc(r['reference'])}</td><td>{cash(r['cents'])}</td><td>{cash(r['balance'])}</td></tr>" for r in result['rows'])
                report=f"""<div class='card'><h2>{esc(driver['name'])}: fuel advance balance</h2>{warning_html}
                  <form method='get'><input type='hidden' name='driver_id' value='{driver['id']}'><label>From<input type='date' name='start' value='{start}' required></label><label>Through<input type='date' name='end' value='{end}' required></label><button>Run Reconciliation</button></form>
                  <table><tr><th>Opening balance</th><td>{cash(result['opening'])}</td></tr><tr><th>Paid Zelle fuel advances</th><td>{cash(result['advances'])}</td></tr><tr><th>Selected approved fuel receipts</th><td>{cash(result['receipts'])}</td></tr><tr><th>Closing balance</th><td style='color:{color};font-weight:bold;'>{cash(result['closing'])}</td></tr></table>
                  <p>Opening + paid advances - selected fuel receipts = closing. Positive: money not yet supported by selected receipts. Negative: receipts exceed advances. Balances carry forward from the account start ({account['start_date']}). Only imported records are included.</p>
                  <a href='/fuel/advances/report.pdf?{urlencode(dict(driver_id=driver['id'],start=start,end=end))}'>Download Reconciliation PDF</a>
                  <div style='overflow:auto;'><table><tr><th>Date</th><th>Type</th><th>Reference</th><th>In / Out</th><th>Balance</th></tr>{entries or '<tr><td colspan="5">No movements in these dates.</td></tr>'}</table></div></div>"""
            receipts=receipt_rows(driver['id']);receipt_items=''
            for r in receipts:
                valid=r['assigned_driver']==driver['id'] and r['fingerprint']==receipt_fingerprint(r)
                label={'advance':'Fuel advance','company_card':'Company card - excluded','other':'Other funds - excluded'}.get(r['funding'],'Choose funding') if valid else 'Review again' if r['funding'] else 'Choose funding'
                receipt_items+=f"<tr><td><input type='checkbox' name='transaction_ids' value='{r['id']}' style='width:auto;'></td><td>{r['purchased_on']}</td><td>{esc(r['merchant'])}<br>{esc(r['transaction_no'])}</td><td>{cash(r['cents'])}</td><td>{label}</td><td><a href='/fuel/receipts/{r['receipt_id']}' target='_blank' rel='noopener'>View Receipt</a></td></tr>"
            receipt_html=f"""<div class='card'><h2>Choose how {esc(driver['name'])}'s receipts were paid</h2><p>Only receipts marked Fuel advance reduce this balance. Company-card receipts stay in the program and are excluded here. Each receipt counts once. Changes to a receipt's date, amount, card or driver require funding review again.</p>
              <form method='post' action='/fuel/advances/receipts'><input type='hidden' name='driver_id' value='{driver['id']}'>
              <label>Funding<select name='funding'><option value='advance'>Paid from fuel advance</option><option value='company_card'>Paid with company card - exclude</option><option value='other'>Paid with other funds - exclude</option><option value='unreviewed'>Clear funding choice</option></select></label><button>Apply to Selected Receipts</button>
              <div style='overflow:auto;'><table><tr><th>Select</th><th>Date</th><th>Station / Receipt</th><th>Amount</th><th>Funding</th><th>Paperwork</th></tr>{receipt_items or '<tr><td colspan="6">No approved receipts assigned to this driver.</td></tr>'}</table></div></form></div>"""
        recipients=query('SELECT * FROM fuel_advance_recipients ORDER BY recipient_name');recipient_html=''
        for r in recipients:
            recipient_html+=f"<form method='post' action='/fuel/advances/recipient'><input type='hidden' name='recipient_key' value='{esc(r['recipient_key'])}'><label>{esc(r['recipient_name'])}<select name='driver_id' required>{options(r['driver_id'])}</select></label><button>Save Recipient Driver</button></form>"
        payments=query('SELECT * FROM fuel_advance_payments ORDER BY paid_on DESC,id');payment_rows=''
        names={r['id']:r['name'] for r in drivers}
        for r in payments:
            is_paid=r['status'].strip().casefold() in PAID
            payment_rows+=f"<tr><td><input style='width:auto;' type='checkbox' name='payment_ids' value='{r['id']}'></td><td>{r['paid_on']}</td><td>{esc(r['recipient_name'])}</td><td>{esc(names.get(r['driver_id'],'Unassigned'))}</td><td>{cash(r['cents'])}</td><td>{esc(r['reference_no'])}</td><td>{esc(r['status'])}{'' if is_paid else ' - excluded'}</td><td>{esc(r['review_state'])}</td></tr>"
        batch=request.args.get('batch','');notice=''
        if batch:
            count=query_one('SELECT COUNT(*) n FROM fuel_advance_batch_items WHERE batch_id=?',(batch,))['n'];notice=f"<p role='status'>Statement saved: {count} Zelle payment(s). Reuploads do not add duplicate transfers. Review which paid transfers are fuel advances below.</p>"
        return page(f"""<div class='card'><h1>Fuel Advances</h1>{notice}<p>Reconcile money sent in advance against the driver's approved fuel receipts. Pending, canceled and failed transfers are excluded. Importing a statement does not create fuel expenses or initiate payments.</p>
          <p>Only Zelle payments explicitly marked fuel in a payment memo, notes, description or purpose column are imported. Other payments are skipped. A bank export without payment notes cannot identify fuel advances.</p>
          <form method='post' action='/fuel/advances/import' enctype='multipart/form-data'><label>Zelle bank statement CSV with payment notes<input type='file' name='file' accept='.csv,text/csv' required></label><button>Upload Zelle Statement</button></form>
          <form method='get'><label>Driver<select name='driver_id' required>{options(chosen)}</select></label><button>Open Driver Reconciliation</button></form></div>{setup}{report}{receipt_html}
          <details class='card'><summary>Bank recipient names / driver assignments</summary><p>These defaults apply to new and unreviewed transfers. Previously reviewed fuel advances keep their assigned driver.</p>{recipient_html or '<p>Upload a statement first.</p>'}</details>
          <div class='card'><h2>Review Zelle Transfers</h2><p>Select paid transfers that were fuel advances, then choose the driver. Other transfers can be excluded. Unreviewed transfers are not counted.</p>
          <form method='post' action='/fuel/advances/payments'><label>Driver for selected fuel advances<select name='driver_id'>{options(chosen)}</select></label><button name='action' value='fuel'>Use Selected as Fuel Advances</button><button name='action' value='excluded'>Exclude Selected - Not Fuel</button><button name='action' value='unreviewed'>Clear Selected Review</button>
          <div style='overflow:auto;'><table><tr><th>Select</th><th>Date</th><th>Bank recipient</th><th>Driver</th><th>Amount</th><th>Confirmation</th><th>Bank status</th><th>Review</th></tr>{payment_rows or '<tr><td colspan="8">No Zelle statements uploaded.</td></tr>'}</table></div></form></div>""")
