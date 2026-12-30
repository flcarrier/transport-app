(() => {
 const config=JSON.parse(document.getElementById('log-config').textContent);
 const status=document.getElementById('log-auto-progress');
 if(!status||!['queued','reading'].includes(config.automatic_state))return;
 let dirty=false;
 document.getElementById('log-review-form').addEventListener('input',()=>dirty=true);
 document.getElementById('log-review-form').addEventListener('change',()=>dirty=true);
 const read=document.getElementById('log-read-handwriting');if(read)read.disabled=true;
 async function poll(){
  try{
   const response=await fetch('/log-books/'+config.id+'/automatic-status',{credentials:'same-origin',cache:'no-store'});
   if(!response.ok)throw new Error('Automatic review continues on the server. Reopen this log to check its status.');
   const result=await response.json();
   status.textContent='Automatic DOT check: '+result.state+' - '+(result.completed||0)+' of '+(result.total||config.pages.length)+' pages read.';
   if(['queued','reading'].includes(result.state)){setTimeout(poll,3000);return;}
   if(result.error)status.textContent+=' '+result.error;
   if(result.state==='done'){
    if(!dirty&&!config.records.length){window.location.reload();return;}
    status.append(document.createTextNode(' Automatic results are saved. Reopen this log to view the report; your current unsaved edits are still on this page.'));
   }
   const link=document.createElement('a');link.href='/log-books/'+config.id;link.textContent=' Open Saved Automatic Review';status.append(link);
  }catch(error){status.textContent=error.message;}
 }
 poll();
})();
