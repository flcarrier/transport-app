"""Read-only duplicate checks and payment evidence for approved fuel receipts."""
from collections import defaultdict
import json
import re
from datetime import date


def approved_receipts(query):
    return [dict(row) for row in query('''SELECT f.*,r.digest,r.original_name,d.name AS driver_name
        FROM fuel_transactions f JOIN fuel_receipts r
        ON r.id=f.receipt_id AND r.transaction_id=f.id AND r.is_discarded=0
        LEFT JOIN drivers d ON d.id=f.driver_id ORDER BY f.purchased_on DESC,f.id''')]


def duplicate_checks(receipts):
    groups=defaultdict(list);result={row['id']:{} for row in receipts}
    for row in receipts:
        keys=[('image',row['digest'])] if row.get('digest') else []
        if row['driver_id'] is not None:keys.append(('details',row['driver_id'],row['purchased_on'],row['cents']))
        reference=re.sub(r'[^a-z0-9]','',str(row['transaction_no'] or '').casefold())
        station=re.sub(r'[^a-z0-9]','',str(row['merchant'] or '').casefold())
        if reference and station and not re.fullmatch(r'receipt[0-9a-f]{8}',reference):
            keys.append(('reference',reference,station,row['cents']))
        for key in keys:groups[key].append(row)
    reasons={'image':'Same uploaded file','details':'Same driver, purchase date and amount',
             'reference':'Same receipt number, station and amount'}
    for key,rows in groups.items():
        if len(rows)<2:continue
        for row in rows:
            for other in rows:
                if row['id']!=other['id']:
                    found=result[row['id']].setdefault(other['id'],dict(receipt=other,reasons=[]))
                    found['reasons'].append(reasons[key[0]])
    return {key:list(value.values()) for key,value in result.items()}


def register_receipt_lookup(app,query,query_one,page,esc,comparison_url,member_key):
    @app.get('/fuel/reconciliation/receipts/<receipt_id>/check')
    def check_receipt_transactions(receipt_id):
        from fuel_advances import PAID,receipt_fingerprint
        receipts=approved_receipts(query)
        receipt=next((row for row in receipts if row['receipt_id']==receipt_id),None)
        if not receipt:return page("<div class='card'><h1>Receipt Check</h1><p role='alert'>Approved receipt not found. It may have been deleted or not saved yet.</p><a href='/fuel/receipts'>All Fuel Receipts</a></div>"),404
        duplicates=duplicate_checks(receipts)[receipt['id']]
        duplicate_rows=''.join(f"""<tr><td>{esc(other['receipt']['driver_name'] or 'Unassigned')}</td>
            <td>{esc(other['receipt']['purchased_on'])}</td><td>{esc(other['receipt']['merchant'])}</td>
            <td>${other['receipt']['cents']/100:,.2f}</td><td>{esc(other['receipt']['transaction_no'])}<br>{esc(other['receipt']['original_name'])}</td>
            <td>{esc('; '.join(other['reasons']))}</td>
            <td><a href='/fuel/receipts/{esc(other['receipt']['receipt_id'])}' target='_blank' rel='noopener'>Open Possible Duplicate</a>
            <form method='get' action='/fuel/receipts/{esc(other['receipt']['receipt_id'])}/delete'>
              <input type='hidden' name='return_lookup' value='1'><input type='hidden' name='lookup_receipt' value='{esc(receipt_id)}'>
              <button>Delete Duplicate Receipt</button></form></td></tr>""" for other in duplicates)
        mapping={row['member_key']:row['driver_id'] for row in query('SELECT * FROM card_statement_members')}
        entries=[dict(row) for row in query('''SELECT e.*,b.original_name,v.decision,v.transaction_id
            FROM card_statement_entries e JOIN card_statement_batches b ON b.id=e.batch_id
            LEFT JOIN card_statement_reviews v ON v.entry_id=e.id
            WHERE lower(trim(e.status)) IN ('cleared','posted','settled') AND e.debit_cents>0
              AND (v.decision IS NULL OR v.decision!='duplicate')''')
            if receipt['driver_id'] is not None and mapping.get(member_key(row['member_name'])) in (None,receipt['driver_id'])]
        entries.sort(key=lambda row:(row['debit_cents']!=receipt['cents'],
            abs((date.fromisoformat(row['purchased_on'])-date.fromisoformat(receipt['purchased_on'])).days),row['batch_id'],row['line_no']))
        statements=''
        for row in entries:
            assignment='Assigned to this driver' if mapping.get(member_key(row['member_name']))==receipt['driver_id'] else 'Driver assignment needed'
            state=('Matched to this receipt' if row['transaction_id']==receipt['id'] else 'Matched to another receipt') if row['decision']=='matched' else 'Excluded with reason' if row['decision']=='ignored' else 'Open / unresolved'
            statements+=f"""<tr><td>{esc(row['purchased_on'])}</td><td>${row['debit_cents']/100:,.2f}</td><td>{esc(row['description'])}</td>
              <td>{esc(row['member_name'])}<br>{assignment}<br>{state}</td><td>{esc(row['original_name'])} · Entry {row['line_no']}</td>
              <td><a href='{esc(comparison_url(row['batch_id'],row['id'],receipt['id']))}' target='_blank' rel='noopener'>Compare Receipt &amp; Statement</a><br>
              <a href='/fuel/reconciliation/{esc(row['batch_id'])}/statement#statement-line-{row['line_no']}' target='_blank' rel='noopener'>Open Statement Entry</a></td></tr>"""
        funding=query_one('SELECT * FROM fuel_advance_receipts WHERE transaction_id=?',(receipt['id'],))
        valid=funding and funding['driver_id']==receipt['driver_id'] and funding['fingerprint']==receipt_fingerprint(receipt)
        funding_label=({'advance':'Fuel advance','company_card':'Company card','other':'Other funds'}.get(funding['funding'],'Needs review') if valid else 'Needs review / not classified')
        payments=query('SELECT * FROM fuel_advance_payments WHERE driver_id=? ORDER BY paid_on DESC,id',(receipt['driver_id'],)) if receipt['driver_id'] is not None else []
        versions=defaultdict(list)
        for row in query('''SELECT v.payment_id,v.payload_json,b.original_name FROM fuel_advance_payment_versions v
            JOIN fuel_advance_batches b ON b.id=v.batch_id JOIN fuel_advance_payments p ON p.id=v.payment_id
            WHERE p.driver_id=? ORDER BY b.uploaded_at DESC,b.id''',(receipt['driver_id'],)):
            versions[row['payment_id']].append(dict(row))
        advances=''
        for row in payments:
            paid=str(row['status']).strip().casefold() in PAID
            eligibility='Confirmed fuel advance' if paid and row['review_state']=='fuel' else 'Excluded from fuel advances' if not paid or row['review_state']=='excluded' else 'Not yet confirmed as a fuel advance'
            evidence=''
            for version in versions[row['id']]:
                fields=json.loads(version['payload_json'])
                values=''.join(f'<tr><th>{label}</th><td>{esc(("$"+format(fields[key]/100,",.2f")) if key=="cents" and key in fields else fields.get(key,""))}</td></tr>' for key,label in [('line','CSV entry'),('date','Payment date'),('recipient','Recipient'),('account','From account'),('reference','Confirmation'),('cents','Amount'),('status','Bank status at import')])
                evidence+=f"<h4>{esc(version['original_name'])}</h4><table>{values}</table>"
            advances+=f"""<tr><td>{esc(row['paid_on'])}</td><td>${row['cents']/100:,.2f}</td><td>{esc(row['recipient_name'])}<br>{esc(row['reference_no'])}</td>
              <td>{esc(row['status'])}<br>{eligibility}</td><td><details><summary>Open Imported Payment Details</summary>{evidence or '<p>No import snapshot retained.</p>'}</details>
              <a href='/fuel/advances?{esc('driver_id='+str(receipt['driver_id']))}#advance-payment-{esc(row['id'])}' target='_blank' rel='noopener'>Locate in Fuel Advances</a></td></tr>"""
        saved=query_one('SELECT images_json FROM fuel_receipts WHERE id=?',(receipt_id,))
        images=''.join(f"<img src='/fuel/receipts/{esc(receipt_id)}/image/{n}' alt='Receipt page {n+1}' style='width:100%;height:auto;'>" for n,_ in enumerate(json.loads(saved['images_json'])))
        duplicate_summary=f"<p role='status' style='color:#b91c1c;font-weight:bold;'>Possible duplicate: {len(duplicates)} other receipt(s) need review.</p>" if duplicates else "<p role='status'>No possible duplicates found using saved receipt details.</p>"
        return page(f"""<style>.receipt-lookup{{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,2fr);gap:16px;align-items:start;}}.receipt-lookup section{{min-width:0;}}@media(max-width:900px){{.receipt-lookup{{grid-template-columns:minmax(0,1fr);}}}}</style>
          <div class='card'><h1>Check Receipt / Find Transaction</h1><p><a href='/fuel/reconciliation/unmatched-receipts'>Back to Unmatched Receipts</a> · <a href='/fuel/receipts/{esc(receipt_id)}'>Receipt Details</a></p>
          <p>{esc(receipt['driver_name'] or 'Unassigned driver')} · {esc(receipt['purchased_on'])} · ${receipt['cents']/100:,.2f} · {esc(receipt['gallons'])} gallons · {esc(receipt['merchant'])}</p>
          {duplicate_summary}<form method='get' action='/fuel/receipts/{esc(receipt_id)}/delete'>
          <input type='hidden' name='return_lookup' value='1'><button>Delete Duplicate Receipt</button></form>
          <p>Opens confirmation to permanently delete the receipt shown here and its fuel purchase. Statement entries are kept. After deleting, you return to your unmatched receipt search.</p>
          <p>Possible duplicates are suggestions based on matching saved details, not proof that scans show the same purchase. Nothing is deleted or matched automatically.</p></div>
          <div class='receipt-lookup'><section class='card'><h2>Receipt</h2>{images}</section><section class='card'>
          <h2>Possible Duplicate Receipts</h2><p>Use the delete button in a receipt's row to select that receipt for deletion. You return here afterward.</p><div style='overflow:auto;'><table><tr><th>Driver</th><th>Date</th><th>Station</th><th>Amount</th><th>Receipt # / file</th><th>Why flagged</th><th>Receipt</th></tr>{duplicate_rows or '<tr><td colspan="7">None found.</td></tr>'}</table></div>
          <h2>Card Statement Entries</h2><p>Posted purchases assigned to this driver or awaiting driver assignment, across all uploaded statements. Same-amount entries are listed first. Pending charges are excluded. Choose Compare to inspect the original statement beside this receipt; confirm only after review.</p>
          <label>Search statement entries<input type='search' data-lookup-search='statement' placeholder='Date, amount, station or statement'></label>
          <div style='overflow:auto;'><table><thead><tr><th>Date</th><th>Amount</th><th>Description</th><th>Assignment / review</th><th>Statement</th><th>Open</th></tr></thead><tbody data-lookup-table='statement'>{statements or '<tr><td colspan="6">No posted entries found for this driver. Review driver assignments in Statement Reconciliation.</td></tr>'}</tbody></table></div>
          <p><a href='/fuel/reconciliation?all=1' target='_blank' rel='noopener'>All Uploaded Statements</a></p>
          <h2>Cash / Zelle Fuel Advances</h2><p>Receipt funding: <strong>{esc(funding_label)}</strong>. These are this driver's saved imported payments, including earlier advances. An advance can cover multiple receipts; equal amounts alone do not establish a match. Pending, canceled and unconfirmed payments are labeled and do not count as confirmed fuel advances.</p>
          <label>Search advance payments<input type='search' data-lookup-search='advance' placeholder='Date, amount, recipient or confirmation'></label>
          <div style='overflow:auto;'><table><thead><tr><th>Date</th><th>Amount</th><th>Recipient / confirmation</th><th>Bank status / review</th><th>Payment evidence</th></tr></thead><tbody data-lookup-table='advance'>{advances or '<tr><td colspan="5">No imported advance payments assigned to this driver.</td></tr>'}</tbody></table></div>
          <p>Payment details show retained fields from the uploaded bank CSV; the original complete bank file was not retained. Use Fuel Advances to review funding. Viewing this page does not change receipt funding, matches or balances.</p></section></div>
          <script>document.querySelectorAll('[data-lookup-search]').forEach(input=>input.addEventListener('input',()=>{{const term=input.value.trim().toLowerCase();document.querySelectorAll('[data-lookup-table="'+input.dataset.lookupSearch+'"] tr').forEach(row=>row.hidden=!row.textContent.toLowerCase().includes(term));}}));</script>""")
