"""Receipt OCR image preparation and cautious support for common fuel layouts."""
import re
from decimal import Decimal

def normalize_text(text):
    text=text.replace('\u00a0',' ').replace('\u2212','-')
    text=re.sub(r'(?<=\d)[ \t]*([./,:-])[ \t]*(?=\d)',r'\1',text)
    return re.sub(r'(?<=\d),(?=\d{2}(?!\d))','.',text)

def improve_fields(text,fields):
    lines=[line.strip() for line in text.splitlines() if line.strip()]
    total_candidates=[]
    money=r'(?<![\d.])\$?\s*(\d{1,7}(?:,\d{3})*\.\d{2})(?!\d)'
    for index,line in enumerate(lines):
        if re.search(r'\b(?:GRAND TOTAL|TOTAL SALE|SALE TOTAL|AMOUNT DUE|TOTAL)\b',line,re.I) and not re.search(r'SUB\s*TOTAL|TAX TOTAL|SAVINGS|DISCOUNT|POINTS',line,re.I):
            values=re.findall(money,line)
            if not values and index+1<len(lines) and re.fullmatch(r'(?:USD\s*)?\$?\s*\d[\d,.]*\s*(?:USD)?',lines[index+1],re.I):
                values=re.findall(money,lines[index+1])
            if values:
                priority=2 if re.search(r'GRAND TOTAL|TOTAL SALE|SALE TOTAL|AMOUNT DUE',line,re.I) else 1
                total_candidates.append((priority,index,values[-1].replace(',','')))
        if not fields.get('gallons') and not re.search(r'PRICE|PER\s*GAL|UNIT\s*COST|PPU',line,re.I):
            label=r'(?:GALLONS?|GALS?\b|VOLUME|QTY|QUANTITY)'
            qty=re.search(label+r'\s*[:=]?\s*(\d+(?:\.\d{1,3})?)',line,re.I)
            qty=qty or re.search(r'(\d+\.\d{1,3})\s*'+label,line,re.I)
            if not qty and re.fullmatch(label+r'\s*[:=]?',line,re.I) and index+1<len(lines):
                qty=re.fullmatch(r'(\d+(?:\.\d{1,3})?)',lines[index+1])
            if qty and Decimal(qty[1])>0:fields['gallons']=qty[1]
        if not fields.get('gallons') and re.search(r'DIESEL|ULSD|\bDSL\b',line,re.I):
            values=re.findall(r'(?<![\d.])(\d+\.\d{2,3})(?!\d)',line)
            if len(values)==3:
                gallons,price,total=map(Decimal,values)
                if 0<gallons<=1000 and 0<price<20 and abs(gallons*price-total)<=Decimal('.03'):fields['gallons']=str(gallons)
        if not fields.get('reference'):
            ref=re.search(r'(?:RECEIPT|TRANS(?:ACTION)?|TICKET)\s*(?:NO\.?|NUMBER|#|ID)\s*[:#-]?\s*([A-Z0-9-]{3,40})',line,re.I)
            if ref and re.search(r'\d',ref[1]):fields['reference']=ref[1]
    if total_candidates:fields['total']=max(total_candidates)[2]
    return loves_fields(text,fields)


def loves_fields(text,fields):
    """Handle Love's ticket labels and column-separated pump/volume/price rows."""
    if not re.search(r"\bLOVE\s*['’`]?\s*S\b",text,re.I):return fields
    fields['merchant']="Love's"
    ticket=re.search(r'\bT\s*K\s*T\s*(?:#|NO\.?|NUMBER)\s*[:#-]?\s*(\d{4,15})\b',text,re.I)
    if ticket:fields['reference']=ticket[1]
    # Reward gallons and loyalty balances below the payment are not purchases.
    sale=re.split(r'\b(?:RECEIVED|AUTH\s*NO|LOYALTY|REWARDS)\b',text,flags=re.I)[0]
    volume=re.search(r'\bGALLONS?\s*:',sale,re.I)
    if not volume:return fields
    block=re.split(r'\bSUB\s*TOTAL\b',sale[volume.end():],flags=re.I)[0]
    # Some OCR modes read all labels first, then the right-hand number column.
    # Recover a volume only when gallons x unit price agrees with a printed amount.
    amounts={Decimal(v.replace(',','')) for v in re.findall(r'(?<![\d.,])(\d{1,7}(?:,\d{3})*\.\d{2})(?!\d)',sale)}
    values={Decimal(v) for v in re.findall(r'(?<![\d.,])(\d{1,4}\.\d{3})(?!\d)',block)}
    matches={g for g in values if 1<=g<=1000 for p in values if g!=p and 1<=p<20
             if any(abs(g*p-a)<=Decimal('.03') for a in amounts if a>0)}
    if len(matches)==1:fields['gallons']=format(matches.pop(),'f')
    return fields

OCR_HELPERS=r"""
function straightenReceipt(source){
 const sample=document.createElement('canvas'),factor=Math.min(1,700/source.width);
 sample.width=Math.round(source.width*factor);sample.height=Math.round(source.height*factor);
 const ctx=sample.getContext('2d',{willReadFrequently:true});ctx.drawImage(source,0,0,sample.width,sample.height);
 const data=ctx.getImageData(0,0,sample.width,sample.height).data,points=[];
 for(let y=Math.round(sample.height*.18);y<sample.height*.76;y+=2)for(let x=Math.round(sample.width*.05);x<sample.width*.95;x+=2){
  const i=(y*sample.width+x)*4;if(.299*data[i]+.587*data[i+1]+.114*data[i+2]<185)points.push([x-sample.width/2,y-sample.height/2]);
 }
 if(points.length<100)return source;
 let best=0,bestScore=0,zeroScore=0;
 for(let half=-16;half<=16;half++){
  const angle=half*.5*Math.PI/180,s=Math.sin(angle),c=Math.cos(angle),bins=new Uint32Array(sample.height+sample.width+4);
  for(const [x,y] of points)bins[Math.round(x*s+y*c+(sample.height+sample.width)/2)]++;
  let score=0;for(const count of bins)score+=count*count;
  if(half===0)zeroScore=score;if(score>bestScore){bestScore=score;best=half*.5;}
 }
 if(Math.abs(best)<.5||bestScore<zeroScore*1.08)return source;
 const angle=best*Math.PI/180,c=Math.abs(Math.cos(angle)),s=Math.abs(Math.sin(angle)),out=document.createElement('canvas');
 out.width=Math.ceil(source.width*c+source.height*s);out.height=Math.ceil(source.height*c+source.width*s);
 const draw=out.getContext('2d');draw.fillStyle='white';draw.fillRect(0,0,out.width,out.height);draw.translate(out.width/2,out.height/2);draw.rotate(angle);draw.drawImage(source,-source.width/2,-source.height/2);return out;
}
async function enhancedReceipt(url,region=null) {
 const image=new Image();image.src=url;await image.decode();
 const top=region?Math.round(image.naturalHeight*region[0]):0,height=region?Math.round(image.naturalHeight*(region[1]-region[0])):image.naturalHeight;
 const scale=Math.min(2,3200/Math.max(image.naturalWidth,height),Math.sqrt(7000000/(image.naturalWidth*height)));
 const canvas=document.createElement('canvas');canvas.width=Math.max(1,Math.round(image.naturalWidth*scale));canvas.height=Math.max(1,Math.round(height*scale));
 let ctx=canvas.getContext('2d',{willReadFrequently:true});ctx.drawImage(image,0,top,image.naturalWidth,height,0,0,canvas.width,canvas.height);
 const aligned=straightenReceipt(canvas);if(aligned!==canvas){canvas.width=aligned.width;canvas.height=aligned.height;ctx=canvas.getContext('2d',{willReadFrequently:true});ctx.drawImage(aligned,0,0);}
 const pixels=ctx.getImageData(0,0,canvas.width,canvas.height),gray=new Uint8Array(canvas.width*canvas.height);
 for(let n=0;n<gray.length;n++)gray[n]=Math.round(.299*pixels.data[n*4]+.587*pixels.data[n*4+1]+.114*pixels.data[n*4+2]);
 const tile=64,cols=Math.ceil(canvas.width/tile),rows=Math.ceil(canvas.height/tile),background=new Float32Array(cols*rows);
 for(let ty=0;ty<rows;ty++)for(let tx=0;tx<cols;tx++){
  const histogram=new Uint32Array(256);let count=0;
  for(let y=ty*tile;y<Math.min(canvas.height,(ty+1)*tile);y++)for(let x=tx*tile;x<Math.min(canvas.width,(tx+1)*tile);x++){histogram[gray[y*canvas.width+x]]++;count++;}
  let sum=0,light=255;for(let value=0;value<256;value++){sum+=histogram[value];if(sum>=count*.9){light=value;break;}}
  background[ty*cols+tx]=Math.max(70,light);
 }
 for(let y=0;y<canvas.height;y++)for(let x=0;x<canvas.width;x++){
  const gx=Math.max(0,Math.min(cols-1,x/tile-.5)),gy=Math.max(0,Math.min(rows-1,y/tile-.5));const x0=Math.floor(gx),y0=Math.floor(gy),x1=Math.min(cols-1,x0+1),y1=Math.min(rows-1,y0+1),fx=gx-x0,fy=gy-y0;
  const light=(1-fy)*((1-fx)*background[y0*cols+x0]+fx*background[y0*cols+x1])+fy*((1-fx)*background[y1*cols+x0]+fx*background[y1*cols+x1]);
  const value=Math.round(Math.max(0,Math.min(255,(gray[y*canvas.width+x]*255/light-155)*2.55)));
  const index=(y*canvas.width+x)*4;pixels.data[index]=pixels.data[index+1]=pixels.data[index+2]=value;pixels.data[index+3]=255;
 }
 ctx.putImageData(pixels,0,0);
 const padded=document.createElement('canvas');padded.width=canvas.width+48;padded.height=canvas.height+48;const out=padded.getContext('2d');out.fillStyle='white';out.fillRect(0,0,padded.width,padded.height);out.drawImage(canvas,24,24);return padded;
}
function receiptReadingScore(data){
 const text=data.text||'';let score=Number(data.confidence)||0;
 if(/\b(?:TOTAL|AMOUNT)\b[^\n]*\d+[.,]\d{2}/i.test(text))score+=18;
 if(/\b(?:GALLONS?|GALS?|QTY|VOLUME)\b/i.test(text)&&/\d+\.\d{3}\b/.test(text))score+=12;
 if(/\b\d{1,2}[/-]\d{1,2}[/-](?:20)?\d{2}\b/.test(text))score+=10;
 if(/[xX*]{2,}\s*\d{4,5}\b/.test(text))score+=8;
 return score+Math.min(8,(text.match(/[A-Za-z0-9]/g)||[]).length/30);
}
async function readReceiptPage(worker,url,isCancelled,status){
 await worker.setParameters({tessedit_pageseg_mode:'3',user_defined_dpi:'300'});
 const original=(await worker.recognize(url)).data;if(isCancelled())return {text:'',alternatives:[]};
 status.textContent='Improving receipt text contrast and checking a second reading…';
 let second;
 try{const image=await enhancedReceipt(url);if(isCancelled())return {text:'',alternatives:[]};await worker.setParameters({tessedit_pageseg_mode:'6',user_defined_dpi:'300'});second=(await worker.recognize(image)).data;}catch(error){if(isCancelled())throw error;return {text:original.text||'',alternatives:[]};}
 const ordered=[original,second].sort((a,b)=>receiptReadingScore(b)-receiptReadingScore(a));
 const combined=ordered.map(data=>data.text||'').join('\n');
 if(/\bLOVE\s*['’`]?\s*S\b/i.test(combined)&&(!/\bTOTAL\s*\$?\s*\d+[.,]\d{2}\b/i.test(combined)||!/\bGALLONS?\s*:\s*\d+\.\d{3}\b/i.test(combined))){
  status.textContent='Checking the fuel and total section of the Love’s receipt…';
  try{const detail=await enhancedReceipt(url,[.34,.62]);if(isCancelled())return {text:'',alternatives:[]};const third=(await worker.recognize(detail)).data;if(third.confidence>=55){third.text="Love's\n"+third.text;ordered.push(third);ordered.sort((a,b)=>receiptReadingScore(b)-receiptReadingScore(a));}}catch(error){if(isCancelled())return {text:'',alternatives:[]};}
 }
 return {text:ordered[0].text||'',alternatives:ordered.slice(1).filter(data=>data.confidence>=55).map(data=>data.text||'')};
}
"""
