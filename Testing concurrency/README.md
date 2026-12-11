# Multi-phone concurrency tests

These tests open the app on several simulated phones at once, each with its own storage. All the phones share one fake Supabase server that runs inside the test, so the tests never touch the real database.

The fake server works the way the real one does for this app:

- It saves events and per-hole cells.
- It sends live updates to every phone. Each phone gets each update after its own random delay, so updates can arrive out of order.
- Every request gets a random network delay (40–700 ms), with occasional 1–2.5 s spikes.

Each test can also break things on one phone at a time:

- no signal
- saves that reach the server but get no reply
- a live connection that dies, with or without an error
- the app going into the background

## Setup (once)

```
pip install playwright
playwright install chromium
```

## Run

```
python3 test_concurrency.py fairway.html golf-outing-tracker-rebased-fixed.html
python3 test_concurrency.py fairway.html --only same_cell_conflict,lost_signal
python3 test_concurrency.py fairway.html --seed 42      # different random timings
```

A full run takes about 7 minutes per app. A test passes only when all of these hold:

- Every phone shows exactly what the server has: the same scores, kickouts, sombreros, team points and Board text.
- No phone has unsent changes left.
- There are no page errors.

## Scenarios

| Name | What happens |
|---|---|
| four_matches | 4 phones score 4 different matches at the same time |
| same_match_split | 2 phones score one match (one per team) while a third watches |
| same_cell_conflict | 2 phones enter different scores for the same hole at the same instant |
| lost_signal | a phone has no signal for about 20 s mid-round and keeps scoring |
| silent_realtime | a phone's live connection dies with no error |
| realtime_error | a phone's live connection errors for 8 s, then comes back |
| sleep_wake | a phone is in a pocket (background, no signal), then wakes |
| lost_responses | saves land on the server, but the phone never hears back |
| mixed_edits | corrections, kickouts, sombrero take and undo from 3 phones at once |
| late_joiner | a phone opens the event mid-round |
| stale_offline_overwrite | a phone back from no signal sends an older score for a hole someone corrected |
| stale_offline_overwrite_sql | the same, with live-scores-newest-wins.sql installed |
| prep_same_time | two people edit Prep at the same moment |
| delete_match_mid_round | a match is removed while later matches have scores and a scorer is mid-match |
| lock_while_scoring | (Fairway only) the event is locked while another phone is scoring |
| rapid_fire | one phone changes scores as fast as a person can while 4 others watch, with the Supabase Free plan limit of 100 messages a second |
| rapid_tabs | the same, in one browser tab while a second tab and a phone watch |
| rapid_hang | rapid scoring when one save request hangs and never answers |
| closed_tab_handoff | a tab with unsent changes is closed, and another open tab sends them |

## Writing a new scenario

Add a function to `test_concurrency.py` and decorate it with `@scenario("...")`. These are the useful calls:

- `h.seed_event(n_matches=4)` creates an event on the fake server.
- `await h.phone('Name', eid)` opens the app on a new phone with that event loaded.
- `await p.tap_team(round, match, team, hole, score)` scores the way the Score tab does.
- `await p.js("() => ...")` runs any app code on that phone.
- `await h.phone('Tab 2', eid, tab_of=p)` opens a second tab in the same browser as `p`.
- `h.server.rate_limit = 100` turns on Supabase's messages-per-second limit. Going over it drops every phone's live connection, and Supabase reconnects them 1–3 s later.
- `p.hang_writes = N` makes that phone's next N saves hang and never answer.
- `await p.set_offline(True/False)`, `await p.kill_realtime('silent'|'error')`, `p.restore_realtime()`, `await p.background(True/False)` and `p.lose_responses = N` break things on that phone.
- `await h.wait_converged(phones, eid, timeout)` returns the seconds until every phone matches the server, or `None`.
