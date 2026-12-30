/* Prepare the file before the click so native sharing keeps user activation. */
(() => {
  'use strict';
  const button = document.getElementById('share-log-whatsapp');
  const status = document.getElementById('log-share-status');
  const element = document.getElementById('log-share-config');
  if (!button || !status || !element) return;
  const fallback = 'Download the report below and attach it in the driver\'s WhatsApp chat.';
  if (!window.isSecureContext || typeof navigator.share !== 'function' || typeof navigator.canShare !== 'function' || typeof File !== 'function') {
    status.textContent = 'This browser does not support sharing PDF files directly. Try Edge or Chrome on Windows with WhatsApp installed. ' + fallback;
    return;
  }
  let config, file;
  try {
    config = JSON.parse(element.textContent);
    const raw = atob(config.pdf_base64);
    if (!raw.startsWith('%PDF-') || !/^log_issues_driver_[0-9]+_[0-9-]+_to_[0-9-]+\.pdf$/.test(config.filename)) throw new Error('Invalid report');
    file = new File([Uint8Array.from(raw, c => c.charCodeAt(0))], config.filename, {type: 'application/pdf'});
    if (!navigator.canShare({files: [file]})) {
      status.textContent = 'Your browser or device cannot share this PDF directly. ' + fallback;
      return;
    }
  } catch (_) {
    status.textContent = 'The PDF could not be prepared for sharing. Refresh this page or use the download below.';
    return;
  }
  const recipient = String(config.driver_name) + ' (' + String(config.driver_number) + ')';
  let sharing = false;
  button.disabled = false;
  status.textContent = 'PDF ready. Choose WhatsApp and ' + recipient + ' in the share menu, then press Send. If WhatsApp is not listed, use the download below.';
  button.addEventListener('click', async () => {
    if (sharing) return;
    sharing = true;
    button.disabled = true;
    try {
      // No fetch or other asynchronous preparation before this call.
      await navigator.share({files: [file], title: 'Log book report - ' + String(config.driver_name), text: String(config.message)});
      status.textContent = 'The share window opened with the PDF. Select WhatsApp and ' + recipient + ', then press Send. This program cannot confirm delivery.';
    } catch (error) {
      status.textContent = error && error.name === 'AbortError'
        ? 'Sharing was canceled or no app accepted the PDF. You can try again. ' + fallback
        : 'The device could not share the PDF. You can try again. ' + fallback;
    } finally {
      sharing = false;
      button.disabled = false;
    }
  });
})();
