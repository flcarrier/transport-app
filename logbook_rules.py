"""Review checks for confirmed paper-log transcriptions, U.S. property 70/8."""
from collections import defaultdict
from datetime import date,timedelta
import hashlib,json,re

STATUSES={'off':'Off duty','sleeper':'Sleeper berth','driving':'Driving','on':'On duty, not driving'}
RULE_URL='https://www.ecfr.gov/current/title-49/section-395.3'
LABELS={'DRIVING_11':'11-hour driving limit','WINDOW_14':'14-hour driving window','BREAK_30':'30-minute driving break',
    'CYCLE_70_8':'70-hour / 8-day limit','HISTORY_INCOMPLETE':'Prior history missing','SIGNATURE':'Signature not confirmed',
    'FORM_FIELDS':'Log fields need review','MANUAL_RULE_REVIEW':'Special rule review','MISSING_TIMES':'Missing duty periods',
    'OVERLAPPING_TIMES':'Overlapping duty periods','DUPLICATE_DATE':'Overlapping dated logs','MANUAL_REVIEW':'Reviewer finding','FUTURE_DATE':'Future log date'}

def finding_label(issue):
    label=LABELS.get(issue['code'],{'FIELD_REVIEW':'Form field needs review','CARRIER_REVIEW':'Carrier name needs correction','TOTALS_REVIEW':'Daily totals disagree','RECAP_REVIEW':'Recap arithmetic','DATE_REVIEW':'Date needs confirmation','READING_REVIEW':'Handwriting needs review'}.get(issue['code'],'Log finding'))
    if issue.get('start') is not None:
        stamp=lambda t:f'{t//60:02d}:{t%60:02d}'
        label+=' ('+stamp(issue['start'])+'-'+stamp(issue['end'])+')'
    return label

def day(value):
    try:
        result=date.fromisoformat(str(value))
        if not 1900<=result.year<=2200:raise ValueError()
        return result
    except (TypeError,ValueError):raise ValueError('Enter dates as YYYY-MM-DD.')

def minute(value,end=False):
    if isinstance(value,int) and not isinstance(value,bool) and 0<=value<=(1440 if end else 1439):return value
    value=str(value).strip()
    if end and value=='24:00':return 1440
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value):raise ValueError('Use 24-hour times, HH:MM; use 24:00 for the end of the day.')
    h,m=map(int,value.split(':'));return h*60+m

def dates(start,end):
    a,b=day(start),day(end)
    if b<a or (b-a).days>365:raise ValueError('Use an ordered date range of no more than 366 days.')
    return [(a+timedelta(days=n)).isoformat() for n in range((b-a).days+1)]

def normalize_records(raw,page_count):
    if not isinstance(raw,list) or not 1<=len(raw)<=100:raise ValueError('Add between 1 and 100 dated log records.')
    result=[];seen=set()
    for item in raw:
        if not isinstance(item,dict):raise ValueError('Invalid log record.')
        ident=str(item.get('id',''))
        if not re.fullmatch(r'[a-f0-9]{32}',ident) or ident in seen:raise ValueError('Reload the log editor; a record identifier is invalid or repeated.')
        seen.add(ident)
        kind=item.get('kind','daily');start=day(item.get('start')).isoformat()
        if kind not in ('daily','off_range'):raise ValueError('Choose Daily log or Full days off duty.')
        end=day(item.get('end') or start).isoformat() if kind=='off_range' else start
        dates(start,end)
        page=int(item.get('page',0))
        if not 0<=page<page_count:raise ValueError('Choose a page from the uploaded document.')
        box=item.get('box')
        if box is not None:
            if not isinstance(box,list) or len(box)!=4:raise ValueError('Select a valid highlight area.')
            box=[float(v) for v in box]
            if not all(0<=v<=1 for v in box) or box[2]-box[0]<.01 or box[3]-box[1]<.01:raise ValueError('Select a larger highlight area within the page.')
        events=[]
        if kind=='daily':
            if not isinstance(item.get('events',[]),list) or len(item.get('events',[]))>200:raise ValueError('Use at most 200 duty periods per day.')
            for event in item.get('events',[]):
                status=event.get('status');a=minute(event.get('start'));b=minute(event.get('end'),True)
                if status not in STATUSES or b<=a:raise ValueError('Choose a duty status and an end later than its start. Split midnight-crossing periods between the two log dates.')
                events.append(dict(status=status,start=a,end=b))
        log_day_start=str(item.get('log_day_start') or '00:00');minute(log_day_start)
        result.append(dict(id=ident,kind=kind,start=start,end=end,page=page,box=box,events=sorted(events,key=lambda e:(e['start'],e['end'])),
            certified=item.get('certified') is True,fields_complete=item.get('fields_complete') is True,
            exception=str(item.get('exception','')).strip()[:1000],log_day_start=log_day_start,
            note=str(item.get('note','')).strip()[:2000]))
    return result

def expanded_documents(documents):
    coverage=defaultdict(list)
    for doc in documents:
        if doc.get('state')!='reviewed':continue
        omitted=set(json.loads(doc.get('excluded_days_json') or '[]'))
        for record in json.loads(doc['records_json']):
            for value in dates(record['start'],record['end']):
                if value not in omitted:coverage[value].append(dict(record,upload_id=doc['id'],original_name=doc['original_name'],source_revision=doc.get('revision',0)))
    return dict(coverage)

def audit_logs(documents):
    coverage=expanded_documents(documents);issues=[];issue_ranges={}
    def issue(record,value,code,message,a=None,b=None):
        key=(record['upload_id'],record['id'],value,code)
        if a is not None and key in issue_ranges and issue_ranges[key]['end']==a:
            issue_ranges[key]['end']=b;return
        row=dict(upload_id=record['upload_id'],record_id=record['id'],date=value,code=code,message=message,
            page=record['page'],box=record.get('box'),start=a,end=b,original_name=record['original_name'],source_revision=record.get('source_revision',0))
        issues.append(row);issue_ranges[key]=row
    off=non_drive=driven=shift_driven=0;shift_start=None;rest_known=False;prior_end=None
    cycle={};restart_at=None;day_valid={}
    for value,records in sorted(coverage.items()):
        record=records[0];segments=record['events'] if record['kind']=='daily' else [dict(start=0,end=1440,status='off')]
        reliable=True
        if day(value)>date.today():issue(record,value,'FUTURE_DATE','The log date is in the future. Check the date against the uploaded source.')
        if len(records)>1:
            reliable=False;issue(record,value,'DUPLICATE_DATE','More than one reviewed log covers this date. Choose which log supplies the date.')
        if not record['certified']:issue(record,value,'SIGNATURE','Driver signature/certification has not been confirmed on this log.')
        if not record['fields_complete']:issue(record,value,'FORM_FIELDS','Confirm the required log fields: miles, vehicle IDs, carrier/address, remarks, totals, shipping details and applicable co-driver information.')
        special=bool(record.get('exception')) or record.get('log_day_start','00:00')!='00:00'
        if special:issue(record,value,'MANUAL_RULE_REVIEW','Special rule, sleeper split, exception or non-midnight log day requires manual HOS review: '+(record.get('exception') or 'Non-midnight log day.'))
        timeline=[None]*1440
        for event in segments:
            for t in range(event['start'],event['end']):
                if timeline[t] is not None:reliable=False
                timeline[t]=event['status']
        if any(t is None for t in timeline):
            reliable=False;issue(record,value,'MISSING_TIMES','Duty periods do not cover all 24 hours. Enter every period, including off duty.')
        if sum(e['end']-e['start'] for e in segments)>sum(t is not None for t in timeline):
            reliable=False;issue(record,value,'OVERLAPPING_TIMES','Duty periods overlap. Check the transcription against the original log.')
        day_valid[value]=reliable and not special
        absolute=day(value).toordinal()*1440
        if prior_end!=absolute or not reliable or special:
            off=non_drive=driven=shift_driven=0;shift_start=None;rest_known=False
            restart_at=None
        cycle={k:v for k,v in cycle.items() if k>=day(value)-timedelta(days=7)}
        history_ok=restart_at is not None or all(day_valid.get((day(value)-timedelta(days=n)).isoformat(),False) for n in range(1,8))
        warned_history=False
        if reliable and not special:
            for t,status in enumerate(timeline):
                now=absolute+t
                if status in ('off','sleeper'):
                    off+=1
                    if off>=600:shift_start=None;shift_driven=0;rest_known=True
                    if off==2040:cycle={};restart_at=now+1;history_ok=True
                else:
                    off=0
                    if shift_start is None:shift_start=now
                if status!='driving':
                    non_drive+=1
                    if non_drive>=30:driven=0
                else:
                    non_drive=0;driven+=1;shift_driven+=1
                if status in ('on','driving'):cycle[day(value)]=cycle.get(day(value),0)+1
                if status=='driving':
                    if not warned_history and (not rest_known or not history_ok):
                        issue(record,value,'HISTORY_INCOMPLETE','Missing prior duty history prevents a full shift / 70-hour check. Supply prior logs or a verified off-duty period. Missing time is not treated as rest.');warned_history=True
                    if shift_driven>660:issue(record,value,'DRIVING_11','Driving exceeds 11 hours within the observed shift (standard rule).',t,t+1)
                    if shift_start is not None and now+1-shift_start>840:issue(record,value,'WINDOW_14','Driving continues beyond the observed 14-hour window (standard rule).',t,t+1)
                    if driven>480:issue(record,value,'BREAK_30','More than 8 cumulative driving hours without a 30-minute non-driving interruption.',t,t+1)
                    if sum(cycle.values())>4200:issue(record,value,'CYCLE_70_8','Driving occurs after 70 on-duty hours in the current 8 log days (standard rule).',t,t+1)
        else:
            # An unreadable or ambiguous day is never counted as rest or certified as compliant.
            restart_at=None
        prior_end=absolute+1440 if reliable and not special else None
    for row in issues:
        row['key']=hashlib.sha256(json.dumps(['hos-70-8-v1',row],sort_keys=True).encode()).hexdigest()
    return coverage,issues

def date_suggestions(text,page):
    text=str(text)[:60000];found=[]
    for match in re.finditer(r'\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b',text):
        try:found.append((match.start(),date(int(match[3]),int(match[1]),int(match[2])).isoformat()))
        except ValueError:pass
    months={name:n for n,name in enumerate(['jan','feb','mar','apr','may','jun','jul','aug','sep','oct','nov','dec'],1)}
    year=re.search(r'\b(20\d{2})\b',text)
    for match in re.finditer(r'\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:[,\s]+(?:of\s+)?(20\d{2}))?',text,re.I):
        chosen=match[3] or (year[1] if year else None)
        if chosen:
            try:found.append((match.start(),date(int(chosen),months[match[1][:3].lower()],int(match[2])).isoformat()))
            except ValueError:pass
    positions={}
    for position,value in sorted(found):positions.setdefault(value,position)
    values=list(positions)
    if not values:return []
    explicit_range=len(values)>=2 and re.search(r'\b(?:to|through|thru|until)\b|[–—-]',text[positions[values[0]]:positions[values[1]]],re.I)
    off_prefix=re.search(r'\boff(?:[- ]duty)?\b',text[max(0,positions[values[0]]-120):positions[values[0]]],re.I)
    if off_prefix and explicit_range:
        try:dates(values[0],values[1])
        except ValueError:return []
        return [dict(kind='off_range',start=values[0],end=values[1],page=page)]
    return [dict(kind='daily',start=values[0],end=values[0],page=page)]
