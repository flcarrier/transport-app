"""Permanently remove receipt data and release upload/reconciliation references."""
import json

def delete_receipts(conn,receipt_ids,postgres=False,normalize_sql=lambda sql:sql):
    def run(sql,args=()):
        cur=conn.cursor();cur.execute(normalize_sql(sql) if postgres else sql,args);return cur
    if not receipt_ids:return 0
    if not postgres:run('BEGIN IMMEDIATE')
    targets=set(receipt_ids)
    # Source scans contain the deleted image too. Remove those scans, but keep
    # independently cropped sibling receipts and their approved purchases.
    while True:
        before=len(targets)
        candidates=run('SELECT id,transaction_id,suggestions_json FROM fuel_receipts ORDER BY id'+(' FOR UPDATE' if postgres else '')).fetchall()
        for row in candidates:
            if row['id'] in targets:
                info=json.loads(row['suggestions_json'])
                if info.get('_split_source'):targets.add(info['_split_source'])
        affected={r['batch_id'] for r in run('SELECT batch_id,receipt_id FROM fuel_receipt_batch_pages').fetchall() if r['receipt_id'] in targets}
        for row in candidates:
            info=json.loads(row['suggestions_json'])
            if info.get('_split_batch') in affected and not row['transaction_id']:targets.add(row['id'])
        if len(targets)==before:break
    marks=','.join('?' for _ in targets)
    rows=run(f'SELECT id,transaction_id FROM fuel_receipts WHERE id IN ({marks})',tuple(sorted(targets))).fetchall()
    targets={row['id'] for row in rows}
    if not targets:return 0
    txids={row['transaction_id'] for row in rows if row['transaction_id']}
    if txids:
        txmarks=','.join('?' for _ in txids);args=tuple(sorted(txids))
        if run(f'SELECT report_id FROM driver_fuel_report_items WHERE active=1 AND transaction_id IN ({txmarks})',args).fetchone():
            raise ValueError('This receipt belongs to a saved fuel report. Void its report coverage before permanently deleting it.')
        run(f"UPDATE card_statement_entries SET is_fuel=1 WHERE id IN (SELECT entry_id FROM card_statement_reviews WHERE transaction_id IN ({txmarks}))",args)
        run(f'DELETE FROM card_statement_reviews WHERE transaction_id IN ({txmarks})',args)
        run(f'DELETE FROM driver_fuel_report_items WHERE transaction_id IN ({txmarks})',args)
        run(f'DELETE FROM fuel_advance_receipts WHERE transaction_id IN ({txmarks})',args)
        run(f'DELETE FROM fuel_transactions WHERE id IN ({txmarks})',args)
    marks=','.join('?' for _ in targets);args=tuple(sorted(targets))
    batches={r['batch_id'] for r in run(f'SELECT DISTINCT batch_id FROM fuel_receipt_batch_pages WHERE receipt_id IN ({marks})',args).fetchall()}
    # Invalidate whole upload manifests so reuploading a PDF regenerates any
    # removed page rather than returning an incomplete cached batch.
    if batches:
        batchmarks=','.join('?' for _ in batches);batchargs=tuple(sorted(batches))
        run(f'DELETE FROM fuel_receipt_batch_pages WHERE batch_id IN ({batchmarks})',batchargs)
        run(f'DELETE FROM fuel_receipt_batches WHERE id IN ({batchmarks})',batchargs)
    run(f'DELETE FROM fuel_receipt_edits WHERE receipt_id IN ({marks})',args)
    run(f'DELETE FROM fuel_receipts WHERE id IN ({marks})',args)
    for row in run('SELECT id,suggestions_json FROM fuel_receipts').fetchall():
        info=json.loads(row['suggestions_json']);original=dict(info)
        if info.get('_split_source') in targets:
            info.pop('_split_source',None);info.pop('_split_source_box',None)
        if info.get('_split_batch') in batches:
            info.pop('_split_batch',None);info.pop('_split_checked',None)
        if info!=original:run('UPDATE fuel_receipts SET suggestions_json=? WHERE id=?',(json.dumps(info),row['id']))
    return len(targets)
