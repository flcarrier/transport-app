"""Private paper-log uploads, reviewed coverage, HOS review and annotated copies."""
import base64,calendar,hashlib,json,re,uuid
from collections import defaultdict
from contextlib import closing
from datetime import date,datetime,timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode
from flask import request,redirect,send_file,jsonify,session,g
from PIL import Image,ImageOps
from pypdf import PdfReader,PdfWriter
from pypdf.annotations import Highlight,Text,Rectangle
from pypdf.generic import ArrayObject,FloatObject,NameObject
from logbook_rules import day,dates,normalize_records,expanded_documents,audit_logs,date_suggestions,RULE_URL,finding_label
from logbook_handwriting import register_handwriting,available as handwriting_available,PDF_RENDER_LOCK
from logbook_automatic import register_automatic,automatic_panel

MAX_BYTES=16*1024*1024


def whatsapp_number(value):
    """Optional international digits; an unprefixed U.S. ten-digit number gets 1."""
    raw=str(value or '').strip()
    if not raw:return ''
    if len(raw)>40 or not re.fullmatch(r'\+?[0-9(). \-]+',raw):
        raise ValueError('Enter a WhatsApp phone number with country code, using digits and phone punctuation only.')
    number=re.sub(r'[^0-9]','',raw)
    if len(number)==10 and not raw.startswith('+'):number='1'+number
    if not re.fullmatch(r'[1-9][0-9]{7,14}',number):
        raise ValueError('Enter a WhatsApp number with 8 to 15 digits including its country code (example: +1 305 555 0123).')
    return number


def date_ranges(values):
    groups=[]
    for value in sorted(set(values)):
        if groups and day(value)==day(groups[-1][1])+timedelta(days=1):groups[-1][1]=value
        else:groups.append([value,value])
    return [a if a==b else f'{a} through {b}' for a,b in groups]


def whatsapp_message(driver,start,end,issues,missing):
    """Bound the click-to-chat text; the PDF retains every date and finding."""
    name=str(driver['name']).replace('\r',' ').replace('\n',' ')[:120]
    lines=[f'Hi {name},',f'Log book review: {start} through {end}.']
    by_day=defaultdict(set)
    for issue in issues:by_day[issue['date']].add(finding_label(issue))
    sections=[(f"Missing or not yet reviewed logs ({len(missing)} day{'s' if len(missing)!=1 else ''}):",date_ranges(missing)),
              (f"Logs needing review ({len(by_day)} day{'s' if len(by_day)!=1 else ''}, {len(issues)} finding{'s' if len(issues)!=1 else ''}):",
               [value+': '+ '; '.join(sorted(labels)) for value,labels in sorted(by_day.items())])]
    for heading,items in sections:
        lines+=['',heading]
        if not items:lines.append('None.');continue
        for n,item in enumerate(items):
            if sum(len(s)+1 for s in lines)+len(item)>1450:
                lines.append(f'Additional {len(items)-n} item(s) are listed in the PDF report.');break
            lines.append('- '+item)
    lines+=['','Please send any missing logs and review the findings against your actual records. See the accompanying PDF report for the dates and details.']
    return '\n'.join(lines)

def scan_pages(data):
    with PDF_RENDER_LOCK:return _scan_pages(data)

def _scan_pages(data):
    pages=[]
    def add(image,text=''):
        image.thumbnail((1800,1800));out=BytesIO();image.save(out,'JPEG',quality=88)
        pages.append(dict(image=base64.b64encode(out.getvalue()).decode(),text=text[:50000]))
    if data.startswith(b'%PDF-'):
        reader=PdfReader(BytesIO(data))
        if reader.is_encrypted or not 1<=len(reader.pages)<=32:raise ValueError('Use an unlocked PDF with 1 to 32 pages.')
        import pypdfium2 as pdfium
        document=pdfium.PdfDocument(data)
        try:
            for n,page in enumerate(reader.pages):
                source=document[n]
                try:
                    bitmap=source.render(scale=min(2,1800/max(source.get_size())))
                    try:add(bitmap.to_pil().convert('RGB'),page.extract_text() or '')
                    finally:bitmap.close()
                finally:source.close()
        finally:document.close()
        mime='application/pdf'
    else:
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:pass
        with Image.open(BytesIO(data)) as source:
            if not 1<=getattr(source,'n_frames',1)<=32:raise ValueError('Use an image with at most 32 pages.')
            for n in range(getattr(source,'n_frames',1)):
                source.seek(n);add(ImageOps.exif_transpose(source).convert('RGB'))
            mime=Image.MIME.get(source.format,'application/octet-stream')
    return pages,mime

def review_pdf(document,issues):
    data=base64.b64decode(document['original_base64']);writer=PdfWriter()
    if data.startswith(b'%PDF-'):
        for page in PdfReader(BytesIO(data)).pages:
            if page.rotation:page.transfer_rotation_to_content()
            writer.add_page(page)
    else:
        for preview in json.loads(document['pages_json']):
            with Image.open(BytesIO(base64.b64decode(preview['image']))) as source:
                image=source.convert('RGB');output=BytesIO();image.save(output,'PDF');image.close()
            writer.add_page(PdfReader(BytesIO(output.getvalue())).pages[0])
    page_notes=defaultdict(list)
    for issue in issues:
        if issue['upload_id']!=document['id']:continue
        n=issue['page'];page=writer.pages[n];crop=page.cropbox
        width,height=float(crop.width),float(crop.height);left,bottom=float(crop.left),float(crop.bottom)
        precise=bool(issue.get('box')) and (issue.get('start') is not None or issue['code'] in ('MANUAL_REVIEW','FIELD_REVIEW','CARRIER_REVIEW','TOTALS_REVIEW','RECAP_REVIEW','DATE_REVIEW'))
        box=issue['box'] if precise else [.03,.02,.97,.08]
        x0,y0,x1,y1=box
        if precise and issue.get('start') is not None:
            span=x1-x0;x1=x0+span*issue['end']/1440;x0+=span*issue['start']/1440
            if x1-x0<.006:x1=min(1,x0+.006)
        rect=(left+x0*width,bottom+(1-y1)*height,left+x1*width,bottom+(1-y0)*height)
        quad=ArrayObject([FloatObject(v) for v in (rect[0],rect[3],rect[2],rect[3],rect[0],rect[1],rect[2],rect[1])])
        note=f"{issue['date']} - {finding_label(issue)}: {issue['message']}"
        if precise:
            annotation=Highlight(rect=rect,quad_points=quad,highlight_color='ffb000',printing=True)
            annotation[NameObject('/CA')]=FloatObject(.25)
            writer.add_annotation(n,annotation)
        else:note+=' Page-level finding; no specific time area was established.'
        if issue.get('review_note'):note+=' Reviewer note: '+issue['review_note']
        if precise:writer.add_annotation(n,Text(rect=(rect[0],rect[3]-18,rect[0]+18,rect[3]),text=note))
        else:page_notes[n].append(note)
    for n,notes in page_notes.items():
        crop=writer.pages[n].cropbox;left,bottom=float(crop.left),float(crop.bottom);width,height=float(crop.width),float(crop.height)
        rect=(left+.03*width,bottom+.92*height,left+.97*width,bottom+.98*height)
        marker=Rectangle(rect=rect);marker[NameObject('/C')]=ArrayObject([FloatObject(1),FloatObject(.4),FloatObject(0)])
        writer.add_annotation(n,marker);writer.add_annotation(n,Text(rect=(rect[0],rect[3]-18,rect[0]+18,rect[3]),text='\n\n'.join(notes)))
    writer.add_metadata({'/Title':'Log Book Review Copy - original retained'})
    result=BytesIO();writer.write(result);return result.getvalue()

def issue_report(driver,start,end,issues,missing,provisional=False,records=None):
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib import colors
    from xml.sax.saxutils import escape
    stream=BytesIO();styles=getSampleStyleSheet();p=lambda s:Paragraph(escape(str(s)),styles['BodyText'])
    notice='Automatic DOT review of unconfirmed scan readings. Findings can be recognition errors. Confirm dates, graph lines, required fields and prior duty history before approving. Calendar coverage is not certified. Confirm paper-log / ELD exemption eligibility separately; the scan does not establish an exemption.' if provisional else 'Review aid based on confirmed transcriptions. Missing history, special rules and unreadable handwriting require review. Corrected logs must accurately reflect the driver\'s actual activities; this report does not change the original log.'
    story=[Paragraph('Automatic DOT Review - Draft' if provisional else 'Log Books - Issues and Missing Days',styles['Title']),p(driver['name']),p(f'{start} through {end} - U.S. property carrying 70 hours / 8 days'),Spacer(1,10),p(notice),Spacer(1,10)]
    rows=[['Date','Needs attention','Source']]
    for value in missing:rows.append([p(value),p('Log not received / reviewed'),p('No reviewed record covering this day')])
    for issue in issues:
        rows.append([p(issue['date']),p(finding_label(issue)+': '+issue['message']),p(f"{issue['original_name']} - page {issue['page']+1}")])
    if len(rows)==1:rows.append([p(''),p('No outstanding findings in the entered data.'),p('This is not a compliance certificate.')])
    table=Table(rows,colWidths=[70,285,165],repeatRows=1)
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eef3ff')),('VALIGN',(0,0),(-1,-1),'TOP'),('BOTTOMPADDING',(0,0),(-1,-1),8),('LINEBELOW',(0,0),(-1,0),.5,colors.grey)]));story.append(table)
    if provisional and records:
        story += [Spacer(1,14),Paragraph('Read Duty Totals - Verify Against Scan',styles['Heading2'])]
        hours=[[p(t) for t in ('Date / source','Driving','Other duty','Rest','Total duty')]]
        for r in sorted(records,key=lambda r:(r['start'],r['page'])):
            totals={s:sum(e['end']-e['start'] for e in r['events'] if e['status']==s)/60 for s in ('driving','on','off','sleeper')}
            if r['kind']=='off_range':totals['off']=24
            label=r['start']+(' through '+r['end'] if r['kind']=='off_range' and r['end']!=r['start'] else '')+f" (page {r['page']+1})"
            hours.append([p(label),p(f"{totals['driving']:g}"),p(f"{totals['on']:g}"),p(f"{totals['off']+totals['sleeper']:g}"),p(f"{totals['driving']+totals['on']:g}")])
        t=Table(hours,colWidths=[200,80,80,80,80],repeatRows=1);t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eef3ff')),('VALIGN',(0,0),(-1,-1),'TOP'),('BOTTOMPADDING',(0,0),(-1,-1),7)]));story.append(t)
        story += [Spacer(1,8),p('Hours are scan transcriptions, not confirmation of actual activity. Missing dates, duplicate dates and unreadable periods prevent a complete check. A 70-hour assessment needs contiguous prior duty history or a confirmed 34-hour restart; do not treat a simple total as a clearance.')]
    story+=[Spacer(1,10),p('Rules: '+RULE_URL),p('Recordkeeping: https://www.ecfr.gov/current/title-49/section-395.8')]
    SimpleDocTemplate(stream,pagesize=(612,792),leftMargin=46,rightMargin=46,topMargin=35,bottomMargin=35).build(story)
    return stream.getvalue()

def register_logbooks(app,db,query,query_one,execute,normalize_sql,page,esc,postgres):
    if postgres:execute('ALTER TABLE drivers ADD COLUMN IF NOT EXISTS whatsapp_number TEXT')
    elif 'whatsapp_number' not in {r['name'] for r in query('PRAGMA table_info(drivers)')}:
        execute('ALTER TABLE drivers ADD COLUMN whatsapp_number TEXT')
    for sql in [
        '''CREATE TABLE IF NOT EXISTS logbook_uploads(id TEXT PRIMARY KEY,driver_id INTEGER NOT NULL,original_name TEXT NOT NULL,digest TEXT NOT NULL,original_base64 TEXT NOT NULL,mime TEXT NOT NULL,pages_json TEXT NOT NULL,records_json TEXT NOT NULL DEFAULT '[]',excluded_days_json TEXT NOT NULL DEFAULT '[]',manual_json TEXT NOT NULL DEFAULT '[]',state TEXT NOT NULL DEFAULT 'pending',revision INTEGER NOT NULL DEFAULT 0,uploaded_at TEXT NOT NULL,reviewed_at TEXT)''',
        '''CREATE UNIQUE INDEX IF NOT EXISTS logbook_upload_unique ON logbook_uploads(driver_id,digest)''',
        '''CREATE TABLE IF NOT EXISTS logbook_pages(upload_id TEXT NOT NULL,page_no INTEGER NOT NULL,image_base64 TEXT NOT NULL,PRIMARY KEY(upload_id,page_no))''',
        '''CREATE TABLE IF NOT EXISTS logbook_settings(driver_id INTEGER PRIMARY KEY,required_from TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS logbook_events(id TEXT PRIMARY KEY,upload_id TEXT,action TEXT NOT NULL,payload_json TEXT NOT NULL,created_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS logbook_issue_reviews(issue_key TEXT PRIMARY KEY,driver_id INTEGER NOT NULL,note TEXT NOT NULL,reviewed_at TEXT NOT NULL)''']:
        execute(sql)
    register_handwriting(app,db,query,query_one,execute,normalize_sql,postgres)
    automatic=register_automatic(app,db,query,query_one,execute,normalize_sql,postgres)
    def run(conn,sql,params=()):
        cursor=conn.cursor();cursor.execute(normalize_sql(sql) if postgres else sql,params);return cursor
    def failure(message,code=400):return page(f"<div class='card'><h1>Log Books</h1><p role='alert'>{esc(message)}</p><a href='/log-books'>Back to Log Books</a></div>"),code
    def document(ident):return query_one('SELECT * FROM logbook_uploads WHERE id=?',(ident,))
    def driver(value):
        if not str(value).isdigit():raise ValueError('Choose a driver.')
        found=query_one('SELECT id,name,is_deleted,whatsapp_number FROM drivers WHERE id=?',(int(value),))
        if not found:raise ValueError('Choose an existing driver.')
        return found
    def audit(driver_id,start,end):
        docs=[dict(row) for row in query("SELECT id,driver_id,original_name,records_json,excluded_days_json,manual_json,state,revision,uploaded_at FROM logbook_uploads WHERE driver_id=? AND state!='void' ORDER BY uploaded_at,id",(driver_id,))]
        lower=(day(start)-timedelta(days=8)).isoformat();upper=end;bounded=[]
        for doc in docs:
            records=[]
            for record in json.loads(doc['records_json']):
                if record['start']<=upper and record['end']>=lower:records.append(dict(record,start=max(record['start'],lower),end=min(record['end'],upper)))
            bounded.append(dict(doc,records_json=json.dumps(records)))
        coverage,issues=audit_logs(bounded)
        for doc in docs:
            for manual in json.loads(doc['manual_json']):
                if start<=manual['date']<=end and manual['date'] not in json.loads(doc['excluded_days_json']):issues.append(dict(manual,upload_id=doc['id'],original_name=doc['original_name'],code='MANUAL_REVIEW',start=None,end=None,record_id='manual',key=manual['id']))
        reviews={row['issue_key']:row['note'] for row in query('SELECT * FROM logbook_issue_reviews WHERE driver_id=?',(driver_id,))}
        for issue in issues:issue['review_note']=reviews.get(issue['key'],'')
        return docs,coverage,[i for i in issues if start<=i['date']<=end]
    def save_event(conn,ident,action,payload):
        run(conn,'INSERT INTO logbook_events VALUES (?,?,?,?,?)',(uuid.uuid4().hex,ident,action,json.dumps(payload),datetime.now().isoformat()))

    def report_context():
        selected=driver(request.args.get('driver_id'));start=day(request.args.get('start')).isoformat();end=day(request.args.get('end')).isoformat();values=dates(start,end)
        docs,coverage,issues=audit(selected['id'],start,end);setting=query_one('SELECT required_from FROM logbook_settings WHERE driver_id=?',(selected['id'],))
        missing=[v for v in values if v<=date.today().isoformat() and (not setting or v>=setting['required_from']) and v not in coverage]
        return selected,start,end,[i for i in issues if not i['review_note']],missing

    @app.post('/drivers/<int:driver_id>/whatsapp')
    def save_driver_whatsapp(driver_id):
        if not query_one('SELECT id FROM drivers WHERE id=?',(driver_id,)):return failure('Driver not found.',404)
        try:number=whatsapp_number(request.form.get('whatsapp_number'))
        except ValueError as exc:return page(f"<div class='card'><h1>Driver WhatsApp Number</h1><p role='alert'>{esc(str(exc))}</p><a href='/drivers'>Back to Drivers</a></div>"),400
        execute('UPDATE drivers SET whatsapp_number=? WHERE id=?',(number,driver_id))
        return redirect('/drivers')

    @app.get('/log-books/whatsapp')
    def logbook_whatsapp():
        try:
            selected,start,end,issues,missing=report_context()
            message=whatsapp_message(selected,start,end,issues,missing)
            message_html='\n'.join(esc(line) for line in message.split('\n'))
            params=urlencode(dict(driver_id=selected['id'],start=start,end=end))
            try:number=whatsapp_number(selected['whatsapp_number'])
            except ValueError:number=''
            share=''
            if number and not selected['is_deleted']:
                link='https://wa.me/'+number+'?'+urlencode(dict(text=message))
                action=f"<a id='open-log-whatsapp' href='{esc(link)}' target='_blank' rel='noopener noreferrer'>Open Driver Chat with Text Only</a>"
                config=dict(filename=f"log_issues_driver_{selected['id']}_{start}_to_{end}.pdf",driver_name=selected['name'],driver_number='+'+number,message=message,pdf_base64=base64.b64encode(issue_report(selected,start,end,issues,missing)).decode())
                share=f"""<button type='button' id='share-log-whatsapp' disabled style='background:#e5f7eb;color:#14532d;border:1px solid #147d41;'>Share Report PDF to WhatsApp</button>
                  <p id='log-share-status' role='status' aria-live='polite'>Preparing the report. If sharing is unavailable, use the download below.</p>
                  <script type='application/json' id='log-share-config'>{json.dumps(config).replace('<','\\u003c')}</script><script src='/log-books/share.js'></script>"""
            elif selected['is_deleted']:action="<p>This driver profile is deleted. Restore it in Drivers before preparing a WhatsApp chat.</p>"
            else:action="<p>Add a WhatsApp number in this driver's profile, then return here. <a href='/drivers'>Open Drivers</a></p>"
            return page(f"""<div class='card'><h1>Notify Driver on WhatsApp</h1>
              <h2>{esc(selected['name'])}</h2><p>WhatsApp number: {esc('+'+number if number else 'Not saved')}</p>
              <form method='get' action='/log-books/whatsapp'><input type='hidden' name='driver_id' value='{selected['id']}'><div class='form-grid'>
              <label>Start date<input type='date' name='start' value='{start}' required></label><label>End date<input type='date' name='end' value='{end}' required></label></div><button>Update Message and Report Dates</button></form>
              <p>{len(missing)} day(s) missing a reviewed log · {len(issues)} finding(s) need review.</p>
              <label>Message preview<textarea id='log-whatsapp-message' readonly rows='16'>{message_html}</textarea></label>
              <p>Share Report PDF includes this report in your device's share menu. Choose WhatsApp, select this driver and press Send. The share menu cannot automatically choose the driver. Some apps may omit the message text; the PDF contains the full report.</p>
              {share}
              <p>If WhatsApp is not listed, download the PDF and attach it in the driver's chat. The text-only chat link does not attach the PDF. Refresh this page to prepare an updated report.</p>
              <p><a id='log-whatsapp-report' href='/log-books/report.pdf?{esc(params)}'>Download Report to Attach</a></p><p>{action}</p>
              <p><a href='/log-books?{esc(urlencode(dict(driver_id=selected['id'],month=start[:7])))}'>Back to Driver Calendar</a> · <a href='/drivers'>Edit Driver WhatsApp Number</a></p></div>""")
        except (ValueError,TypeError) as exc:return failure(str(exc))

    @app.get('/log-books/share.js')
    def logbook_share_script():return app.response_class(Path(__file__).with_name('logbook_share.js').read_text(encoding='utf-8'),mimetype='application/javascript')

    @app.get('/log-books')
    def logbook_home():
        previous=session.get('logbook_view',{});account=str(getattr(g,'auth_user',{}).get('id','local')) if isinstance(getattr(g,'auth_user',{}),dict) else str(g.auth_user['id'])
        if not any(k in request.args for k in ('driver_id','month')) and previous.get('account')==account:return redirect('/log-books?'+urlencode(dict(driver_id=previous.get('driver_id',''),month=previous.get('month',date.today().strftime('%Y-%m')))))
        chosen=request.args.get('driver_id','');month=request.args.get('month',date.today().strftime('%Y-%m'))
        try:
            first=day(month+'-01');last=first.replace(day=calendar.monthrange(first.year,first.month)[1])
            selected=driver(chosen) if chosen else None
        except (ValueError,TypeError):return failure('Choose a valid driver and calendar month.')
        drivers=query('SELECT id,name,is_deleted FROM drivers ORDER BY name,id')
        options="<option value=''>Choose driver</option>"+''.join(f"<option value='{d['id']}' {'selected' if str(d['id'])==chosen else ''}>{esc(d['name'])}{' - Deleted profile' if d['is_deleted'] else ''}</option>" for d in drivers)
        panel=''
        if selected:
            session['logbook_view']=dict(account=account,driver_id=chosen,month=month)
            docs,coverage,issues=audit(selected['id'],first.isoformat(),last.isoformat())
            setting=query_one('SELECT required_from FROM logbook_settings WHERE driver_id=?',(selected['id'],));required=setting['required_from'] if setting else first.isoformat()
            by_day=defaultdict(list)
            for issue in issues:by_day[issue['date']].append(issue)
            draft_days=defaultdict(list)
            for doc in docs:
                if doc['state']=='pending':
                    for r in json.loads(doc['records_json']):
                        for value in dates(r['start'],r['end']):draft_days[value].append(doc['id'])
            cells=[];missing=[]
            for _ in range(first.weekday()):cells.append("<div class='log-day log-muted'></div>")
            for number in range(1,last.day+1):
                value=first.replace(day=number).isoformat();records=coverage.get(value,[]);flags=by_day[value]
                if value<required:label,color='Before tracking','#eeeeee'
                elif records:
                    unresolved=any(not i['review_note'] for i in flags)
                    label=('Needs review' if unresolved else 'Reviewed flags' if flags else 'Off duty received' if all(r['kind']=='off_range' for r in records) else 'Received / basic checks')
                    color='#fee2e2' if unresolved else '#dbeafe' if flags else '#dcfce7'
                elif value>date.today().isoformat():label,color='Future date','#eeeeee'
                elif draft_days.get(value):label,color='Uploaded / not reviewed','#fef3c7';missing.append(value)
                else:label,color='Missing log','#fee2e2';missing.append(value)
                link=f"<a href='/log-books/{records[0]['upload_id']}'>{label}</a>" if records else f"<a href='/log-books/{draft_days[value][0]}'>{label}</a>" if draft_days.get(value) else label
                cells.append(f"<div class='log-day' style='background:{color};'><strong>{number}</strong><br>{link}</div>")
            outstanding=[i for i in issues if not i['review_note']]
            issue_rows=''.join(f"<tr><td>{i['date']}</td><td>{esc(finding_label(i))}<br>{esc(i['message'])}</td><td><a href='/log-books/{i['upload_id']}'>Review {esc(i['original_name'])}, page {i['page']+1}</a></td></tr>" for i in outstanding)
            all_docs=query('SELECT id,original_name,state,uploaded_at FROM logbook_uploads WHERE driver_id=? ORDER BY uploaded_at DESC,id',(selected['id'],))
            document_rows=''.join(f"<tr><td><a href='/log-books/{d['id']}'>{esc(d['original_name'])}</a></td><td>{esc(d['state'])}</td><td>{esc(d['uploaded_at'])}</td><td><a href='/log-books/{d['id']}/original'>Original</a> · <a href='/log-books/{d['id']}/annotated.pdf'>Highlighted Review PDF</a></td></tr>" for d in all_docs)
            params=urlencode(dict(driver_id=chosen,start=first.isoformat(),end=last.isoformat()))
            panel=f"""<div class='card'><h2>{esc(selected['name'])} - {esc(month)}</h2>
              <p>{len(missing)} day(s) missing a reviewed log · {len(outstanding)} finding(s) need review. Green means a reviewed record and no outstanding basic checks; it is not a compliance certificate.</p>
              <div class='log-calendar'>{''.join(f'<strong>{s}</strong>' for s in ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'])}{''.join(cells)}</div>
              <form method='post' action='/log-books/settings'><input type='hidden' name='driver_id' value='{chosen}'><input type='hidden' name='month' value='{esc(month)}'><label>Require daily logs starting<input type='date' name='required_from' value='{esc(required)}' required></label><button>Save Tracking Start</button></form>
              <p>Missing dates: {', '.join(missing) or 'None'}. A confirmed full-day off-duty range counts for every included date. Uploads with unknown dates remain pending below.</p>
              <p><a href='/log-books/report.pdf?{esc(params)}'>Download Logs Needing Attention PDF</a></p><p><a style='display:inline-block;padding:12px 16px;border:1px solid #147d41;border-radius:6px;background:#e5f7eb;color:#14532d;font-weight:bold;' href='/log-books/whatsapp?{esc(params)}'>Notify Driver on WhatsApp</a></p><h2>Findings to Review</h2><div style='overflow:auto;'><table><tr><th>Date</th><th>Finding</th><th>Log</th></tr>{issue_rows or '<tr><td colspan="3">No outstanding findings in entered data.</td></tr>'}</table></div></div>
              <div class='card'><h2>Uploaded Logs</h2><div style='overflow:auto;'><table><tr><th>File</th><th>Review</th><th>Uploaded</th><th>Downloads</th></tr>{document_rows or '<tr><td colspan="4">No logs uploaded for this driver.</td></tr>'}</table></div></div>"""
        return page(f"""<style>.log-calendar{{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px;}}.log-day{{min-height:80px;padding:6px;overflow-wrap:anywhere;font-size:13px;}}.log-day a{{display:block;}}@media(max-width:600px){{.log-day{{padding:3px;font-size:10px;min-height:65px;}}}}</style><div class='card'><h1>Log Books</h1>
          <p>Paper logs - U.S. interstate property-carrying, 70 hours / 8 days. Standard checks: 11-hour driving, 14-hour window, 30-minute break, 70/8 cycle and 34-hour restart. Special rules and missing history require review.</p>
          <form method='get'><div class='form-grid'><label>Driver<select name='driver_id' required>{options}</select></label><label>Calendar month<input type='month' name='month' value='{esc(month)}' required></label></div><button>Open Driver Calendar</button></form>
          <form method='post' action='/log-books/upload' enctype='multipart/form-data'><label>Upload logs for driver<select name='driver_id' required>{options}</select></label><label>Scanned log files<input type='file' name='files' accept='.pdf,.jpg,.jpeg,.png,.heic,.heif,.tif,.tiff' multiple required></label>
          <label><input type='checkbox' name='automatic_review' value='yes' {'checked' if handwriting_available() else 'disabled'} style='width:auto;'> Automatically read all pages with OpenAI, run DOT checks and prepare highlighted errors. API usage charges apply. Results remain a draft for review.</label><button>Upload Log Books</button></form>
          <p>Upload PDFs or phone scans, then review dates, duty periods and off-duty ranges before calendar coverage is confirmed. Keep the original log; highlights are added only to review copies.</p>
          <p><a href='{RULE_URL}' target='_blank' rel='noopener'>Hours-of-service rules</a> · <a href='https://www.ecfr.gov/current/title-49/section-395.8' target='_blank' rel='noopener'>Recordkeeping and multi-day off-duty records</a></p></div>{panel}""")

    @app.post('/log-books/settings')
    def logbook_settings():
        try:chosen=driver(request.form.get('driver_id'));required=day(request.form.get('required_from')).isoformat()
        except ValueError as exc:return failure(str(exc))
        execute('INSERT INTO logbook_settings VALUES (?,?) ON CONFLICT(driver_id) DO UPDATE SET required_from=excluded.required_from',(chosen['id'],required))
        return redirect('/log-books?'+urlencode(dict(driver_id=chosen['id'],month=request.form.get('month',required[:7]))))

    @app.post('/log-books/upload')
    def logbook_upload():
        try:
            chosen=driver(request.form.get('driver_id'));files=[f for f in request.files.getlist('files') if f.filename]
            if not 1<=len(files)<=10:raise ValueError('Choose 1 to 10 log files.')
            ready=[];total=0;page_count=0
            for uploaded in files:
                data=uploaded.read(MAX_BYTES+1);total+=len(data)
                if not data or len(data)>MAX_BYTES or total>40*1024*1024:raise ValueError('Use files under 16 MB and a total under 40 MB.')
                digest=hashlib.sha256(data).hexdigest();old=query_one('SELECT id FROM logbook_uploads WHERE driver_id=? AND digest=?',(chosen['id'],digest))
                if old:ready.append(dict(id=old['id'],existing=True));continue
                pages,mime=scan_pages(data);page_count+=len(pages)
                if page_count>64:raise ValueError('Upload no more than 64 pages at a time.')
                ready.append(dict(id=uuid.uuid4().hex,data=data,digest=digest,name=uploaded.filename.replace('\\','/').split('/')[-1][:200],pages=pages,mime=mime))
            with closing(db()) as conn:
                try:
                    for item in ready:
                        if item.get('existing'):continue
                        inserted=run(conn,'''INSERT INTO logbook_uploads(id,driver_id,original_name,digest,original_base64,mime,pages_json,uploaded_at)
                            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(driver_id,digest) DO NOTHING''',(item['id'],chosen['id'],item['name'],item['digest'],base64.b64encode(item['data']).decode(),item['mime'],json.dumps([dict(text=p['text']) for p in item['pages']]),datetime.now().isoformat())).rowcount
                        if inserted:
                            for n,preview in enumerate(item['pages']):run(conn,'INSERT INTO logbook_pages VALUES (?,?,?)',(item['id'],n,preview['image']))
                    conn.commit()
                except Exception:conn.rollback();raise
            ident=ready[0]['id'] if ready[0].get('existing') else query_one('SELECT id FROM logbook_uploads WHERE driver_id=? AND digest=?',(chosen['id'],ready[0]['digest']))['id']
            if request.form.get('automatic_review')=='yes' and handwriting_available():
                for item in ready:
                    actual=item['id'] if item.get('existing') else query_one('SELECT id FROM logbook_uploads WHERE driver_id=? AND digest=?',(chosen['id'],item['digest']))['id']
                    if document(actual)['state']!='void':automatic['enqueue'](actual)
            return redirect('/log-books/'+ident)
        except (ValueError,TypeError,OverflowError) as exc:return failure(str(exc))
        except Exception:app.logger.exception('Log upload failed');return failure('The log file could not be read. Try an unlocked PDF, JPG or PNG scan.',409)

    @app.get('/log-books/<ident>/original')
    def logbook_original(ident):
        found=query_one('SELECT original_base64,mime,original_name FROM logbook_uploads WHERE id=?',(ident,))
        if not found:return failure('Log not found.',404)
        return send_file(BytesIO(base64.b64decode(found['original_base64'])),mimetype=found['mime'],as_attachment=True,download_name=found['original_name'])

    @app.get('/log-books/<ident>/image/<int:n>')
    def logbook_image(ident,n):
        found=query_one('SELECT image_base64 FROM logbook_pages WHERE upload_id=? AND page_no=?',(ident,n))
        if not found:return failure('Page not found.',404)
        response=send_file(BytesIO(base64.b64decode(found['image_base64'])),mimetype='image/jpeg');response.headers['Cache-Control']='private, no-store';return response

    @app.post('/log-books/<ident>/suggest')
    def logbook_suggest(ident):
        found=document(ident)
        if not found:return failure('Log not found.',404)
        body=request.get_json(silent=True) or {};texts=body.get('texts',[]);count=len(json.loads(found['pages_json']))
        if not isinstance(texts,list) or len(texts)!=count or any(not isinstance(t,str) or len(t)>60000 for t in texts):return jsonify(error='Invalid page readings.'),400
        return jsonify(records=[r for n,text in enumerate(texts) for r in date_suggestions(text,n)],note='Suggestions are not saved. Confirm dates and transcribe the duty graph; OCR does not verify handwriting or infer a reliable duty graph.')

    @app.get('/log-books/editor.js')
    def logbook_editor_script():return app.response_class(Path(__file__).with_name('logbook_editor.js').read_text(encoding='utf-8'),mimetype='application/javascript')

    @app.get('/log-books/automatic.js')
    def logbook_automatic_script():return app.response_class(Path(__file__).with_name('logbook_automatic.js').read_text(encoding='utf-8'),mimetype='application/javascript')

    @app.get('/log-books/<ident>/automatic-report.pdf')
    def logbook_automatic_report(ident):
        found=document(ident)
        if not found:return failure('Log not found.',404)
        records,issues=automatic['findings'](ident)
        if not automatic['get'](ident) or not (records or issues):return failure('No current automatic findings are available. Run or resume Automatic DOT Check first.',409)
        values=[r['start'] for r in records]+[r['end'] for r in records]
        data=issue_report(driver(found['driver_id']),min(values) if values else 'Unknown dates',max(values) if values else 'Unknown dates',issues,[],True,records)
        return send_file(BytesIO(data),mimetype='application/pdf',as_attachment=False,download_name='automatic-log-review.pdf')

    @app.get('/log-books/<ident>')
    def logbook_review(ident,message='',status=200,submitted=None):
        found=document(ident)
        if not found:return failure('Log not found.',404)
        selected=driver(found['driver_id']);pages=json.loads(found['pages_json']);records=submitted if submitted is not None else json.loads(found['records_json'])
        record_dates=([v for r in records for v in dates(r['start'],r['end'])] if records else [])+[i['date'] for i in json.loads(found['manual_json'])]
        issues=audit(selected['id'],min(record_dates),max(record_dates))[2] if record_dates else []
        issues=[i for i in issues if i['upload_id']==ident]
        config=dict(id=ident,driver_id=found['driver_id'],revision=found['revision'],records=records,handwriting_available=handwriting_available(),pages=[dict(url=f'/log-books/{ident}/image/{n}',text=p['text']) for n,p in enumerate(pages)])
        auto_job=automatic['get'](ident);auto_issues=automatic['findings'](ident)[1]
        config['automatic_state']=auto_job['state'] if auto_job and automatic['valid'](auto_job,found) else 'not_started'
        auto_panel=automatic_panel(ident,auto_job,found,len(pages),auto_issues,esc,handwriting_available())
        issue_html=''.join(f"""<tr><td>{i['date']}<br>Page {i['page']+1}</td><td>{esc(finding_label(i))}: {esc(i['message'])}<br>{'Reviewed: '+esc(i['review_note']) if i['review_note'] else 'Needs review'}</td><td><form method='post' action='/log-books/issues/review'><input type='hidden' name='driver_id' value='{found['driver_id']}'><input type='hidden' name='upload_id' value='{ident}'><input type='hidden' name='issue_key' value='{i['key']}'><label>Review / exception explanation<input name='note' maxlength='2000' required></label><button>Record Review Note</button></form></td></tr>""" for i in issues)
        return page(f"""<style>.log-edit{{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start;}}.log-edit>*{{min-width:0;}}.log-record{{border:1px solid #ccc;padding:12px;margin:12px 0;}}.log-record input[type=checkbox]{{width:auto;}}#log-image-wrap{{position:relative;touch-action:none;}}#log-image{{width:100%;display:block;}}#log-selection{{position:absolute;border:2px solid #d97706;background:#ffb00033;pointer-events:none;display:none;}}@media(max-width:900px){{.log-edit{{grid-template-columns:minmax(0,1fr);}}}}</style>
          <div class='card'><h1>Review Log Book</h1><p>{esc(selected['name'])} - {esc(found['original_name'])} - {esc(found['state'])}</p>
          {f"<p role='alert'>{esc(message)}</p>" if message else ''}<p><a href='/log-books?{esc(urlencode(dict(driver_id=found['driver_id'],month=record_dates[0][:7] if record_dates else date.today().strftime('%Y-%m'))))}'>Driver Calendar / Uploaded Logs</a> · <a href='/log-books/{ident}/original'>Download Original</a> · <a href='/log-books/{ident}/annotated.pdf'>Highlighted Review PDF</a></p>
          <p>Read Handwriting / Fill Fields enters readable dates and duty periods into an editable draft. Check unclear entries against the scan before saving the reviewed log. Use an off-duty range only when the source explicitly records full consecutive days off duty. Use the home terminal's time basis.</p></div>{auto_panel}
          <div class='card'><form method='post' action='/log-books/{ident}/state'><label><input type='checkbox' name='confirmed' value='yes' required style='width:auto;'> Keep the original and change only whether this upload contributes to the calendar and checks.</label><button name='action' value='{'restore' if found['state']=='void' else 'void'}'>{'Restore as Draft for Review' if found['state']=='void' else 'Remove This Upload from Calendar / Checks'}</button></form></div>
          <div class='log-edit'><section class='card'><label>Source page<select id='log-page'>{''.join(f'<option value="{n}">Page {n+1}</option>' for n in range(len(pages)))}</select></label>
          <div id='log-image-wrap'><img id='log-image' alt='Uploaded log page'><div id='log-selection'></div></div>
          <p>Drag across the duty grid to select a highlight area. For automatic time highlights, select only the 00:00-to-24:00 grid. If no area is selected, the review PDF uses a page-level marker.</p>
          <label>Apply selected area to record<select id='log-area-record'></select></label><button type='button' id='log-apply-area'>Use Selected Log Area</button>
          <h2>Automatic Handwriting Entry</h2>
          <p>{'The reader sends the selected scanned pages to OpenAI to read handwriting and graph lines. AI usage charges may apply. Unclear details require your review.' if handwriting_available() else 'Automatic handwriting entry needs administrator setup. You can still use the basic date reader or enter details manually.'}</p>
          <label>Pages to read<select id='log-read-scope'><option value='all'>All {len(pages)} pages</option><option value='current'>Current source page only</option></select></label>
          <label><input type='checkbox' id='log-ai-confirmed' style='width:auto;'> I agree to send these scanned pages to OpenAI for automatic reading.</label>
          <button type='button' id='log-read-handwriting' {'disabled' if not handwriting_available() or found['state']=='void' else ''}>Read Handwriting / Fill Fields</button>
          <button type='button' id='log-undo-handwriting' disabled>Undo Automatic Fill</button><p id='log-handwriting-status' role='status' aria-live='polite'></p><div id='log-handwriting-results'></div>
          <details><summary>Basic date reader</summary><button type='button' id='log-ocr'>Read Scan / Suggest Dates Only</button><p id='log-ocr-status' role='status'></p><div id='log-suggestions'></div></details>
          <form id='log-manual-issue' method='post' action='/log-books/{ident}/issues'><input type='hidden' name='page' value='0'><input type='hidden' name='box_json' value=''><label>Issue date<input name='date' type='date' required></label><label>Problem found on this page<textarea name='message' maxlength='2000' required></textarea></label><button>Add Highlighted Issue</button></form></section>
          <section class='card'><form id='log-review-form' method='post' action='/log-books/{ident}/review'><input type='hidden' name='expected_revision' value='{found['revision']}'><input type='hidden' name='records_json'>
          <div id='log-records'></div><button type='button' id='log-add-record'>Add Log Date / Off-Duty Range</button>
          <label><input type='checkbox' name='replace_coverage' value='yes' style='width:auto;'> Use this log for overlapping dates, keeping prior originals and their non-overlapping dates.</label>
          <label><input type='checkbox' name='confirmed' value='yes' style='width:auto;'> I reviewed the driver, dates, full-day off-duty ranges, duty periods and selected source areas against this uploaded log.</label>
          <button name='action' value='review'>Save Reviewed Log / Run Checks</button><button name='action' value='draft'>Save Draft</button></form></section></div>
          <div class='card'><h2>Log Findings</h2><p>Review notes record your assessment and never alter the original. Special exceptions, sleeper splits and incomplete history require qualified review; standard checks do not certify compliance.</p><div style='overflow:auto;'><table><tr><th>Date / page</th><th>Finding</th><th>Review</th></tr>{issue_html or '<tr><td colspan="3">Save reviewed dates and duty periods to run checks. Manual issues are also listed after a dated record is added.</td></tr>'}</table></div></div>
          <script type='application/json' id='log-config'>{json.dumps(config).replace('<','\\u003c')}</script><script src='/log-books/editor.js'></script><script src='/log-books/automatic.js'></script>"""),status

    @app.post('/log-books/<ident>/review')
    def logbook_save(ident):
        found=document(ident)
        if not found:return failure('Log not found.',404)
        records=None
        try:
            raw=request.form.get('records_json','')
            if len(raw)>300000:raise ValueError('Use a smaller log transcription.')
            records=normalize_records(json.loads(raw),len(json.loads(found['pages_json'])))
            new_days={v for r in records for v in dates(r['start'],r['end'])}
            if len(new_days)>400 or (day(max(new_days))-day(min(new_days))).days>400:raise ValueError('Use dates within a 400-day span per uploaded log.')
            if request.form.get('action') not in ('review','draft'):raise ValueError('Choose Save Draft or Save Reviewed Log.')
            state='reviewed' if request.form.get('action')=='review' else 'pending'
            if state=='reviewed' and request.form.get('confirmed')!='yes':raise ValueError('Check the review confirmation before counting these dates as received.')
            if int(request.form.get('expected_revision','-1'))!=found['revision']:raise ValueError('This log changed in another window. Reopen it before saving.')
            with closing(db()) as conn:
                try:
                    if not postgres:conn.execute('BEGIN IMMEDIATE')
                    # Serialize date coverage changes for the same driver, including first uploads.
                    run(conn,'SELECT id FROM drivers WHERE id=?'+(' FOR UPDATE' if postgres else ''),(found['driver_id'],)).fetchone()
                    latest=run(conn,'SELECT * FROM logbook_uploads WHERE id=?'+(' FOR UPDATE' if postgres else ''),(ident,)).fetchone()
                    if latest['revision']!=found['revision']:raise ValueError('This log changed in another window. Reopen it before saving.')
                    if latest['state']=='void':raise ValueError('Restore this upload as a draft before saving its log records.')
                    if state=='reviewed':
                        others=[dict(r) for r in run(conn,"SELECT id,original_name,records_json,excluded_days_json,state,revision FROM logbook_uploads WHERE driver_id=? AND id!=? AND state='reviewed'",(found['driver_id'],ident)).fetchall()]
                        for other in others:
                            prior_days=set(expanded_documents([other]));overlap=prior_days&new_days
                            if overlap:
                                if request.form.get('replace_coverage')!='yes':raise ValueError('Reviewed logs already cover '+', '.join(sorted(overlap)[:8])+'. Check Use this log for overlapping dates only after reviewing the replacement.')
                                excluded=set(json.loads(other['excluded_days_json']))|overlap
                                save_event(conn,other['id'],'coverage replaced',dict(replacement=ident,previous=dict(records=other['records_json'],excluded=other['excluded_days_json'])))
                                run(conn,'UPDATE logbook_uploads SET excluded_days_json=?,revision=revision+1 WHERE id=?',(json.dumps(sorted(excluded)),other['id']))
                    save_event(conn,ident,'review saved' if state=='reviewed' else 'draft saved',dict(previous=dict(records=latest['records_json'],excluded=latest['excluded_days_json'],state=latest['state']),new_records=records))
                    run(conn,'UPDATE logbook_uploads SET records_json=?,excluded_days_json=?,state=?,revision=revision+1,reviewed_at=? WHERE id=?',(json.dumps(records),'[]',state,datetime.now().isoformat(),ident))
                    conn.commit()
                except Exception:conn.rollback();raise
            return redirect('/log-books/'+ident)
        except (ValueError,TypeError,KeyError,OverflowError) as exc:return logbook_review(ident,str(exc),400,records)

    @app.post('/log-books/<ident>/state')
    def logbook_state(ident):
        found=document(ident)
        if not found:return failure('Log not found.',404)
        action=request.form.get('action')
        if request.form.get('confirmed')!='yes' or action not in ('void','restore'):return failure('Confirm whether to remove the upload from checks or restore it for review.')
        with closing(db()) as conn:
            try:
                if not postgres:conn.execute('BEGIN IMMEDIATE')
                run(conn,'SELECT id FROM drivers WHERE id=?'+(' FOR UPDATE' if postgres else ''),(found['driver_id'],)).fetchone()
                run(conn,'UPDATE logbook_uploads SET state=?,revision=revision+1 WHERE id=?',('void' if action=='void' else 'pending',ident))
                save_event(conn,ident,action,dict(original_retained=True));conn.commit()
            except Exception:conn.rollback();raise
        return redirect('/log-books/'+ident)

    @app.post('/log-books/<ident>/issues')
    def logbook_manual_issue(ident):
        found=document(ident)
        if not found:return failure('Log not found.',404)
        try:
            value=day(request.form.get('date')).isoformat();n=int(request.form.get('page','0'));message=request.form.get('message','').strip()
            if not message or len(message)>2000 or not 0<=n<len(json.loads(found['pages_json'])):raise ValueError('Choose a source page, date and issue description.')
            box=json.loads(request.form.get('box_json') or 'null')
            if box is not None:
                check=normalize_records([dict(id=uuid.uuid4().hex,kind='off_range',start=value,end=value,page=n,box=box)],len(json.loads(found['pages_json'])));box=check[0]['box']
            with closing(db()) as conn:
                try:
                    if not postgres:conn.execute('BEGIN IMMEDIATE')
                    latest=run(conn,'SELECT manual_json FROM logbook_uploads WHERE id=?'+(' FOR UPDATE' if postgres else ''),(ident,)).fetchone()
                    manual=json.loads(latest['manual_json'])
                    if len(manual)>=200:raise ValueError('Use no more than 200 manual issues per file.')
                    item=dict(id=uuid.uuid4().hex,date=value,page=n,box=box,message=message);manual.append(item)
                    run(conn,'UPDATE logbook_uploads SET manual_json=? WHERE id=?',(json.dumps(manual),ident));save_event(conn,ident,'manual issue',item);conn.commit()
                except Exception:conn.rollback();raise
            return redirect('/log-books/'+ident)
        except (ValueError,TypeError) as exc:return failure(str(exc))

    @app.post('/log-books/issues/review')
    def logbook_issue_review():
        try:
            selected=driver(request.form.get('driver_id'));ident=request.form.get('upload_id');found=document(ident)
            if not found or found['driver_id']!=selected['id']:raise ValueError('Log not found for this driver.')
            note=request.form.get('note','').strip();key=request.form.get('issue_key','')
            record_dates=[v for r in json.loads(found['records_json']) for v in dates(r['start'],r['end'])]
            record_dates+=[i['date'] for i in json.loads(found['manual_json'])]
            if not record_dates or not note or len(note)>2000:raise ValueError('Enter a review explanation for a current finding.')
            if key not in {i['key'] for i in audit(selected['id'],min(record_dates),max(record_dates))[2] if i['upload_id']==ident}:raise ValueError('This finding changed. Reopen the log and review it again.')
            with closing(db()) as conn:
                try:
                    run(conn,'INSERT INTO logbook_issue_reviews VALUES (?,?,?,?) ON CONFLICT(issue_key) DO UPDATE SET note=excluded.note,reviewed_at=excluded.reviewed_at',(key,selected['id'],note,datetime.now().isoformat()))
                    save_event(conn,ident,'issue reviewed',dict(issue_key=key,note=note));conn.commit()
                except Exception:conn.rollback();raise
            return redirect('/log-books/'+ident)
        except ValueError as exc:return failure(str(exc))

    @app.get('/log-books/<ident>/annotated.pdf')
    def logbook_annotated(ident):
        found=document(ident)
        if not found:return failure('Log not found.',404)
        values=[v for r in json.loads(found['records_json']) for v in dates(r['start'],r['end'])]+[i['date'] for i in json.loads(found['manual_json'])]
        issues=audit(found['driver_id'],min(values),max(values))[2] if values else []
        issues+=automatic['findings'](ident)[1]
        if found['mime']!='application/pdf':
            found=dict(found,pages_json=json.dumps([dict(image=r['image_base64']) for r in query('SELECT image_base64 FROM logbook_pages WHERE upload_id=? ORDER BY page_no',(ident,))]))
        return send_file(BytesIO(review_pdf(found,issues)),mimetype='application/pdf',as_attachment=True,download_name='log_review_'+ident[:8]+'.pdf')

    @app.get('/log-books/report.pdf')
    def logbook_report():
        try:
            selected,start,end,issues,missing=report_context()
            return send_file(BytesIO(issue_report(selected,start,end,issues,missing)),mimetype='application/pdf',as_attachment=True,download_name=f"log_issues_driver_{selected['id']}_{start}_to_{end}.pdf")
        except ValueError as exc:return failure(str(exc))
