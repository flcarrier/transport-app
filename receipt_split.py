"""Suggest and review separate receipt areas within a single scanned page."""
import base64
import hashlib
import json
import math
import re
import uuid
from contextlib import closing
from datetime import datetime
from io import BytesIO
from flask import request,redirect
from PIL import Image,ImageOps,ImageFilter


def suggest_boxes(encoded):
    with Image.open(BytesIO(base64.b64decode(encoded))) as source:
        image=source.convert('L');image.thumbnail((640,640))
    width,height=image.size
    pixels=list(image.getdata())
    def bounds(mask,region):
        x0,y0,x1,y1=region;xs=[];ys=[];count=0
        for y in range(y0,y1):
            for x in range(x0,x1):
                if mask[y*width+x]:xs.append(x);ys.append(y);count+=1
        return (min(xs),min(ys),max(xs)+1,max(ys)+1,count) if count else None
    def pieces(mask,region,depth=0):
        bbox=bounds(mask,region)
        if not bbox:return []
        x0,y0,x1,y1,total=bbox
        if depth>=3:return [(x0,y0,x1,y1)]
        choices=[]
        for axis in (0,1):
            lo,hi=(x0,x1) if axis==0 else (y0,y1)
            counts=[0]*(hi-lo)
            for y in range(y0,y1):
                for x in range(x0,x1):
                    if mask[y*width+x]:counts[(x if axis==0 else y)-lo]+=1
            minimum=max(18,round((width if axis==0 else height)*.045))
            start=None;gaps=[]
            for index,count in enumerate(counts+[999999]):
                if count<=1 and start is None:start=index
                if count>1 and start is not None:
                    if index-start>=minimum and start>0 and index<len(counts):gaps.append((start,index))
                    start=None
            for a,b in gaps:
                cut=lo+(a+b)//2
                regions=[(x0,y0,cut,y1),(cut,y0,x1,y1)] if axis==0 else [(x0,y0,x1,cut),(x0,cut,x1,y1)]
                boxes=[bounds(mask,r) for r in regions]
                if any(not box or box[4]<max(60,total*.18) or box[2]-box[0]<width*.17 or box[3]-box[1]<height*.17 for box in boxes):continue
                choices.append(((b-a)/(hi-lo),regions))
        if not choices:return [(x0,y0,x1,y1)]
        regions=max(choices,key=lambda item:item[0])[1]
        return sum((pieces(mask,r,depth+1) for r in regions),[])
    candidates=[]
    for mask in ([v>205 for v in pixels],[v<170 for v in pixels]):
        boxes=pieces(mask,(0,0,width,height))
        if 2<=len(boxes)<=8:candidates.append(boxes)
    if not candidates:return [[0,0,100,100]]
    boxes=min(candidates,key=len)
    result=[]
    for x0,y0,x1,y1 in sorted(boxes,key=lambda b:(b[1]//max(1,height//10),b[0])):
        pad=3
        result.append([round(max(0,x0-pad)*100/width,2),round(max(0,y0-pad)*100/height,2),
                       round(min(width,x1+pad)*100/width,2),round(min(height,y1+pad)*100/height,2)])
    # Padding must not introduce overlaps between neighboring receipt areas.
    for i,a in enumerate(result):
        for b in result[i+1:]:
            if min(a[2],b[2])>max(a[0],b[0]) and min(a[3],b[3])>max(a[1],b[1]):
                return [[round(x0*100/width,2),round(y0*100/height,2),round(x1*100/width,2),round(y1*100/height,2)] for x0,y0,x1,y1 in boxes]
    return result


def receipt_crop(encoded):
    """Conservative bright-paper boundary; uncertain scenes retain the full frame."""
    with Image.open(BytesIO(base64.b64decode(encoded))) as source:
        image=source.convert('L');image.thumbnail((480,480))
    width,height=image.size;pixels=list(image.getdata())
    edge=[pixels[y*width+x] for y in range(height) for x in range(width) if x<3 or y<3 or x>=width-3 or y>=height-3]
    background=sorted(edge)[len(edge)//2];bright=sorted(pixels)[int(len(pixels)*.92)]
    if bright-background<25:return [0,0,100,100]
    threshold=background+(bright-background)*.6
    visited=bytearray(width*height);best=None
    for start,value in enumerate(pixels):
        if visited[start] or value<threshold:continue
        visited[start]=1;pending=[start];x0=width;y0=height;x1=y1=count=0
        while pending:
            index=pending.pop();y,x=divmod(index,width);count+=1
            x0=min(x0,x);y0=min(y0,y);x1=max(x1,x+1);y1=max(y1,y+1)
            for neighbor in (index-1 if x else -1,index+1 if x+1<width else -1,index-width if y else -1,index+width if y+1<height else -1):
                if neighbor>=0 and not visited[neighbor] and pixels[neighbor]>=threshold:
                    visited[neighbor]=1;pending.append(neighbor)
        area=(x1-x0)*(y1-y0)
        if count>=width*height*.04 and x1-x0>=width*.08 and y1-y0>=height*.08 and count>=area*.6 and (best is None or count>best[0]):best=(count,x0,y0,x1,y1)
    if not best:return [0,0,100,100]
    _,x0,y0,x1,y1=best
    # Leave a small safety margin for torn edges and faint printing.
    pad=max(3,round(max(width,height)*.012))
    return [round(max(0,x0-pad)*100/width,2),round(max(0,y0-pad)*100/height,2),round(min(width,x1+pad)*100/width,2),round(min(height,y1+pad)*100/height,2)]


def suggested_areas(encoded):
    boxes=suggest_boxes(encoded)
    return boxes if len(boxes)>1 else [receipt_crop(encoded)]


def prepare_crop(image,box,scan_finish):
    cropped=image.crop(box).convert('RGB')
    if scan_finish:
        cropped=ImageOps.autocontrast(ImageOps.grayscale(cropped),cutoff=.3)
        cropped=cropped.filter(ImageFilter.UnsharpMask(radius=1,percent=130,threshold=3)).convert('RGB')
    buffer=BytesIO();cropped.save(buffer,format='JPEG',quality=95)
    return buffer.getvalue()


def validate_boxes(raw,width,height):
    if not isinstance(raw,list) or not 1<=len(raw)<=20:raise ValueError('Select 1 to 20 receipt areas, or use the full original image.')
    boxes=[]
    for values in raw:
        if not isinstance(values,list) or len(values)!=4:raise ValueError('Each receipt needs four boundary coordinates.')
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in values):raise ValueError('Receipt boundaries must be valid numbers.')
        x0,y0,x1,y1=values
        if not 0<=x0<x1<=100 or not 0<=y0<y1<=100:raise ValueError('Keep every receipt boundary inside the image.')
        box=(round(x0*width/100),round(y0*height/100),round(x1*width/100),round(y1*height/100))
        if box[2]-box[0]<25 or box[3]-box[1]<25:raise ValueError('A receipt area is too small. Include the complete receipt.')
        for other in boxes:
            if min(box[2],other[2])>max(box[0],other[0]) and min(box[3],other[3])>max(box[1],other[1]):raise ValueError('Receipt areas overlap. Adjust them so each area contains only one receipt.')
        boxes.append(box)
    return boxes


def register_receipt_split(app,db,query,query_one,execute,normalize_sql,page,esc,postgres):
    def run(conn,sql,args=()):
        cur=conn.cursor();cur.execute(normalize_sql(sql) if postgres else sql,args);return cur
    def error(message,code=400):return page(f"<div class='card'><h1>Separate Receipts</h1><p role='alert'>{esc(message)}</p><a href='/fuel/receipts'>Back to receipts</a></div>"),code
    def metadata(receipt):return json.loads(receipt['suggestions_json'])

    @app.before_request
    def detect_multiple_receipts():
        match=re.fullmatch(r'/fuel/receipts/([a-f0-9]{32})',request.path)
        if request.method!='GET' or not match:return
        receipt=query_one('SELECT * FROM fuel_receipts WHERE id=?',(match[1],))
        if not receipt or receipt['transaction_id']:return
        info=metadata(receipt)
        if info.get('_split_batch'):
            if not receipt['is_discarded']:execute('UPDATE fuel_receipts SET is_discarded=1 WHERE id=?',(receipt['id'],))
            return redirect('/fuel/receipt-batches/'+info['_split_batch'])
        if receipt['is_discarded']:return
        if info.get('_split_suggestions'):return redirect('/fuel/receipts/'+receipt['id']+'/split')
        if info.get('_split_checked'):return
        images=json.loads(receipt['images_json'])
        if len(images)!=1:return
        boxes=suggested_areas(images[0]);info['_split_checked']=True
        if boxes!=[[0,0,100,100]]:info['_split_suggestions']=boxes
        execute('UPDATE fuel_receipts SET suggestions_json=? WHERE id=? AND transaction_id IS NULL AND is_discarded=0 AND suggestions_json=?',(json.dumps(info),receipt['id'],receipt['suggestions_json']))
        if info.get('_split_suggestions'):return redirect('/fuel/receipts/'+receipt['id']+'/split')

    @app.route('/fuel/receipts/<receipt_id>/split',methods=['GET','POST'])
    def separate_receipts(receipt_id):
        receipt=query_one('SELECT * FROM fuel_receipts WHERE id=?',(receipt_id,))
        if not receipt:return error('Receipt not found.',404)
        info=metadata(receipt)
        if info.get('_split_batch'):return redirect('/fuel/receipt-batches/'+info['_split_batch'])
        if receipt['transaction_id']:return error('This receipt is already approved. Only unapproved receipt drafts can be separated.',409)
        if receipt['is_discarded']:return error('Restore this receipt draft before separating it.',409)
        images=json.loads(receipt['images_json'])
        if len(images)!=1:return error('Separate one scanned page at a time. Upload the PDF again to review each page separately.')
        boxes=info.get('_split_suggestions') or suggested_areas(images[0]);message=''
        if request.method=='POST':
            if request.form.get('action')=='keep':
                info['_split_checked']=True;info.pop('_split_suggestions',None)
                execute('UPDATE fuel_receipts SET suggestions_json=? WHERE id=? AND transaction_id IS NULL AND is_discarded=0 AND suggestions_json=?',(json.dumps(info),receipt_id,receipt['suggestions_json']))
                return redirect('/fuel/receipts/'+receipt_id)
            try:
                if request.form.get('confirmed')!='yes':raise ValueError('Check that each outlined area contains one complete receipt.')
                raw=json.loads(request.form.get('boxes','[]'))
                if isinstance(raw,list) and 1<=len(raw)<=20 and all(isinstance(b,list) and len(b)==4 and all(isinstance(v,(int,float)) and math.isfinite(v) for v in b) for b in raw):boxes=raw
                with Image.open(BytesIO(base64.b64decode(images[0]))) as image:
                    pixels=validate_boxes(raw,*image.size);parts=[]
                    for box in pixels:
                        parts.append(prepare_crop(image,box,request.form.get('scan_finish')=='yes'))
                batch=hashlib.sha256(('split:'+receipt['digest']+':'+json.dumps(pixels)+':'+str(request.form.get('scan_finish')=='yes')).encode()).hexdigest()
                with closing(db()) as conn:
                    try:
                        if not postgres:conn.execute('BEGIN IMMEDIATE')
                        current=run(conn,'SELECT transaction_id,is_discarded,suggestions_json FROM fuel_receipts WHERE id=?'+(' FOR UPDATE' if postgres else ''),(receipt_id,)).fetchone()
                        current_info=json.loads(current['suggestions_json'])
                        if current_info.get('_split_batch'):return redirect('/fuel/receipt-batches/'+current_info['_split_batch'])
                        if current['transaction_id'] or current['is_discarded']:raise ValueError('This receipt changed. Reopen it before separating it.')
                        run(conn,'INSERT INTO fuel_receipt_batches(id,original_name,uploaded_at) VALUES (?,?,?) ON CONFLICT(id) DO NOTHING',(batch,receipt['original_name']+' - separated receipts',datetime.now().isoformat()))
                        child_ids=[]
                        for n,data in enumerate(parts,1):
                            digest=hashlib.sha256(data).hexdigest();encoded=base64.b64encode(data).decode('ascii')
                            child_info={'_split_checked':True,'_split_source':receipt_id,'_split_source_box':pixels[n-1]}
                            run(conn,'''INSERT INTO fuel_receipts(id,digest,original_name,original_base64,mime,images_json,suggestions_json,uploaded_at)
                                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(digest) DO NOTHING''',(uuid.uuid4().hex,digest,receipt['original_name'].rsplit('.',1)[0][:140]+f' - receipt {n}.jpg',encoded,'image/jpeg',json.dumps([encoded]),json.dumps(child_info),datetime.now().isoformat()))
                            actual=run(conn,'SELECT id FROM fuel_receipts WHERE digest=?',(digest,)).fetchone()['id'];child_ids.append(actual)
                            run(conn,'INSERT INTO fuel_receipt_batch_pages(batch_id,page_no,receipt_id) VALUES (?,?,?) ON CONFLICT(batch_id,page_no) DO NOTHING',(batch,n,actual))
                        # Keep the original upload's page list useful after a page is separated.
                        parents=run(conn,'SELECT DISTINCT batch_id FROM fuel_receipt_batch_pages WHERE receipt_id=? ORDER BY batch_id',(receipt_id,)).fetchall()
                        for parent in parents:
                            run(conn,'SELECT id FROM fuel_receipt_batches WHERE id=?'+(' FOR UPDATE' if postgres else ''),(parent['batch_id'],)).fetchone()
                            rows=run(conn,'SELECT receipt_id FROM fuel_receipt_batch_pages WHERE batch_id=? ORDER BY page_no',(parent['batch_id'],)).fetchall()
                            expanded=sum(([row['receipt_id']] if row['receipt_id']!=receipt_id else child_ids for row in rows),[])
                            if len(expanded)>20:raise ValueError('This upload would exceed 20 receipt drafts. Upload fewer pages before separating receipts.')
                            run(conn,'DELETE FROM fuel_receipt_batch_pages WHERE batch_id=?',(parent['batch_id'],))
                            for n,child in enumerate(expanded,1):run(conn,'INSERT INTO fuel_receipt_batch_pages(batch_id,page_no,receipt_id) VALUES (?,?,?)',(parent['batch_id'],n,child))
                        current_info.update(_split_checked=True,_split_batch=batch)
                        run(conn,'UPDATE fuel_receipts SET is_discarded=1,suggestions_json=? WHERE id=?',(json.dumps(current_info),receipt_id));conn.commit()
                    except Exception:conn.rollback();raise
                return redirect('/fuel/receipts/'+child_ids[0] if len(child_ids)==1 else '/fuel/receipt-batches/'+batch)
            except (ValueError,TypeError,json.JSONDecodeError) as exc:message=str(exc)
            except Exception:
                app.logger.exception('Could not separate receipt image');message='The receipts could not be separated. Nothing was saved. Try again.'
        initial=json.dumps(boxes).replace('<','\\u003c')
        return page(EDITOR.replace('RECEIPT_ID',receipt_id).replace('INITIAL_BOXES',initial).replace('ERROR_MESSAGE',esc(message)))


EDITOR="""<div class='card'><h1>Crop / Separate Receipts</h1><p>Remove the surrounding area by adjusting the box around the receipt. For multiple receipts, use a separate box for each. Each numbered box becomes one receipt. Drag a box to move it, drag its lower-right corner to resize it, or edit the boundary percentages below. Include the entire receipt and keep the boxes from overlapping.</p>
<p role='alert' style='color:#a11;'>ERROR_MESSAGE</p><div id='receipt-split-stage' style='position:relative;max-width:900px;margin:auto;touch-action:none;user-select:none;'><img id='receipt-split-image' src='/fuel/receipts/RECEIPT_ID/image/0' alt='Original scan with adjustable receipt boundaries' style='width:100%;display:block;'></div>
<div style='display:flex;gap:8px;flex-wrap:wrap;'><button type='button' id='split-side' style='width:auto;'>Two side by side</button><button type='button' id='split-stack' style='width:auto;'>Two top and bottom</button><button type='button' id='split-add' style='width:auto;'>Add Receipt Area</button></div>
<form method='post' id='receipt-split-form'><input type='hidden' name='boxes' id='receipt-split-boxes'><div id='receipt-split-fields'></div><label><input type='checkbox' name='confirmed' value='yes' required style='width:auto;'> I checked that each box contains one complete receipt.</label><label><input type='checkbox' name='scan_finish' value='yes' checked style='width:auto;'> Improve text contrast (black and white)</label><button name='action' value='split'>Apply Crop / Create Receipt Drafts</button></form>
<form method='post'><button name='action' value='keep'>Keep as One Receipt / Use Full Original</button></form><p>Nothing is added to fuel until you review and approve each separate receipt. <a href='/fuel/receipts/RECEIPT_ID/original'>Download original upload</a></p></div>
<script>(()=>{
let boxes=INITIAL_BOXES;
const stage=document.getElementById('receipt-split-stage'),fields=document.getElementById('receipt-split-fields'),hidden=document.getElementById('receipt-split-boxes');
function draw(){
 stage.querySelectorAll('[data-crop]').forEach(el=>el.remove());fields.replaceChildren();hidden.value=JSON.stringify(boxes);
 boxes.forEach((box,n)=>{
  const overlay=document.createElement('div');overlay.dataset.crop=n;overlay.style.cssText=`position:absolute;box-sizing:border-box;border:3px solid #005bd1;background:#005bd112;left:${box[0]}%;top:${box[1]}%;width:${box[2]-box[0]}%;height:${box[3]-box[1]}%;touch-action:none;cursor:move;`;
  const label=document.createElement('strong');label.textContent='Receipt '+(n+1);label.style.cssText='background:#005bd1;color:white;padding:3px;';overlay.append(label);
  const handle=document.createElement('span');handle.style.cssText='position:absolute;right:-3px;bottom:-3px;width:24px;height:24px;background:#005bd1;cursor:nwse-resize;';overlay.append(handle);
  overlay.addEventListener('pointerdown',event=>{
   event.preventDefault();overlay.setPointerCapture(event.pointerId);const start=[event.clientX,event.clientY],original=box.slice(),rect=stage.getBoundingClientRect(),resize=event.target===handle;
   function move(e){let dx=(e.clientX-start[0])*100/rect.width,dy=(e.clientY-start[1])*100/rect.height;
    if(resize){box[2]=Math.max(original[0]+2,Math.min(100,original[2]+dx));box[3]=Math.max(original[1]+2,Math.min(100,original[3]+dy));}
    else{dx=Math.max(-original[0],Math.min(100-original[2],dx));dy=Math.max(-original[1],Math.min(100-original[3],dy));box[0]=original[0]+dx;box[2]=original[2]+dx;box[1]=original[1]+dy;box[3]=original[3]+dy;}
    overlay.style.left=box[0]+'%';overlay.style.top=box[1]+'%';overlay.style.width=(box[2]-box[0])+'%';overlay.style.height=(box[3]-box[1])+'%';hidden.value=JSON.stringify(boxes);
   }
   function end(){overlay.removeEventListener('pointermove',move);overlay.removeEventListener('pointerup',end);overlay.removeEventListener('pointercancel',end);draw();}
   overlay.addEventListener('pointermove',move);overlay.addEventListener('pointerup',end);overlay.addEventListener('pointercancel',end);
  });stage.append(overlay);
  const group=document.createElement('fieldset'),legend=document.createElement('legend');legend.textContent='Receipt '+(n+1);group.append(legend);
  ['Left','Top','Right','Bottom'].forEach((name,k)=>{const label=document.createElement('label');label.textContent=name+' (%)';const input=document.createElement('input');input.type='number';input.min=0;input.max=100;input.step=.1;input.value=box[k].toFixed(1);input.addEventListener('change',()=>{const value=Number(input.value);if(Number.isFinite(value))box[k]=Math.max(0,Math.min(100,value));draw();});label.append(input);group.append(label);});
  const remove=document.createElement('button');remove.type='button';remove.textContent='Remove Receipt Area';remove.addEventListener('click',()=>{boxes.splice(n,1);draw();});group.append(remove);fields.append(group);
 });
}
document.getElementById('split-side').addEventListener('click',()=>{boxes=[[0,0,50,100],[50,0,100,100]];draw();});
document.getElementById('split-stack').addEventListener('click',()=>{boxes=[[0,0,100,50],[0,50,100,100]];draw();});
document.getElementById('split-add').addEventListener('click',()=>{if(boxes.length<20){boxes.push([25,25,75,75]);draw();}});
document.getElementById('receipt-split-form').addEventListener('submit',()=>{hidden.value=JSON.stringify(boxes);});draw();
})();</script>"""
