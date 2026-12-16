"""화면이 멈추지 않도록 음성인식·파일 작업을 작업 스레드에서 실행 (NFR-04)."""
import json
import threading
import uuid
from dataclasses import dataclass
from functools import partial

from PySide6.QtCore import QObject, QThread, Signal

from wavetextadd import paths
from wavetextadd.audio import convert, merge, wavio
from wavetextadd.stt import client, dialog


class SttWorker(QThread):
    """신호에 작업자 자신을 함께 실어 보내, 받는 쪽(메인 창 메서드)이 어느 작업인지 알 수 있게 한다.
    메인 창의 바운드 메서드로 연결하면 Qt가 화면 스레드에서 실행한다(대기열 연결)."""
    progressed = Signal(object, float)        # (작업자, 0~1)
    result = Signal(object, object, str)      # (작업자, {"transcript","words"} 또는 None, 오류 메시지)

    def __init__(self, pcm, stt_cfg, model, parent=None, transcribe=None):
        super().__init__(parent)
        self.pcm = pcm
        self.cfg = stt_cfg
        self.model = model
        self.tag = None
        self.stop_event = threading.Event()
        self._transcribe = transcribe or client.transcribe_with_retry

    def cancel(self):
        self.stop_event.set()

    @property
    def cancelled(self):
        return self.stop_event.is_set()

    def run(self):
        try:
            r = self._transcribe(self.pcm, self.cfg, self.model, f"wavetextadd-{uuid.uuid4().hex[:12]}",
                                 on_progress=lambda x: self.progressed.emit(self, x), stop=self.stop_event)
            self.result.emit(self, {"transcript": r["transcript"], "words": r.get("words") or []}, "")
        except client.SttError as e:
            self.result.emit(self, None, str(e))
        except Exception as e:  # 예상 못 한 오류도 화면에 알린다
            self.result.emit(self, None, f"{type(e).__name__}: {e}")


class TaskWorker(QThread):
    """시간이 걸리는 계산·파일 저장(노이즈 제거, Wav 쓰기)을 작업 스레드에서 실행한다 (NFR-04)."""
    result = Signal(object, object, str)   # (작업자, 반환값 또는 None, 오류 메시지)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn
        self.tag = None

    def cancel(self):
        pass

    def run(self):
        try:
            self.result.emit(self, self.fn(), "")
        except OSError as e:
            self.result.emit(self, None, f"파일 저장 실패: {e}")
        except Exception as e:
            self.result.emit(self, None, f"{type(e).__name__}: {e}")


class HealthWorker(QThread):
    done = Signal(bool, str)

    def __init__(self, server, parent=None):
        super().__init__(parent)
        self.server = server

    def run(self):
        ok, msg = client.health(self.server)
        self.done.emit(ok, msg)


# ================= 대화 병합 (v0.2.0, FR-34~FR-39, FR-44, FR-45, NFR-04) =================
@dataclass
class MergeTask:
    """한 쌍 처리 지시."""
    entry: object               # audio.merge.PairEntry
    offset_ms: int = 0
    write_wav: bool = True      # [다시 인식]은 병합 음성을 바꾸지 않는다
    force: frozenset = frozenset()  # 결과가 있어도 새로 인식할 채널 ('rx'/'tx')
    fail_nowords: bool = True   # 단어 시간 없는 채널 결과면 실패로 기록 (일괄 처리, OI-09)
    commit_at_end: bool = False  # 두 채널이 모두 성공해야 채널 결과 파일을 바꾼다 ([다시 인식], FR-37)


class MergeFail(Exception):
    pass


def _side_label(side):
    return f"{merge.SPEAKER[side]}({side})"


def prepare_pair(folders, task, stop):
    """작업 스레드: 채널 결과 확인 → 두 파일 읽기·맞춤 → 병합 음성 저장 → 인식할 채널의 PCM.
    오류는 {"error": 이유}로 돌려준다(쓰다 만 파일은 남기지 않음, NFR-09)."""
    try:
        e = task.entry
        words, need = {}, []
        for side in ("rx", "tx"):
            state, w = paths.channel_result(folders, getattr(e, side).stem)
            if side in task.force or state == "none":
                need.append(side)
            elif state == "words":
                words[side] = w
            elif task.fail_nowords:
                raise MergeFail(f"{_side_label(side)} 결과에 단어 시간 없음 (.stt.json 없음) · 기존 문장 유지")
            else:
                need.append(side)
        try:
            rx_a, tx_a = merge.read_pair(e)
        except wavio.UnsupportedWav as ex:
            raise MergeFail(f"형식 오류: {ex}")
        prep = merge.prepare(rx_a, tx_a)
        if stop.is_set():
            raise MergeFail("사용자 중지")
        if task.write_wav:  # 교체 직전에 중지됐으면 병합 Wav를 바꾸지 않는다 (dm-5)
            merge.write_merge(paths.merge_wav_path(folders, e.key), prep, task.offset_ms, abort=stop.is_set)
        pcm = {}
        for side, a in (("rx", rx_a), ("tx", tx_a)):
            if side in need:
                pcm[side] = convert.to_stt_pcm(a.samples, a.rate)
        n = len(merge.apply_offset(prep, task.offset_ms)[0])
        return {"words": words, "pcm": pcm, "duration": n / prep.rate}
    except MergeFail as ex:
        return {"error": str(ex)}
    except wavio.WriteAborted:
        return {"error": "사용자 중지"}
    except OSError as ex:
        return {"error": f"파일 저장 실패: {ex}"}


class MergeJob(QObject):
    """한 쌍 처리·일괄 처리 진행자. 쌍마다 병합(작업 스레드) → 채널 인식 결과 확보(고객 → 상담사 차례, OI-06)
    → 대화록 생성·저장을 한다. 음성인식은 메인 창과 같은 stt_factory로 만들어 시험에서 서버 없이 돈다.
    작업 스레드의 신호는 이 객체의 바운드 메서드로 받고, 바깥으로는 자신을 실어 보낸다(람다 연결 금지)."""
    progressed = Signal(object, object)          # (작업, {"index","total","key","stage","side","ratio"})
    pairDone = Signal(object, str, bool, str)    # (작업, 키, 성공, 이유)
    finished = Signal(object, object)            # (작업, 결과 {"ok","failed","skipped","not_done","stopped"})

    def __init__(self, folders, tasks, stt_factory, stt_got, live_workers, skipped=(), parent=None):
        super().__init__(parent)
        self.folders = folders
        self.tasks = list(tasks)
        self.stt_factory = stt_factory
        self.stt_got = stt_got          # ((stt 설정, 모델), 오류 메시지)
        self.live = live_workers        # 창을 닫을 때 기다릴 작업 스레드 모음 (메인 창 _workers)
        self.result = {"ok": [], "failed": [], "skipped": list(skipped), "not_done": [], "stopped": False}
        self.i = -1
        self.stopped = False
        self.done = False
        self.stop_event = threading.Event()
        self._worker = None
        self._cur = None

    # ---------- 진행 ----------
    def start(self):
        self._next_pair()

    def cancel(self):
        """중지: 바로 멈춘 것으로 알리고(1초 안, OI-12) 늦게 오는 결과는 버린다. 진행 중이던 쌍의 대화록은 저장하지 않는다."""
        if self.done:
            return
        self.stopped = True
        self.stop_event.set()
        if self._worker is not None:
            self._worker.cancel()
        self.result["stopped"] = True
        self.result["not_done"] = [t.entry.key for t in self.tasks[max(0, self.i):]]
        self._finish()

    def _finish(self):
        self.done = True
        self._worker = None
        self.finished.emit(self, self.result)

    def _emit(self, stage, side=None, ratio=0.0):
        t = self.tasks[self.i]
        self.progressed.emit(self, {"index": self.i + 1, "total": len(self.tasks), "key": t.entry.key,
                                    "stage": stage, "side": side, "ratio": ratio})

    def _track(self, w):
        self._worker = w
        self.live.add(w)

    def _release(self, w):
        self.live.discard(w)
        w.wait(2000)
        w.deleteLater()
        if w is self._worker:
            self._worker = None

    def _next_pair(self):
        if self.stopped:
            return
        self.i += 1
        if self.i >= len(self.tasks):
            self._finish()
            return
        task = self.tasks[self.i]
        self._cur = {"task": task, "words": {}, "texts": {}, "pcm": {}}
        try:  # 병합 Wav를 다시 쓰는 처리는 시작할 때 이전 기록·대화록을 지운다. 중지·실패하면 이 쌍은 ○ 미처리로 남고,
            # 새 병합 Wav와 옛 보정의 대화록이 함께 ✔로 남는 일이 없다 (FR-45, DM-1).
            # [다시 인식]은 병합 Wav를 바꾸지 않고 기록 보정값을 쓰므로 지우지 않는다: 실패하면 기존 결과 그대로 (FR-37, D-03)
            if task.write_wav:
                paths.clear_merge_result(self.folders, task.entry.key, task.offset_ms)
        except OSError as ex:
            self._emit(self._first_stage(task))
            self._fail(f"이전 대화록을 지우지 못했습니다: {ex}")
            return
        self._emit(self._first_stage(task))
        w = TaskWorker(partial(prepare_pair, self.folders, task, self.stop_event), self.parent())
        w.result.connect(self._on_prepared)
        self._track(w)
        w.start()

    @staticmethod
    def _first_stage(task):
        """1단계 이름: [다시 인식]은 병합 음성을 다시 쓰지 않고 두 파일을 읽어 준비만 한다."""
        return "병합 음성 저장" if task.write_wav else "음성 준비"

    def _fail(self, reason):
        key = self.tasks[self.i].entry.key
        self.result["failed"].append((key, reason))
        self.pairDone.emit(self, key, False, reason)
        self._next_pair()

    def _on_prepared(self, w, r, err):
        self._release(w)
        if self.stopped or self.done:
            return
        if r is None or "error" in r:
            self._fail(err or r["error"])
            return
        self._cur.update(words=dict(r["words"]), pcm=r["pcm"])
        self._next_channel()

    def _next_channel(self):
        cur = self._cur
        for side in ("rx", "tx"):
            if side in cur["pcm"] and side not in cur["words"]:
                got, err = self.stt_got
                if not got:
                    self._fail(f"{_side_label(side)} 인식 실패: {err}")
                    return
                stt = dict(got[0])
                stt["result"] = dict(stt.get("result") or {}, word_alignment=True)  # 대화록은 단어 시간으로 만든다
                self._emit(f"{_side_label(side)} 인식", side, 0.0)
                w = self.stt_factory(cur["pcm"][side], stt, got[1], self.parent())
                w.tag = side
                w.progressed.connect(self._on_stt_progress)
                w.result.connect(self._on_stt_result)
                self._track(w)
                w.start()
                return
            if side not in cur["pcm"]:
                self._emit(f"{_side_label(side)} 인식 결과 재사용 · 서버 요청 없음", side, 1.0)
        self._write_dialog()

    def _on_stt_progress(self, w, ratio):
        if w is self._worker and not self.stopped:
            self._emit(f"{_side_label(w.tag)} 인식", w.tag, ratio)

    def _on_stt_result(self, w, r, err):
        mine = w is self._worker
        self._release(w)
        if self.stopped or self.done or not mine:
            return
        side = w.tag
        if not isinstance(r, dict):
            self._fail(f"{_side_label(side)} 인식 실패: {err}")
            return
        cur = self._cur
        words, text = list(r.get("words") or []), r.get("transcript", "") or ""
        if text.strip() and not words:  # 문장은 있는데 단어 시간이 없으면 대화록을 만들 수 없다 (FR-36, DM-2)
            self._fail(f"{_side_label(side)} 인식 결과에 단어 시간 없음")
            return
        cur["words"][side] = words
        cur["texts"][side] = text
        if not cur["task"].commit_at_end:
            try:  # 성공한 채널 결과는 바로 남긴다 (FR-36). 메인 창 ②와 같은 파일
                paths.save_channel_result(self.folders, getattr(cur["task"].entry, side).stem, cur["texts"][side], cur["words"][side])
            except OSError as ex:
                self._fail(f"파일 저장 실패: {ex}")
                return
        self._next_channel()

    def _write_dialog(self):
        cur, task = self._cur, self._cur["task"]
        e = task.entry
        self._emit("대화록 만들기·저장")
        try:
            if task.commit_at_end:
                for side, text in cur["texts"].items():
                    paths.save_channel_result(self.folders, getattr(e, side).stem, text, cur["words"][side])
            rec, text = dialog.build(cur["words"].get("rx"), cur["words"].get("tx"), task.offset_ms,
                                     key=e.key, rx_file=e.rx.name, tx_file=e.tx.name)
            paths.write_text_atomic(paths.merge_json_path(self.folders, e.key), json.dumps(rec, ensure_ascii=False, indent=1))
            paths.write_text_atomic(paths.merge_txt_path(self.folders, e.key), text)
        except OSError as ex:
            self._fail(f"파일 저장 실패: {ex}")
            return
        self.result["ok"].append(e.key)
        self.pairDone.emit(self, e.key, True, "")
        self._next_pair()
