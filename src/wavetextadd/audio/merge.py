"""대화 병합 순수 로직 (FR-32, FR-34, FR-35, FR-42). Qt에 의존하지 않는다.

- 짝 찾기: 원본 폴더에서 이름 끝이 `_rx.wav`/`_tx.wav`(대소문자 무시)이고 키가 같은 두 파일을 한 쌍으로 묶는다.
- 맞춤: 높은 샘플레이트로 변환, 모노화, 상담사 시작 보정(+는 상담사 앞에 무음, −는 상담사 앞부분 잘라냄),
  짧은 쪽 끝 무음으로 두 채널 길이를 같게 한다.
- 스테레오 합치기: L = 고객(rx), R = 상담사(tx), 비트 수는 두 원본 중 큰 쪽. 노이즈 제거·페이드는 하지 않는다.
"""
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from wavetextadd.audio import convert, wavio

RXTX_RE = re.compile(r"^(?P<key>.+)_(?P<side>rx|tx)\.wav$", re.IGNORECASE)
_EXCLUDE_RE = (re.compile(r"\.merge\.wav$", re.IGNORECASE), re.compile(r"\.part-\d+\.wav$", re.IGNORECASE))
OFFSET_MIN_MS, OFFSET_MAX_MS = -5000, 5000   # 상담사 시작 보정 입력 범위 (OI-11)
SPEAKER = {"rx": "고객", "tx": "상담사"}
TARGETS = ("both", "rx", "tx")                # 재생 대상: 양쪽 / 고객만 / 상담사만


@dataclass
class PairEntry:
    """대화 병합 쌍. 한쪽만 있으면 짝 없음."""
    key: str
    rx: Path | None = None
    tx: Path | None = None

    @property
    def complete(self):
        return self.rx is not None and self.tx is not None

    @property
    def missing(self):
        """없는 쪽 'rx'/'tx', 짝이 있으면 None."""
        if self.rx is None:
            return "rx"
        if self.tx is None:
            return "tx"
        return None


def side_of(name):
    """파일 이름에서 (키, 'rx'|'tx'). 규칙 밖이거나 병합·분할 파일이면 None."""
    name = Path(name).name
    if any(r.search(name) for r in _EXCLUDE_RE):
        return None
    m = RXTX_RE.match(name)
    if not m:
        return None
    return m.group("key"), m.group("side").lower()


def pairs_from_files(files):
    """파일 경로 목록 → 키 순서(대소문자 무시)의 PairEntry 목록 (FR-32)."""
    found = {}
    for p in files:
        s = side_of(p)
        if s is None:
            continue
        key, side = s
        e = found.setdefault(key.lower(), PairEntry(key))
        setattr(e, side, Path(p))
    return [found[k] for k in sorted(found)]


def find_pairs(src):
    src = Path(src)
    if not src.is_dir():
        return []
    return pairs_from_files(p for p in src.iterdir() if p.is_file() and p.suffix.lower() == ".wav")


def partner_keys(files):
    """짝이 있는 rx/tx 파일 경로(str, 소문자) → 키. 메인 파일 목록의 병합 표시에 쓴다 (FR-46)."""
    out = {}
    for e in pairs_from_files(files):
        if e.complete:
            out[str(e.rx).lower()] = e.key
            out[str(e.tx).lower()] = e.key
    return out


def valid_offset(text):
    """보정 입력 문자열 → 정수 ms, 범위 밖·정수 아님이면 None (FR-34, OI-11)."""
    t = str(text).strip().replace("−", "-")
    if not re.fullmatch(r"[+-]?\d+", t):
        return None
    v = int(t)
    return v if OFFSET_MIN_MS <= v <= OFFSET_MAX_MS else None


@dataclass
class Prepared:
    """샘플레이트를 맞추고 모노로 만든 두 채널 (보정 전). 보정을 바꿀 때마다 다시 변환하지 않도록 따로 둔다."""
    rate: int
    sampwidth: int
    rx: np.ndarray
    tx: np.ndarray


def to_mono(samples):
    """(frames, channels) → 모노 1차원. 스테레오는 두 채널 평균 (FR-34)."""
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim == 2:
        x = x.mean(axis=1) if x.shape[1] > 1 else x[:, 0]
    return np.ascontiguousarray(x, dtype=np.float32)


def prepare(rx_audio, tx_audio):
    """두 Audio를 높은 샘플레이트로 맞추고 모노로 만든다. 비트 수는 큰 쪽."""
    rate = max(rx_audio.rate, tx_audio.rate)
    rx = convert.resample(to_mono(rx_audio.samples), rx_audio.rate, rate)
    tx = convert.resample(to_mono(tx_audio.samples), tx_audio.rate, rate)
    return Prepared(rate, max(rx_audio.info.sampwidth, tx_audio.info.sampwidth),
                    np.asarray(rx, np.float32), np.asarray(tx, np.float32))


def apply_offset(prep, offset_ms):
    """상담사 보정을 적용하고 길이를 맞춘 (rx, tx). 두 배열 길이 = 두 채널 중 긴 쪽 (FR-34)."""
    n = int(round(abs(int(offset_ms)) * prep.rate / 1000))
    tx = prep.tx
    if offset_ms > 0:
        tx = np.concatenate([np.zeros(n, np.float32), tx])
    elif offset_ms < 0:
        tx = tx[n:]
    rx = prep.rx
    length = max(len(rx), len(tx))
    rx = np.pad(rx, (0, length - len(rx)))
    tx = np.pad(tx, (0, length - len(tx)))
    return rx.astype(np.float32), tx.astype(np.float32)


def stereo(rx, tx):
    """L = 고객(rx), R = 상담사(tx) 2채널 (frames, 2)."""
    return np.ascontiguousarray(np.stack([rx, tx], axis=1), dtype=np.float32)


def play_signal(rx, tx, target):
    """재생용 신호 (FR-42). 양쪽은 L·R 2채널, 고객만·상담사만은 그 채널만(양쪽 스피커로) 소리 낸다."""
    if target == "rx":
        return rx[:, None].astype(np.float32)
    if target == "tx":
        return tx[:, None].astype(np.float32)
    return stereo(rx, tx)


def read_pair(entry):
    """쌍의 두 파일을 읽는다. 지원하지 않는 형식이면 wavio.UnsupportedWav (NFR-05). 원본은 읽기만 한다 (NFR-09)."""
    return wavio.read(entry.rx), wavio.read(entry.tx)


def write_merge(path, prep, offset_ms, abort=None):
    """병합 음성을 저장한다. 임시 파일에 다 쓴 뒤 교체하므로 쓰다 만 파일이 남지 않는다 (FR-35, NFR-09).
    돌려주는 값: (프레임 수, 샘플레이트, 비트 수)."""
    rx, tx = apply_offset(prep, offset_ms)
    wavio.write(path, stereo(rx, tx), prep.rate, prep.sampwidth, replace=True, abort=abort)
    return len(rx), prep.rate, prep.sampwidth * 8
