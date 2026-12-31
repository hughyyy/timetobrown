# Agent instructions — timetobrown

`main` deploys itself: the host pulls it every two minutes and rsyncs `site/` to production.
Merging a PR is shipping it.

## Before opening a PR

1. **Use the changed path in a real browser.** `python3 scripts/serve.py`, then open the page:
   the list and its groups, the player, lyrics, favourites, `/full`, and any collection you
   touched. A page that loads is not a page that works — play the track.
2. **Songs** (`site/library.json` + `site/media/<id>/`): the library must parse and every
   entry must resolve — `duration` within ~0.5 s of `ffprobe`, the mp3 decodes without errors,
   cover and thumb within `add_song.py`'s limits (1200 / 320 px), lyrics plain Markdown with no
   raw HTML. `scripts/add_song.py` does all of it; do not hand-assemble a song.
3. **Stateful things** (headers, cookies, counters, the play log, the fold): assert the
   observable contract across a **sequence** of requests, and test both branches — the header
   sent on one request and absent on the next, the empty value and the filled one.
   `nginx -t`, `py_compile` and `node --check` only prove a file parses.
4. **Derived numbers must be plausible.** Run the fold on a copy of the log and state:

   ```bash
   python3 scripts/ttb_counts.py aggregate --log .dev-data/events.log \
       --state .dev-data/state.json --public .dev-data/public/plays.json \
       --library site/library.json
   ```

   then read the published JSON and check the shape: sessions per visitor, events per
   session, transitions per song. A figure that says every visit is one event, or that every
   transition is zero, is a pipeline bug, not a fact.
5. **Say what you ran.** The PR body names the commands and what came back. A change that
   cannot name a test is not ready for review.

## Lyric sync

A song with lyrics but no `sync` field can be timed from the audio with the STT tool —
`scripts/sync_lyrics.py`, documented in `docs/LYRICS.md` ("Timing from the audio (tool)")
and in the `ttb-lyric-sync` skill. It needs its own venv (faster-whisper; see the doc). Read
its report: every **interpolated** line is a guess — fix those in `/?sync#<id>` (or list them
in the PR body for the owner to check) and play one synced song in the preview to confirm the
highlight follows the vocal.

## Deploy boundaries

- `site/` (HTML, JS, CSS, library, media) ships from `main` via the host pull.
- The fold (`scripts/ttb_counts.py`, mirrored to slopfactory) and the nginx config are
  installed separately from slopfactory; merging does not install them. Say so in the PR.
- Never push to `main`; open a PR. The classifier comments song-only vs app changes; a human
  approves and merges.
