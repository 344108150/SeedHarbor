import importlib
import time
from threading import Event

import pytest
from fastapi.testclient import TestClient

from qbclean import credentials, notifier, transfer
from qbclean.models import Connection, NotificationSettings, TransferPathRule
from qbclean.transmission import TransmissionClient


def _make_bencode_torrent(name: str, announce: str = '') -> bytes:
    parts = [b'd']
    if announce:
        enc = announce.encode('utf-8')
        parts.append(b'8:announce' + f'{len(enc)}:'.encode() + enc)
    name_b = name.encode('utf-8')
    parts.append(b'4:infod4:name' + f'{len(name_b)}:'.encode() + name_b + b'e')
    parts.append(b'e')
    return b''.join(parts)


class _FakeHttpResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data if data is not None else {'code': 200, 'message': 'success'}

    def json(self):
        return self._data


class _FakeHttpClient:
    sent = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, json=None):
        _FakeHttpClient.sent.append((url, json))
        return _FakeHttpResponse(200, {'code': 200, 'message': 'success'})


class _FakeQB:
    def __init__(self, conn, tasks, *, version='v4.6.5', trackers=None, raw_torrents=None):
        self.conn = conn
        self._tasks = [dict({'amount_left': 0, 'added_on': 100}, **task) for task in tasks]
        self._version = version
        self._trackers = trackers or {}
        self._raw = raw_torrents or {}
        self.paused = []
        self.deleted = []

    def login(self):
        return self._version

    def infos(self):
        return [dict(task) for task in self._tasks if task['hash'] not in self.deleted]

    def export_torrent(self, h):
        return self._raw.get(h, _make_bencode_torrent(f'Release.{h[:6]}', 'https://tracker.example/announce'))

    def raw_trackers(self, h):
        return list(self._trackers.get(h, ['https://tracker.example/announce']))

    def pause_tasks(self, hashes):
        self.paused.extend(hashes)
        for task in self._tasks:
            if task['hash'] in hashes:
                task['state'] = 'stoppedUP'

    def delete_tasks(self, hashes):
        self.deleted.extend(hashes)

    def close(self):
        pass


class _FakeTR:
    def __init__(self, conn, existing_hashes=(), verify_outcomes=None):
        self.conn = conn
        self.existing = set(h.lower() for h in existing_hashes)
        self.outcomes = verify_outcomes or {}
        self.added = []
        self.added_trackers = []
        self.verified = []
        self.started = []
        self.deleted = []
        self._polls = {}
        self.loaded = set()
        self.paths = {}
        self.ids = {}

    def login(self):
        return '4.0.5'

    def torrent_rows(self, fields, hashes=None):
        if hashes is not None:
            return [dict({'percent_done': 1.0, 'left_until_done': 0, 'error': 0, **self.outcomes.get(raw, {})},
                         id=self.ids[raw], hash_string=raw, status=6 if raw in self.started else 0,
                         added_date=123, download_dir=self.paths.get(raw, ''))
                    for raw in map(TransmissionClient.raw_hash, hashes) if raw in self.loaded - set(self.deleted)]
        return [{'hash_string': raw, 'name': raw, 'download_dir': '/data'}
                for raw in (self.existing | self.loaded) - set(self.deleted)]

    def add_torrents(self, *, urls=(), files=(), save_path='', tags=(), paused=False):
        self.added.append({'files': files, 'save_path': save_path, 'tags': list(tags), 'paused': paused})
        added = [name.removesuffix('.torrent') for name, data in files]
        for raw in added:
            self.ids[raw] = 12 + len(self.ids)
        self.loaded.update(added)
        self.paths.update(dict.fromkeys(added, save_path))
        return {'added': len(files), 'added_hashes': added, 'added_ids': {raw: self.ids[raw] for raw in added}}

    def add_trackers(self, hashes, urls):
        raw = [raw for ident in hashes for raw, task_id in self.ids.items() if task_id == ident]
        self.added_trackers.append((raw, list(urls)))

    def verify_torrents(self, hashes):
        self.verified.extend(raw for ident in hashes for raw, task_id in self.ids.items() if task_id == ident)

    def torrent_verify_states(self, hashes):
        out = {}
        for ident in hashes:
            h = TransmissionClient.raw_hash(ident)
            self._polls[h] = self._polls.get(h, 0) + 1
            if self._polls[h] == 1:
                out[h] = {'hash_string': h, 'status': transfer.TR_STATUS_CHECK, 'percent_done': 0.5, 'recheck_progress': 0.5, 'error': 0, 'error_string': ''}
            else:
                outcome = self.outcomes.get(h, {'percent_done': 1.0, 'error': 0, 'error_string': ''})
                out[h] = {'id': self.ids[h], 'hash_string': h, 'status': transfer.TR_STATUS_STOPPED, 'recheck_progress': 1.0,
                          'left_until_done': 0, 'added_date': 123, 'download_dir': self.paths.get(h, ''), **outcome}
        return out

    def start_torrents(self, hashes):
        self.started.extend(raw for ident in hashes for raw, task_id in self.ids.items() if task_id == ident)

    def delete_tasks(self, hashes):
        self.deleted.extend(raw for raw in self.loaded if self.ids[raw] in hashes or 'tr:' + raw in hashes)

    def close(self):
        pass


def test_bark_secret_coexists_with_passwords_and_masks(tmp_path):
    conn = Connection(qb_enabled=True, qb_url='http://127.0.0.1:8080', qb_password='secret-qb-pass')
    credentials.save_passwords(tmp_path, conn)
    credentials.save_notification_secret(tmp_path, 'https://api.day.app/MySuperSecretKey123')
    # Saving connection passwords again must preserve bark_url
    credentials.save_passwords(tmp_path, conn)
    loaded = credentials.load_passwords(tmp_path)
    assert loaded['qb_password'] == 'secret-qb-pass'
    assert loaded['bark_url'] == 'https://api.day.app/MySuperSecretKey123'

    s = NotificationSettings(bark_enabled=True, bark_url='https://api.day.app/MySuperSecretKey123')
    pub = s.public()
    assert pub['has_bark_url'] is True
    assert 'MySuperSecretKey123' not in pub['bark_url_masked']
    assert pub['bark_url_masked'] == 'https://api.day.app/••••••'
    assert 'bark_url' not in pub


def test_bark_notifier_dispatch_and_urgent_error():
    _FakeHttpClient.sent.clear()
    n = notifier.Notifier(client_factory=_FakeHttpClient)
    s = NotificationSettings(
        bark_enabled=True,
        bark_url='https://api.day.app/TestDeviceKey99',
        bark_group='SeedHarbor',
        bark_sound='bell',
        bark_urgent_on_error=True,
        notify_cleanup_done=True,
        notify_scan_done=False,
        notify_on_error=True,
    )
    assert n.dispatch(s, 'scan', title='Scan', body='done', sync=True) is False
    assert n.dispatch(s, 'cleanup', title='Cleanup Done', body='Freed 10 GiB', sync=True) is True
    assert n.dispatch(s, 'error', title='Job Failed', body='Timeout', is_error=True, sync=True) is True
    assert len(_FakeHttpClient.sent) == 2
    assert _FakeHttpClient.sent[0][1]['group'] == 'SeedHarbor'
    assert _FakeHttpClient.sent[0][1]['sound'] == 'bell'
    assert 'level' not in _FakeHttpClient.sent[0][1]
    assert _FakeHttpClient.sent[1][1]['level'] == 'timeSensitive'


def test_transfer_path_conversion_modes():
    rules = [
        TransferPathRule(mode='replace', source_prefix='/downloads/PT', target_prefix='/data/PT'),
        TransferPathRule(mode='sub', source_prefix='/mnt/media', target_prefix=''),
        TransferPathRule(mode='add', source_prefix='/movies', target_prefix='/vol1'),
    ]
    assert transfer.convert_path('/downloads/PT/4K', rules) == '/data/PT/4K'
    assert transfer.convert_path('/mnt/media/TV/Show1', rules) == '/TV/Show1'
    assert transfer.convert_path('/movies/2026', rules) == '/vol1/movies/2026'
    assert transfer.convert_path('/other/path', rules) == '/other/path'


def test_transfer_preview_and_execute_verify_gate():
    h_ok = 'a' * 40
    h_fail = 'b' * 40
    h_exists = 'c' * 40
    h_incomp = 'd' * 40

    qb_tasks = [
        {'hash': h_ok, 'name': 'Movie.OK', 'size': 10_000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/downloads/PT', 'content_path': '/downloads/PT/Movie.OK', 'tags': 'hdhome, 4k', 'category': 'movies'},
        {'hash': h_fail, 'name': 'Movie.BadPath', 'size': 20_000, 'progress': 1.0, 'state': 'stalledUP', 'save_path': '/downloads/PT', 'content_path': '/downloads/PT/Movie.BadPath', 'tags': '', 'category': ''},
        {'hash': h_exists, 'name': 'Movie.AlreadyInTR', 'size': 30_000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/downloads/PT', 'tags': '', 'category': ''},
        {'hash': h_incomp, 'name': 'Movie.Downloading', 'size': 40_000, 'progress': 0.45, 'state': 'downloading', 'save_path': '/downloads/PT', 'tags': '', 'category': ''},
    ]
    conn = Connection(
        qb_enabled=True, qb_url='http://127.0.0.1:8080',
        transmission_enabled=True, transmission_url='http://127.0.0.1:9091/transmission/rpc',
    )
    rules = [TransferPathRule(mode='replace', source_prefix='/downloads', target_prefix='/data')]

    fake_qb_holder = {}
    fake_tr_holder = {}

    def make_qb(c):
        inst = _FakeQB(
            c, qb_tasks,
            trackers={h_ok: ['https://extra.tracker/announce']},
            # Empty announce inside .torrent triggers missing-tracker fallback patch
            raw_torrents={h_ok: _make_bencode_torrent('Movie.OK', '')},
        )
        fake_qb_holder['qb'] = inst
        return inst

    def make_tr(c):
        inst = _FakeTR(
            c,
            existing_hashes=[h_exists],
            verify_outcomes={
                h_ok: {'percent_done': 1.0, 'error': 0, 'error_string': ''},
                h_fail: {'percent_done': 0.0, 'error': 0, 'error_string': ''},
            },
        )
        fake_tr_holder['tr'] = inst
        return inst

    prev = transfer.preview_transfer(
        connection=conn, source_id='qb', target_id='transmission',
        path_rules=rules, qb_factory=make_qb, tr_factory=make_tr,
    )
    assert prev['counts'] == {'total': 4, 'ready': 2, 'skip_exists': 1, 'skip_incomplete': 1, 'skip_transferred': 0, 'skip_dead': 0, 'in_tr_total': 1}
    ready_paths = {i['hash']: i['target_path'] for i in prev['items'] if i['status'] == 'ready'}
    assert ready_paths[h_ok] == '/data/PT'

    ledger = {}
    report = transfer.execute_transfer(
        connection=conn, source_id='qb', target_id='transmission',
        hashes=[h_ok, h_fail], path_rules=rules, switch_mode='pause_source',
        sync_tags=True, sync_category_as_label=True, extra_label='from-qb',
        verify_concurrency=2, skip_transferred=True,
        qb_factory=make_qb, tr_factory=make_tr,
        ledger=ledger, save_ledger=lambda d: None,
        progress=lambda d, t, m: None, poll_interval=0.0,
    )
    assert report['summary']['ok'] == 1
    assert report['summary']['verify_failed'] == 1
    assert report['failed_tr_hashes'] == [h_fail]

    qb_inst = fake_qb_holder['qb']
    tr_inst = fake_tr_holder['tr']
    # Both added paused=True with mapped save_path
    assert all(x['paused'] is True for x in tr_inst.added)
    assert all(x['save_path'] == '/data/PT' for x in tr_inst.added)
    assert tr_inst.added[0]['tags'] == ['hdhome', '4k', 'movies', 'from-qb']
    # Missing tracker patched
    assert tr_inst.added_trackers == [([h_ok], ['https://extra.tracker/announce'])]
    # 100% gate: only h_ok paused in qB and started in TR; h_fail untouched in qB and NOT started in TR!
    assert qb_inst.paused == [h_ok]
    assert qb_inst.deleted == []
    assert tr_inst.started == [h_ok]
    assert transfer.ledger_key('qb', 'transmission', h_ok) in ledger

    # Cleanup failed TR task (never deletes local data)
    cleaned = transfer.cleanup_failed_tr(connection=conn, report=report, hashes=[h_fail], tr_factory=lambda conn: tr_inst)
    assert cleaned == tr_inst.deleted == [h_fail]


def test_server_notifications_and_transfer_routes(tmp_path, monkeypatch):
    monkeypatch.setenv('QBCLEAN_DATA', str(tmp_path))
    import qbclean.server as server
    server = importlib.reload(server)
    _FakeHttpClient.sent.clear()
    server.state.notifier = notifier.Notifier(client_factory=_FakeHttpClient)

    with TestClient(server.app) as client:
        headers = {'X-Local-Token': server.state.token}

        # 1. Save Bark settings and test delivery
        r = client.post('/api/notifications', headers=headers, json={
            'bark_enabled': True,
            'bark_url': 'https://api.day.app/SecretTestKey888',
            'bark_group': 'SeedHarbor',
            'notify_transfer_done': True,
        })
        assert r.status_code == 200
        body = r.json()
        assert body['settings']['has_bark_url'] is True
        assert 'SecretTestKey888' not in body['settings']['bark_url_masked']

        r_test = client.post('/api/notifications/test', headers=headers, json={})
        assert r_test.status_code == 200
        assert len(_FakeHttpClient.sent) == 1

        # 2. Configure qB + TR and run preview + execute via HTTP API
        server.state.connection = Connection(
            qb_enabled=True, qb_url='http://127.0.0.1:8080',
            transmission_enabled=True, transmission_url='http://127.0.0.1:9091/transmission/rpc',
        )
        h_one = 'e' * 40
        monkeypatch.setattr(server, 'QBClient', lambda c: _FakeQB(c, [
            {'hash': h_one, 'name': 'Demo.Movie', 'size': 5000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl', 'tags': 'pt', 'category': ''}
        ]))
        monkeypatch.setattr(server, 'TransmissionClient', lambda c: _FakeTR(c))
        monkeypatch.setattr(transfer, 'STOP_GRACE_SEC', 0.0)

        ep = client.get('/api/transfer/endpoints', headers=headers)
        assert ep.status_code == 200
        assert len(ep.json()['sources']) == 1
        assert len(ep.json()['targets']) == 1

        prev = client.post('/api/transfer/preview', headers=headers, json={
            'source_id': 'qb', 'target_id': 'transmission',
            'path_rules': [{'mode': 'replace', 'source_prefix': '/dl', 'target_prefix': '/tr'}],
        })
        assert prev.status_code == 200
        assert prev.json()['counts']['ready'] == 1

        ex = client.post('/api/transfer/execute', headers=headers, json={
            'source_id': 'qb', 'target_id': 'transmission', 'hashes': [h_one],
            'path_rules': [{'mode': 'replace', 'source_prefix': '/dl', 'target_prefix': '/tr'}],
            'switch_mode': 'pause_source',
        })
        assert ex.status_code == 200

        # Wait briefly for background job to finish
        for _ in range(40):
            j = client.get('/api/job', headers=headers).json()
            if j and j.get('status') != 'running':
                break
            time.sleep(0.05)
        assert j['status'] == 'done'
        assert server.state.transfer_report['summary']['ok'] == 1
        # Wait briefly for async Bark dispatch
        for _ in range(20):
            if len(_FakeHttpClient.sent) >= 2:
                break
            time.sleep(0.05)
        assert len(_FakeHttpClient.sent) >= 2
        assert '转种' in _FakeHttpClient.sent[-1][1]['title']

        # 3. Unified job cancellation works on any running background job
        started_flag = []
        def long_work(progress):
            started_flag.append(True)
            for i in range(1, 50):
                progress(i, 50, f'步骤 {i}')
                time.sleep(0.02)

        server.start_job('模拟长任务', long_work, kind='disk')
        for _ in range(30):
            if started_flag:
                break
            time.sleep(0.01)
        rc = client.post('/api/job/cancel', headers=headers)
        assert rc.status_code == 200
        for _ in range(40):
            j2 = client.get('/api/job', headers=headers).json()
            if j2 and j2.get('status') != 'running':
                break
            time.sleep(0.02)
        assert j2['status'] == 'cancelled'


def test_transfer_strict_per_item_stop_grace(monkeypatch):
    """Fix 1: force_wait=True sleeps until min(ready_at) and NEVER bypasses ready_at for later items."""
    h1 = '1' * 40
    h2 = '2' * 40
    clock = {'t': 100.0}
    events = []

    def fake_time():
        return clock['t']

    def fake_sleep(sec):
        clock['t'] += float(sec)

    monkeypatch.setattr(transfer.time, 'time', fake_time)
    monkeypatch.setattr(transfer.time, 'sleep', fake_sleep)

    qb_tasks = [
        {'hash': h1, 'name': 'Movie.1', 'size': 1000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl'},
        {'hash': h2, 'name': 'Movie.2', 'size': 2000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl'},
    ]
    conn = Connection(
        qb_enabled=True, qb_url='http://127.0.0.1:8080',
        transmission_enabled=True, transmission_url='http://127.0.0.1:9091/transmission/rpc',
    )

    class _ClockQB(_FakeQB):
        def pause_tasks(self, hashes):
            events.append(('pause', list(hashes), round(clock['t'], 2)))
            super().pause_tasks(hashes)

        def delete_tasks(self, hashes):
            events.append(('delete', list(hashes), round(clock['t'], 2)))
            super().delete_tasks(hashes)

    class _StaggeredTR(_FakeTR):
        def torrent_verify_states(self, hashes):
            out = {}
            for ident in hashes:
                h = TransmissionClient.raw_hash(ident)
                self._polls[h] = self._polls.get(h, 0) + 1
                # h1 finishes on poll 1 (t=101.0), h2 finishes on poll 3 (t=103.0)
                done_poll = 1 if h == h1 else 3
                if self._polls[h] < done_poll:
                    out[h] = {'hash_string': h, 'status': transfer.TR_STATUS_CHECK, 'percent_done': 0.5, 'recheck_progress': 0.5, 'error': 0, 'error_string': ''}
                else:
                    out[h] = {'id': self.ids[h], 'hash_string': h, 'status': transfer.TR_STATUS_STOPPED, 'recheck_progress': 1.0, 'percent_done': 1.0, 'left_until_done': 0, 'error': 0, 'error_string': '', 'added_date': 123, 'download_dir': self.paths[h]}
            return out

        def start_torrents(self, hashes):
            events.append(('start', [raw for raw, ident in self.ids.items() if ident in hashes], round(clock['t'], 2)))
            super().start_torrents(hashes)

    report = transfer.execute_transfer(
        connection=conn, source_id='qb', target_id='transmission',
        hashes=[h1, h2], path_rules=[], switch_mode='delete_source',
        sync_tags=False, sync_category_as_label=False, extra_label='',
        verify_concurrency=2, skip_transferred=False,
        qb_factory=lambda c: _ClockQB(c, qb_tasks),
        tr_factory=lambda c: _StaggeredTR(c),
        ledger={}, save_ledger=lambda d: None,
        progress=lambda d, t, m: None,
        poll_interval=1.0, stop_grace_sec=5.0,
    )
    assert report['summary']['ok'] == 2
    # h1 paused at 101.0 -> ready at 106.0; h2 paused at 103.0 -> ready at 108.0.
    # Neither may be deleted/started before its own ready_at!
    pause_times = {h: t for kind, hs, t in events if kind == 'pause' for h in hs}
    delete_times = {h: t for kind, hs, t in events if kind == 'delete' for h in hs}
    start_times = {h: t for kind, hs, t in events if kind == 'start' for h in hs}
    assert delete_times[h1] - pause_times[h1] >= 5.0
    assert delete_times[h2] - pause_times[h2] >= 5.0
    assert start_times[h1] == 106.0
    assert start_times[h2] == 108.0


def test_transfer_batched_delete_and_start_with_fallback():
    """Fix 2: Batched qb.delete_tasks + tr.start_torrents in both modes, plus per-item fallback on error."""
    h1 = '3' * 40
    h2 = '4' * 40
    qb_tasks = [
        {'hash': h1, 'name': 'Batch.1', 'size': 1000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl'},
        {'hash': h2, 'name': 'Batch.2', 'size': 2000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl'},
    ]
    conn = Connection(
        qb_enabled=True, qb_url='http://127.0.0.1:8080',
        transmission_enabled=True, transmission_url='http://127.0.0.1:9091/transmission/rpc',
    )

    # 2a. delete_source happy path: 1 batched delete_tasks call + 1 batched start_torrents call
    delete_calls = []
    start_calls = []

    class _BatchQB(_FakeQB):
        def delete_tasks(self, hashes):
            delete_calls.append(list(hashes))
            super().delete_tasks(hashes)

    class _BatchTR(_FakeTR):
        def start_torrents(self, hashes):
            start_calls.append(list(hashes))
            super().start_torrents(hashes)

    rep1 = transfer.execute_transfer(
        connection=conn, source_id='qb', target_id='transmission',
        hashes=[h1, h2], path_rules=[], switch_mode='delete_source',
        sync_tags=False, sync_category_as_label=False, extra_label='',
        verify_concurrency=2, skip_transferred=False,
        qb_factory=lambda c: _BatchQB(c, qb_tasks),
        tr_factory=lambda c: _BatchTR(c),
        ledger={}, save_ledger=lambda d: None,
        progress=lambda d, t, m: None, poll_interval=0.0,
    )
    assert rep1['summary']['ok'] == 2
    assert delete_calls == [[h1, h2]]
    assert start_calls == [[12, 13]]

    # 2b. pause_source happy path: 0 delete_tasks calls + 1 batched start_torrents call
    delete_calls.clear()
    start_calls.clear()
    rep2 = transfer.execute_transfer(
        connection=conn, source_id='qb', target_id='transmission',
        hashes=[h1, h2], path_rules=[], switch_mode='pause_source',
        sync_tags=False, sync_category_as_label=False, extra_label='',
        verify_concurrency=2, skip_transferred=False,
        qb_factory=lambda c: _BatchQB(c, qb_tasks),
        tr_factory=lambda c: _BatchTR(c),
        ledger={}, save_ledger=lambda d: None,
        progress=lambda d, t, m: None, poll_interval=0.0,
    )
    assert rep2['summary']['ok'] == 2
    assert delete_calls == []
    assert start_calls == [[12, 13]]
    assert rep2['paused_source_hashes'] == [h1, h2]

    # 2c. delete_source partial failure: batch qb.delete_tasks fails -> per-item fallback isolates h2
    delete_calls.clear()
    start_calls.clear()

    class _PartialFailQB(_FakeQB):
        def delete_tasks(self, hashes):
            delete_calls.append(list(hashes))
            if len(hashes) > 1:
                raise transfer.BatchRejected('request too large')
            if h2 in hashes:
                raise RuntimeError('qb delete boom on h2')
            super().delete_tasks(hashes)

    rep3 = transfer.execute_transfer(
        connection=conn, source_id='qb', target_id='transmission',
        hashes=[h1, h2], path_rules=[], switch_mode='delete_source',
        sync_tags=False, sync_category_as_label=False, extra_label='',
        verify_concurrency=2, skip_transferred=False,
        qb_factory=lambda c: _PartialFailQB(c, qb_tasks),
        tr_factory=lambda c: _BatchTR(c),
        ledger={}, save_ledger=lambda d: None,
        progress=lambda d, t, m: None, poll_interval=0.0,
    )
    assert rep3['summary']['ok'] == 1
    assert rep3['summary']['error'] == 1
    assert delete_calls == [[h1, h2], [h1], [h2]]
    assert start_calls == [[12, 13]]
    assert rep3['pending_source_hashes'] == [h2]


@pytest.fixture
def handover():
    ident = 'a' * 40
    conn = Connection(qb_url='http://qb.invalid', transmission_url='http://tr.invalid')
    task = dict(hash=ident, name='Demo', progress=1, state='uploading', save_path='/demo', added_on=100)
    source = _FakeQB(conn, [task])
    target = _FakeTR(conn)
    cancel = Event()
    reports = []

    def run(**overrides):
        options = dict(connection=conn, source_id='qb', target_id='transmission', hashes=[ident],
                       path_rules=[], switch_mode='delete_source', sync_tags=False, sync_category_as_label=False,
                       extra_label='', verify_concurrency=1, skip_transferred=False, qb_factory=lambda conn: source,
                       tr_factory=lambda conn: target, ledger={}, save_ledger=lambda ledger: None, progress=lambda *args: None,
                       cancel_event=cancel, poll_interval=0, on_report=reports.append)
        return transfer.execute_transfer(**{**options, **overrides})

    return run, source, target, cancel, ident, reports


@pytest.mark.parametrize('fields', [dict(percent_done=0.99995), dict(left_until_done=1), dict(left_until_done=None)])
def test_incomplete_verification_never_switches(handover, fields):
    run, source, target, _, ident, _ = handover
    target.outcomes[ident] = {'percent_done': 1, 'error': 0, **fields}
    assert run()['summary']['verify_failed'] == 1
    assert not source.paused and not source.deleted and not target.started


@pytest.mark.parametrize('fields', [dict(progress=0.99995), dict(amount_left=1), dict(state='missingFiles'),
                                    dict(state='error'), dict(state='unknown')])
def test_incomplete_source_is_skipped(handover, fields):
    run, source, target, *_ = handover
    source._tasks[0].update(fields)
    assert run()['summary']['skip'] == 1
    assert not target.added and not source.paused


@pytest.mark.parametrize('value', ['missing', None, False, '0', -1, 0.1])
def test_source_needs_explicit_zero_bytes_in_preview_and_execution(handover, value):
    run, source, target, *_ = handover
    if value == 'missing':
        source._tasks[0].pop('amount_left')
    else:
        source._tasks[0]['amount_left'] = value
    preview = transfer.preview_transfer(connection=source.conn, source_id='qb', target_id='transmission',
                                        path_rules=[], qb_factory=lambda conn: source, tr_factory=lambda conn: target)
    assert preview['counts']['skip_incomplete'] == 1
    assert run()['summary']['skip'] == 1 and not target.added


@pytest.mark.parametrize('outcome', ['ignored', 'delayed', 'unavailable', 'lost_reply'])
def test_source_removal_needs_observed_absence(handover, outcome):
    run, source, _, _, ident, _ = handover
    original = source.infos
    attempts, reads, ledger = [], [], {}

    def remove(hashes):
        attempts.append(list(hashes))
        if outcome == 'lost_reply':
            source.deleted.extend(hashes)
            raise TimeoutError()

    def infos():
        if attempts:
            reads.append(True)
            if outcome == 'unavailable':
                raise TimeoutError()
            if outcome == 'delayed' and len(reads) == 2:
                source.deleted.append(ident)
        return original()

    source.delete_tasks, source.infos = remove, infos
    report = run(ledger=ledger)
    success = outcome in ('delayed', 'lost_reply')
    assert attempts == [[ident]] and bool(ledger) == success
    assert report['summary']['ok'] == int(success)
    assert report['pending_source_hashes'] == ([] if success else [ident])


def test_partial_batch_timeout_does_not_replay_or_remove_stale_target(handover):
    run, source, target, _, first, _ = handover
    second = 'b' * 40
    source._tasks.append(dict(source._tasks[0], hash=second))
    calls = []

    def partial(hashes):
        calls.append(list(hashes))
        source.deleted.append(hashes[0])
        if len(hashes) == 2:
            target.started.remove(second)
            raise TimeoutError()

    source.delete_tasks = partial
    report = run(hashes=[first, second], verify_concurrency=2)
    assert calls == [[first, second]] and source.deleted == [first]
    assert report['summary']['ok'] == 1 and report['pending_source_hashes'] == [second]


def test_cancel_after_add_records_pending_target(handover):
    run, source, target, cancel, ident, reports = handover
    original = target.add_torrents

    def interrupt(**kwargs):
        result = original(**kwargs)
        cancel.set()
        return result

    target.add_torrents = interrupt
    report = run()
    assert report['cancelled'] and not source.paused and not target.verified
    assert reports[-1]['pending_target_hashes'] == [ident]
    assert report['items'][0]['status'] == 'pending' and not report['failed_tr_hashes']


def test_lost_target_add_reply_is_not_replayed(handover):
    run, source, target, _, ident, _ = handover
    checkpoints = []
    add = target.add_torrents

    def lose_reply(**kwargs):
        assert checkpoints[-1]['pending_target_hashes'] == [ident]
        add(**kwargs)
        raise TimeoutError('mock lost add reply')

    target.add_torrents = lose_reply
    report = run(checkpoint=checkpoints.append)
    assert report['state'] == 'pending_review' and report['pending_target_hashes'] == [ident]
    assert not source.paused and not source.deleted and not target.verified
    assert run()['summary']['skip'] == 1
    assert len(target.added) == 1


def test_checkpoint_write_failure_blocks_target_add(handover):
    run, source, target, _, _, _ = handover

    def unavailable(report):
        if report['pending_target_hashes']:
            raise OSError('mock disk full')

    report = run(checkpoint=unavailable)
    assert report['state'] == 'pending_review'
    assert not target.added and not source.paused and not source.deleted


def test_duplicate_add_never_claims_existing_target(handover):
    run, source, target, *_ = handover
    target.add_torrents = lambda **kwargs: {'added': 0, 'added_hashes': []}
    report = run()
    assert not target.verified and not source.paused and not report['failed_tr_hashes']
    assert not report['summary']['ok']


@pytest.mark.parametrize('stage', ['timeout', 'target_id_changed', 'source_replaced'])
def test_transfer_rejects_replacement_before_write(handover, stage):
    run, source, target, _, ident, _ = handover
    if stage == 'timeout':
        target.torrent_verify_states = lambda hashes: {ident: dict(
            id=13, hash_string=ident, status=transfer.TR_STATUS_CHECK, percent_done=.5,
            left_until_done=10, recheck_progress=.1, error=0, added_date=124, download_dir='/demo')}
        report = run(stall_timeout=-1)
        assert report['pending_target_hashes'] == [ident]
        assert not report['failed_tr_hashes']
    elif stage == 'target_id_changed':
        target.outcomes[ident] = dict(percent_done=.5, left_until_done=10)
        report = run()
        rows = target.torrent_rows
        target.torrent_rows = lambda *args: [dict(row, id=13) for row in rows(*args)]
        removed = transfer.cleanup_failed_tr(connection=source.conn, report=report, hashes=[ident],
                                              tr_factory=lambda conn: target)
        assert not removed and not target.deleted
    else:
        states = target.torrent_verify_states

        def replace_source(hashes):
            source._tasks[0]['added_on'] += 1
            return states(hashes)

        target.torrent_verify_states = replace_source
        report = run(switch_mode='pause_source')
        assert not report['summary']['ok'] and not target.started
        assert report['pending_target_hashes'] == [ident]
    assert not source.paused and not source.deleted


@pytest.mark.parametrize('changed', ['target', 'source'])
def test_transfer_checks_both_tasks_again_after_pausing(handover, changed):
    run, source, target, _, ident, _ = handover
    pause = source.pause_tasks

    def change_after_pause(hashes):
        pause(hashes)
        if changed == 'target':
            target.ids[ident] += 1
        else:
            source._tasks[0]['state'] = 'uploading'

    source.pause_tasks = change_after_pause
    target.start_torrents = lambda *args: pytest.fail('a changed task must not be started')
    report = run()
    assert not source.deleted and not report['summary']['ok']
    assert report['pending_source_hashes'] == [ident]


def test_lost_disable_reply_restores_session(handover):
    run, _, target, *_ = handover
    target.session = {'incomplete_dir_enabled': True}
    settings = dict(target.session)

    def rpc(method, params=None):
        if method == 'session-get':
            return dict(settings)
        enabled = params['incomplete-dir-enabled']
        settings['incomplete_dir_enabled'] = enabled
        if not enabled:
            raise TimeoutError()

    target.rpc = rpc
    report = run()
    assert settings['incomplete_dir_enabled'] and not report['recovery_errors']


def test_cancel_during_connection_does_not_touch_session(handover):
    run, source, target, cancel, _, reports = handover
    writes = []
    target.session = {'incomplete_dir_enabled': True}
    target.login = cancel.set
    target.rpc = lambda method, params: writes.append(method)
    assert run()['cancelled'] and reports[-1]['cancelled']
    assert not writes and not target.added and not source.paused


@pytest.mark.parametrize('stage', ['verify', 'pause', 'start', 'confirm'])
def test_cancel_blocks_next_mutation(handover, stage):
    run, source, target, cancel, ident, _ = handover
    owner, method = {'verify': (target, 'torrent_verify_states'), 'pause': (source, 'pause_tasks'),
                     'start': (target, 'start_torrents'), 'confirm': (target, 'torrent_rows')}[stage]
    original = getattr(owner, method)

    def interrupt(*args, **kwargs):
        result = original(*args, **kwargs)
        if stage != 'confirm' or target.started:
            cancel.set()
        return result

    setattr(owner, method, interrupt)
    report = run()
    assert report['cancelled'] and not source.deleted and not report['summary']['ok']
    assert source.paused == ([] if stage == 'verify' else [ident])
    assert target.started == ([ident] if stage in ('start', 'confirm') else [])
    assert report['pending_source_hashes'] == source.paused


@pytest.mark.parametrize('failure', ['start', 'stopped', 'missing', 'checking', 'queued', 'remaining', 'local_error', 'replaced', 'delayed'])
def test_handover_before_removal(handover, failure):
    run, source, target, _, ident, _ = handover
    original = target.torrent_rows
    observed = []

    def rows(fields, hashes=None):
        if hashes is None:
            return original(fields)
        assert not source.deleted and 'leftUntilDone' in fields
        if not target.started:
            return original(fields, hashes)
        observed.append(True)
        if failure == 'missing':
            return []
        status = {'stopped': 0, 'checking': 2, 'queued': 5, 'delayed': 0 if len(observed) == 1 else 6}.get(failure, 6)
        return [dict(id=13 if failure == 'replaced' else 12, hash_string=ident, status=status, percent_done=1,
                     left_until_done=int(failure == 'remaining'), error=3 if failure == 'local_error' else 0,
                     added_date=123, download_dir='/demo')]

    def fail_start(hashes):
        raise RuntimeError('not started')

    target.torrent_rows = rows
    if failure == 'start':
        target.start_torrents = fail_start
    report = run()
    if failure == 'delayed':
        assert len(observed) == 2 and source.deleted == [ident] and report['summary']['ok'] == 1
    else:
        assert not source.deleted and report['pending_source_hashes'] == [ident]
        assert report['summary']['error'] == 1 and not report['summary']['ok']


def test_transfer_ledger_failure_restores_settings_reports_and_closes(handover):
    run, source, target, _, ident, reports = handover
    events = []
    target.session = {'incomplete_dir_enabled': True}
    target.rpc = lambda method, params: events.append(params['incomplete-dir-enabled'])
    source.close = lambda: events.append('qb')
    target.close = lambda: events.append('tr')

    def fail_save(ledger):
        raise OSError('mock disk full')

    with pytest.raises(OSError, match='mock disk full'):
        run(save_ledger=fail_save)
    assert events == [False, True, 'qb', 'tr']
    assert reports[-1]['summary']['ok'] == 1 and source.deleted == [ident]


def test_verify_only_remains_paused(handover):
    run, source, target, *_ = handover
    assert run(switch_mode='verify_only')['summary']['ok'] == 1
    assert not source.paused and not source.deleted and not target.started


@pytest.fixture
def manual_cleanup(tmp_path, monkeypatch, handover):
    monkeypatch.setenv('QBCLEAN_DATA', str(tmp_path))
    from qbclean import server
    importlib.reload(server)
    _, source, target, _, ident, _ = handover
    server.state.connection = source.conn
    monkeypatch.setattr(server, 'QBClient', lambda conn: source)
    monkeypatch.setattr(server, 'TransmissionClient', lambda conn: target)
    execute = transfer.execute_transfer
    monkeypatch.setattr(transfer, 'execute_transfer', lambda **kwargs: execute(**kwargs, poll_interval=0))
    with TestClient(server.app) as client:
        def post(path, **params):
            return client.post('/api/transfer/' + path, headers={'X-Local-Token': server.state.token}, json=params)

        def start():
            assert post('execute', hashes=[ident], switch_mode='pause_source').status_code == 200
            for attempt in range(200):
                if server.state.job['status'] != 'running':
                    break
                time.sleep(.01)
            assert server.state.job['status'] == 'done'
            return server.state.transfer_report.get('report_id', 'old-report')

        yield server, source, target, ident, start, post


@pytest.mark.parametrize('case', ['missing', 'running', 'readded', 'target_readded', 'target_moved', 'offline', 'foreign', 'rerouted', 'stale', 'legacy', 'ignored', 'ok'])
def test_manual_source_cleanup_requires_live_pair_and_current_report(manual_cleanup, case):
    server, source, target, ident, start, post = manual_cleanup
    report_id = start()
    request = dict(hashes=[ident], report_id=report_id, source_id='qb', target_id='transmission')
    if case == 'missing':
        target.deleted.append(ident)
    elif case == 'running':
        source._tasks[0]['state'] = 'uploading'
    elif case == 'readded':
        source._tasks[0]['added_on'] += 1
    elif case in ('target_readded', 'target_moved'):
        rows = target.torrent_rows
        changed = {'added_date': 124} if case == 'target_readded' else {'download_dir': '/other'}
        target.torrent_rows = lambda *args: [dict(row, **changed) for row in rows(*args)]
    elif case == 'offline':
        def offline(*args):
            raise TimeoutError()
        target.torrent_rows = offline
    elif case == 'foreign':
        request['hashes'].append('b' * 40)
    elif case == 'rerouted':
        server.state.connection.transmission_url = 'http://other.invalid'
    elif case == 'stale':
        request['report_id'] = 'stale'
    elif case == 'legacy':
        server.state.transfer_report.pop('schema_version')
    elif case == 'ignored':
        source.delete_tasks = lambda hashes: None
    response = post('cleanup-source', **request)
    if case == 'ok':
        assert response.status_code == 200 and response.json()['removed'] == 1
        assert source.deleted == [ident] and not server.state.transfer_report['paused_source_hashes']
        assert post('cleanup-source', **request).status_code == 409
    else:
        assert response.status_code == 409 and not source.deleted
        assert server.state.transfer_report['paused_source_hashes'] == [ident]


@pytest.mark.parametrize('case', ['foreign', 'stale', 'recovered', 'replaced', 'ok'])
def test_manual_failed_cleanup_only_removes_owned_failures(manual_cleanup, case):
    server, _, target, ident, start, post = manual_cleanup
    target.outcomes[ident] = dict(percent_done=.2, error=0, left_until_done=10)
    request = dict(hashes=[ident], report_id=start())
    if case == 'foreign':
        request['hashes'] = ['b' * 40]
    elif case == 'stale':
        request['report_id'] = 'old-report'
    elif case == 'recovered':
        target.started.append(ident)
    elif case == 'replaced':
        rows = target.torrent_rows
        target.torrent_rows = lambda *args: [dict(row, added_date=124) for row in rows(*args)]
    response = post('cleanup-failed', **request)
    assert response.status_code == (200 if case == 'ok' else 409)
    assert target.deleted == ([ident] if case == 'ok' else [])
    if case == 'ok':
        assert not server.state.transfer_report['failed_tr_hashes']
        assert post('cleanup-failed', **request).status_code == 409


def test_reconcile_checks_live_pair_without_writes(manual_cleanup, monkeypatch):
    server, source, target, ident, start, post = manual_cleanup
    report_id = start()
    saved = (server.DATA / 'transfer-last-report.json').read_bytes()
    source.pause_tasks = source.delete_tasks = target.start_torrents = target.delete_tasks = (
        lambda *args: pytest.fail('read-only reconciliation must not mutate downloaders'))
    response = post('reconcile', report_id=report_id)
    assert response.status_code == 200
    item, = response.json()['items']
    assert item['hash'] == ident and item['report_status'] == 'ok'
    assert item['source_ready'] and item['target_ready'] and item['safe_actions'] == ['cleanup_source']
    rows = target.torrent_rows
    monkeypatch.setattr(target, 'torrent_rows', lambda *args: [dict(row, download_dir='/other') for row in rows(*args)])
    item, = post('reconcile', report_id=report_id).json()['items']
    assert not item['target_owned'] and not item['safe_actions']
    assert post('reconcile', report_id=report_id, hashes=['b' * 40]).status_code == 409
    assert post('reconcile', report_id='different').status_code == 409
    assert (server.DATA / 'transfer-last-report.json').read_bytes() == saved
    audit, = server.state.transfer_audit
    assert audit['tasks'] == {ident: 'ok'} and audit['event'] == 'transfer_finished'
    assert 'name' not in audit and 'source_path' not in audit and 'target_path' not in audit


def test_report_without_target_id_supports_read_only_reconciliation(manual_cleanup):
    server, source, _, ident, start, post = manual_cleanup
    report_id = start()
    server.state.transfer_report.pop('target_ids')
    response = post('reconcile', report_id=report_id)
    assert response.status_code == 200
    item, = response.json()['items']
    assert item['target_present'] and not item['target_owned'] and not item['safe_actions']
    assert post('cleanup-source', hashes=[ident], report_id=report_id).status_code == 409
    assert not source.deleted


def test_restart_loads_active_checkpoint_without_overwriting_last_complete(manual_cleanup, monkeypatch):
    server, source, target, ident, start, post = manual_cleanup
    report_id = start()
    final = server.state.transfer_report
    assert server.State().transfer_report == final
    report_path = server.DATA / 'transfer-last-report.json'
    saved = report_path.read_bytes()
    checkpoint = {**final, 'report_id': 'interrupted-demo', 'state': 'running', 'finished_at': None,
                  'pending_source_hashes': [ident]}
    server.save('transfer-checkpoint.json', checkpoint, durable=True)
    restarted = server.State()
    restarted.connection = source.conn
    monkeypatch.setattr(server, 'state', restarted)
    recovered = restarted.transfer_report
    assert recovered['report_id'] != report_id and recovered['state'] == 'pending_review'
    assert recovered['interrupted'] and recovered['finished_at'] is None
    with TestClient(server.app):
        item, = post('reconcile', report_id=recovered['report_id']).json()['items']
        assert item['source_ready'] and item['target_ready'] and not item['safe_actions']
        assert post('cleanup-source', report_id=recovered['report_id'], hashes=[ident]).status_code == 409
    assert not source.deleted and not target.deleted and report_path.read_bytes() == saved


@pytest.mark.parametrize('failed_file', ['transfer-last-report.json', 'transfer-history.json', 'transfer-audit.json'])
def test_final_persistence_failure_remains_reconcilable(manual_cleanup, monkeypatch, failed_file):
    from pathlib import Path

    server, source, target, ident, start, post = manual_cleanup
    start()
    previous = (server.DATA / 'transfer-last-report.json').read_bytes()
    completed = dict(server.state.transfer_report)
    executions = []

    def finish(**kwargs):
        executions.append(ident)
        kwargs['checkpoint'](completed)
        kwargs['on_report'](completed)
        return dict(completed)

    replace = Path.replace

    def unavailable(path, destination):
        if Path(destination).name == failed_file:
            raise OSError('mock disk full')
        return replace(path, destination)

    monkeypatch.setattr(transfer, 'execute_transfer', finish)
    monkeypatch.setattr(Path, 'replace', unavailable)
    assert post('execute', hashes=[ident], switch_mode='pause_source').status_code == 200
    for _ in range(200):
        if server.state.job['status'] != 'running':
            break
        time.sleep(.01)

    report = server.state.transfer_report
    assert server.state.job['status'] == 'error'
    assert report['state'] == 'pending_review' and report['interrupted']
    assert report['summary']['ok'] == 1 and report['recovery_errors']
    assert executions == [ident] and len(target.added) == 1 and source.paused == [ident]
    assert not source.deleted and not target.deleted and server.state.transfer_cancel is None
    item, = post('reconcile', report_id=report['report_id']).json()['items']
    assert item['source_ready'] and item['target_ready'] and not item['safe_actions']
    assert post('cleanup-source', report_id=report['report_id'], hashes=[ident]).status_code == 409
    restored = server.State().transfer_report
    assert restored['report_id'] == report['report_id'] and restored['state'] == 'pending_review'
    assert restored['summary']['ok'] == 1 and restored['recovery_errors']
    assert not list(server.DATA.glob('transfer-*.tmp'))
    if failed_file == 'transfer-last-report.json':
        assert (server.DATA / failed_file).read_bytes() == previous
    history_ids = [entry['report_id'] for entry in server.state.transfer_history]
    assert len(history_ids) == len(set(history_ids))


def test_transfer_partial_history_persisted_on_crash(tmp_path, monkeypatch):
    """Fix 3: Mid-run crash after >=1 ok item still persists transfer-last-report.json and transfer-history.json."""
    monkeypatch.setenv('QBCLEAN_DATA', str(tmp_path))
    import qbclean.server as server
    server = importlib.reload(server)
    _FakeHttpClient.sent.clear()
    server.state.notifier = notifier.Notifier(client_factory=_FakeHttpClient)

    h1 = '5' * 40
    h2 = '6' * 40

    class _CrashingTR(_FakeTR):
        def __init__(self, conn):
            super().__init__(conn)
            self._verify_calls = 0

        def torrent_verify_states(self, hashes):
            self._verify_calls += 1
            if self._verify_calls >= 3:
                raise RuntimeError('simulated TR RPC disconnect mid-run')
            return super().torrent_verify_states(hashes)

    with TestClient(server.app) as client:
        headers = {'X-Local-Token': server.state.token}
        server.state.connection = Connection(
            qb_enabled=True, qb_url='http://127.0.0.1:8080',
            transmission_enabled=True, transmission_url='http://127.0.0.1:9091/transmission/rpc',
        )
        monkeypatch.setattr(server, 'QBClient', lambda c: _FakeQB(c, [
            {'hash': h1, 'name': 'OK.First', 'size': 1000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl', 'tags': '', 'category': ''},
            {'hash': h2, 'name': 'Crash.Second', 'size': 2000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl', 'tags': '', 'category': ''},
        ]))
        monkeypatch.setattr(server, 'TransmissionClient', lambda c: _CrashingTR(c))
        monkeypatch.setattr(transfer, 'STOP_GRACE_SEC', 0.0)

        ex = client.post('/api/transfer/execute', headers=headers, json={
            'source_id': 'qb', 'target_id': 'transmission', 'hashes': [h1, h2],
            'switch_mode': 'pause_source', 'verify_concurrency': 1,
        })
        assert ex.status_code == 200

        for _ in range(60):
            j = client.get('/api/job', headers=headers).json()
            if j and j.get('status') != 'running':
                break
            time.sleep(0.05)

        assert j['status'] == 'error'
        assert (tmp_path / 'transfer-last-report.json').exists()
        assert (tmp_path / 'transfer-history.json').exists()
        assert server.state.transfer_report['summary']['ok'] == 1
        assert len(server.state.transfer_history) == 1
        assert server.state.transfer_history[0]['summary']['ok'] == 1


def test_transfer_preview_last_activity_and_skip_dead():
    """Fix 4: Preview exposes last_activity: int and marks dead torrents as skip_dead when skip_dead=True."""
    h_ok = '7' * 40
    h_dead_task = '8' * 40
    h_dead_torrent = '9' * 40
    h_fallback_ts = 'a' * 39 + '1'

    qb_tasks = [
        {'hash': h_ok, 'name': 'Alive.Movie', 'size': 1000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl', 'last_activity': 1700000100},
        {'hash': h_dead_task, 'name': 'Dead.Unregistered', 'size': 2000, 'progress': 1.0, 'state': 'stalledUP', 'save_path': '/dl', 'completion_on': 1700000200},
        {'hash': h_dead_torrent, 'name': 'Dead.Banned', 'size': 3000, 'progress': 1.0, 'state': 'stalledUP', 'save_path': '/dl', 'added_on': 1700000300},
        {'hash': h_fallback_ts, 'name': 'NoTs.Movie', 'size': 4000, 'progress': 1.0, 'state': 'uploading', 'save_path': '/dl', 'added_on': 0},
    ]
    data_view = {
        'tasks': [
            {'hash': h_dead_task, 'anomalies': [{'type': 'removed', 'message': 'Unregistered torrent', 'label': '站点返回种子不存在'}]},
        ],
        'torrents': [
            {'hash': h_dead_torrent, 'tracker_msg': 'Torrent has been banned from tracker'},
        ],
    }
    conn = Connection(
        qb_enabled=True, qb_url='http://127.0.0.1:8080',
        transmission_enabled=True, transmission_url='http://127.0.0.1:9091/transmission/rpc',
    )

    prev = transfer.preview_transfer(
        connection=conn, source_id='qb', target_id='transmission',
        path_rules=[], qb_factory=lambda c: _FakeQB(c, qb_tasks), tr_factory=lambda c: _FakeTR(c),
        data_view=data_view, skip_dead=True,
    )
    assert prev['counts']['ready'] == 2
    assert prev['counts']['skip_dead'] == 2
    by_h = {item['hash']: item for item in prev['items']}
    assert by_h[h_ok]['last_activity'] == 1700000100 and isinstance(by_h[h_ok]['last_activity'], int)
    assert by_h[h_dead_task]['last_activity'] == 1700000200
    assert by_h[h_dead_torrent]['last_activity'] == 1700000300
    assert by_h[h_fallback_ts]['last_activity'] == 0
    assert by_h[h_dead_task]['status'] == 'skip_dead'
    assert 'Unregistered torrent' in by_h[h_dead_task]['reason']
    assert by_h[h_dead_torrent]['status'] == 'skip_dead'
    assert 'banned' in by_h[h_dead_torrent]['reason'].lower()

    # With skip_dead=False, dead torrents stay ready
    prev_no_skip = transfer.preview_transfer(
        connection=conn, source_id='qb', target_id='transmission',
        path_rules=[], qb_factory=lambda c: _FakeQB(c, qb_tasks), tr_factory=lambda c: _FakeTR(c),
        data_view=data_view, skip_dead=False,
    )
    assert prev_no_skip['counts']['ready'] == 4
    assert prev_no_skip['counts']['skip_dead'] == 0
