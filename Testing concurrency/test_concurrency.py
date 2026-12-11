# Concurrency tests: several phones using the app at the same time.
# Usage: python3 test_concurrency.py <app.html> [<app.html> ...] [--only name,name] [--seed N]
import asyncio, sys, time, json, argparse
from playwright.async_api import async_playwright
from harness import Harness

SCENARIOS = []
def scenario(title, apps=None):
    def deco(fn):
        SCENARIOS.append((fn.__name__, title, fn, apps)); return fn
    return deco

def score(rng): return rng.choice([3, 4, 4, 4, 5, 5, 6])


@scenario("Four phones score four different matches at the same time")
async def four_matches(h):
    eid = h.seed_event(n_matches=4)
    phones = [await h.phone(f'Phone {i+1}', eid) for i in range(4)]
    async def play(p, m):
        for hole in range(1, 19):
            for team in (0, 1):
                await p.tap_team(0, m, team, hole, score(h.rng)); await h.think()
    await asyncio.gather(*(play(p, i) for i, p in enumerate(phones)))
    t = await h.wait_converged(phones, eid, 8)
    n = len(h.server.expected_cells(eid))
    return t is not None and n == 4 * 18 * 4, f"all 4 phones identical {t}s after the last tap ({n} cells)" if t is not None else "phones still disagree after 8s"


@scenario("Two phones score the same match (one per team) while a third watches")
async def same_match_split(h):
    eid = h.seed_event(n_matches=2)
    a, b, c = [await h.phone(n, eid) for n in ('Aces scorer', 'Birdies scorer', 'Spectator')]
    async def play(p, team):
        for hole in range(1, 19):
            await p.tap_team(0, 0, team, hole, score(h.rng)); await h.think(0.05, 0.3)
    await asyncio.gather(play(a, 0), play(b, 1))
    t = await h.wait_converged([a, b, c], eid, 8)
    return t is not None, f"identical {t}s after the last tap" if t is not None else "phones still disagree after 8s"


@scenario("Two phones enter DIFFERENT scores for the same hole at the same instant")
async def same_cell_conflict(h):
    eid = h.seed_event(n_matches=1)
    a, b, c = [await h.phone(n, eid) for n in ('Phone A', 'Phone B', 'Spectator')]
    for hole in range(1, 9):
        await asyncio.gather(a.tap_team(0, 0, 0, hole, 4), b.tap_team(0, 0, 0, hole, 5))
        await h.think(0.05, 0.2)
    t = await h.wait_converged([a, b, c], eid, 25)
    return t is not None, (f"all phones agree on one value per hole after {t}s" + (" (needed the 15s safety-net refresh)" if t > 10 else "")) if t is not None else "phones still show different values after 25s"


@scenario("A phone loses signal for 20s mid-round and keeps scoring")
async def lost_signal(h):
    eid = h.seed_event(n_matches=3)
    phones = [await h.phone(f'Phone {i+1}', eid) for i in range(3)]
    async def play(p, m):
        for hole in range(1, 13):
            if p is phones[0] and hole == 4: await p.set_offline(True); t_off = time.time()
            if p is phones[0] and hole == 10: await p.set_offline(False)
            for team in (0, 1):
                await p.tap_team(0, m, team, hole, score(h.rng)); await h.think(0.3, 0.9)
    await asyncio.gather(*(play(p, i) for i, p in enumerate(phones)))
    t = await h.wait_converged(phones, eid, 20)
    n = len(h.server.expected_cells(eid))
    return t is not None and n == 3 * 12 * 4, f"offline scores delivered, all phones identical {t}s after the last tap" if t is not None else f"not converged after 20s ({n} cells on server)"


@scenario("A phone's live connection dies silently (no error) while others score")
async def silent_realtime(h):
    eid = h.seed_event(n_matches=2)
    a, b, c = [await h.phone(n, eid) for n in ('Phone A', 'Phone B', 'Dead-socket phone')]
    await c.kill_realtime('silent')
    t0 = time.time()
    async def play(p, m):
        for hole in range(1, 7):
            for team in (0, 1):
                await p.tap_team(0, m, team, hole, score(h.rng)); await h.think()
    await asyncio.gather(play(a, 0), play(b, 1))
    t = await h.wait_converged([a, b, c], eid, 25)
    return t is not None, f"caught up {t}s after the last tap via the 15s refresh" if t is not None else "never caught up within 25s"


@scenario("A phone's live connection errors out for 8s, then comes back")
async def realtime_error(h):
    eid = h.seed_event(n_matches=2)
    a, b, c = [await h.phone(n, eid) for n in ('Phone A', 'Phone B', 'Flaky phone')]
    async def play(p, m):
        for hole in range(1, 8):
            if p is a and hole == 2: await c.kill_realtime('error')
            if p is a and hole == 6: c.restore_realtime()
            for team in (0, 1):
                await p.tap_team(0, m, team, hole, score(h.rng)); await h.think()
    await asyncio.gather(play(a, 0), play(b, 1))
    t = await h.wait_converged([a, b, c], eid, 20)
    return t is not None, f"reconnected and caught up, identical {t}s after the last tap" if t is not None else "never caught up within 20s"


@scenario("A phone sits in a pocket (app in background, no signal) then wakes")
async def sleep_wake(h):
    eid = h.seed_event(n_matches=2)
    a, b, c = [await h.phone(n, eid) for n in ('Phone A', 'Phone B', 'Pocket phone')]
    await c.background(True); await c.set_offline(True); await c.kill_realtime('silent')
    async def play(p, m):
        for hole in range(1, 8):
            for team in (0, 1):
                await p.tap_team(0, m, team, hole, score(h.rng)); await h.think()
    await asyncio.gather(play(a, 0), play(b, 1))
    await c.set_offline(False); await c.background(False); t_wake = time.time()
    t = await h.wait_converged([a, b, c], eid, 15)
    return t is not None and t <= 6, f"up to date {t}s after waking" if t is not None else "not up to date 15s after waking"


@scenario("Saves reach the server but the phone never hears back (lost responses)")
async def lost_responses(h):
    eid = h.seed_event(n_matches=2)
    a, b = [await h.phone(n, eid) for n in ('Phone A', 'Phone B')]
    a.lose_responses = 4
    async def play(p, m):
        for hole in range(1, 7):
            for team in (0, 1):
                await p.tap_team(0, m, team, hole, score(h.rng)); await h.think()
    await asyncio.gather(play(a, 0), play(b, 1))
    t = await h.wait_converged([a, b], eid, 40)
    return t is not None, f"retried safely, identical {t}s after the last tap" if t is not None else "not converged within 40s"


@scenario("Corrections, kickouts and sombreros from three phones at once")
async def mixed_edits(h):
    eid = h.seed_event(n_matches=1)
    a, b, c = [await h.phone(n, eid) for n in ('Phone A', 'Phone B', 'Phone C')]
    for hole in range(1, 7):
        await a.tap_team(0, 0, 0, hole, 5); await a.tap_team(0, 0, 1, hole, 5)
    await h.wait_converged([a, b, c], eid, 5)
    async def corrector():
        for hole in (2, 4, 6):
            await b.tap_team(0, 0, 0, hole, 3); await h.think()
    async def extras():
        for hole in (1, 3, 5):
            await c.js("(h) => { selectLiveMatch(0,0); takeSombrero(JSON.stringify(['A1','A2']), h); }", hole); await h.think()
            await c.js("(h) => recordKickout(JSON.stringify(['B1']), h, 1)", hole); await h.think()
        await c.js("() => undoSombrero(JSON.stringify(['A1','A2']), 3)")
    async def more_scores():
        for hole in range(7, 11):
            await a.tap_team(0, 0, 0, hole, 4); await a.tap_team(0, 0, 1, hole, 4); await h.think()
    await asyncio.gather(corrector(), extras(), more_scores())
    t = await h.wait_converged([a, b, c], eid, 20)
    exp = h.server.expected_cells(eid)
    right = exp.get('0|0|score|A1|4') == 3 and '0|0|sombrero_take|0|3' not in exp and exp.get('0|0|sombrero_take|0|5') == 1
    return t is not None and right, f"identical {t}s after the last tap; corrections and the undone sombrero stuck" if (t is not None and right) else f"converged={t}, server values right={right}"


@scenario("A phone opens the event mid-round and sees everything")
async def late_joiner(h):
    eid = h.seed_event(n_matches=2)
    a, b = [await h.phone(n, eid) for n in ('Phone A', 'Phone B')]
    async def play(p, m):
        for hole in range(1, 10):
            for team in (0, 1):
                await p.tap_team(0, m, team, hole, score(h.rng)); await h.think(0.05, 0.2)
    await asyncio.gather(play(a, 0), play(b, 1))
    await h.wait_converged([a, b], eid, 8)
    late = await h.phone('Late phone', eid)
    t = await h.wait_converged([a, b, late], eid, 5)
    return t is not None, f"late phone matched the others {t}s after opening" if t is not None else "late phone doesn't match"


async def _stale(h, sql):
    h.server.newer_wins = sql
    eid = h.seed_event(n_matches=1)
    a, b = [await h.phone(n, eid) for n in ('Phone A (no signal)', 'Phone B')]
    await a.set_offline(True)
    await a.tap_team(0, 0, 0, 7, 6)            # entered first, while out of signal
    await asyncio.sleep(2)
    await b.tap_team(0, 0, 0, 7, 4)            # correction entered later, online
    await asyncio.sleep(2)
    await a.set_offline(False)                 # A comes back and sends its older 6
    t = await h.wait_converged([a, b], eid, 25)
    final = h.server.expected_cells(eid).get('0|0|score|A1|7')
    return t is not None and final == 4, f"newer score (4) kept on every phone" if final == 4 else f"older score ({final}) overwrote the newer correction on every phone"

@scenario("Newest entry wins: a phone back from no signal sends an older score")
async def stale_offline_overwrite(h): return await _stale(h, False)

@scenario("Same, with live-scores-newest-wins.sql installed on the server")
async def stale_offline_overwrite_sql(h): return await _stale(h, True)


@scenario("Two people edit Prep at the same time (one adds a match, one adds a player)")
async def prep_same_time(h):
    eid = h.seed_event(n_matches=2)
    a, b = [await h.phone(n, eid) for n in ('Organizer A', 'Organizer B')]
    await asyncio.gather(
        a.js("""() => { event.rounds[1].matches.push({format:'Scramble',team0Players:['A1','A2'],team1Players:['B1','B2'],team0Score:null,team1Score:null,result:null,holeFinished:null,marginOfVictory:null,blowoutBonus:0}); saveCurrentEvent(); }"""),
        b.js("""() => { teamRosters[0].players.push({name:'Newbie', phone:null}); syncEventTeamsFromRosters(); saveCurrentEvent({blobOnly:true}); }"""),
    )
    await asyncio.sleep(4)
    blob = json.loads(h.server.events[eid]['event_data'])
    has_match = len(blob['rounds'][1]['matches']) == 1
    has_player = any(p['name'] == 'Newbie' for p in blob['teamRosters'][0]['players'])
    sa, sb = await a.state(), await b.state()
    same = sa['matches'] == sb['matches'] and sa['roster'] == sb['roster']
    ok = has_match and has_player and same
    lost = [x for x, kept in (('the new match', has_match), ('the new player', has_player)) if not kept]
    return ok, "both changes kept on both phones" if ok else (f"saved event lost {' and '.join(lost)}" if lost else "") + ("" if same else "; the two phones show different setups")


@scenario("Organizer removes a match while later matches already have scores")
async def delete_match_mid_round(h):
    eid = h.seed_event(n_matches=3)
    a, b = [await h.phone(n, eid) for n in ('Organizer', 'Scorer')]
    for m, s in ((0, 3), (1, 4), (2, 5)):
        for hole in (1, 2):
            await b.tap_team(0, m, 0, hole, s); await b.tap_team(0, m, 1, hole, s + 1)
    # Old match 2's Aces take the sombrero on hole 1, old match 3's on hole 2
    await b.js("() => { selectLiveMatch(0, 1); takeSombrero(JSON.stringify(event.rounds[0].matches[1].team0Players), 1); }")
    await b.js("() => { selectLiveMatch(0, 2); takeSombrero(JSON.stringify(event.rounds[0].matches[2].team0Players), 2); }")
    await h.wait_converged([a, b], eid, 6)
    await b.js("() => selectLiveMatch(0, 2)")       # scorer is on (old) match 3
    await a.js("async () => { await deleteMatch(0, 0); }")
    await asyncio.sleep(3)
    # The scorer keeps scoring hole 3 for the match they were on
    await b.js("() => recordTeamScore(0, 3, 7)")
    late = await h.phone('Late phone', eid)
    conv = await h.wait_converged([a, b, late], eid, 20)
    landed = h.server.expected_cells(eid).get('0|1|score|A5|3')
    rows = []
    for p in (a, b, late):
        rows.append(await p.js("() => [0,1].map(m => { const x = event.liveScores[0] && event.liveScores[0][m]; const k = event.rounds[0].matches[m] && event.rounds[0].matches[m].team0Players[0]; return x && k && x[k] ? x[k][0] : null; })"))
    somb = []
    for p in (a, b, late):
        somb.append(await p.js("() => [0,1].map(m => { const g = event.liveScores[0] && event.liveScores[0][m] && event.liveScores[0][m].__goldenSombreros__; return g && g.__teamSombreros__ ? g.__teamSombreros__[0].map(x => x + 1) : []; })"))
    # After removing match 1, the old match 2 (score 4) is now first and old match 3 (score 5) second,
    # and each keeps its own sombrero
    ok_scores = all(r == [4, 5] for r in rows)
    ok_somb = all(s == [[1], [2]] for s in somb)
    ok = ok_scores and ok_somb and landed == 7 and conv is not None
    if ok: return ok, f"remaining matches kept their own scores and sombreros; the scorer's next tap went to the right match; all phones identical after {conv}s"
    msg = []
    if not ok_scores: msg.append(f"hole-1 scores for the remaining matches: organizer {rows[0]}, scorer {rows[1]}, late phone {rows[2]} (should be [4, 5])")
    if landed != 7: msg.append("scorer's next tap did not land on the match they were scoring")
    if conv is None: msg.append("phones disagree")
    if not ok_somb: msg.append(f"sombrero holes per remaining match: organizer {somb[0]}, scorer {somb[1]}, late phone {somb[2]} (should be [[1], [2]])")
    return ok, '; '.join(msg)


@scenario("Event is locked while another phone is still scoring", apps=('fairway',))
async def lock_while_scoring(h):
    eid = h.seed_event(n_matches=1)
    a, b, c = [await h.phone(n, eid) for n in ('Organizer', 'Scorer', 'Spectator')]
    for hole in range(1, 4):
        await b.tap_team(0, 0, 0, hole, 4); await b.tap_team(0, 0, 1, hole, 5)
    await h.wait_converged([a, b, c], eid, 6)
    await a.js("async () => { await lockEvent(); }")
    await asyncio.sleep(2.5)
    before = dict(h.server.expected_cells(eid))
    await b.tap_team(0, 0, 0, 9, 2)            # tries to score after the lock reached it
    await asyncio.sleep(2)
    after = h.server.expected_cells(eid)
    locked = [(await p.state())['locked'] for p in (a, b, c)]
    ok = all(locked) and before == after
    return ok, "all phones locked; scorer's later tap was refused" if ok else f"locked on phones: {locked}; score changed after lock: {before != after}"


async def _rapid(h, tapper, watchers, eid, seconds, pause_check=True, catch_up=3.0):
    """Tap as fast as a person can (about 8-12 changes a second) on a few holes,
    with a short pause in the middle: by then every screen must have caught up."""
    allp = [tapper] + watchers
    mid = None
    t_end = time.time() + seconds
    half = time.time() + seconds / 2
    paused = False
    while time.time() < t_end:
        if pause_check and not paused and time.time() > half:
            paused = True
            mid = await h.wait_converged(allp, eid, catch_up)
        await tapper.tap_random(h.rng)
        await h.think(0.05, 0.12)
    end = await h.wait_converged(allp, eid, 20)
    return mid, end

def _rapid_msg(h, mid, end, extra='', catch_up=3.0, taps=None):
    over = f"; Supabase message limit hit {h.server.overloads}x" if h.server.overloads else ''
    extra += f"; {h.server.messages} live messages" + (f" for {taps} taps" if taps else '')
    if mid is None or end is None:
        bits = []
        if mid is None: bits.append(f"mid-way pause: other screens still behind after {catch_up:g}s")
        if end is None: bits.append("end: still out of sync 20s after the last tap")
        elif end > 3: bits.append(f"end: caught up only after {end}s")
        return False, '; '.join(bits) + over + extra
    ok = end <= catch_up
    return ok, f"caught up {mid}s into the mid-way pause and {end}s after the last tap{over}{extra}"


@scenario("Rapid-fire score changes on one phone while 4 others watch (Free plan message limit)")
async def rapid_fire(h):
    h.server.rate_limit = 100
    eid = h.seed_event(n_matches=1)
    phones = [await h.phone(f'Phone {i+1}', eid) for i in range(5)]
    mid, end = await _rapid(h, phones[0], phones[1:], eid, 14, catch_up=8.0)
    return _rapid_msg(h, mid, end, catch_up=8.0, taps=phones[0].taps)


@scenario("Rapid-fire score changes in one browser tab while another tab and a phone watch")
async def rapid_tabs(h):
    eid = h.seed_event(n_matches=1)
    a = await h.phone('Tab 1', eid)
    b = await h.phone('Tab 2', eid, tab_of=a)
    c = await h.phone('Phone', eid)
    mid, end = await _rapid(h, a, [b, c], eid, 12, catch_up=6.0)
    return _rapid_msg(h, mid, end, catch_up=6.0)


@scenario("Rapid-fire scoring when one save request hangs and never answers")
async def rapid_hang(h):
    eid = h.seed_event(n_matches=1)
    a, b = [await h.phone(n, eid) for n in ('Tapper', 'Watcher')]
    for _ in range(4):
        await a.tap_random(h.rng); await h.think(0.05, 0.12)
    a.hang_writes = 1
    mid, end = await _rapid(h, a, [b], eid, 8, pause_check=False)
    pend = (await a.state())['pending']
    ok = end is not None and end <= 15
    return ok, (f"later saves still went through; caught up {end}s after the last tap" if ok
                else f"saving stopped: {pend} changes stuck on the tapping phone 20s after the last tap")


@scenario("A tab with unsent changes is closed; another open tab sends them")
async def closed_tab_handoff(h):
    eid = h.seed_event(n_matches=1)
    a = await h.phone('Tab 1', eid)
    b = await h.phone('Tab 2', eid, tab_of=a)
    a.offline = True                                 # this tab's requests fail
    await a.tap_team(0, 0, 0, 5, 3); await a.tap_team(0, 0, 1, 5, 6)
    await asyncio.sleep(1.5)
    pend = (await a.state())['pending']
    await a.page.close()                             # closed before it could send
    h.devices.remove(a); h.server.devices.remove(a)
    t0 = time.time()
    while time.time() - t0 < 35 and h.server.expected_cells(eid).get('0|0|score|A1|5') != 3:
        await asyncio.sleep(0.5)
    sent = h.server.expected_cells(eid).get('0|0|score|A1|5') == 3 and h.server.expected_cells(eid).get('0|0|score|B1|5') == 6
    t = await h.wait_converged([b], eid, 5) if sent else None
    ok = pend == 4 and sent and t is not None
    return ok, (f"the other tab sent them {time.time()-t0:.0f}s after the first tab closed" if ok
                else f"unsent before closing: {pend}; sent by the other tab: {sent}")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('apps', nargs='+'); ap.add_argument('--only'); ap.add_argument('--seed', type=int, default=7)
    args = ap.parse_args()
    only = set(args.only.split(',')) if args.only else None
    summary = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        for app in args.apps:
            short = app.split('/')[-1]
            print(f"\n=== {short}")
            for name, title, fn, apps in SCENARIOS:
                if only and name not in only: continue
                if apps and not any(a in short for a in apps): continue
                h = Harness(browser, app, args.seed)
                t0 = time.time()
                try:
                    ok, msg = await fn(h)
                    if not ok:
                        d = await h.diff(h.devices, next(iter(h.server.events))) if h.server.events else ''
                        if d: msg += '\n' + d
                except Exception as e:
                    ok, msg = False, f"test error: {e!r}"
                errs = [f"{d.name}: {e}" for d in h.devices for e in d.errors]
                if errs: ok = False; msg += "\n      page errors: " + '; '.join(errs[:3])
                await h.close()
                print(f"  {'PASS' if ok else 'FAIL'}  {title}\n        {msg}  [{time.time()-t0:.0f}s]", flush=True)
                summary.append((short, name, ok))
        await browser.close()
    print(f"\n{sum(ok for *_, ok in summary)}/{len(summary)} passed")

asyncio.run(main())
