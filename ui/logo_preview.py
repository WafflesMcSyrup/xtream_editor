"""Hover a logo address in a table and a small preview pops up. Pictures load in the background and are kept, so
hovering the same address again is instant. Nothing is saved or changed."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QTimer, QUrl, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QApplication, QLabel

DELAY_MS = 500
MAX_W, MAX_H = 320, 200        # the picture is fitted inside this
MAX_CACHED = 300
BACKING = "#2B2B2B"


def web_address(text):
    """The address if it's something we can fetch (http/https), else ''."""
    t = (text or "").strip()
    return t if t.lower().startswith(("http://", "https://")) else ""


class LogoHover(QObject):
    """Install on a QTableView. column_urls: {column number: callable(index) -> logo address (may be '')}."""

    def __init__(self, table, column_urls, parent=None):
        super().__init__(parent or table)
        self.table = table
        self.column_urls = column_urls
        self.cache = {}                                   # address -> (QPixmap or None, message)
        self.net = QNetworkAccessManager(self)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(DELAY_MS)
        self.timer.timeout.connect(self._show)
        self.popup = None
        self.cur = None                                   # (row, col, address) being hovered
        self.pos = QPoint()
        self.pending = {}                                 # address -> reply in flight
        table.setMouseTracking(True)
        table.viewport().setMouseTracking(True)
        table.viewport().installEventFilter(self)

    # -- events
    def eventFilter(self, obj, ev):
        t = ev.type()
        if t == QEvent.MouseMove:
            self._moved(ev.position().toPoint(), ev.globalPosition().toPoint())
        elif t in (QEvent.Leave, QEvent.MouseButtonPress, QEvent.Wheel, QEvent.KeyPress, QEvent.Hide):
            self._hide()
        return False

    def _moved(self, local, glob):
        idx = self.table.indexAt(local)
        fn = self.column_urls.get(idx.column()) if idx.isValid() else None
        url = (fn(idx) or "").strip() if fn else ""
        key = (idx.row(), idx.column(), url) if url else None
        self.pos = glob
        if key == self.cur:
            return
        self._hide()
        self.cur = key
        if key:
            self.timer.start()

    # -- popup
    def _hide(self):
        self.timer.stop()
        self.cur = None
        if self.popup is not None:
            self.popup.hide()

    def _show(self):
        if not self.cur:
            return
        url = self.cur[2]
        addr = web_address(url)
        if not addr:
            return self._display(None, "Not a web address, so there's nothing to preview.", url)
        if addr in self.cache:
            pm, msg = self.cache[addr]
            return self._display(pm, msg, url)
        self._display(None, "Loading...", url)
        if addr not in self.pending:
            req = QNetworkRequest(QUrl(addr))
            req.setAttribute(QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.NoLessSafeRedirectPolicy)
            req.setTransferTimeout(8000)
            rep = self.net.get(req)
            self.pending[addr] = rep
            rep.finished.connect(lambda a=addr, r=rep: self._done(a, r))

    def _done(self, addr, rep):
        self.pending.pop(addr, None)
        pm, msg = None, ""
        if rep.error() != QNetworkReply.NoError:
            code = rep.attribute(QNetworkRequest.HttpStatusCodeAttribute)
            msg = f"Couldn't load it (HTTP {code})." if code else "Couldn't reach that address."
        else:
            img = QPixmap()
            if img.loadFromData(bytes(rep.readAll())):
                pm = img
                msg = f"{img.width()} x {img.height()}"
            else:
                msg = "That address isn't a picture."
        rep.deleteLater()
        if len(self.cache) >= MAX_CACHED:
            self.cache.pop(next(iter(self.cache)))
        self.cache[addr] = (pm, msg)
        if self.cur and web_address(self.cur[2]) == addr:      # still hovering it
            self._display(pm, msg, self.cur[2])

    def _display(self, pm, msg, url):
        if self.popup is None:
            self.popup = QLabel(None, Qt.ToolTip)
            self.popup.setTextFormat(Qt.RichText)
            self.popup.setStyleSheet(f"QLabel {{ background: {BACKING}; color: #ddd; padding: 8px; "
                                     "border: 1px solid #666; }")
        if pm is not None:
            scale = min(MAX_W / pm.width(), MAX_H / pm.height(), 2.0)
            w, h = max(1, int(pm.width() * scale)), max(1, int(pm.height() * scale))
            shown = pm.scaled(w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.popup.setPixmap(shown)
            self.popup.setText("")
            self._set_with_caption(shown, msg)
        else:
            self.popup.setPixmap(QPixmap())
            self.popup.setText(msg)
        self.popup.adjustSize()
        self.popup.move(self.pos + QPoint(16, 18))
        self.popup.show()

    def _set_with_caption(self, shown, msg):
        # picture with its size written under it, drawn into one pixmap so it needs no temporary files
        from PySide6.QtGui import QColor, QPainter
        cap_h = 20
        w = max(shown.width(), 90)
        out = QPixmap(w, shown.height() + cap_h)
        out.fill(QColor(BACKING))
        p = QPainter(out)
        p.drawPixmap((w - shown.width()) // 2, 0, shown)
        p.setPen(QColor("#bbb"))
        p.drawText(0, shown.height(), w, cap_h, Qt.AlignCenter, msg)
        p.end()
        self.popup.setPixmap(out)
