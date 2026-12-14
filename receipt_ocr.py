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
    return fields

OCR_HELPERS=r"""
async function enhancedReceipt(url) {
 const image=new Image();image.src=url;await image.decode();
 const scale=Math.min(2,3200/Math.max(image.naturalWidth,image.naturalHeight),Math.sqrt(7000000/(image.naturalWidth*image.naturalHeight)));
 const canvas=document.createElement('canvas');canvas.width=Math.max(1,Math.round(image.naturalWidth*scale));canvas.height=Math.max(1,Math.round(image.naturalHeight*scale));
 const ctx=canvas.getContext('2d',{willReadFrequently:true});ctx.drawImage(image,0,0,canvas.width,canvas.height);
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
 return {text:ordered[0].text||'',alternatives:ordered.slice(1).filter(data=>data.confidence>=55&&receiptReadingScore(data)>=receiptReadingScore(ordered[0])-20).map(data=>data.text||'')};
}
"""
