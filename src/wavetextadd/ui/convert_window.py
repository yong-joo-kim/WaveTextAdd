"""음성 변환 창 (FR-49, 화면설계서 9장).

원본 음성 폴더 안의 mp3·m4a를 목록으로 보여 주고, 고른 파일을 [변환] 한 번으로
음성인식용 Wave PCM 16 bit, 8000 Hz, 128 kbps, mono .wav로 바꿔 저장 위치에 같은 이름으로 저장한다.
저장 위치는 저장 폴더 설정의 '코덱 변환 Wav'(비우면 원본 음성 폴더\\codec-wav)이다. 입력 폴더는 언제나 원본 음성 폴더이고
창에서 바꾸지 않는다(저장 폴더 설정과 엇갈려 헷갈리지 않게). 폴더가 없으면 변환할 때 만든다. 저장 위치에 같은 이름 .wav가 이미 있으면 '이미 있음'으로 표시하고 건너뛴다([이미 있는 .wav 덮어쓰기]를 켜면 다시 변환).
변환은 workers.ConvertWorker(작업 스레드)가 하고, 이 창은 진행 신호를 바운드 메서드로 받는다(람다 연결 금지).
창이 열려 있는 동안 메인 창은 쓸 수 없다(모달).
"""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QProgressBar,
                               QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout)

from wavetextadd import paths
from wavetextadd.audio import transcode
from wavetextadd.ui import merge_window
from wavetextadd.ui.theme import C
from wavetextadd.ui.workers import ConvertWorker

COLS = ["파일 이름", "형식", "크기", "상태"]
COL_NAME, COL_KIND, COL_SIZE, COL_STATE = range(4)


def ask_yes_no(parent, title, text, yes_text):
    """덮어쓰기·중지 확인 (시험에서는 이 함수를 바꿔 끼운다). 기본 단추는 '아니요'."""
    return merge_window.ask_yes_no(parent, title, text, yes_text)


class Row:
    """목록 한 줄의 상태."""

    def __init__(self, target):
        self.t = target
        self.exists = target.exists
        self.state = "exists" if target.exists else "todo"   # todo/exists/clash/queued/busy/ok/skip/fail/stopped
        self.msg = ""
        if target.clash is not None:
            self.state = "clash"

    @property
    def clash(self):
        return self.t.clash is not None


class ConvertWindow(QDialog):
    def __init__(self, main, decode=None):
        super().__init__(main)
        self.main = main
        self.decode = decode          # None이면 ConvertWorker가 ui.decoder.qt_decode를 쓴다 (시험에서 가짜 주입)
        self.folder = ""
        self.out_dir = None           # 저장 위치(코덱 변환 Wav 폴더). 열 때·폴더를 바꿀 때 저장 폴더 설정에서 다시 정한다
        self.rows = []
        self.worker = None
        self.total = 0
        self.finished_n = 0
        self.written = []             # 이번 창에서 새로 쓴 .wav 경로
        self.last_result = None
        self._filling = False
        self.setWindowTitle("음성 변환")
        self.setModal(True)
        self._build()

    # ================= 화면 구성 =================
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)
        root.addWidget(QLabel("음성 변환", objectName="paneTitle"))
        hint = QLabel(f"mp3·m4a 원본을 음성인식용 {transcode.OUT_DESC} .wav로 바꿔 저장 위치에 같은 이름으로 저장합니다. "
                      "예: a_rx.mp3 → a_rx.wav", objectName="hint")
        hint.setWordWrap(True)
        root.addWidget(hint)
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.btn_run = QPushButton("▶ 변환")
        self.btn_run.setProperty("kind", "primary")
        self.btn_run.setMinimumHeight(40)
        self.btn_run.setToolTip("체크한 파일을 모두 차례로 변환합니다")
        self.btn_run.clicked.connect(self.start)
        self.btn_stop = QPushButton("■ 중지")
        self.btn_stop.setProperty("kind", "danger")
        self.btn_stop.setMinimumHeight(40)
        self.btn_stop.setToolTip("변환 중인 파일을 멈춥니다. 쓰다 만 .wav는 남지 않습니다")
        self.btn_stop.clicked.connect(self.stop)
        bar.addWidget(self.btn_run)
        bar.addWidget(self.btn_stop)
        bar.addSpacing(12)
        bar.addWidget(QLabel("원본 음성 폴더"))
        self.lbl_folder = QLabel(objectName="paneSub")
        self.lbl_folder.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bar.addWidget(self.lbl_folder, 1)
        root.addLayout(bar)
        self.lbl_out = QLabel(objectName="hint")  # 저장 위치: … (저장 폴더 설정의 '코덱 변환 Wav')
        self.lbl_out.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_out.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.lbl_out)
        opt = QHBoxLayout()
        opt.setSpacing(8)
        self.btn_all = QPushButton("전체 선택")
        self.btn_all.clicked.connect(self.check_all)
        self.btn_none = QPushButton("전체 해제")
        self.btn_none.clicked.connect(self.check_none)
        self.chk_over = QCheckBox("이미 있는 .wav 덮어쓰기")
        self.chk_over.setToolTip("켜면 '이미 있음' 파일도 다시 변환해 기존 .wav를 바꿉니다 (기본: 끔)")
        self.chk_over.toggled.connect(self._overwrite_toggled)
        opt.addWidget(self.btn_all)
        opt.addWidget(self.btn_none)
        opt.addSpacing(8)
        opt.addWidget(self.chk_over)
        opt.addStretch(1)
        self.lbl_sum = QLabel(objectName="hint")
        opt.addWidget(self.lbl_sum)
        root.addLayout(opt)
        t = self.table = QTableWidget(0, len(COLS))
        t.setHorizontalHeaderLabels(COLS)
        t.verticalHeader().hide()
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        h = t.horizontalHeader()
        h.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(COL_STATE, QHeaderView.ResizeMode.Stretch)
        t.setColumnWidth(COL_KIND, 70)
        t.setColumnWidth(COL_SIZE, 100)
        t.itemChanged.connect(self._item_changed)
        root.addWidget(t, 1)
        self.prog = QProgressBar(textVisible=False)
        self.prog.setRange(0, 1000)
        root.addWidget(self.prog)
        foot = QHBoxLayout()
        self.lbl_step = QLabel()
        self.lbl_step.setStyleSheet("font-weight:700;")
        self.msg = QLabel(objectName="hint")
        self.msg.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.btn_close = QPushButton("닫기")
        self.btn_close.clicked.connect(self.reject)
        foot.addWidget(self.lbl_step)
        foot.addWidget(self.msg, 1)
        foot.addWidget(self.btn_close)
        root.addLayout(foot)
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)

    # ================= 열기·목록 =================
    def open_for(self, folder):
        """메인 창이 부른다: 폴더의 mp3·m4a를 읽고 모달로 연다."""
        self.chk_over.blockSignals(True)
        self.chk_over.setChecked(False)  # 덮어쓰기는 열 때마다 끈 상태로 시작한다
        self.chk_over.blockSignals(False)
        self.written = []
        self.last_result = None
        self.set_folder(folder)
        self._resize()
        self.open()

    def _resize(self):
        scr = (self.main.screen() or QGuiApplication.primaryScreen()).availableGeometry()
        w, h = min(1040, scr.width() - 48), min(720, scr.height() - 48)
        self.setMinimumSize(min(820, w), min(520, h))
        self.resize(max(w, self.minimumWidth()), max(h, self.minimumHeight()))

    def _resolve_out_dir(self):
        """저장 위치와 기본값 여부: 저장 폴더 설정의 '코덱 변환 Wav', 비었으면 원본 음성 폴더\\codec-wav.
        원본 음성 폴더도 없으면 지금 고른 입력 폴더\\codec-wav."""
        f = self.main.folders
        try:
            return f.codec_wav_dir, not f.codec_wav.strip()
        except ValueError:
            return (Path(self.folder) / paths.DEFAULT_SUBDIRS["codec_wav"] if self.folder else None), True

    def set_folder(self, folder):
        self.folder = str(folder or "")
        self.lbl_folder.setText(self.folder or "(폴더 없음)")
        self.lbl_folder.setToolTip(self.folder)
        self.out_dir, default = self._resolve_out_dir()
        out = str(self.out_dir) if self.out_dir is not None else "-"
        self.lbl_out.setText(f"저장 위치: {out}" + (" (기본값)" if default and self.out_dir is not None else ""))
        self.lbl_out.setToolTip(f"{out}\n저장 폴더 설정(파일 › 저장 폴더 설정)의 '{paths.FOLDER_LABELS['codec_wav']}'에서 바꿉니다. "
                                "폴더가 없으면 변환할 때 만듭니다")
        QGuiApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self.rows = ([Row(t) for t in transcode.list_targets(self.folder, self.out_dir)]
                         if self.folder and self.out_dir is not None else [])
        finally:
            QGuiApplication.restoreOverrideCursor()
        self._fill()
        self.prog.setValue(0)
        self.lbl_step.setText("")
        if not self.folder or not Path(self.folder).is_dir():
            self.message("원본 음성 폴더가 없습니다. 파일 › 저장 폴더 설정에서 원본 음성 폴더를 지정하세요.", error=True)
        elif not self.rows:
            self.message("이 폴더에 mp3·m4a 파일이 없습니다.")
        else:
            n_exists = sum(1 for r in self.rows if r.exists)
            self.message(f"변환할 파일을 체크하고 [변환]을 누르세요."
                         + (f" 저장 위치에 같은 이름 .wav가 있는 {n_exists}개는 '이미 있음'으로 건너뜁니다." if n_exists else ""))
        self._update_controls()

    def _checkable(self, r):
        return not r.clash and (not r.exists or self.chk_over.isChecked())

    def _fill(self):
        self._filling = True
        self.table.setRowCount(len(self.rows))
        for i, r in enumerate(self.rows):
            name = QTableWidgetItem(r.t.src.name)
            name.setToolTip(f"원본: {r.t.src}\n저장: {r.t.dst}")
            self.table.setItem(i, COL_NAME, name)
            self.table.setItem(i, COL_KIND, QTableWidgetItem(r.t.kind))
            size = QTableWidgetItem(transcode.fmt_size(r.t.size))
            size.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(i, COL_SIZE, size)
            self.table.setItem(i, COL_STATE, QTableWidgetItem())
            self._set_check(i, self._checkable(r) and not r.exists)
            self._row_text(i)
        self._filling = False
        self._update_sum()

    def _set_check(self, i, on):
        it = self.table.item(i, COL_NAME)
        r = self.rows[i]
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if self._checkable(r):
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        it.setFlags(flags)
        it.setCheckState(Qt.CheckState.Checked if on and self._checkable(r) else Qt.CheckState.Unchecked)

    def _row_text(self, i):
        r = self.rows[i]
        it = self.table.item(i, COL_STATE)
        st = r.state
        if st == "clash":
            text, color = f"⚠ 이름 겹침 · {r.t.clash.name}와 같은 {r.t.dst.name}", C["warning-60"]
        elif st == "exists":
            text, color = "✔ 이미 있음", C["gray-60"]
        elif st == "queued":
            text, color = "… 대기", C["gray-70"]
        elif st == "busy":
            text, color = "● 변환 중" + (f" · {r.msg}" if r.msg else ""), C["primary-60"]
        elif st == "ok":
            text, color = f"✔ 변환 완료 · {r.msg}", C["success-60"]
        elif st == "skip":
            text, color = "✔ 이미 있음 · 건너뜀", C["gray-60"]
        elif st == "fail":
            text, color = f"✕ 실패: {r.msg}", C["danger-60"]
        elif st == "stopped":
            text, color = "■ 중지됨 · 저장하지 않음", C["warning-60"]
        else:
            text, color = "○ 변환 전", C["gray-90"]
        it.setText(text)
        it.setToolTip(text + (f"\n저장: {r.t.dst}" if st != "clash" else "\n앞 파일만 변환합니다. 이름을 바꾸면 따로 변환할 수 있습니다"))
        it.setForeground(QColor(color))

    def checked_rows(self):
        return [i for i in range(len(self.rows))
                if self.table.item(i, COL_NAME).checkState() == Qt.CheckState.Checked and self._checkable(self.rows[i])]

    def _update_sum(self):
        n = len(self.rows)
        sel = len(self.checked_rows())
        ex = sum(1 for r in self.rows if r.exists)
        cl = sum(1 for r in self.rows if r.clash)
        self.lbl_sum.setText(f"mp3·m4a {n:,}개 · 선택 {sel:,}개 · 이미 있음 {ex:,}개" + (f" · 이름 겹침 {cl:,}개" if cl else ""))

    def _item_changed(self, it):
        if not self._filling and it.column() == COL_NAME:
            self._update_sum()
            self._update_controls()

    def check_all(self):
        self._filling = True
        for i, r in enumerate(self.rows):
            self._set_check(i, True)
        self._filling = False
        self._update_sum()
        self._update_controls()

    def check_none(self):
        self._filling = True
        for i in range(len(self.rows)):
            self._set_check(i, False)
        self._filling = False
        self._update_sum()
        self._update_controls()

    def _overwrite_toggled(self, on):
        """덮어쓰기를 켜면 '이미 있음' 줄도 체크해 다시 변환하고, 끄면 그 줄의 체크를 푼다."""
        self._filling = True
        for i, r in enumerate(self.rows):
            if r.exists and not r.clash:
                self._set_check(i, on)
        self._filling = False
        self._update_sum()
        self._update_controls()

    # ================= 변환 =================
    def start(self):
        if self.worker is not None:
            return
        rows = self.checked_rows()
        if not rows:
            self.message("변환할 파일을 체크하세요.", error=True)
            return
        over = self.chk_over.isChecked()
        n_over = sum(1 for i in rows if self.rows[i].exists)
        if over and n_over and not ask_yes_no(
                self, "덮어쓰기 확인",
                f"이미 있는 .wav {n_over}개를 새로 변환한 파일로 바꿉니다. 그 .wav로 만든 인식 결과·학습용 파일은 그대로 남습니다. "
                "계속할까요?", "덮어쓰기"):
            return
        for i in rows:
            self.rows[i].state, self.rows[i].msg = "queued", ""
            self._row_text(i)
        self.total = len(rows)
        self.finished_n = 0
        self.prog.setValue(0)
        w = self.worker = ConvertWorker([(i, self.rows[i].t.src, self.rows[i].t.dst) for i in rows], overwrite=over, decode=self.decode, parent=self)
        w.fileStarted.connect(self._on_file_started)
        w.progressed.connect(self._on_progress)
        w.fileDone.connect(self._on_file_done)
        w.allDone.connect(self._on_all_done)
        self.main._workers.add(w)  # 메인 창을 닫을 때 기다린다
        self.message(f"{self.total}개 변환을 시작합니다.")
        self._update_controls()
        w.start()

    def stop(self):
        if self.worker is not None and not self.worker.cancelled:
            self.worker.cancel()
            self.message("중지하는 중입니다…")
            self._update_controls()

    def _on_file_started(self, w, idx):
        if w is not self.worker:
            return
        r = self.rows[idx]
        r.state, r.msg = "busy", ""
        self._row_text(idx)
        self.table.scrollToItem(self.table.item(idx, COL_NAME))
        self.lbl_step.setText(f"{self.finished_n + 1} / {self.total} · {r.t.src.name}")

    def _on_progress(self, w, idx, seconds):
        if w is not self.worker or w.cancelled:
            return
        r = self.rows[idx]
        r.msg = f"음성 {transcode.clock(seconds)}까지 읽음"
        self._row_text(idx)
        self.lbl_step.setText(f"{self.finished_n + 1} / {self.total} · {r.t.src.name} · {r.msg}")

    def _on_file_done(self, w, idx, state, msg):
        if w is not self.worker:
            return
        r = self.rows[idx]
        r.msg = msg
        if state == "ok":
            r.state, r.exists = "ok", True
            self.written.append(r.t.dst)
        elif state == "exists":
            r.state, r.exists = "skip", True
        elif state == "stopped":
            r.state = "stopped"
        else:
            r.state = "fail"
        self._filling = True
        self._set_check(idx, False)  # 끝난 줄은 체크를 푼다 (다시 누르면 남은 것만 변환)
        self._filling = False
        self._row_text(idx)
        self.finished_n += 1
        self.prog.setValue(self.finished_n * 1000 // max(1, self.total))

    def _on_all_done(self, w, res):
        if w is not self.worker:
            return
        self.main._workers.discard(w)
        w.wait(2000)
        w.deleteLater()
        self.worker = None
        self.last_result = res
        for idx in res.get("not_done") or []:  # 중지로 시작하지 못한 줄은 변환 전 상태로 되돌린다
            r = self.rows[idx]
            if r.state in ("queued", "busy"):
                r.state, r.msg = ("exists" if r.exists else "todo"), ""
                self._row_text(idx)
        ok, ex, fail = len(res["ok"]), len(res["exists"]), len(res["failed"])
        head = "중지했습니다" if res["stopped"] else "변환을 마쳤습니다"
        text = f"{head} · 완료 {ok}개 · 이미 있음 {ex}개 · 실패 {fail}개"
        if res["stopped"]:
            text += f" · 남은 {len(res['not_done'])}개는 변환하지 않음"
        self.lbl_step.setText(text)
        notes = []
        if res["ok"]:
            if self.main.sources_converted(self.out_dir, [self.rows[i].t.dst for i in res["ok"]]):
                notes.append("파일 목록을 새로 읽었습니다")
            else:  # 저장 위치가 원본 음성 폴더가 아니면 메인 목록에는 나타나지 않는다
                notes.append(f"변환한 Wav는 {self.out_dir}에 저장했습니다. 작업하려면 원본 음성 폴더를 이 폴더로 바꾸세요")
        if fail:
            notes.append(f"실패 {fail}개는 상태 칸에서 이유를 확인하세요")
        self.message(" · ".join(notes), error=bool(fail))
        if not res["stopped"]:
            self.prog.setValue(1000)
        self._update_sum()
        self._update_controls()

    # ================= 상태 =================
    def _update_controls(self):
        busy = self.worker is not None
        self.btn_run.setEnabled(not busy and bool(self.checked_rows()))
        self.btn_stop.setEnabled(busy and not self.worker.cancelled)
        for b in (self.btn_all, self.btn_none, self.chk_over):
            b.setEnabled(not busy)  # 진행 중에도 목록은 볼 수 있다(체크를 바꿔도 이번 변환에는 영향 없음)

    def message(self, text, error=False):
        self.msg.setText(("✕ " if error else "") + text)
        self.msg.setStyleSheet(f"color:{C['danger-60']}; font-weight:700;" if error else "")
        self.msg.setToolTip(text)

    def reject(self):
        """[닫기]·[✕]·Esc: 변환 중이면 확인 후 중지하고 닫는다. 쓰다 만 .wav는 남지 않는다."""
        if self.worker is not None:
            if not ask_yes_no(self, "변환 중입니다", "음성 변환 중입니다. 중지하고 창을 닫을까요? 변환 중이던 파일은 저장하지 않고, "
                              "이미 끝난 파일은 그대로 둡니다.", "중지하고 닫기"):
                return
            w = self.worker
            w.cancel()
            w.wait(5000)
        super().reject()
