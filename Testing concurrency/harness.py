# Multi-device harness: several simulated phones (separate browser sessions, each
# with its own storage) share ONE fake Supabase server that lives in this Python
# process. The fake server does what the real one does for this app:
#   - stores the events row and live_scores cells (upsert on the cell key)
#   - pushes realtime changes to every subscribed phone, each with its own delay,
#     so changes can arrive out of order
#   - adds random network delay to every request, with occasional slow spikes
# and lets a test break things per phone: no signal, lost responses, a live
# connection that dies (with or without an error), the app going to the background.
import asyncio, json, random, time, uuid

PK = ('event_id', 'round_idx', 'match_idx', 'cell_type', 'cell_key', 'hole')

CLIENT_JS = r"""
(() => {
  const chans = {}; const subs = {}; let seq = 0;
  window.__rt = (subId, payload) => { const s = subs[subId]; if (s) { try { s(payload); } catch (e) { console.error(e); } } };
  window.__rtStatus = (chanId, status) => { const c = chans[chanId]; if (c && c.statusCb) c.statusCb(status); };
  function builder(table) {
    const calls = [];
    const p = new Proxy({}, { get(_, prop) {
      if (typeof prop === 'symbol') return undefined;
      if (prop === 'then') return (res, rej) => window.__rpc({ table, calls }).then(res, rej);
      if (prop === 'catch' || prop === 'finally') return (f) => window.__rpc({ table, calls })[prop](f);
      return (...args) => { calls.push([prop, JSON.parse(JSON.stringify(args.map(a => a === undefined ? null : a)))]); return p; };
    }});
    return p;
  }
  const client = {
    from: builder,
    channel(name) {
      const ch = { id: ++seq, name, handlers: [], statusCb: null };
      const api = {
        __ch: ch,
        on(type, cfg, cb) { const id = ++seq; subs[id] = cb; ch.handlers.push({ id, type, table: cfg && cfg.table, event: cfg && cfg.event, filter: cfg && cfg.filter }); return api; },
        subscribe(cb) {
          ch.statusCb = cb || null; chans[ch.id] = ch;
          window.__subscribe({ chanId: ch.id, name, handlers: ch.handlers }).then(st => { if (cb) cb(st); });
          return api;
        },
        unsubscribe() { window.__unsubscribe(ch.id); }
      };
      return api;
    },
    removeChannel(api) { if (api && api.__ch) { window.__unsubscribe(api.__ch.id); delete chans[api.__ch.id]; } return Promise.resolve('ok'); },
    removeAllChannels() { Object.keys(chans).forEach(id => window.__unsubscribe(Number(id))); return Promise.resolve([]); },
  };
  window.supabase = { createClient: () => client };
})();
"""

# What a phone currently shows, reduced to comparable facts
STATE_JS = r"""() => {
  const cells = {};
  const ls = (typeof event !== 'undefined' && event.liveScores) || {};
  for (const r in ls) for (const m in ls[r]) {
    const x = ls[r][m] || {};
    for (const k in x) {
      if (k.startsWith('__') || !Array.isArray(x[k])) continue;
      x[k].forEach((v, h) => { if (v !== null && v !== undefined) cells[`${r}|${m}|score|${k}|${h + 1}`] = v; });
    }
    const ko = x.__kickouts__ || {};
    for (const k in ko) (ko[k] || []).forEach((v, h) => { if (v) cells[`${r}|${m}|kickout|${k}|${h + 1}`] = v; });
    const ts = x.__goldenSombreros__ && x.__goldenSombreros__.__teamSombreros__;
    if (ts) ts.forEach((holes, t) => (holes || []).forEach(h => cells[`${r}|${m}|sombrero_take|${t}|${h + 1}`] = 1));
  }
  const board = document.getElementById('liveScoreboardContent');
  return {
    cells,
    points: (event.teams || []).map(t => t.points),
    pending: (typeof readOutbox === 'function') ? readOutbox().length : 0,
    board: board ? board.innerText.replace(/\s+/g, ' ').trim() : '',
    matches: (event.rounds || []).map(r => (r.matches || []).map(m => [...m.team0Players, 'v', ...m.team1Players].join(' '))),
    roster: (typeof teamRosters !== 'undefined' ? teamRosters : []).map(t => t.players.map(p => p.name || p).join(',')),
    locked: !!event.locked,
  };
}"""


class Device:
    def __init__(self, name, harness):
        self.name, self.h = name, harness
        self.offline = False
        self.rt = 'ok'               # ok | silent (drops pushes, no error) | error
        self.lose_responses = 0      # next N writes land on the server but the phone never hears back
        self.subs = {}               # chanId -> {handlers}
        self.kicked = {}             # channels the server dropped for too many messages (auto-rejoin)
        self.removed = set()         # channels the app itself removed
        self.hang_writes = 0         # next N saves never get an answer (request hangs)
        self.errors = []
        self.ctx = self.page = None

    async def start(self, app_path, tab_of=None):
        if tab_of:                   # another tab in the same browser: shared storage
            self.ctx = tab_of.ctx
        else:
            self.ctx = await self.h.browser.new_context(viewport={'width': 390, 'height': 844})
            await self.ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith('file:') else r.abort())
            await self.ctx.add_init_script(CLIENT_JS)
            h = self.h
            await self.ctx.expose_binding('__rpc', lambda src, req: h.server.rpc(h.dev_of(src['page']), req))
            await self.ctx.expose_binding('__subscribe', lambda src, info: h.server.subscribe(h.dev_of(src['page']), info))
            await self.ctx.expose_binding('__unsubscribe', lambda src, cid: h.dev_of(src['page']).unsubscribe(cid))
        self.page = await self.ctx.new_page()
        self.h.pages[self.page] = self
        self.page.on('pageerror', lambda e: self.errors.append(str(e) + ' @ ' + ((getattr(e, 'stack', '') or '').split(chr(10))[1:3].__str__())))
        self.page.on('dialog', lambda d: asyncio.ensure_future(d.dismiss()))
        await self.page.goto('file://' + app_path)
        await self.page.wait_for_timeout(700)

    def unsubscribe(self, cid):
        self.removed.add(cid); self.subs.pop(cid, None); self.kicked.pop(cid, None)

    async def open_event(self, event_id):
        await self.page.evaluate("async (id) => { showCustomModal = async () => true; await loadSavedEvent(id); }", event_id)
        await self.page.wait_for_timeout(300)

    async def js(self, code, arg=None):
        return await self.page.evaluate(code, arg)

    async def tap_team(self, r, m, team, hole, score):
        await self.js("([r,m,t,h,s]) => { if (currentLiveRound !== r || currentLiveMatch !== m) selectLiveMatch(r, m); recordTeamScore(t, h, s); }",
                      [r, m, team, hole, score])

    async def state(self):
        return await self.js(STATE_JS)

    async def tap_random(self, rng, r=0, m=0, holes=6):
        self.taps = getattr(self, 'taps', 0) + 1
        await self.tap_team(r, m, rng.randint(0, 1), rng.randint(1, holes), rng.choice([3, 4, 5, 6, 7]))

    async def set_offline(self, off):
        self.offline = off
        await self.ctx.set_offline(off)          # fires the browser's offline/online events

    async def kill_realtime(self, mode):
        """mode 'silent': pushes stop with no error (common on phones).
           mode 'error': every open channel reports CHANNEL_ERROR, new ones time out."""
        self.rt = mode
        if mode == 'error':
            for cid in list(self.subs):
                self.subs.pop(cid, None)
                await self.js("(c) => __rtStatus(c, 'CHANNEL_ERROR')", cid)

    def restore_realtime(self):
        self.rt = 'ok'

    async def background(self, hidden):
        await self.js("""(hidden) => {
            window.__vis = hidden ? 'hidden' : 'visible';
            if (!window.__visPatched) {
              Object.defineProperty(document, 'visibilityState', { get: () => window.__vis, configurable: true });
              Object.defineProperty(document, 'hidden', { get: () => window.__vis === 'hidden', configurable: true });
              window.__visPatched = true;
            }
            document.dispatchEvent(new Event('visibilitychange'));
            window.dispatchEvent(new Event(hidden ? 'blur' : 'focus'));
            if (!hidden) window.dispatchEvent(new Event('pageshow'));
        }""", hidden)


class Server:
    def __init__(self, rng, net):
        self.rng, self.net = rng, net
        self.events, self.cells = {}, {}
        self.devices = []
        self.newer_wins = False      # simulates the optional "newest entry wins" SQL
        self.writes = 0
        self.rate_limit = None       # project messages/second (Supabase Free plan: 100)
        self.sent = []               # delivery times, for the rate limit
        self.overloads = 0
        self.messages = 0            # live messages delivered to phones

    # ---- network model ----
    def delay(self):
        lo, hi, spike_p, spike = self.net
        d = self.rng.uniform(lo, hi)
        if self.rng.random() < spike_p: d += self.rng.uniform(*spike)
        return d

    async def rpc(self, dev, req):
        await asyncio.sleep(self.delay())
        if dev.offline:
            return {'data': None, 'error': {'message': 'TypeError: Failed to fetch'}}
        is_write = any(c[0] in ('upsert', 'insert', 'update', 'delete') for c in req['calls'])
        if is_write and dev.hang_writes > 0:
            dev.hang_writes -= 1
            await asyncio.Event().wait()             # never answers
        res = self.apply(req)
        await asyncio.sleep(self.delay())
        if dev.offline:
            return {'data': None, 'error': {'message': 'TypeError: Failed to fetch'}}
        if is_write and dev.lose_responses > 0:
            dev.lose_responses -= 1
            return {'data': None, 'error': {'message': 'TypeError: Failed to fetch'}}
        return res

    async def subscribe(self, dev, info):
        if dev.rt == 'error':
            await asyncio.sleep(1.0)
            return 'TIMED_OUT'
        if dev.rt == 'silent':
            dev.rt = 'ok'            # opening a new channel reconnects the socket
        await asyncio.sleep(self.rng.uniform(0.05, 0.3))
        dev.subs[info['chanId']] = info
        return 'SUBSCRIBED'

    def push(self, table, ev_type, new, old):
        for dev in self.devices:
            for chan in list(dev.subs.values()):
                for hd in chan['handlers']:
                    if hd.get('table') != table: continue
                    if hd.get('event') not in (None, '*', ev_type): continue
                    flt = hd.get('filter')
                    if flt:
                        col, val = flt.split('=eq.', 1)
                        row = new or old
                        if str(row.get(col)) != val: continue
                    payload = {'eventType': ev_type, 'new': new or {}, 'old': old or {}, 'table': table, 'schema': 'public'}
                    asyncio.ensure_future(self._deliver(dev, hd['id'], payload))

    async def _deliver(self, dev, sub_id, payload):
        # Each phone has its own delay, but its updates arrive in the order they
        # happened (one socket per phone, like real Supabase): one queue per phone.
        loop = asyncio.get_event_loop()
        at = max(getattr(dev, 'rt_next', 0), loop.time() + self.rng.uniform(0.03, 0.9))
        dev.rt_next = at
        if not hasattr(dev, 'rt_queue'):
            dev.rt_queue = asyncio.Queue()
            dev.rt_task = asyncio.ensure_future(self._pump(dev))
        dev.rt_queue.put_nowait((at, sub_id, payload))

    async def _pump(self, dev):
        loop = asyncio.get_event_loop()
        while True:
            at, sub_id, payload = await dev.rt_queue.get()
            wait = at - loop.time()
            if wait > 0: await asyncio.sleep(wait)
            if dev.rt != 'ok' or dev.offline: continue     # lost while the connection is down
            if not any(hd['id'] == sub_id for ch in dev.subs.values() for hd in ch['handlers']):
                continue                                  # that channel is closed: message lost
            if self.rate_limit:
                now = loop.time()
                self.sent = [t for t in self.sent if now - t < 1.0] + [now]
                if len(self.sent) > self.rate_limit:
                    await self.overload()
                    continue
            self.messages += 1
            try:
                await dev.page.evaluate("([i, p]) => window.__rt && window.__rt(i, p)", [sub_id, payload])
            except Exception:
                pass

    async def overload(self):
        # Supabase: "channels that exceed the average are closed with Too many messages
        # per second, which supabase-js recovers from by rejoining". Messages sent while
        # a channel is closed are lost.
        self.overloads += 1
        self.sent = []
        for dev in self.devices:
            for cid, info in list(dev.subs.items()):
                dev.subs.pop(cid, None); dev.kicked[cid] = info
                try: await dev.page.evaluate("(c) => __rtStatus(c, 'CHANNEL_ERROR')", cid)
                except Exception: pass
                asyncio.ensure_future(self._rejoin(dev, cid))

    async def _rejoin(self, dev, cid):
        await asyncio.sleep(self.rng.uniform(1.0, 3.0))
        info = dev.kicked.pop(cid, None)
        if info is None or cid in dev.removed: return
        dev.subs[cid] = info
        try: await dev.page.evaluate("(c) => __rtStatus(c, 'SUBSCRIBED')", cid)
        except Exception: pass

    # ---- tables ----
    def apply(self, req):
        table, calls = req['table'], req['calls']
        op, payload, opts, filters, single = 'select', None, {}, [], None
        for name, args in calls:
            if name in ('upsert', 'insert', 'update'):
                op, payload = name, (args[0] if args else None)
                opts = (args[1] if len(args) > 1 and args[1] else {})
            elif name == 'delete': op = 'delete'
            elif name == 'eq': filters.append((args[0], args[1]))
            elif name == 'match': filters.extend(args[0].items())
            elif name in ('single', 'maybeSingle'): single = name

        def ok(rows):
            if single:
                if not rows:
                    return {'data': None, 'error': ({'code': 'PGRST116', 'message': 'no rows'} if single == 'single' else None)}
                return {'data': rows[0], 'error': None}
            return {'data': rows, 'error': None}

        def match(row):
            return all(str(row.get(k)) == str(v) for k, v in filters)

        if table == 'events':
            if op == 'select':
                return ok([dict(r) for r in self.events.values() if match(r)])
            if op in ('upsert', 'insert'):
                existing = next((r for r in self.events.values() if r['event_name'] == payload['event_name']), None)
                if existing and op == 'insert':
                    return {'data': None, 'error': {'code': '23505', 'message': 'duplicate key'}}
                if existing:
                    old = dict(existing); existing.update(payload)
                    self.push('events', 'UPDATE', dict(existing), old)
                    return ok([dict(existing)])
                row = {'id': str(uuid.uuid4()), **payload}
                self.events[row['id']] = row
                self.push('events', 'INSERT', dict(row), None)
                return ok([dict(row)])
            if op == 'update':
                out = []
                for r in self.events.values():
                    if match(r):
                        old = dict(r); r.update(payload); out.append(dict(r))
                        self.push('events', 'UPDATE', dict(r), old)
                return ok(out)
            if op == 'delete':
                for k in [k for k, r in self.events.items() if match(r)]:
                    old = self.events.pop(k); self.push('events', 'DELETE', None, old)
                return ok([])

        if table == 'live_scores':
            if op == 'select':
                return ok([dict(r) for r in self.cells.values() if match(r)])
            if op in ('upsert', 'insert'):
                rows = payload if isinstance(payload, list) else [payload]
                for r in rows:
                    self.writes += 1
                    k = tuple(str(r[c]) for c in PK)
                    cur = self.cells.get(k)
                    if cur and opts.get('ignoreDuplicates'):
                        continue
                    if cur and self.newer_wins and (r.get('updated_at') or '') < (cur.get('updated_at') or ''):
                        continue             # an older entry arriving late is ignored
                    self.cells[k] = dict(r)
                    self.push('live_scores', 'UPDATE' if cur else 'INSERT', dict(r), dict(cur) if cur else None)
                return ok([])
            if op == 'delete':
                for k in [k for k, r in self.cells.items() if match(r)]:
                    old = self.cells.pop(k); self.push('live_scores', 'DELETE', None, old)
                return ok([])

        # Tables this test doesn't model (courses, SMS, legacy tables)
        return ok([])

    def expected_cells(self, event_id):
        out = {}
        for r in self.cells.values():
            if r['event_id'] != event_id or r['value'] in (None, 0): continue
            out[f"{r['round_idx']}|{r['match_idx']}|{r['cell_type']}|{r['cell_key']}|{r['hole']}"] = r['value']
        return out


class Harness:
    def __init__(self, browser, app, seed, net=(0.04, 0.7, 0.05, (1.0, 2.5))):
        self.browser, self.app = browser, app
        self.rng = random.Random(seed)
        self.server = Server(self.rng, net)
        self.devices = []
        self.pages = {}

    def dev_of(self, page):
        return self.pages[page]

    async def phone(self, name, event_id=None, tab_of=None):
        d = Device(name, self)
        self.server.devices.append(d)
        await d.start(self.app, tab_of)
        if event_id: await d.open_event(event_id)
        self.devices.append(d)
        return d

    async def close(self):
        for d in self.devices:
            if hasattr(d, 'rt_task'): d.rt_task.cancel()
            try: await d.page.close()
            except Exception: pass
            try: await d.ctx.close()
            except Exception: pass

    def seed_event(self, name='Concurrency Cup', n_matches=4, rounds=2):
        t0 = [f'A{i}' for i in range(1, 2 * n_matches + 1)]
        t1 = [f'B{i}' for i in range(1, 2 * n_matches + 1)]
        matches = [{'format': 'Scramble', 'team0Players': t0[2*i:2*i+2], 'team1Players': t1[2*i:2*i+2],
                    'team0Score': None, 'team1Score': None, 'result': None, 'holeFinished': None,
                    'marginOfVictory': None, 'blowoutBonus': 0} for i in range(n_matches)]
        blob = {
            'teams': [{'name': 'Aces', 'players': t0, 'points': 0}, {'name': 'Birdies', 'players': t1, 'points': 0}],
            'rounds': [{'roundNumber': 1, 'format': 'Scramble', 'date': '2026-06-01', 'matches': matches}] +
                      [{'roundNumber': i + 1, 'format': 'Scramble', 'date': '', 'matches': []} for i in range(1, rounds)],
            'liveScores': {},
            'teamRosters': [{'name': 'Aces', 'captain': 0, 'players': [{'name': p, 'phone': None} for p in t0]},
                            {'name': 'Birdies', 'captain': 0, 'players': [{'name': p, 'phone': None} for p in t1]}],
            'locked': False, 'lockedAt': None,
        }
        eid = str(uuid.uuid4())
        self.server.events[eid] = {'id': eid, 'event_name': name, 'scoring_type': 'match', 'blowout_bonus_enabled': False,
                                   'num_rounds': rounds, 'event_data': json.dumps(blob)}
        return eid

    async def think(self, lo=0.15, hi=0.6):
        await asyncio.sleep(self.rng.uniform(lo, hi))

    async def converged(self, devices, event_id):
        exp = self.server.expected_cells(event_id)
        states = [await d.state() for d in devices]
        ok = all(s['pending'] == 0 and s['cells'] == exp for s in states)
        ok = ok and all(s['points'] == states[0]['points'] for s in states)
        ok = ok and all(s['board'] == states[0]['board'] for s in states)
        return ok, states, exp

    async def wait_converged(self, devices, event_id, timeout):
        """Seconds until every phone shows exactly what the server has, or None."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            ok, _, _ = await self.converged(devices, event_id)
            if ok: return round(time.time() - t0, 1)
            await asyncio.sleep(0.25)
        return None

    async def diff(self, devices, event_id):
        _, states, exp = await self.converged(devices, event_id)
        lines = []
        for d, s in zip(devices, states):
            missing = {k: v for k, v in exp.items() if s['cells'].get(k) != v}
            extra = {k: v for k, v in s['cells'].items() if k not in exp}
            if missing or extra or s['pending']:
                lines.append(f"      {d.name}: {len(missing)} wrong/missing, {len(extra)} extra, {s['pending']} unsent "
                             f"{list(missing.items())[:3]} {list(extra.items())[:3]}")
            if s['points'] != states[0]['points']:
                lines.append(f"      {d.name}: points {s['points']} vs {devices[0].name} {states[0]['points']}")
        return '\n'.join(lines)
