"""PDFium is not thread-safe; all app renderers share this process lock."""
from threading import RLock
PDF_RENDER_LOCK=RLock()
