"""대화록 만들기 (FR-38, FR-39). Qt에 의존하지 않는다.

두 채널의 단어(원래 파일 시각)에 상담사 보정을 더해 병합 시각으로 바꾸고, 시작 시각 순(같으면 고객 먼저)으로 합친다.
화자가 바뀌거나 같은 화자라도 0.8초 이상 쉬면 새 발화를 시작한다. 한 줄은 `[mm:ss.cc] 화자: 문장`.
"""
import math
import re

SPEAKER = {"rx": "고객", "tx": "상담사"}
GAP_S = 0.8
VERSION = 1
LINE_TIME_RE = re.compile(r"^\s*\[(\d+):([0-5]\d)\.(\d\d)\]")


def merge_words(rx_words, tx_words, offset_ms=0):
    """화자별 단어 → 병합 시각 순 단어 목록. 각 단어는 word, start, end(원래 시각), speaker, merged_start, merged_end.
    − 보정으로 잘려 나간 상담사 단어(병합 끝 시각 ≤ 0)는 뺀다."""
    off = int(offset_ms) / 1000.0
    out = []
    for order, (side, words, shift) in enumerate((("rx", rx_words, 0.0), ("tx", tx_words, off))):
        for i, w in enumerate(words or []):
            try:
                word, s, e = str(w["word"]).strip(), float(w["start"]), float(w["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if not word:
                continue
            ms, me = s + shift, e + shift
            if me <= 0:
                continue
            out.append({"word": word, "start": s, "end": e, "speaker": side,
                        "merged_start": round(max(0.0, ms), 6), "merged_end": round(me, 6), "_k": (order, i)})
    out.sort(key=lambda w: (w["merged_start"], w["_k"][0], w["_k"][1]))
    for w in out:
        del w["_k"]
    return out


def utterances(words, gap=GAP_S):
    """병합 단어 → 발화 목록 [{speaker, name, start, end, text}]."""
    utts = []
    for w in words:
        cur = utts[-1] if utts else None
        if cur is None or cur["speaker"] != w["speaker"] or w["merged_start"] - cur["end"] >= gap - 1e-9:
            utts.append({"speaker": w["speaker"], "name": SPEAKER[w["speaker"]], "start": w["merged_start"],
                         "end": w["merged_end"], "words": [w["word"]]})
        else:
            cur["words"].append(w["word"])
            cur["end"] = max(cur["end"], w["merged_end"])
    for u in utts:
        u["text"] = " ".join(u.pop("words"))
    return utts


def fmt_ts(t):
    """초 → mm:ss.cc. 1/100초 미만은 버리고 60분 이상이면 분을 그대로 늘린다."""
    cs = int(math.floor(max(0.0, t) * 100 + 1e-6))
    return f"{cs // 6000:02d}:{cs % 6000 // 100:02d}.{cs % 100:02d}"


def line_of(u):
    return f"[{fmt_ts(u['start'])}] {u['name']}: {u['text']}"


def to_text(utts):
    """대화록 문자열(발화마다 한 줄, 끝 줄바꿈 포함). 발화가 없으면 빈 문자열."""
    return "".join(line_of(u) + "\n" for u in utts)


def build(rx_words, tx_words, offset_ms=0, **extra):
    """대화록 기록(JSON으로 저장할 사전)과 대화록 문자열을 함께 만든다 (FR-38, FR-39)."""
    words = merge_words(rx_words, tx_words, offset_ms)
    utts = utterances(words)
    rec = {"version": VERSION, "offset_ms": int(offset_ms), **extra, "words": words, "utterances": utts}
    return rec, to_text(utts)


def line_time(line):
    """대화록 줄 앞 [mm:ss.cc] → 초. 시각이 없거나 형식이 틀리면 None (FR-43)."""
    m = LINE_TIME_RE.match(line or "")
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2)) + int(m.group(3)) / 100


def current_line(times, t):
    """재생 위치 t가 속한 줄: 시각이 t 이하인 마지막 줄 번호. times는 줄별 시각(없으면 None)."""
    k = None
    for i, x in enumerate(times):
        if x is not None and x <= t + 1e-9:
            k = i
    return k
