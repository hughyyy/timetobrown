#!/usr/bin/env python3
"""Time the lyric lines of a song from its audio with an STT model.

Transcribes the mp3 with faster-whisper (word-level timestamps), aligns the
recognised words to the lyric lines in the song's lyrics.md, and writes a
lyrics.sync.json in the site's format: {version: 1, lines: [{time, line}]}.

faster-whisper is installed in its own venv, not system-wide:

    ~/.local/share/ttb-lyric-sync/venv/bin/python scripts/sync_lyrics.py <song-id> [options]

Options:
    --dry-run             print the timing table, write nothing (default is to print + write)
    --no-write            same as --dry-run
    --model NAME          faster-whisper model (default small.en)
    --language LANG       language code (default en)
    --lead SECONDS        shift each line this much earlier than its first word (default 0.15)
    --transcript FILE     skip the model; read a saved word list (from --dump-transcript)
    --dump-transcript F   save the recognised words to FILE
    --rematch             overwrite an existing lyrics.sync.json
    --outro               append an outro entry (line = number of lyric lines) when the singing
                          stops more than 3 s before the end of the audio

The alignment is plain: tokenise the lyrics and the transcript the same way,
find the longest ordered matches, and take each line's start from the first
word of the line that matched. Lines with no matched word are interpolated
between their neighbours and listed at the end of the report so they can be
fixed by ear (open the song with ?sync to adjust).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
LIBRARY = SITE / "library.json"


# The same line rules as renderLyrics() in site/assets/app.js: headings, [labels]
# and rules are not lyric lines; a leading H1 is ignored; a leading list marker is
# stripped. Keep these in step or `line` indices will drift.
def lyric_lines(md: str) -> list[str]:
    out: list[str] = []
    for raw in md.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if re.match(r"^#{1,6}\s+", line):
            pass                                    # heading, never a lyric line
        elif re.match(r"^\[.*\]$", line):
            pass                                    # section label
        elif re.match(r"^(-{3,}|\*{3,})$", line):
            pass                                    # rule
        else:
            text = re.sub(r"^[-*>]\s+", "", line)
            text = re.sub(r"\s{2,}$", "", text)
            out.append(text)
    return out


# Mirror norm() in app.js: lower-case, non-letter/digit runs become spaces.
def norm_words(s: str) -> list[str]:
    s = re.sub(r"[^\w]|_", " ", s.lower())
    return [w for w in s.split() if w]


def words_of(line: str) -> list[str]:
    return norm_words(re.sub(r"\*\*|[*_]", "", line))


def transcribe(audio: Path, model_name: str, language: str) -> list[dict]:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        sys.exit("faster-whisper is not available: run me with the sync venv:\n"
                 "  ~/.local/share/ttb-lyric-sync/venv/bin/python scripts/sync_lyrics.py <song-id>")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, info = model.transcribe(str(audio), language=language, word_timestamps=True,
                                      vad_filter=False, beam_size=5, condition_on_previous_text=False)
    words = []
    for seg in segments:
        for w in seg.words or []:
            words.append({"word": w.word, "start": round(w.start, 3), "end": round(w.end, 3)})
    return words


def token_pairs(a: list[str], b: list[str], threshold: float = 0.72) -> dict[int, int]:
    """Order-preserving alignment of two token lists (Needleman-Wunsch).

    Exact matches score best, near-matches (ASR spelling of the same word) score
    less, gaps and mismatches cost. Returns lyric index -> transcript index for
    every aligned token pair.
    """
    n, m = len(a), len(b)
    NEG = -1e9
    score = [[0.0] * (m + 1) for _ in range(n + 1)]
    move = [[0] * (m + 1) for _ in range(n + 1)]      # 0 diag, 1 up (a gap), 2 left (b gap)
    for i in range(1, n + 1):
        score[i][0] = -i
        move[i][0] = 1
    for j in range(1, m + 1):
        score[0][j] = -j
        move[0][j] = 2
    for i in range(1, n + 1):
        ai = a[i - 1]
        for j in range(1, m + 1):
            bj = b[j - 1]
            if ai == bj:
                diag = score[i - 1][j - 1] + 2.0
                ok = True
            else:
                r = SequenceMatcher(None, ai, bj).ratio()
                if r >= threshold:
                    diag = score[i - 1][j - 1] + 1.0
                    ok = True
                else:
                    diag = score[i - 1][j - 1] - 1.0
                    ok = False
            up = score[i - 1][j] - 1.0
            left = score[i][j - 1] - 1.0
            best, mv = diag, 0
            if up > best:
                best, mv = up, 1
            if left > best:
                best, mv = left, 2
            score[i][j] = best
            move[i][j] = mv if (mv or ok) else 0
            # remember whether a diagonal step was a real match
            move[i][j] = mv
            if mv == 0 and not ok:
                # a mismatch diagonal: same cost as gaps; mark it as no match later via check
                pass
    pairs: dict[int, int] = {}
    i, j = n, m
    while i > 0 and j > 0:
        mv = move[i][j]
        if mv == 0:
            if a[i - 1] == b[j - 1] or SequenceMatcher(None, a[i - 1], b[j - 1]).ratio() >= threshold:
                pairs[i - 1] = j - 1
            i -= 1
            j -= 1
        elif mv == 1:
            i -= 1
        else:
            j -= 1
    return pairs


def align(lines: list[str], words: list[dict], lead: float, duration: float | None):
    """Return per-line start times (seconds), the match report and the last word end."""
    lyric_tokens: list[tuple[str, int]] = []
    for li, line in enumerate(lines):
        for tok in words_of(line):
            lyric_tokens.append((tok, li))
    trans_tokens: list[tuple[str, float, float]] = []
    for w in words:
        for tok in norm_words(w["word"]):
            trans_tokens.append((tok, w["start"], w["end"]))
    a = [t for t, _ in lyric_tokens]
    b = [t for t, _, _ in trans_tokens]
    matched = token_pairs(a, b)

    times: list[float | None] = [None] * len(lines)
    matched_tokens = 0
    for ti, (tok, li) in enumerate(lyric_tokens):
        if ti in matched:
            matched_tokens += 1
            w = trans_tokens[matched[ti]][1]
            if times[li] is None or w < times[li]:
                times[li] = w

    # Shift each line a touch before its first word: a line should light as the word starts.
    shifted: list[float | None] = [None if t is None else max(0.0, t - lead) for t in times]
    # Interpolate lines that matched nothing from their neighbours.
    known = [(i, t) for i, t in enumerate(shifted) if t is not None]
    interpolated: list[int] = []
    for i, t in enumerate(shifted):
        if t is not None:
            continue
        interpolated.append(i)
        prev = max((k for k, _ in known if k < i), default=None)
        nxt = min((k for k, _ in known if k > i), default=None)
        if prev is not None and nxt is not None:
            (t0, t1) = (shifted[prev], shifted[nxt])
            shifted[i] = t0 + (t1 - t0) * (i - prev) / (nxt - prev)
        elif prev is not None:
            shifted[i] = shifted[prev] + 0.4 * (i - prev)
        elif nxt is not None:
            shifted[i] = max(0.0, shifted[nxt] - 0.4 * (nxt - i))
        else:
            shifted[i] = 0.5 if lines else 0.0
    # Keep the times strictly increasing.
    out: list[float] = []
    for i, t in enumerate(shifted):
        t = float(t)
        if out and t <= out[-1] + 0.02:
            t = out[-1] + 0.02
        out.append(t)
    if out and duration:
        for i, t in enumerate(out):
            out[i] = min(t, duration - 0.05 * (len(out) - i))

    last_end = max((w["end"] for w in words), default=out[-1] if out else 0.0)
    report = {
        "lines": len(lines),
        "matched_lines": len(lines) - len(interpolated),
        "interpolated": interpolated,
        "lyric_tokens": len(lyric_tokens),
        "matched_tokens": matched_tokens,
        "coverage": (matched_tokens / len(lyric_tokens)) if lyric_tokens else 0.0,
        "transcript_words": len(words),
        "last_word_end": last_end,
    }
    return [round(t, 2) for t in out], report, last_end


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("song", help="song id in site/library.json")
    ap.add_argument("--model", default="small.en")
    ap.add_argument("--language", default="en")
    ap.add_argument("--lead", type=float, default=0.15)
    ap.add_argument("--transcript")
    ap.add_argument("--dump-transcript")
    ap.add_argument("--dry-run", "--no-write", dest="dry_run", action="store_true")
    ap.add_argument("--rematch", action="store_true", help="overwrite an existing sync file")
    ap.add_argument("--outro", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    lib = json.loads(LIBRARY.read_text(encoding="utf-8"))
    song = next((s for s in lib["songs"] if s["id"] == args.song), None)
    if not song:
        sys.exit(f"no song '{args.song}' in {LIBRARY}")
    audio = SITE / song["audio"]
    lyrics_path = SITE / song["lyrics"]
    sync_path = lyrics_path.with_name("lyrics.sync.json")
    if sync_path.exists() and not args.rematch and not args.dry_run:
        sys.exit(f"{sync_path} exists (use --rematch to overwrite, or --dry-run to look)")

    lines = lyric_lines(lyrics_path.read_text(encoding="utf-8"))
    if not lines:
        sys.exit(f"no lyric lines in {lyrics_path}")

    if args.transcript:
        words = json.loads(Path(args.transcript).read_text(encoding="utf-8"))
    else:
        if not args.quiet:
            print(f"transcribing {audio.name} ({song.get('duration', 0):.0f}s) with {args.model} ...",
                  file=sys.stderr)
        words = transcribe(audio, args.model, args.language)
    if args.dump_transcript:
        Path(args.dump_transcript).write_text(json.dumps(words, indent=1) + "\n", encoding="utf-8")

    times, report, last_end = align(lines, words, args.lead, song.get("duration"))
    entries = [{"time": 0, "line": -1}]
    entries += [{"time": t, "line": i} for i, t in enumerate(times)]
    if args.outro and song.get("duration") and song["duration"] - last_end > 3:
        entries.append({"time": round(min(last_end + 0.3, song["duration"] - 0.1), 2), "line": len(lines)})

    for i, (line, t) in enumerate(zip(lines, times)):
        flag = "  <- interpolated" if i in report["interpolated"] else ""
        print(f"{i:3}  {t:7.2f}  {line[:90]}{flag}")
    print(f"\n{alignment_summary(report)}", file=sys.stderr)

    if args.dry_run:
        return
    sync_path.write_text(json.dumps({"version": 1, "lines": entries}, indent=2) + "\n", encoding="utf-8")
    song["sync"] = sync_path.relative_to(SITE).as_posix()
    LIBRARY.write_text(json.dumps(lib, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {sync_path.relative_to(ROOT)} and set sync on '{song['id']}'", file=sys.stderr)


def alignment_summary(r: dict) -> str:
    return (f"{r['matched_lines']}/{r['lines']} lines matched, "
            f"{r['matched_tokens']}/{r['lyric_tokens']} lyric words found "
            f"({100 * r['coverage']:.0f}%), {r['transcript_words']} transcript words, "
            f"interpolated: {r['interpolated'] or 'none'}")


if __name__ == "__main__":
    main()
