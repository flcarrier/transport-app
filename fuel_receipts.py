"""Receipt upload, browser OCR, required review, and driver-assigned fuel."""
import base64
import hashlib
import json
import re
import threading
import uuid
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from io import BytesIO

from flask import request, redirect, jsonify, send_file
from PIL import Image, ImageOps, UnidentifiedImageError

from receipt_ocr import normalize_text, improve_fields, OCR_HELPERS

from pdf_render_lock import PDF_RENDER_LOCK as PDF_LOCK


def receipt_upload_controls():
    # Keep native inputs visible: iPhone Safari can open them directly on a tap,
    # without a hidden-input click, asynchronous handler, or camera permission API.
    return """
      <style>
        .receipt-upload {max-width:680px;min-width:0;}
        .receipt-upload form {border:1px solid #ddd;border-radius:12px;padding:14px;margin:14px 0;}
        .receipt-upload input[type=file] {display:block;min-height:52px;max-width:100%;font-size:16px;background:#f0f5ff;border:1px solid #b8cbee;border-radius:8px;}
        .receipt-upload input::file-selector-button {min-height:44px;padding:10px;font-size:16px;cursor:pointer;}
        .receipt-upload button {min-height:48px;font-size:16px;}
        .receipt-upload label {display:block;font-weight:bold;}
        .receipt-upload h2 {font-size:20px;}
        @media(max-width:600px) {body {margin:12px;} .receipt-upload form {padding:10px;}}
      </style>
      <div class='receipt-upload'>
        <p>Take a receipt photo here and upload it directly. It will be available on your PC for review. No email needed.</p>
        <section style='border:1px solid #b8cbee;border-radius:12px;padding:14px;margin:14px 0;'>
          <h2>Scan With Live Camera</h2>
          <label for='receipt-scan-mode'>Receipt finish</label>
          <select id='receipt-scan-mode'><option value='scan'>Document scan (black and white)</option><option value='color'>Original color photo</option></select>
          <p class='muted'>Place the receipt flat on a darker surface with all edges visible. After uploading, adjust the suggested crop to remove the surroundings. Scan mode improves text contrast; check faint print before saving.</p>
          <button type='button' id='receipt-open-camera'>Open Live Camera</button>
          <video id='receipt-live-video' autoplay muted playsinline hidden style='width:100%;max-height:65vh;background:#111;'></video>
          <button type='button' id='receipt-take-photo' hidden>Capture Receipt</button>
          <img id='receipt-live-photo' alt='Your receipt photo for review' hidden style='max-width:100%;max-height:65vh;'>
          <button type='button' id='receipt-upload-photo' hidden>Upload This Receipt</button>
          <button type='button' id='receipt-retake-photo' hidden>Retake Photo</button>
          <button type='button' id='receipt-close-camera' hidden>Close Camera</button>
          <p id='receipt-camera-status' role='status' aria-live='polite'></p>
        </section>
        <form method='post' action='/fuel/receipts/upload' enctype='multipart/form-data'>
          <h2>Take Receipt Photo</h2>
          <label for='receipt-camera'>Tap Choose File below to open your camera</label>
          <input id='receipt-camera' type='file' name='file' accept='image/*' capture='environment' required>
          <button>Upload Camera Photo</button>
        </form>
        <form method='post' action='/fuel/receipts/upload' enctype='multipart/form-data'>
          <h2>Choose Photos</h2>
          <label for='receipt-photos'>Select one or more receipt photos</label>
          <input id='receipt-photos' type='file' name='file' accept='image/*' multiple required>
          <button>Upload Selected Photos</button>
        </form>
        <form method='post' action='/fuel/receipts/upload' enctype='multipart/form-data'>
          <h2>Choose PDFs / Files</h2>
          <label for='receipt-files'>Select saved scans from Files</label>
          <input id='receipt-files' type='file' name='file' multiple required>
          <p class='muted'>Choose PDF, JPG, PNG or HEIC files. Photos or PDF pages can contain multiple receipts. Review and adjust the suggested receipt areas before saving.</p>
          <button>Upload Selected Files</button>
        </form>
        <p role='status' id='receipt-upload-status' aria-live='polite'></p>
        <p>Up to 20 files and 20 receipts per upload, 12 MB per file and 48 MB total. Uploading keeps a draft; review each receipt before saving fuel.</p>
        <p class='muted'>If the camera does not open inside an email or another app, open this page directly in Safari. You can also scan with Notes, save the PDF to Files, and choose it above.</p>
      </div>
      <script>
      (() => {
        const byId = id => document.getElementById(id);
        const video = byId('receipt-live-video'), photo = byId('receipt-live-photo');
        const open = byId('receipt-open-camera'), take = byId('receipt-take-photo');
        const upload = byId('receipt-upload-photo'), retake = byId('receipt-retake-photo');
        const close = byId('receipt-close-camera'), cameraStatus = byId('receipt-camera-status');
        const scanMode = byId('receipt-scan-mode');
        let stream = null, blob = null, photoUrl = null, cameraRequest = 0, capturedCanvas = null, previewRequest = 0;
        const stop = () => { if(stream) stream.getTracks().forEach(t => t.stop()); stream = null; video.srcObject = null; video.hidden = true; take.hidden = true; };
        const clearPhoto = () => { ++previewRequest; if(photoUrl) URL.revokeObjectURL(photoUrl); photoUrl = null; blob = null; capturedCanvas = null; photo.hidden = true; upload.hidden = true; retake.hidden = true; };
        const renderReceipt = () => {
          if(!capturedCanvas) return;
          const request = ++previewRequest;
          upload.disabled = true; blob = null;
          const output = document.createElement('canvas');
          output.width = capturedCanvas.width; output.height = capturedCanvas.height;
          const ctx = output.getContext('2d'); ctx.drawImage(capturedCanvas,0,0);
          if(scanMode.value === 'scan') {
            const image = ctx.getImageData(0,0,output.width,output.height), pixels = image.data;
            const histogram = new Uint32Array(256);
            for(let i=0;i<pixels.length;i+=4) {
              const gray = Math.round(.299*pixels[i]+.587*pixels[i+1]+.114*pixels[i+2]);
              pixels[i]=pixels[i+1]=pixels[i+2]=gray; histogram[gray]++;
            }
            const count = output.width*output.height;
            let low=0, high=255, sum=0;
            for(let n=0;n<256;n++) { sum+=histogram[n]; if(sum>=count*.005) {low=n;break;} }
            sum=0;
            for(let n=255;n>=0;n--) {sum+=histogram[n];if(sum>=count*.02) {high=n;break;} }
            const range = Math.max(32,high-low);
            for(let i=0;i<pixels.length;i+=4) {
              const normalized = Math.max(0,Math.min(1,(pixels[i]-low)/range));
              const value = Math.round(255*Math.pow(normalized,.85));
              pixels[i]=pixels[i+1]=pixels[i+2]=value;
            }
            ctx.putImageData(image,0,0);
          }
          output.toBlob(result => {
            if(request !== previewRequest) return;
            if(!result) { cameraStatus.textContent = 'Could not prepare the receipt. Retake it and try again.'; return; }
            if(photoUrl) URL.revokeObjectURL(photoUrl);
            blob = result; photoUrl = URL.createObjectURL(blob); photo.src = photoUrl;
            photo.hidden = false; upload.hidden = false; upload.disabled = false; retake.hidden = false;
            cameraStatus.textContent = scanMode.value === 'scan' ? 'Document scan ready. Check faint numbers; switch to Original color photo if needed.' : 'Original photo ready. Check that all receipt details are readable.';
          },'image/jpeg',.94);
        };
        scanMode.addEventListener('change',renderReceipt);
        const startCamera = async () => {
          const request = ++cameraRequest;
          stop(); clearPhoto(); open.disabled = true; close.hidden = false;
          cameraStatus.textContent = 'Opening camera. Choose Allow if Safari asks for camera access.';
          try {
            if(!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw new Error('unsupported');
            const captured = await navigator.mediaDevices.getUserMedia({audio:false, video:{facingMode:{ideal:'environment'},width:{ideal:1920},height:{ideal:2560}}});
            if(request !== cameraRequest) { captured.getTracks().forEach(t => t.stop()); return; }
            stream = captured; video.srcObject = stream; video.hidden = false;
            await video.play(); take.hidden = false;
            cameraStatus.textContent = 'Fit the entire receipt in the picture, then tap Capture Receipt.';
          } catch(error) {
            if(request !== cameraRequest) return;
            stop();
            cameraStatus.textContent = error.name === 'NotAllowedError' ? 'Safari blocked camera access. Tap the page settings icon beside the address, open Website Settings, and allow Camera, then try again.' : error.name === 'NotFoundError' ? 'No camera was found. Use Choose Photos or Files below.' : 'The camera could not open. Open this link directly in Safari over HTTPS, check camera permission, and try again. You can also use the photo option below.';
          } finally { if(request === cameraRequest) open.disabled = false; }
        };
        open.addEventListener('click', startCamera);
        retake.addEventListener('click', startCamera);
        close.addEventListener('click', () => { ++cameraRequest; stop(); clearPhoto(); open.disabled = false; close.hidden = true; cameraStatus.textContent = 'Camera closed.'; });
        take.addEventListener('click', () => {
          if(!video.videoWidth || !video.videoHeight) { cameraStatus.textContent = 'Wait for the camera picture, then try again.'; return; }
          take.disabled = true;
          const canvas = document.createElement('canvas');
          const scale = Math.min(1,2600/Math.max(video.videoWidth,video.videoHeight));
          canvas.width = Math.round(video.videoWidth*scale); canvas.height = Math.round(video.videoHeight*scale);
          canvas.getContext('2d').drawImage(video,0,0,canvas.width,canvas.height);
          capturedCanvas = canvas; take.disabled = false; stop(); renderReceipt();
        });
        upload.addEventListener('click', async () => {
          if(!blob) return;
          upload.disabled = true; retake.disabled = true; close.disabled = true; open.disabled = true; scanMode.disabled = true;
          cameraStatus.textContent = 'Uploading your receipt. Keep this page open.';
          try {
            const data = new FormData(); data.append('file',blob,(scanMode.value === 'scan' ? 'receipt-scan-' : 'camera-receipt-')+Date.now()+'.jpg');
            const response = await fetch('/fuel/receipts/upload',{method:'POST',body:data,credentials:'same-origin'});
            if(!response.ok || !response.redirected) throw new Error('upload');
            const destination = new URL(response.url);
            if(destination.origin !== location.origin || !destination.pathname.startsWith('/fuel/receipts/')) throw new Error('response');
            location.assign(destination.href);
          } catch(error) { cameraStatus.textContent = 'Receipt not uploaded. It is still shown here. Check your connection and tap Upload This Receipt again.'; }
          finally { upload.disabled = false; retake.disabled = false; close.disabled = false; open.disabled = false; scanMode.disabled = false; }
        });
        window.addEventListener('pagehide', () => { ++cameraRequest; stop(); });
        const status = document.getElementById('receipt-upload-status');
        document.querySelectorAll('.receipt-upload form').forEach(form => {
          const input = form.querySelector('input[type=file]');
          input.addEventListener('change', () => {
            status.textContent = input.files.length ? input.files.length + ' file(s) selected. Tap the upload button in that section.' : '';
          });
          form.addEventListener('submit', event => {
            const files = Array.from(input.files);
            if(files.length > 20 || files.some(f => f.size > 12*1024*1024) || files.reduce((n,f) => n+f.size,0) > 48*1024*1024) {
              event.preventDefault(); status.textContent = 'Choose up to 20 files, 12 MB per file and 48 MB total.';
              status.scrollIntoView({block:'center'}); return;
            }
            status.textContent = 'Uploading receipts. Keep this page open until review appears.';
            form.querySelector('button').disabled = true;
          });
        });
      })();
      </script>
    """


def basic_receipt_fields(text):
    """Suggestions only: do not infer a driver from a name printed on a receipt."""
    lines = [re.sub(r'\s+', ' ', line).strip() for line in text[:30000].splitlines() if line.strip()]
    result = dict(purchased_on='', merchant='', gallons='', total='', card='', reference='')
    dates = []
    for line in lines:
        for token in re.findall(r'\b(?:20\d{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[/.-]\d{1,2}[/.-](?:20\d{2}|\d{2}))\b', line):
            for fmt in ('%Y-%m-%d','%Y/%m/%d','%m/%d/%Y','%m/%d/%y','%m-%d-%Y','%m-%d-%y','%m.%d.%Y'):
                try:
                    dates.append(datetime.strptime(token, fmt).strftime('%Y-%m-%d'))
                    break
                except ValueError:
                    pass
    if dates:
        result['purchased_on'] = dates[0]
    merchant_candidates = [line for line in lines[:8] if re.search('[a-zA-Z]{3}', line) and
                           not re.search(r'RECEIPT|THANK|CUSTOMER COPY|MERCHANT COPY|TRANSACTION', line, re.I)]
    if merchant_candidates:
        result['merchant'] = merchant_candidates[0][:150]
    cards = set()
    for line in lines:
        masked = re.findall(r'(?:\*|[xX]|•){2,}[\s-]*(\d{4,5})(?!\d)', line)
        cards.update(masked)
        if re.search(r'CARD|VISA|MASTER|AMEX|ACCOUNT', line, re.I):
            ending = re.search(r'(?:ENDING|LAST\s*[45]|CARD\s*(?:NO|NUMBER|#)?\s*[:.]?)\s*(\d{4,5})\b', line, re.I)
            if ending:
                cards.add(ending.group(1))
        if not re.search(r'PRICE|PER GAL|UNIT COST', line, re.I):
            qty = re.search(r'(?:GALLONS?|VOLUME|QTY|QUANTITY)\s*[:=]?\s*(\d+(?:\.\d{1,3})?)', line, re.I)
            qty = qty or re.search(r'(\d+\.\d{1,3})\s*(?:GAL\b|GALLONS?\b)', line, re.I)
            if qty and not result['gallons']:
                result['gallons'] = qty.group(1)
        if re.search(r'\b(?:GRAND TOTAL|TOTAL SALE|SALE TOTAL|AMOUNT DUE|TOTAL)\b', line, re.I) and not re.search(r'SUBTOTAL|TAX TOTAL', line, re.I):
            values = re.findall(r'(?<![\d.])\$?\s*(\d{1,7}(?:,\d{3})*\.\d{2})(?!\d)', line)
            if values:
                result['total'] = values[-1].replace(',', '')
        ref = re.search(r'(?:RECEIPT|TRANS(?:ACTION)?|TICKET)\s*(?:NO\.?|NUMBER|#|ID)?\s*[:#-]\s*([A-Z0-9-]{3,40})', line, re.I)
        if ref:
            result['reference'] = ref.group(1)
    if len(cards) == 1:
        result['card'] = cards.pop()
    return result


def receipt_fields(text):
    text=normalize_text(text)
    return improve_fields(text,basic_receipt_fields(text))


def receipt_images(data):
    """Decode uploads by content, strip metadata, and bound OCR image sizes."""
    pages = []
    if data.startswith(b'%PDF-'):
        import pypdfium2 as pdfium
        with PDF_LOCK:
            with pdfium.PdfDocument(data) as doc:
                if not 1 <= len(doc) <= 3:
                    raise ValueError('Upload one receipt at a time, with no more than three PDF pages.')
                for n in range(len(doc)):
                    page = doc[n]
                    try:
                        width, height = page.get_size()
                        if width <= 0 or height <= 0:
                            raise ValueError('This PDF page could not be read.')
                        bitmap = page.render(scale=min(2.5, 2600 / max(width,height)))
                        try:
                            pages.append(bitmap.to_pil().convert('RGB').copy())
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
        mime = 'application/pdf'
    else:
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        try:
            with Image.open(BytesIO(data)) as image:
                if image.width * image.height > 36000000 or image.width * image.height == 0:
                    raise ValueError('Choose an image smaller than 36 megapixels.')
                mime = Image.MIME.get(image.format, 'application/octet-stream')
                pages.append(ImageOps.exif_transpose(image).convert('RGB').copy())
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise ValueError('Choose a readable JPG, PNG, HEIC photo, or a PDF receipt.') from exc
    images = []
    for image in pages:
        image.thumbnail((2600,3600))
        image = ImageOps.autocontrast(ImageOps.grayscale(image))
        stream = BytesIO()
        image.save(stream, format='JPEG', quality=92)
        images.append(base64.b64encode(stream.getvalue()).decode('ascii'))
        image.close()
    return images, mime


def split_receipt_pdf(data):
    """One receipt per PDF page; validate the whole upload before storing drafts."""
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        raise ValueError('Upload an unlocked PDF without a password.')
    if not 1 <= len(reader.pages) <= 20:
        raise ValueError('Upload a PDF with 1 to 20 pages.')
    parts = []
    size = 0
    for source in reader.pages:
        writer = PdfWriter()
        writer.add_page(source)
        output = BytesIO()
        writer.write(output)
        part = output.getvalue()
        images, mime = receipt_images(part)
        size += len(part) + sum(len(image) for image in images)
        if size > 48 * 1024 * 1024:
            raise ValueError('This PDF is too complex to split at once. Upload fewer pages per file.')
        parts.append((part, images, mime))
    return parts


def register_receipts(app, db, query, query_one, execute, normalize_sql, page, esc, postgres):
    for column, sql_type in [('driver_id','INTEGER'),('receipt_id','TEXT')]:
        if postgres:
            execute(f'ALTER TABLE fuel_transactions ADD COLUMN IF NOT EXISTS {column} {sql_type}')
        elif column not in {r['name'] for r in query('PRAGMA table_info(fuel_transactions)')}:
            execute(f'ALTER TABLE fuel_transactions ADD COLUMN {column} {sql_type}')
    execute('''CREATE UNIQUE INDEX IF NOT EXISTS unique_fuel_receipt_transaction
               ON fuel_transactions(receipt_id) WHERE receipt_id IS NOT NULL''')
    execute('''CREATE TABLE IF NOT EXISTS fuel_receipts (
        id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, original_name TEXT NOT NULL,
        original_base64 TEXT NOT NULL, mime TEXT NOT NULL, images_json TEXT NOT NULL,
        suggestions_json TEXT NOT NULL, uploaded_at TEXT NOT NULL, transaction_id TEXT)''')
    if postgres:
        execute('ALTER TABLE fuel_receipts ADD COLUMN IF NOT EXISTS is_discarded INTEGER NOT NULL DEFAULT 0')
    elif 'is_discarded' not in {r['name'] for r in query('PRAGMA table_info(fuel_receipts)')}:
        execute('ALTER TABLE fuel_receipts ADD COLUMN is_discarded INTEGER NOT NULL DEFAULT 0')
    execute('''CREATE TABLE IF NOT EXISTS fuel_receipt_batches (
        id TEXT PRIMARY KEY, original_name TEXT NOT NULL, uploaded_at TEXT NOT NULL)''')
    execute('''CREATE TABLE IF NOT EXISTS fuel_receipt_batch_pages (
        batch_id TEXT NOT NULL, page_no INTEGER NOT NULL, receipt_id TEXT NOT NULL,
        PRIMARY KEY(batch_id,page_no))''')
    execute('''CREATE TABLE IF NOT EXISTS fuel_receipt_edits (
        id TEXT PRIMARY KEY,receipt_id TEXT NOT NULL,edited_at TEXT NOT NULL,
        before_json TEXT NOT NULL,after_json TEXT NOT NULL)''')
    # Preserve the user's existing card assignments when moving to receipt entry.
    execute('''UPDATE fuel_transactions SET driver_id=(SELECT d.id FROM drivers d
               WHERE d.fuel_card=fuel_transactions.card AND COALESCE(d.is_deleted,0)=0)
               WHERE driver_id IS NULL AND receipt_id IS NULL AND EXISTS
               (SELECT 1 FROM drivers d WHERE d.fuel_card=fuel_transactions.card AND COALESCE(d.is_deleted,0)=0)''')

    def run(conn, sql, args=()):
        cur=conn.cursor()
        cur.execute(normalize_sql(sql) if postgres else sql,args)
        return cur

    def fail(message, status=400):
        return page(f"<div class='card'><h1>Fuel Receipt</h1><p>{esc(message)}</p><a href='/fuel/receipts'>Back to receipts</a></div>"),status

    def matched_driver(card):
        if not re.fullmatch(r'\d{4,5}',card or ''):
            return None
        candidates=[r for r in query('SELECT id,name,fuel_card FROM drivers WHERE COALESCE(is_deleted,0)=0')
                    if r['fuel_card'] and (str(r['fuel_card']).endswith(card) or card.endswith(str(r['fuel_card'])))]
        return candidates[0] if len(candidates)==1 else None

    def batch_rows(batch_id):
        return query('''SELECT b.page_no,r.* FROM fuel_receipt_batch_pages b
                        JOIN fuel_receipts r ON r.id=b.receipt_id WHERE b.batch_id=? ORDER BY b.page_no''',(batch_id,))

    def batch_links(receipt_id):
        source = query_one('SELECT batch_id,page_no FROM fuel_receipt_batch_pages WHERE receipt_id=? ORDER BY batch_id LIMIT 1',(receipt_id,))
        if not source:
            return ''
        rows = batch_rows(source['batch_id'])
        following = next((r for r in rows if r['page_no']>source['page_no'] and r['id']!=receipt_id and not r['transaction_id'] and not r['is_discarded']),None)
        next_link = f" · <a href='/fuel/receipts/{following['id']}'>Review Next Receipt</a>" if following else ''
        return f"<p>Receipt {source['page_no']} of {len(rows)} · <a href='/fuel/receipt-batches/{source['batch_id']}'>All Receipts in This Upload</a>{next_link}</p>"

    @app.route('/fuel/receipt-batches/<batch_id>')
    def receipt_batch(batch_id):
        batch = query_one('SELECT * FROM fuel_receipt_batches WHERE id=?',(batch_id,))
        if not batch:
            return fail('Receipt PDF not found.',404)
        rows = batch_rows(batch_id)
        saved = sum(bool(r['transaction_id']) for r in rows)
        items = ''.join(f"<tr><td>{r['page_no']}</td><td><a href='/fuel/receipts/{r['id']}'>{esc(r['original_name'])}</a></td><td>{'Deleted' if r['is_discarded'] else ('Saved' if r['transaction_id'] else 'Review needed')}</td><td>"+(f"<a href='/fuel/receipts/{r['id']}/split'>Separate Receipts</a>" if not r['transaction_id'] and not r['is_discarded'] else '')+'</td></tr>' for r in rows)
        pending = next((r for r in rows if not r['transaction_id'] and not r['is_discarded']),None)
        start = f"<p><a href='/fuel/receipts/{pending['id']}'>Review Next Receipt</a></p>" if pending else ''
        return page(f"""<div class='card'><h1>Uploaded Receipts</h1><p>{esc(batch['original_name'])}</p>
          <p>{len(rows)} separate receipt(s) · {saved} saved to fuel.</p>
          <p>Open each photo or PDF page to check for multiple receipts. Use Separate Receipts to adjust the suggested areas. Review each driver's assignment, date, gallons and fuel amount before saving. Uploading alone does not add fuel charges.</p>
          {start}<div style='overflow:auto;'><table><tr><th>#</th><th>Receipt</th><th>Status</th><th>Actions</th></tr>{items}</table></div>
          <p><a href='/fuel/receipts'>Upload More Receipts</a></p></div>""")

    def upload_pdf(data, filename):
        batch_id = hashlib.sha256(data).hexdigest()
        if query_one('SELECT id FROM fuel_receipt_batches WHERE id=?',(batch_id,)):
            return redirect('/fuel/receipt-batches/'+batch_id)
        try:
            parts = split_receipt_pdf(data)
        except Exception as exc:
            app.logger.warning('Receipt PDF could not be split: %s',type(exc).__name__)
            return fail(str(exc) if isinstance(exc,ValueError) else 'This PDF could not be split. Try an unlocked PDF or upload receipt photos.')
        with closing(db()) as conn:
            try:
                run(conn,'''INSERT INTO fuel_receipt_batches(id,original_name,uploaded_at) VALUES (?,?,?)
                            ON CONFLICT(id) DO NOTHING''',(batch_id,filename[:200],datetime.now().isoformat()))
                for number,(part,images,mime) in enumerate(parts,1):
                    digest = hashlib.sha256(part).hexdigest()
                    receipt_id = uuid.uuid4().hex
                    stem = filename.rsplit('.',1)[0][:160]
                    run(conn,'''INSERT INTO fuel_receipts
                        (id,digest,original_name,original_base64,mime,images_json,suggestions_json,uploaded_at)
                        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(digest) DO NOTHING''',
                        (receipt_id,digest,f'{stem} - page {number}.pdf',base64.b64encode(part).decode('ascii'),mime,
                         json.dumps(images),'{}',datetime.now().isoformat()))
                    actual = run(conn,'SELECT id FROM fuel_receipts WHERE digest=?',(digest,)).fetchone()
                    run(conn,'''INSERT INTO fuel_receipt_batch_pages(batch_id,page_no,receipt_id) VALUES (?,?,?)
                                ON CONFLICT(batch_id,page_no) DO NOTHING''',(batch_id,number,actual['id']))
                conn.commit()
            except Exception:
                conn.rollback()
                app.logger.exception('Could not save split receipt PDF')
                return fail('No partial upload was saved. Please try uploading this PDF again.',409)
        return redirect('/fuel/receipt-batches/'+batch_id)

    @app.route('/fuel/receipts/scan')
    def receipt_scan():
        return page("<div class='card'><h1>Scan Fuel Receipts</h1>" + receipt_upload_controls() +
                    "<p><a href='/fuel/receipts'>View All Fuel Receipts</a></p></div>")

    @app.route('/fuel/receipts')
    def receipt_home():
        rows=query('''SELECT r.id,r.original_name,r.uploaded_at,r.transaction_id,f.purchased_on,f.cents,d.name AS driver_name
                      FROM fuel_receipts r LEFT JOIN fuel_transactions f ON f.id=r.transaction_id
                      LEFT JOIN drivers d ON d.id=f.driver_id WHERE r.is_discarded=0 ORDER BY r.uploaded_at DESC''')
        discarded=query('SELECT id,original_name FROM fuel_receipts WHERE is_discarded=1 AND suggestions_json NOT LIKE ? ORDER BY uploaded_at DESC',('%"_split_batch"%',))
        restore=''.join(f"<p>{esc(r['original_name'])} <a href='/fuel/receipts/{r['id']}/delete'>Permanently Delete Receipt</a></p>" for r in discarded)
        items=''.join(f"<tr><td><a href='/fuel/receipts/{r['id']}'>{esc(r['original_name'])}</a></td>"
                      f"<td>{esc(r['driver_name'] or 'Review needed')}</td><td>{esc(r['purchased_on'] or '')}</td>"
                      f"<td>{('$'+format(r['cents']/100,',.2f')) if r['cents'] is not None else ''}</td>"
                      f"<td>{'Saved' if r['transaction_id'] else 'Not saved to fuel yet'}</td><td><a href='/fuel/receipts/{r['id']}/delete'>Delete Receipt</a></td></tr>" for r in rows)
        return page(f"""<div class='card'><h1>Scan / Upload Fuel Receipt</h1>
          <form method='get' action='/fuel/reconciliation/unmatched-receipts'><button>Show Unmatched Receipts</button></form>
          <p><a href='/fuel/receipts/scan'>Open Phone Camera / Scan Page</a></p>
          {receipt_upload_controls()}
          <p>Card digits suggest a driver only when the match is unique. Cash or unreadable cards can be assigned manually.</p>
          <p><a href='/fuel'>Fuel Reports</a> · <a href='/driver-loads'>Driver Reports</a></p>
          <div style='overflow:auto;'><table><tr><th>Receipt</th><th>Driver</th><th>Purchase date</th><th>Total</th><th>Status</th><th>Actions</th></tr>{items}</table></div>
          {('<details><summary>Previously deleted receipts</summary>'+restore+'</details>') if restore else ''}</div>""")

    def upload_multiple(uploads):
        if len(uploads) > 20:
            return fail('Select no more than 20 files per upload.')
        parts = []
        total_bytes = 0
        decoded_bytes = 0
        source_digests = []
        for uploaded in uploads:
            data = uploaded.read(12 * 1024 * 1024 + 1)
            total_bytes += len(data)
            if not data or len(data) > 12 * 1024 * 1024:
                return fail(f'{uploaded.filename[:200]}: choose a non-empty file no larger than 12 MB. No files from this upload were saved.')
            if total_bytes > 48 * 1024 * 1024:
                return fail('Keep the total upload under 48 MB. No files from this upload were saved.')
            source_digests.append(hashlib.sha256(data).hexdigest())
            try:
                if data.startswith(b'%PDF-'):
                    decoded = split_receipt_pdf(data)
                    stem = uploaded.filename.rsplit('.', 1)[0][:160]
                    named = [(f'{stem} - page {n}.pdf', part, images, mime)
                             for n, (part, images, mime) in enumerate(decoded, 1)]
                else:
                    images, mime = receipt_images(data)
                    named = [(uploaded.filename[:200], data, images, mime)]
                for name, part, images, mime in named:
                    decoded_bytes += len(part) + sum(len(image) for image in images)
                    parts.append((name, part, images, mime))
                if len(parts) > 20 or decoded_bytes > 48 * 1024 * 1024:
                    raise ValueError('Upload no more than 20 receipts at once, or use smaller files.')
            except Exception as exc:
                app.logger.warning('Multiple receipt upload rejected: %s', type(exc).__name__)
                message = str(exc) if isinstance(exc, ValueError) else 'This file could not be read. Try a JPG, PNG, HEIC photo or unlocked PDF.'
                return fail(f'{uploaded.filename[:200]}: {message} No files from this upload were saved.')
        batch_id = hashlib.sha256(('multiple:' + ':'.join(source_digests)).encode()).hexdigest()
        with closing(db()) as conn:
            try:
                run(conn, '''INSERT INTO fuel_receipt_batches(id,original_name,uploaded_at)
                    VALUES (?,?,?) ON CONFLICT(id) DO NOTHING''',
                    (batch_id, f'{len(uploads)} files uploaded together', datetime.now().isoformat()))
                for number, (name, data, images, mime) in enumerate(parts, 1):
                    digest = hashlib.sha256(data).hexdigest()
                    run(conn, '''INSERT INTO fuel_receipts
                        (id,digest,original_name,original_base64,mime,images_json,suggestions_json,uploaded_at)
                        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(digest) DO NOTHING''',
                        (uuid.uuid4().hex, digest, name, base64.b64encode(data).decode('ascii'),
                         mime, json.dumps(images), '{}', datetime.now().isoformat()))
                    actual = run(conn, 'SELECT id FROM fuel_receipts WHERE digest=?', (digest,)).fetchone()
                    run(conn, 'UPDATE fuel_receipts SET is_discarded=0 WHERE id=? AND transaction_id IS NULL', (actual['id'],))
                    run(conn, '''INSERT INTO fuel_receipt_batch_pages(batch_id,page_no,receipt_id)
                        VALUES (?,?,?) ON CONFLICT(batch_id,page_no) DO NOTHING''',
                        (batch_id, number, actual['id']))
                conn.commit()
            except Exception:
                conn.rollback()
                app.logger.exception('Could not save multiple receipt upload')
                return fail('No partial upload was saved. Please try uploading these files again.', 409)
        return redirect('/fuel/receipt-batches/' + batch_id)

    @app.route('/fuel/receipts/upload',methods=['POST'])
    def upload_receipt():
        uploads = [item for item in request.files.getlist('file') if item.filename]
        if len(uploads) > 1:
            return upload_multiple(uploads)
        uploaded=request.files.get('file')
        if not uploaded or not uploaded.filename:
            return fail('Choose a receipt photo or PDF.')
        data=uploaded.read(12*1024*1024+1)
        if not data or len(data)>12*1024*1024:
            return fail('Choose a non-empty receipt smaller than 12 MB.')
        if data.startswith(b'%PDF-'):
            return upload_pdf(data,uploaded.filename)
        digest=hashlib.sha256(data).hexdigest()
        existing=query_one('SELECT id FROM fuel_receipts WHERE digest=?',(digest,))
        if existing:
            execute('UPDATE fuel_receipts SET is_discarded=0 WHERE id=? AND transaction_id IS NULL',(existing['id'],))
            return redirect('/fuel/receipts/'+existing['id'])
        try:
            images,mime=receipt_images(data)
        except Exception as exc:
            app.logger.warning('Receipt image could not be decoded: %s',type(exc).__name__)
            return fail(str(exc) if isinstance(exc,ValueError) else 'This receipt could not be opened. Try a JPG or PNG photo.')
        receipt_id=uuid.uuid4().hex
        try:
            execute('''INSERT INTO fuel_receipts(id,digest,original_name,original_base64,mime,images_json,suggestions_json,uploaded_at)
                       VALUES (?,?,?,?,?,?,?,?)''',(receipt_id,digest,uploaded.filename[:200],base64.b64encode(data).decode('ascii'),mime,
                       json.dumps(images),json.dumps({}),datetime.now().isoformat()))
        except Exception:
            existing=query_one('SELECT id FROM fuel_receipts WHERE digest=?',(digest,))
            if existing:
                return redirect('/fuel/receipts/'+existing['id'])
            raise
        return redirect('/fuel/receipts/'+receipt_id)

    @app.route('/fuel/receipts/<receipt_id>/image/<int:page_no>')
    def receipt_image(receipt_id,page_no):
        receipt=query_one('SELECT images_json FROM fuel_receipts WHERE id=?',(receipt_id,))
        if not receipt:
            return 'Receipt not found',404
        images=json.loads(receipt['images_json'])
        if not 0<=page_no<len(images):
            return 'Page not found',404
        response=send_file(BytesIO(base64.b64decode(images[page_no])),mimetype='image/jpeg')
        response.headers['Cache-Control']='private, no-store'
        return response

    @app.route('/fuel/receipts/<receipt_id>/original')
    def receipt_original(receipt_id):
        receipt=query_one('SELECT * FROM fuel_receipts WHERE id=?',(receipt_id,))
        if not receipt:
            return 'Receipt not found',404
        return send_file(BytesIO(base64.b64decode(receipt['original_base64'])),mimetype=receipt['mime'],
                         as_attachment=True,download_name=receipt['original_name'])

    @app.route('/fuel/receipts/<receipt_id>/extract',methods=['POST'])
    def extract_receipt(receipt_id):
        receipt=query_one('SELECT transaction_id,suggestions_json FROM fuel_receipts WHERE id=?',(receipt_id,))
        if not receipt:
            return jsonify(error='Receipt not found'),404
        if receipt['transaction_id']:
            return jsonify(error='This receipt was already saved.'),409
        body=request.get_json(silent=True) or {}
        text=body.get('text','')
        if not isinstance(text,str) or len(text)>30000:
            return jsonify(error='Receipt text is too large.'),400
        suggestions=receipt_fields(text)
        alternatives=body.get('alternatives',[])
        if not isinstance(alternatives,list) or len(alternatives)>6 or any(not isinstance(t,str) or len(t)>30000 for t in alternatives):
            return jsonify(error='Invalid alternative receipt readings.'),400
        conflicts=[]
        readings=[suggestions]+[receipt_fields(alternative) for alternative in alternatives]
        for other in readings[1:]:
            for field in ('total','gallons','card','purchased_on','reference'):
                first=suggestions.get(field);second=other.get(field)
                if not first and second:suggestions[field]=second;continue
                if not first or not second:continue
                same=(Decimal(first)==Decimal(second)) if field in ('total','gallons') else (first.endswith(second) or second.endswith(first)) if field=='card' else first==second
                if not same and field not in conflicts:conflicts.append(field)
        for field in conflicts:suggestions[field]=''
        if conflicts:suggestions['reading_note']='The readings disagree on '+', '.join(conflicts)+'. Enter those values from the receipt.'
        match=matched_driver(suggestions['card'])
        suggestions['driver_id']=str(match['id']) if match else ''
        suggestions['match_note']=('Card match suggests '+match['name']+'. Please confirm.' if match else
                                   'No unique card match. Choose the driver manually.')
        execute('UPDATE fuel_receipts SET suggestions_json=? WHERE id=? AND transaction_id IS NULL AND is_discarded=0 AND suggestions_json=?',
                (json.dumps({**{k:v for k,v in json.loads(receipt['suggestions_json']).items() if k.startswith('_split_')},**suggestions}),receipt_id,receipt['suggestions_json']))
        return jsonify(suggestions)

    def review(receipt, values=None, message='', duplicate=False):
        if receipt['is_discarded']:
            return page(f"<div class='card'><h1>Deleted Receipt</h1><p>This receipt is excluded from current fuel totals and reconciliation.</p><a href='/fuel/receipts/{receipt['id']}/delete'>Permanently Delete Receipt</a><a href='/fuel/receipts'>All receipts</a></div>")
        fields=dict(json.loads(receipt['suggestions_json']))
        if values is not None:
            fields.update({k:values.get(k,'') for k in ('purchased_on','merchant','location','gallons','total','card','reference','driver_id')})
        saved=None
        if receipt['transaction_id']:
            saved=query_one('SELECT f.*,d.name AS driver_name FROM fuel_transactions f LEFT JOIN drivers d ON d.id=f.driver_id WHERE f.id=?',(receipt['transaction_id'],))
        drivers=query('SELECT id,name FROM drivers WHERE COALESCE(is_deleted,0)=0 ORDER BY name')
        options="<option value=''>Choose driver — required</option>"+''.join(
            f"<option value='{r['id']}' {'selected' if str(r['id'])==str(fields.get('driver_id','')) else ''}>{esc(r['name'])}</option>" for r in drivers)
        images=json.loads(receipt['images_json'])
        urls=[f"/fuel/receipts/{receipt['id']}/image/{n}" for n in range(len(images))]
        preview=''.join(f"<a href='{url}' target='_blank' rel='noopener'><img src='{url}' alt='Receipt page {n+1}' style='max-width:100%;max-height:700px;object-fit:contain;'></a>" for n,url in enumerate(urls))
        source_link=(f"<p><a href='/fuel/receipts/{esc(fields['_split_source'])}/original'>Download original full scan</a></p>" if fields.get('_split_source') else '')
        notice=f"<p role='alert' style='color:#a11;font-weight:bold;'>Receipt not saved. {esc(message)}</p>" if message else ''
        if saved:
            return page(f"""<div class='card'><h1>Saved Fuel Receipt</h1><p role='status' style='color:#176b32;font-weight:bold;'>Fuel receipt saved successfully.</p>{batch_links(receipt['id'])}<p>This receipt is already saved. Uploading it again will not create another charge.</p>
              <p>Driver: <strong>{esc(saved['driver_name'])}</strong> · Date: {saved['purchased_on']} · Gallons: {esc(saved['gallons'])} · Total: ${saved['cents']/100:,.2f}</p><p><a href='/fuel/receipts/{receipt['id']}/edit'>Edit Receipt</a> · <a href='/fuel/receipts/{receipt['id']}/delete'>Delete Receipt</a></p>
              <p><a href='/fuel/reconciliation/receipts/{receipt['id']}/check'>Check Duplicates / Find Statement or Advance Payment</a></p>
              <p><a href='/fuel/receipts'>More receipts</a> · <a href='/fuel'>Fuel Reports</a> · <a href='/fuel/receipts/{receipt['id']}/original'>Download original receipt</a></p>{source_link}{preview}</div>""")
        duplicate_check=("<label><input type='checkbox' name='allow_duplicate' value='yes' style='width:auto;' required> I checked the possible duplicate and this is a different purchase.</label>" if duplicate else '')
        return page(f"""<div class='card'><h1>Review Fuel Receipt</h1>{batch_links(receipt['id'])}{notice}
          <p><a href='/fuel/receipts/{receipt['id']}/split'>Crop / Separate Receipts</a></p>{source_link}
          <p id='ocr-status' role='status'>Nothing has been added to fuel yet. Read the receipt or use automatic reading, then confirm the details.</p>
          <p><button type='button' id='read-receipt'>Read Receipt Automatically</button>
          <button type='button' id='stop-reading'>Enter Details Manually</button></p>
          <div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:20px;'>
          <div>{preview}<a href='/fuel/receipts/{receipt['id']}/original'>Download original receipt</a></div>
          <form id='receipt-review' method='post' action='/fuel/receipts/{receipt['id']}/save' novalidate>
            <p id='save-error-top' role='alert' style='color:#a11;font-weight:bold;' hidden></p>
            <label>Driver<select name='driver_id' required>{options}</select></label>
            <p id='card-match'>{esc(fields.get('match_note','Choose the driver manually if the receipt has no recognized card.'))}</p>
            <label>Purchase date<input type='date' name='purchased_on' value='{esc(fields.get('purchased_on',''))}' required></label>
            <label>Fuel station<input name='merchant' maxlength='150' value='{esc(fields.get('merchant',''))}' required></label>
            <label>Station city / location (optional)<input name='location' maxlength='200' value='{esc(fields.get('location',''))}'></label>
            <label>Gallons<input type='number' min='0.001' step='0.001' name='gallons' value='{esc(fields.get('gallons',''))}' required></label>
            <label>Fuel total paid ($)<input type='number' min='0.01' step='0.01' name='total' value='{esc(fields.get('total',''))}' required></label>
            <label>Card last 4 or 5 digits (optional; leave blank for cash)<input name='card' inputmode='numeric' pattern='[0-9]{{4,5}}' maxlength='5' value='{esc(fields.get('card',''))}'></label>
            <label>Receipt / transaction number (optional)<input name='reference' maxlength='80' value='{esc(fields.get('reference',''))}'></label>
            <p>Confirm that the amount and gallons are fuel only. Remove any store purchases from the amount.</p>
            {duplicate_check}
            <label><input style='width:auto;' type='checkbox' name='confirmed' value='yes' required> I reviewed the receipt, driver, date, gallons and fuel amount.</label>
            {notice}<p id='save-error' role='alert' style='color:#a11;font-weight:bold;' hidden></p>
            <p id='save-status' role='status' aria-live='polite'>Check the review box, then press Confirm and Save Fuel Receipt. Review Next Receipt does not save this receipt.</p>
            <button type='submit' id='save-receipt'>Confirm and Save Fuel Receipt</button>
            <a href='/fuel/receipts'>Back to receipts</a>
          </form></div><form method='post' action='/fuel/receipts/{receipt['id']}/discard'><button>Delete Receipt</button></form></div>
          <script>
          (() => {{
            const form=document.getElementById('receipt-review'),status=document.getElementById('ocr-status');
            const read=document.getElementById('read-receipt'),save=document.getElementById('save-receipt');
            const urls={json.dumps(urls)}; let worker=null,cancelled=false,busy=false;
            const saveStatus=document.getElementById('save-status');
            const saveErrors=[document.getElementById('save-error'),document.getElementById('save-error-top')];
            const labels={{driver_id:'Driver',purchased_on:'Purchase date',merchant:'Fuel station',gallons:'Gallons',total:'Fuel total paid',card:'Card last 4 or 5 digits',confirmed:'Review confirmation',allow_duplicate:'Duplicate confirmation'}};
            form.addEventListener('submit',event=>{{
              const invalid=Array.from(form.elements).filter(el=>el.willValidate&&!el.validity.valid);
              if(invalid.length){{
                event.preventDefault();
                const messages=invalid.map(el=>el.name==='driver_id'?'Choose a driver.':
                  el.name==='confirmed'?'Check the receipt review box.':
                  el.name==='allow_duplicate'?'Confirm that this is a different purchase.':
                  (labels[el.name]||el.name)+': '+el.validationMessage);
                const text='Receipt not saved. '+messages.join(' ');
                saveErrors.forEach(el=>{{el.hidden=false;el.textContent=text;}});
                saveStatus.textContent='Correct the fields listed above, then press Confirm and Save again.';
                invalid[0].focus();invalid[0].scrollIntoView({{block:'center',behavior:'smooth'}});
                return;
              }}
              saveErrors.forEach(el=>el.hidden=true);
              saveStatus.textContent='Saving your receipt. Please wait for the saved confirmation.';
              save.disabled=true;save.textContent='Saving Receipt…';
            }});
            window.addEventListener('pageshow',()=>{{save.disabled=false;save.textContent='Confirm and Save Fuel Receipt';}});
            form.querySelectorAll('input,select').forEach(el=>el.addEventListener('input',()=>el.dataset.edited='yes'));
            document.getElementById('stop-reading').addEventListener('click',()=>{{
              cancelled=true; if(worker) worker.terminate().catch(()=>{{}});
              save.disabled=false; status.textContent='Enter or correct the receipt details, then confirm and save.';
            }});
            async function loadOcr() {{
              if(window.Tesseract) return;
              await new Promise((resolve,reject)=>{{
                const script=document.createElement('script');
                const timer=setTimeout(()=>reject(new Error('OCR library unavailable')),20000);
                script.src='https://cdn.jsdelivr.net/npm/tesseract.js@6.0.1/dist/tesseract.min.js';
                script.onload=()=>{{clearTimeout(timer);resolve();}};
                script.onerror=()=>{{clearTimeout(timer);reject(new Error('OCR library unavailable'));}};
                document.head.appendChild(script);
              }});
            }}
            {OCR_HELPERS}
            async function scan() {{
              if(busy)return; busy=true;cancelled=false;read.disabled=true;save.disabled=true;
              const timeout=setTimeout(()=>{{cancelled=true;if(worker)worker.terminate().catch(()=>{{}});save.disabled=false;status.textContent='Automatic reading took too long. Enter the details manually.';}},90000);
              try {{
                status.textContent='Loading automatic receipt reader…'; await loadOcr();
                if(cancelled)return;
                worker=await Tesseract.createWorker('eng',1,{{logger:m=>{{if(!cancelled&&m.status==='recognizing text')status.textContent='Reading receipt: '+Math.round(m.progress*100)+'%';}}}});
                let text='',alternatives=[];
                for(const url of urls){{if(cancelled)return;const result=await readReceiptPage(worker,url,()=>cancelled,status);text+=result.text+'\\n';alternatives.push(...result.alternatives);}}
                if(cancelled)return;
                const response=await fetch('/fuel/receipts/{receipt['id']}/extract',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{text,alternatives}})}});
                const result=await response.json();if(!response.ok)throw new Error('Could not read receipt');
                for(const [name,value] of Object.entries(result)){{const input=form.elements.namedItem(name);if(input&&input.dataset.edited!=='yes')input.value=value||'';}}
                document.getElementById('card-match').textContent=result.match_note;
                status.textContent=(result.reading_note||'Suggested details are ready.')+' Check every field against the receipt before saving.';
              }} catch(error) {{if(!cancelled)status.textContent='Automatic reading could not finish. You can enter the details manually below.';}}
              finally {{clearTimeout(timeout);if(worker)await worker.terminate().catch(()=>{{}});worker=null;busy=false;read.disabled=false;save.disabled=false;}}
            }}
            read.addEventListener('click',scan);
            {'scan();' if not any(not k.startswith('_split_') for k in fields) and not message else ''}
          }})();
          </script>""")

    @app.route('/fuel/receipts/<receipt_id>')
    def review_receipt(receipt_id):
        receipt=query_one('SELECT * FROM fuel_receipts WHERE id=?',(receipt_id,))
        return review(receipt) if receipt else fail('Receipt not found.',404)

    @app.route('/fuel/receipts/<receipt_id>/delete',methods=['GET','POST'])
    def delete_receipt(receipt_id):
        receipt=query_one('SELECT * FROM fuel_receipts WHERE id=?',(receipt_id,))
        if not receipt:return fail('Receipt not found.',404)
        compare_batch=request.values.get('compare_batch','');compare_entry=request.values.get('compare_entry','')
        return_lookup=request.values.get('return_lookup')=='1'
        lookup_receipt=request.values.get('lookup_receipt','')
        lookup_return=''
        comparison='';cancel='/fuel/receipts/'+receipt_id;return_fields='';context=''
        if compare_batch or compare_entry:
            if not query_one('SELECT id FROM card_statement_entries WHERE id=? AND batch_id=?',(compare_entry,compare_batch)):
                return fail('Statement entry not found. Return to reconciliation and reopen the receipt.',400)
            comparison='/fuel/reconciliation/'+compare_batch+'/entries/'+compare_entry+'/compare'
            if receipt['transaction_id']:
                from urllib.parse import urlencode
                cancel=comparison+'?'+urlencode(dict(transaction_id=receipt['transaction_id']))
            else:cancel=comparison
            return_fields=f"<input type='hidden' name='compare_batch' value='{esc(compare_batch)}'><input type='hidden' name='compare_entry' value='{esc(compare_entry)}'>"
            context="<p>The statement entry will be kept. Any match to the deleted receipt will be removed so the charge can be reviewed again. A match to a different receipt is unchanged.</p>"
        elif return_lookup:
            cancel='/fuel/reconciliation/receipts/'+receipt_id+'/check'
            return_fields="<input type='hidden' name='return_lookup' value='1'>"
            context="<p>Statement entries are kept. Any match to this deleted receipt is removed so its statement charge can be reviewed again. You will return to your unmatched receipt search.</p>"
            if lookup_receipt and lookup_receipt!=receipt_id:
                if not query_one('''SELECT r.id FROM fuel_receipts r JOIN fuel_transactions f
                    ON f.id=r.transaction_id AND f.receipt_id=r.id WHERE r.id=? AND r.is_discarded=0''',(lookup_receipt,)):
                    return fail('The receipt check page changed. Reopen the duplicate list before deleting.',400)
                lookup_return='/fuel/reconciliation/receipts/'+lookup_receipt+'/check'
                cancel=lookup_return
                return_fields+=f"<input type='hidden' name='lookup_receipt' value='{esc(lookup_receipt)}'>"
                context="<p>Only the receipt identified below is selected for deletion. Statement entries are kept, and any match to this deleted receipt is removed. You will return to the receipt check page afterward.</p>"
        if comparison or return_lookup:
            purchase=query_one('SELECT f.*,d.name AS driver_name FROM fuel_transactions f LEFT JOIN drivers d ON d.id=f.driver_id WHERE f.id=?',(receipt['transaction_id'],)) if receipt['transaction_id'] else None
            if purchase:
                context+=f"<p><strong>Receipt selected for deletion:</strong> {esc(purchase['driver_name'] or 'Unassigned driver')} · {esc(purchase['purchased_on'])} · ${purchase['cents']/100:,.2f} · {esc(purchase['merchant'])} · {esc(purchase['transaction_no'])}</p>"
        if request.method=='POST':
            if request.form.get('confirmed')!='yes':return fail('Confirm Delete Receipt before continuing.')
            with closing(db()) as conn:
                try:
                    from receipt_delete import delete_receipts
                    delete_receipts(conn,[receipt_id],postgres,normalize_sql)
                    conn.commit()
                except ValueError as exc:
                    conn.rollback();return fail(str(exc),409)
                except Exception:
                    conn.rollback();raise
            if lookup_return and not query_one('SELECT id FROM fuel_receipts WHERE id=?',(lookup_receipt,)):
                lookup_return=''
            return redirect(comparison or lookup_return or ('/fuel/reconciliation/unmatched-receipts' if return_lookup else '/fuel/receipts'))
        return page(f"""<div class='card'><h1>Delete Receipt</h1><p>{esc(receipt['original_name'])}</p>
          <p>This permanently deletes the receipt image, its fuel entry and saved duplicate check. It cannot be restored. You can upload a replacement afterward. Separate active cropped receipts are kept.</p>
          {context}<form method='post'>{return_fields}<label><input type='checkbox' name='confirmed' value='yes' required style='width:auto;'> Permanently delete this receipt and its fuel purchase. This cannot be undone.</label><button>Confirm Delete Receipt</button></form>
          <a href='{esc(cancel)}'>Cancel</a></div>""")

    @app.route('/fuel/receipts/<receipt_id>/discard',methods=['POST'])
    def discard_receipt(receipt_id):
        return redirect('/fuel/receipts/'+receipt_id+'/delete')

    @app.route('/fuel/receipts/<receipt_id>/restore',methods=['POST'])
    def restore_receipt(receipt_id):
        return fail('Permanently deleted receipts cannot be restored. Upload the replacement receipt instead.',410)

    @app.route('/fuel/receipts/<receipt_id>/save',methods=['POST'])
    def save_receipt(receipt_id):
        from fuel_reports import iso_date, number
        receipt=query_one('SELECT * FROM fuel_receipts WHERE id=?',(receipt_id,))
        if not receipt:
            return fail('Receipt not found.',404)
        if receipt['transaction_id']:
            return redirect('/fuel/receipts/'+receipt_id)
        try:
            if json.loads(receipt['suggestions_json']).get('_split_suggestions'):
                raise ValueError('A receipt crop or multiple receipt areas were detected. Use Crop / Separate Receipts, or choose Use Full Original, before saving.')
            if receipt['is_discarded']:
                raise ValueError('Restore this deleted receipt before saving it.')
            if request.form.get('confirmed')!='yes':
                raise ValueError('Confirm the receipt details and driver before saving.')
            raw_driver=request.form.get('driver_id','').strip()
            if not raw_driver.isdigit():
                raise ValueError('Choose a driver before saving the receipt.')
            driver_id=int(raw_driver)
            driver=query_one('SELECT id,name FROM drivers WHERE id=? AND COALESCE(is_deleted,0)=0',(driver_id,))
            if not driver:
                raise ValueError('Choose an active driver.')
            purchased_on=iso_date(request.form.get('purchased_on'))
            merchant=request.form.get('merchant','').strip()[:150]
            location=request.form.get('location','').strip()[:200]
            gallons=number(request.form.get('gallons'))
            total=number(request.form.get('total'))
            if not merchant or not 0<gallons<=10000 or gallons!=gallons.quantize(Decimal('.001')):
                raise ValueError('Enter the fuel station and valid gallons with up to three decimal places.')
            if not 0<total<=1000000 or total!=total.quantize(Decimal('.01')):
                raise ValueError('Enter a valid fuel total with up to two decimal places.')
            card=request.form.get('card','').strip()
            if card and not re.fullmatch(r'\d{4,5}',card):
                raise ValueError('Enter only the last four or five card digits, or leave the card blank for cash.')
            cents=int(total*100)
            duplicates=query('''SELECT f.id FROM fuel_transactions f
                WHERE NOT EXISTS (SELECT 1 FROM fuel_receipts r WHERE r.transaction_id=f.id AND r.is_discarded=1) AND f.purchased_on=? AND f.cents=? AND (f.driver_id=? OR
                (f.driver_id IS NULL AND ?!='' AND f.card!='' AND (? LIKE (? || f.card) OR f.card LIKE ?)))''',
                (purchased_on,cents,driver_id,card,card,'%', '%'+card))
            if duplicates and request.form.get('allow_duplicate')!='yes':
                return review(receipt,request.form,'Possible duplicate: a fuel purchase for this driver or card already has this date and amount. Check it before saving another charge.',True),409
            transaction_id='receipt-'+receipt['digest']
            reference=request.form.get('reference','').strip()[:80] or 'Receipt '+receipt_id[:8]
            with closing(db()) as conn:
                try:
                    if not postgres:conn.execute('BEGIN IMMEDIATE')
                    latest=run(conn,'SELECT is_discarded,suggestions_json FROM fuel_receipts WHERE id=?'+(' FOR UPDATE' if postgres else ''),(receipt_id,)).fetchone()
                    if latest['is_discarded']:raise ValueError('Restore this deleted receipt before saving it.')
                    if json.loads(latest['suggestions_json']).get('_split_suggestions'):raise ValueError('Separate the detected receipts, or choose Keep as One Receipt, before saving.')
                    existing=run(conn,'SELECT id FROM fuel_transactions WHERE receipt_id=?',(receipt_id,)).fetchone()
                    if not existing:
                        run(conn,'''INSERT INTO fuel_transactions
                            (id,account_key,transaction_no,purchased_on,posted_on,card,asset,merchant,location,product,gallons,cents,imported_at,driver_id,receipt_id)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(transaction_id,'receipt',reference,purchased_on,purchased_on,card,'',merchant,location,
                            'Fuel receipt',str(gallons),cents,datetime.now().isoformat(),driver_id,receipt_id))
                    run(conn,'UPDATE fuel_receipts SET transaction_id=?,is_discarded=0 WHERE id=?',(transaction_id,receipt_id))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        except (ValueError,TypeError) as exc:
            return review(receipt,request.form,str(exc)),400
        except Exception:
            app.logger.exception('Fuel receipt save failed')
            if query_one('SELECT id FROM fuel_transactions WHERE receipt_id=?',(receipt_id,)):
                return redirect('/fuel/receipts/'+receipt_id)
            return review(receipt,request.form,'The receipt could not be saved. Your uploaded image is still available; please try again.'),409
        return redirect('/fuel/receipts/'+receipt_id)

    def edit_values(row):
        return dict(driver_id=str(row['driver_id'] or ''),purchased_on=row['purchased_on'],
                    merchant=row['merchant'] or '',location=row['location'] or '',gallons=str(row['gallons']),
                    total=str(Decimal(row['cents'])/100),card=row['card'] or '',reference=row['transaction_no'])

    def edit_signature(row):
        return hashlib.sha256(json.dumps(edit_values(row),sort_keys=True).encode()).hexdigest()

    @app.route('/fuel/receipts/<receipt_id>/edit',methods=['GET','POST'])
    def edit_saved_receipt(receipt_id):
        from fuel_reports import iso_date, number
        receipt=query_one('SELECT * FROM fuel_receipts WHERE id=?',(receipt_id,))
        if not receipt or receipt['is_discarded'] or not receipt['transaction_id']:
            return fail('Save and approve this receipt before editing it.',404)
        saved=query_one('SELECT * FROM fuel_transactions WHERE id=? AND receipt_id=?',(receipt['transaction_id'],receipt_id))
        if not saved:return fail('Saved fuel purchase not found.',404)
        fields=edit_values(saved);message='';code=200
        if request.method=='POST':
            fields.update({k:request.form.get(k,'').strip() for k in fields})
            try:
                if request.form.get('confirmed')!='yes':raise ValueError('Review the corrected receipt and check the confirmation box.')
                if not fields['driver_id'].isdigit():raise ValueError('Choose a driver.')
                driver_id=int(fields['driver_id'])
                driver=query_one('SELECT id FROM drivers WHERE id=? AND (COALESCE(is_deleted,0)=0 OR id=?)',(driver_id,saved['driver_id']))
                if not driver:raise ValueError('Choose an active driver.')
                date=iso_date(fields['purchased_on'])
                gallons=number(fields['gallons']);total=number(fields['total'])
                if not fields['merchant'] or len(fields['merchant'])>150 or len(fields['location'])>200 or len(fields['reference'])>80:
                    raise ValueError('Enter the station and keep the station, location and reference within their limits.')
                if not 0<gallons<=10000 or gallons!=gallons.quantize(Decimal('.001')):raise ValueError('Enter valid gallons with up to three decimal places.')
                if not 0<total<=1000000 or total!=total.quantize(Decimal('.01')):raise ValueError('Enter a valid fuel total with up to two decimal places.')
                card=fields['card']
                if card and not re.fullmatch(r'\d{4,5}',card):raise ValueError('Use the last four or five card digits, or leave the card blank.')
                cents=int(total*100)
                with closing(db()) as conn:
                    try:
                        if not postgres:conn.execute('BEGIN IMMEDIATE')
                        current=run(conn,'SELECT * FROM fuel_transactions WHERE id=?'+(' FOR UPDATE' if postgres else ''),(saved['id'],)).fetchone()
                        if not current or request.form.get('version')!=edit_signature(current):
                            raise ValueError('This receipt changed since you opened it. Reopen Edit Receipt and review the latest values.')
                        covered=run(conn,'SELECT report_id FROM driver_fuel_report_items WHERE transaction_id=? AND active=1',(saved['id'],)).fetchone()
                        if covered and (driver_id!=current['driver_id'] or date!=current['purchased_on']):
                            raise ValueError('This receipt is covered by a saved fuel report. Void that report coverage using the link below before changing its driver or purchase date.')
                        duplicates=run(conn,'''SELECT id FROM fuel_transactions WHERE NOT EXISTS (SELECT 1 FROM fuel_receipts r WHERE r.transaction_id=fuel_transactions.id AND r.is_discarded=1) AND id!=? AND purchased_on=? AND cents=? AND
                            (driver_id=? OR (driver_id IS NULL AND ?!='' AND card!='' AND (? LIKE (? || card) OR card LIKE ?)))''',
                            (saved['id'],date,cents,driver_id,card,card,'%', '%'+card)).fetchall()
                        if duplicates and request.form.get('allow_duplicate')!='yes':
                            raise ValueError('Possible duplicate: another purchase has this date and amount for the driver/card. Review it and check the different-purchase box if this is correct.')
                        reference=fields['reference'] or current['transaction_no']
                        after=dict(driver_id=str(driver_id),purchased_on=date,merchant=fields['merchant'],location=fields['location'],
                                   gallons=str(gallons),total=str(total),card=card,reference=reference)
                        if edit_values(current)!=after:
                            run(conn,'''INSERT INTO fuel_receipt_edits(id,receipt_id,edited_at,before_json,after_json) VALUES (?,?,?,?,?)''',
                                (uuid.uuid4().hex,receipt_id,datetime.now().isoformat(),json.dumps(edit_values(current)),json.dumps(after)))
                            run(conn,'''UPDATE fuel_transactions SET driver_id=?,purchased_on=?,posted_on=?,merchant=?,location=?,gallons=?,cents=?,card=?,transaction_no=? WHERE id=?''',
                                (driver_id,date,date,fields['merchant'],fields['location'],str(gallons),cents,card,reference,current['id']))
                        conn.commit()
                    except Exception:
                        conn.rollback();raise
                return redirect('/fuel/receipts/'+receipt_id+'?updated=1')
            except (ValueError,TypeError) as exc:
                message=str(exc);code=400
            except Exception:
                app.logger.exception('Fuel receipt correction failed')
                message='The correction could not be saved. Your original entry is unchanged. Please reopen the receipt and try again.';code=409
        drivers=query('SELECT id,name,is_deleted FROM drivers WHERE COALESCE(is_deleted,0)=0 OR id=? ORDER BY name',(saved['driver_id'],))
        options=''.join(f"<option value='{d['id']}' {'selected' if str(d['id'])==fields['driver_id'] else ''}>{esc(d['name'])}{' (deleted profile)' if d['is_deleted'] else ''}</option>" for d in drivers)
        coverage=query('SELECT report_id FROM driver_fuel_report_items WHERE transaction_id=? AND active=1',(saved['id'],))
        coverage_html=' '.join(f"<a href='/fuel/reports/{esc(r['report_id'])}'>View saved fuel report coverage</a>" for r in coverage)
        history=''
        for row in query('SELECT * FROM fuel_receipt_edits WHERE receipt_id=? ORDER BY edited_at DESC,id DESC',(receipt_id,)):
            before=json.loads(row['before_json']);after=json.loads(row['after_json'])
            changes='; '.join(f"{key.replace('_',' ')}: {before.get(key,'')} → {value}" for key,value in after.items() if before.get(key)!=value)
            history+=f"<li>{esc(row['edited_at'])}: {esc(changes)}</li>"
        inputs=''
        labels={'purchased_on':('Purchase date','date'),'merchant':('Fuel station','text'),'location':('Station city / location','text'),
                'gallons':('Gallons','number'),'total':('Fuel total paid ($)','number'),'card':('Card last 4 or 5 digits (optional)','text'),'reference':('Receipt / transaction number','text')}
        for name,(label,kind) in labels.items():
            step=" step='0.001' min='0.001'" if name=='gallons' else " step='0.01' min='0.01'" if name=='total' else ''
            required=' required' if name in ('purchased_on','merchant','gallons','total') else ''
            inputs+=f"<label>{label}<input name='{name}' type='{kind}' value='{esc(fields[name])}'{step}{required}></label>"
        images=json.loads(receipt['images_json'])
        preview=''.join(f"<img src='/fuel/receipts/{receipt_id}/image/{n}' alt='Original receipt page {n+1}' style='max-width:100%;max-height:700px;'>" for n in range(len(images)))
        notice=f"<p role='alert'>{esc(message)}</p>" if message else ''
        return page(f"""<div class='card'><h1>Edit Fuel Receipt</h1>{notice}
          <p>Correct the saved entry below. This updates reports using this purchase and keeps the original receipt and correction history. No second fuel charge is created.</p>
          <p>{coverage_html}</p><div class='form-grid'><div>{preview}</div><form method='post'>
          <input type='hidden' name='version' value='{esc(request.form.get('version',edit_signature(saved)))}'>
          <label>Driver<select name='driver_id' required>{options}</select></label>{inputs}
          <label><input type='checkbox' name='allow_duplicate' value='yes' style='width:auto;'> If a possible duplicate is flagged, I checked that this is a different purchase.</label>
          <label><input type='checkbox' name='confirmed' value='yes' required style='width:auto;'> I reviewed these corrections against the receipt.</label>
          <button>Save Receipt Corrections</button><a href='/fuel/receipts/{receipt_id}'>Cancel</a></form></div>
          <h2>Correction History</h2><ul>{history or '<li>No corrections yet.</li>'}</ul></div>"""),code

    from receipt_split import register_receipt_split
    register_receipt_split(app,db,query,query_one,execute,normalize_sql,page,esc,postgres)
    return matched_driver
