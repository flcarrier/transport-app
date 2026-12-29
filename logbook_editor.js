(() => {
 const config=JSON.parse(document.getElementById('log-config').textContent),form=document.getElementById('log-review-form');
 const container=document.getElementById('log-records'),pageSelect=document.getElementById('log-page'),image=document.getElementById('log-image');
 const wrap=document.getElementById('log-image-wrap'),overlay=document.getElementById('log-selection'),areaRecord=document.getElementById('log-area-record');
 const manual=document.getElementById('log-manual-issue'),status=document.getElementById('log-ocr-status');
 const labels={off:'Off duty',sleeper:'Sleeper berth',driving:'Driving',on:'On duty, not driving'};
 const key='transport-log-draft:'+config.id+':'+config.revision;
 let records=config.records,selection=null,origin=null;
 function time(value){if(typeof value==='string')return value;return String(Math.floor(value/60)).padStart(2,'0')+':'+String(value%60).padStart(2,'0');}
 function blank(item={}){return {id:crypto.randomUUID().replaceAll('-',''),kind:'daily',start:'',end:'',page:Number(pageSelect.value),box:null,events:[],certified:false,fields_complete:false,exception:'',log_day_start:'00:00',note:'',...item};}
 try{const draft=JSON.parse(sessionStorage.getItem(key)||'null');if(Array.isArray(draft)&&draft.length)records=draft;}catch(e){}
 function element(tag,text,parent){const node=document.createElement(tag);if(text!==null)node.textContent=text;if(parent)parent.append(node);return node;}
 function field(parent,label,type,value,changed){const holder=element('label',label,parent),input=element('input',null,holder);input.type=type;if(type==='checkbox')input.checked=!!value;else input.value=value??'';const update=()=>{changed(type==='checkbox'?input.checked:input.value);remember();};input.addEventListener('input',update);input.addEventListener('change',update);return input;}
 function select(parent,label,choices,value,changed){const holder=element('label',label,parent),input=element('select',null,holder);Object.entries(choices).forEach(([key,text])=>{const option=element('option',text,input);option.value=key;});input.value=String(value);input.addEventListener('change',()=>{changed(input.value);remember();});return input;}
 function button(parent,label,action){const b=element('button',label,parent);b.type='button';b.addEventListener('click',action);return b;}
 function remember(){try{sessionStorage.setItem(key,JSON.stringify(records));}catch(e){}}
 function render(){
   container.replaceChildren();areaRecord.replaceChildren();
   records.forEach((record,index)=>{
     const box=element('div',null,container);box.className='log-record';element('h3','Record '+(index+1),box);
     const option=element('option','Record '+(index+1)+' - '+(record.start||'date not entered'),areaRecord);option.value=record.id;
     select(box,'Record type',{daily:'Daily log',off_range:'Full consecutive days off duty'},record.kind,value=>{record.kind=value;render();});
     field(box,'Log date / first full off-duty day','date',record.start,value=>{record.start=value;if(record.kind==='daily')record.end=value;});
     if(record.kind==='off_range')field(box,'Last full off-duty day (included)','date',record.end,value=>record.end=value);
     select(box,'Source page',Object.fromEntries(config.pages.map((_,n)=>[n,'Page '+(n+1)])),record.page,value=>record.page=Number(value));
     field(box,'24-hour log day starts at (home terminal time)','time',record.log_day_start,value=>record.log_day_start=value);
     if(record.kind==='daily'){
       element('p','Enter all duty periods in 24-hour time. Use 24:00 for the end of the day; put midnight-crossing periods on both dates.',box);
       record.events.forEach((event,n)=>{
         const row=element('div',null,box);row.className='form-grid';
         select(row,'Duty status',labels,event.status,value=>event.status=value);
         field(row,'From (HH:MM)','text',time(event.start),value=>event.start=value).placeholder='00:00';
         field(row,'To (HH:MM / 24:00)','text',time(event.end),value=>event.end=value).placeholder='24:00';
         button(row,'Remove Period',()=>{record.events.splice(n,1);remember();render();});
       });
       button(box,'Add Duty Period',()=>{record.events.push({status:'off',start:'00:00',end:'24:00'});remember();render();});
     }else element('p','Only use this range when the scan explicitly states that every included 24-hour day was fully off duty. Partial driving or work days need separate daily records.',box);
     field(box,'Driver signed / certified this log','checkbox',record.certified,value=>record.certified=value);
     field(box,'Required form fields were checked and are present','checkbox',record.fields_complete,value=>record.fields_complete=value);
     element('p','Check dates, driver, carrier and office address, vehicle IDs, miles, duty totals, remarks / change-of-duty locations, shipping details and applicable co-driver information.',box);
     field(box,'Special rule / sleeper split / exception needing review (optional)','text',record.exception,value=>record.exception=value);
     field(box,'Reviewer transcription note (optional)','text',record.note,value=>record.note=value);
     element('p',record.box?'Source highlight area selected on page '+(record.page+1):'No precise source area selected; findings use page-level markers.',box);
     button(box,'Clear Highlight Area',()=>{record.box=null;remember();render();});
     button(box,'Remove This Record',()=>{records.splice(index,1);remember();render();});
   });
 }
 if(!records.length)records=[blank()];render();
 function changePage(){image.src=config.pages[Number(pageSelect.value)].url;selection=null;overlay.style.display='none';manual.elements.page.value=pageSelect.value;manual.elements.box_json.value='';}
 pageSelect.addEventListener('change',changePage);changePage();
 function point(event){const b=image.getBoundingClientRect();return [Math.max(0,Math.min(1,(event.clientX-b.left)/b.width)),Math.max(0,Math.min(1,(event.clientY-b.top)/b.height))];}
 function paint(){if(!selection)return;overlay.style.display='block';overlay.style.left=selection[0]*100+'%';overlay.style.top=selection[1]*100+'%';overlay.style.width=(selection[2]-selection[0])*100+'%';overlay.style.height=(selection[3]-selection[1])*100+'%';}
 wrap.addEventListener('pointerdown',event=>{origin=point(event);wrap.setPointerCapture(event.pointerId);event.preventDefault();});
 wrap.addEventListener('pointermove',event=>{if(!origin)return;const p=point(event);selection=[Math.min(origin[0],p[0]),Math.min(origin[1],p[1]),Math.max(origin[0],p[0]),Math.max(origin[1],p[1])];paint();});
 wrap.addEventListener('pointerup',()=>{origin=null;if(selection)manual.elements.box_json.value=JSON.stringify(selection);});
 document.getElementById('log-apply-area').addEventListener('click',()=>{const record=records.find(r=>r.id===areaRecord.value);if(!record||!selection){status.textContent='Drag over the source area, then choose a record.';return;}record.box=selection;record.page=Number(pageSelect.value);remember();render();});
 document.getElementById('log-add-record').addEventListener('click',()=>{records.push(blank());remember();render();});
 form.addEventListener('submit',()=>{form.elements.records_json.value=JSON.stringify(records);remember();});
 window.addEventListener('pagehide',remember);
 document.getElementById('log-ocr').addEventListener('click',async event=>{
   const b=event.currentTarget;b.disabled=true;let worker;
   try{
     status.textContent='Reading log pages. Confirm all suggestions before saving.';
     if(!window.Tesseract)await new Promise((resolve,reject)=>{const script=document.createElement('script');script.src='https://cdn.jsdelivr.net/npm/tesseract.js@6.0.1/dist/tesseract.min.js';script.onload=resolve;script.onerror=reject;document.head.append(script);});
     worker=await Tesseract.createWorker('eng');const texts=[];
     for(let n=0;n<config.pages.length;n++){
       status.textContent='Reading page '+(n+1)+' of '+config.pages.length;
       const result=await worker.recognize(config.pages[n].url);texts.push((config.pages[n].text+'\n'+result.data.text).slice(0,60000));
     }
     const response=await fetch('/log-books/'+config.id+'/suggest',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':form.elements._csrf?.value||''},body:JSON.stringify({texts})});
     const result=await response.json();if(!response.ok)throw new Error(result.error||'Please sign in again or reopen the log.');
     status.textContent=result.note;
     const list=document.getElementById('log-suggestions');list.replaceChildren();
     if(!result.records.length)element('p','No reliable dated suggestions were found. Enter the dates and duty periods from the scan.',list);
     result.records.forEach(item=>button(list,'Use '+(item.kind==='off_range'?'off-duty range ':'log date ')+item.start+(item.end!==item.start?' to '+item.end:'')+' (page '+(item.page+1)+')',()=>{
       if(records.length===1&&!records[0].start&&!records[0].events.length)records=[];
       records.push(blank(item));remember();render();
     }));
   }catch(error){status.textContent='Automatic reading could not finish. Enter the log details manually. '+(error.message||'');}
   finally{if(worker)await worker.terminate();b.disabled=false;}
 });
})();
