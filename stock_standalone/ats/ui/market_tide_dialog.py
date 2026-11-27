"""全局潮汐：批量矢量投影与按分钟联动的板块、个股视图。"""
import logging
import math
import time

import numpy as np
from PyQt6.QtCore import (QAbstractTableModel, QModelIndex, QObject, QPointF, QRunnable,
                          Qt, QThreadPool, QTimer, pyqtSignal)
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
                             QSlider, QSplitter, QTableView, QVBoxLayout, QWidget)
from pyqtgraph.functions import arrayToQPath

from ats.fusion.market_tide import MINUTES, SPLIT, TideSource, minute_label

log = logging.getLogger(__name__)
COLORS = ('#ffae52', '#49d6db', '#b49aff', '#74c783', '#f383ab')


def ranked(heat):
    good = np.flatnonzero(np.isfinite(heat))
    return good[np.argsort(-heat[good], kind='stable')[:5]]


class TidePlot(QWidget):
    picked = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(280, 210)
        self.data = None
        self.angle, self.tilt = -.50, .47
        self.slot, self.selected = 0, -1
        self.origin = self.geometry_cache = None
        self.dragged = False
        self.setToolTip('拖动旋转 · 点击曲线查看板块 · 双击恢复视角')

    def show_frame(self, data, slot, selected):
        self.data, self.slot, self.selected = data, slot, selected
        self.geometry_cache = None
        self.update()

    def resizeEvent(self, event):
        self.geometry_cache = None
        super().resizeEvent(event)

    def _geometry(self):
        d = self.data
        w,h = self.width(), self.height()
        # 原始全分辨率用于排名和命中；全景每条曲线最多约 120 个点。
        end = self.slot
        ticks = np.unique(np.r_[np.arange(0, end+1, max(1, (end+119)//120)),
                                [x for x in (SPLIT-1, SPLIT, end) if x <= end]]).astype(int)
        z = d['heat'][ticks].T
        peak = max(.5, float(np.nanmax(np.abs(z))) if np.isfinite(z).any() else .5)
        a, b = math.cos(self.angle), math.sin(self.angle)
        def project(t, lane, value):
            x = t/(len(MINUTES)-1) - .5
            y = lane/max(1,len(d['sectors'])-1) - .5
            return (w*(.5+.82*(a*x-b*y*.65)/(abs(a)+abs(b)*.65)),
                    h*(.51+.54*self.tilt*(b*x+a*y*.65)-.34*value/peak))
        lanes = np.arange(len(z))[:, None]
        xx, yy = project(ticks[None,:], lanes, z)
        xx = np.broadcast_to(xx, z.shape)
        valid = np.isfinite(z)
        # connect[i] 指示第 i 点向下一点连线；板块边界、午休和缺测断开。
        conn = np.zeros(z.shape, dtype=np.int32)
        conn[:,:-1] = valid[:,:-1] & valid[:,1:] & (ticks[:-1]//SPLIT == ticks[1:]//SPLIT)
        # 抽样端点之间如有缺测也须断开。
        for j in np.flatnonzero(np.diff(ticks)>1):
            conn[:,j] &= np.isfinite(d['heat'][ticks[j]:ticks[j+1]+1]).all(axis=0)
        ysafe = np.nan_to_num(yy)
        def path(x, y, mask):
            return arrayToQPath(x.ravel(), y.ravel(), connect=mask.ravel(), finiteCheck=False)
        bg = path(xx, ysafe, conn)
        top = ranked(d['heat'][end]).tolist()
        focus = [(k, COLORS[i]) for i,k in enumerate(top)]
        if self.selected >= 0 and self.selected not in top:
            focus.append((self.selected, '#f5f5f5'))
        lines = [(k,color,path(xx[k], ysafe[k], conn[k])) for k,color in focus]
        self.geometry_cache = (xx, yy, conn, project, peak, bg, lines)
        return self.geometry_cache

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#101b24'))
        if self.data is None:
            p.setPen(QColor('#b7cad2'))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '等待分钟截面')
            return
        x,y,conn,project,peak,bg,lines = self.geometry_cache or self._geometry()
        n = len(self.data['sectors'])-1
        def pt(t,k,z):
            return QPointF(*project(t,k,z))
        p.setPen(QPen(QColor('#354852'), 1))
        for t in (0,60,120,121,181,241):
            p.drawLine(pt(t,0,0), pt(t,n,0))
        for k in np.linspace(0,n,5):
            p.drawLine(pt(0,k,0),pt(241,k,0))
        p.drawLine(pt(0,0,-peak),pt(0,0,peak))
        p.setPen(QPen(QColor(90,152,169,55), 1))
        p.drawPath(bg)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for k,color,path in lines:
            p.setPen(QPen(QColor(color), 2.8 if k==self.selected else 1.8))
            p.drawPath(path)
            if np.isfinite(y[k,-1]):
                end = QPointF(x[k,-1], y[k,-1])
                p.drawEllipse(end, 3, 3)
                if x.shape[1]>1 and conn[k,-2]:
                    dx,dy=x[k,-1]-x[k,-2],y[k,-1]-y[k,-2]
                    length=math.hypot(dx,dy)
                    if length>2:
                        dx,dy=dx/length,dy/length
                        for sign in (-1,1):
                            p.drawLine(end,QPointF(end.x()-7*dx+sign*3*dy,end.y()-7*dy-sign*3*dx))
        p.setPen(QColor('#c8d7de'))
        p.drawText(9,18,f'5 分钟超额涨幅（百分点）   ±{peak:.2f}   ·   {len(self.data["sectors"])} 个板块')
        for t, label in ((0,'09:30'), (120,'午休'), (241,'15:00')):
            q=pt(t,n,0)
            p.drawText(q+QPointF(-14,16),label)
        p.drawText(9,self.height()-9,'时间 × 板块 × 相对强度')

    def mousePressEvent(self, event):
        if event.button()==Qt.MouseButton.LeftButton:
            self.origin=event.position()
            self.dragged=False

    def mouseMoveEvent(self, event):
        if self.origin is None:
            return
        delta=event.position()-self.origin
        if not self.dragged and delta.manhattanLength()<4:
            return
        self.dragged=True
        self.angle+=delta.x()*.008
        self.tilt=max(.2,min(.95,self.tilt+delta.y()*.005))
        self.origin=event.position()
        self.geometry_cache=None
        self.update()

    def mouseReleaseEvent(self, event):
        if self.origin is not None and not self.dragged and self.geometry_cache:
            x,y,conn,*_=self.geometry_cache
            px,py=event.position().x(),event.position().y()
            dist=(x-px)**2+(y-py)**2
            if x.shape[1]>1:
                dx,dy=np.diff(x),np.diff(y)
                f=np.clip(((px-x[:,:-1])*dx+(py-y[:,:-1])*dy)/np.maximum(dx*dx+dy*dy,1e-9),0,1)
                seg=(x[:,:-1]+f*dx-px)**2+(y[:,:-1]+f*dy-py)**2
                dist[:,:-1]=np.fmin(dist[:,:-1],np.where(conn[:,:-1],seg,np.nan))
            if np.isfinite(dist).any() and np.nanmin(dist)<=81:
                self.picked.emit(int(np.unravel_index(np.nanargmin(dist),dist.shape)[0]))
        self.origin=None

    def mouseDoubleClickEvent(self,event):
        self.angle,self.tilt=-.50,.47
        self.geometry_cache=None
        self.update()


class TideTable(QAbstractTableModel):
    def __init__(self, sectors, parent):
        super().__init__(parent)
        self.sector_table=sectors
        self.headers=('板块 Top 5','超额 pp','上涨占比','覆盖') if sectors else ('代码','名称','末价','超额 pp')
        self.data_frame=None
        self.ids=()

    def set_frame(self, frame, slot, ids):
        self.beginResetModel()
        self.data_frame,self.slot,self.ids=frame,slot,ids
        self.endResetModel()

    def rowCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.ids)

    def columnCount(self,parent=QModelIndex()):
        return len(self.headers)

    def headerData(self,section,orientation,role=Qt.ItemDataRole.DisplayRole):
        if role==Qt.ItemDataRole.DisplayRole and orientation==Qt.Orientation.Horizontal:
            return self.headers[section]
        return super().headerData(section,orientation,role)

    def data(self,index,role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        k=self.ids[index.row()]
        col=index.column()
        d,t=self.data_frame,self.slot
        if role==Qt.ItemDataRole.ForegroundRole and self.sector_table and col==0:
            return QColor(COLORS[index.row()])
        if role!=Qt.ItemDataRole.DisplayRole:
            return None
        if self.sector_table:
            return (d['sectors'][k],f"{d['heat'][t,k]:+.2f}",f"{d['breadth'][t,k]:.0f}%",
                    f"{d['count'][t,k]}/{d['sizes'][k]}")[col]
        if col<2:
            return (d['codes'][k],d['names'][k])[col]
        v=d['prices' if col==2 else 'strength'][t,k]
        return (f'{v:.2f}' if col==2 else f'{v:+.2f}') if np.isfinite(v) else '—'


class _Result(QObject):
    ready=pyqtSignal(object)


class _Read(QRunnable):
    def __init__(self, source, day, frame, result, force_snapshot=False):
        super().__init__()
        self.source, self.day, self.frame, self.result = source, day, frame, result
        self.force_snapshot = bool(force_snapshot)

    def run(self):
        try:
            days, data = self.source.refresh(self.day, self.frame, force_snapshot=self.force_snapshot)
            payload = (self.day, days, data, '')
        except Exception as exc:
            log.warning('全局潮汐读取失败: %s', exc)
            payload = (self.day, (), None, str(exc))
        try:
            self.result.ready.emit(payload)
        except RuntimeError:
            pass  # 主窗口可能已经销毁。


class MarketTideDialog(QDialog):
    def __init__(self,parent=None,source=None):
        super().__init__(parent)
        self.setWindowTitle('全局潮汐 · 分钟回放')
        self.resize(1060,640)
        self.source=source or TideSource()
        self.result=_Result()
        self.result.ready.connect(self._received)
        self.busy=False
        self.frame=None
        self.epoch=0
        self.active_request=0
        self.day=QComboBox()
        self.day.addItem('最新交易日','')
        self.follow=QPushButton('跟随最新')
        self.follow.setCheckable(True)
        self.follow.setChecked(True)
        self.play=QPushButton('播放')
        self.play.setCheckable(True)
        self.clock=QLabel('—')
        self.slider=QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0,0)
        self.plot=TidePlot()
        self.sector=QComboBox()
        self.status=QLabel()
        self.status.setWordWrap(True)
        self.top=TideTable(True,self)
        self.stocks=TideTable(False,self)
        side=QWidget()
        right=QVBoxLayout(side)
        views=[]
        for model in (self.top,self.stocks):
            if model is self.stocks:
                right.addWidget(self.sector)
            table=QTableView()
            table.setModel(model)
            table.verticalHeader().hide()
            table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
            table.horizontalHeader().setStretchLastSection(True)
            table.setColumnWidth(0,140 if model is self.top else 75)
            table.setColumnWidth(1,72)
            table.setColumnWidth(2,72)
            right.addWidget(table,1 if model is self.top else 3)
            views.append(table)
        views[0].clicked.connect(lambda idx:self.sector.setCurrentIndex(int(self.top.ids[idx.row()])))
        self.plot.picked.connect(self.sector.setCurrentIndex)
        split=QSplitter()
        split.addWidget(self.plot)
        split.addWidget(side)
        split.setSizes([680,380])
        bar=QHBoxLayout()
        for widget in (self.day,self.follow,self.play,self.slider,self.clock):
            bar.addWidget(widget)
        layout=QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(split)
        layout.addWidget(self.status)
        self.timer=QTimer(self)
        self.timer.setInterval(3000)
        self.timer.timeout.connect(self.refresh)
        self.animation=QTimer(self)
        self.animation.setInterval(250)
        self.animation.timeout.connect(self._step)
        self.day.currentIndexChanged.connect(self._day_changed)
        self.follow.toggled.connect(self._follow)
        self.play.toggled.connect(self._play)
        self.slider.valueChanged.connect(self._draw)
        self.slider.actionTriggered.connect(lambda _:self.follow.setChecked(False))
        self.sector.currentIndexChanged.connect(self._draw)

    def showEvent(self,event):
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def hideEvent(self,event):
        self.timer.stop()
        self.play.setChecked(False)
        super().hideEvent(event)

    def _day_changed(self):
        self.epoch+=1
        self.frame=None
        self.plot.show_frame(None,0,-1)
        self.top.set_frame(None,0,())
        self.stocks.set_frame(None,0,())
        self.clock.setText('—')
        self.status.setText('读取所选交易日…')
        self.play.setChecked(False)
        self.follow.setChecked(True)
        self.refresh()

    def refresh(self):
        if self.busy or not self.isVisible():
            return
        self.busy=True
        self.active_request=self.epoch
        raw_df = getattr(self.parent(),'current_df',None)
        safe_df = None
        if raw_df is not None and not getattr(raw_df, 'empty', True) and 'ticktime' in raw_df.columns:
            cols = [c for c in ('ticktime', 'trade', 'close', 'price', 'volume', 'vol', 'amount', 'trade_date') if c in raw_df.columns]
            safe_df = raw_df[cols].copy()
            safe_df.attrs = dict(getattr(raw_df, 'attrs', {}) or {})
        self._job=_Read(self.source,self.day.currentData() or '',
                        safe_df,self.result,force_snapshot=(self.frame is None))
        QThreadPool.globalInstance().start(self._job)

    def _received(self,payload):
        self.busy=False
        self._job=None
        requested,dates,frame,error=payload
        if self.active_request!=self.epoch:
            self.refresh()
            return
        if error:
            self.status.setText('行情读取失败 · '+error)
            return
        if tuple(self.day.itemData(i) for i in range(1,self.day.count()))!=dates:
            self.day.blockSignals(True)
            self.day.clear()
            self.day.addItem('最新交易日','')
            for day in dates:
                self.day.addItem(day,day)
            self.day.setCurrentIndex(max(0,self.day.findData(requested)))
            self.day.blockSignals(False)
        if frame is not None:
            prior=self.frame
            self.frame=frame
            if prior is None or prior['sectors']!=frame['sectors']:
                selected=self.sector.currentText()
                self.sector.blockSignals(True)
                self.sector.clear()
                self.sector.addItems(frame['sectors'])
                last=ranked(frame['heat'][max(0,frame['latest'])])
                idx=self.sector.findText(selected)
                self.sector.setCurrentIndex(idx if idx>=0 else int(last[0]) if len(last) else 0)
                self.sector.blockSignals(False)
            self.slider.blockSignals(True)
            self.slider.setMaximum(max(0,frame['latest']))
            if self.follow.isChecked():
                self.slider.setValue(self.slider.maximum())
            self.slider.blockSignals(False)
            self._draw()
        self._status()

    def _status(self):
        if self.frame is None:
            return
        d=self.frame
        if d['latest']<0:
            self.status.setText(d['day']+' · 缺少可见分钟行情')
            return
        quote=d['start']+d['last_quote']
        lag=int(time.time()-quote)
        mode='盘后回放' if d['day']!=time.strftime('%Y-%m-%d') or time.strftime('%H:%M')>='15:00' else ('行情滞后' if lag>300 else '盘中行情')
        self.status.setText(f"{d['day']} · {mode} · 分钟缓存{' + ATS 行情' if d['live'] else ''} · 最近报价 {time.strftime('%H:%M:%S',time.localtime(quote))} · 成员名册 {d['roster']} · 排名要求至少 8 股且覆盖 ≥70%")

    def _follow(self,checked):
        if checked:
            self.play.setChecked(False)
            self.slider.setValue(self.slider.maximum())

    def _play(self,checked):
        self.play.setText('暂停' if checked else '播放')
        if checked:
            self.follow.setChecked(False)
            if self.slider.value()==self.slider.maximum():
                self.slider.setValue(0)
            self.animation.start()
        else:
            self.animation.stop()

    def _step(self):
        if self.slider.value()>=self.slider.maximum():
            self.play.setChecked(False)
        else:
            self.slider.setValue(self.slider.value()+1)

    def _draw(self,*args):
        if self.frame is None:
            return
        d,t,k=self.frame,self.slider.value(),self.sector.currentIndex()
        self.clock.setText(minute_label(t))
        self.plot.show_frame(d,t,k)
        self.top.set_frame(d,t,ranked(d['heat'][t]))
        ids=d['groups'][k] if k>=0 else np.array([],dtype=int)
        self.stocks.set_frame(d,t,ids[np.argsort(-d['strength'][t,ids],kind='stable')])
