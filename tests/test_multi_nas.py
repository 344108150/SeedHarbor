import importlib

import pytest


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv('QBCLEAN_DATA', str(tmp_path))
    from qbclean import server as module
    importlib.reload(module)
    return module


class Recorder:
    def __init__(self, key):
        self.key = key
        self.calls = []

    def run(self, request, timeout=600):
        self.calls.append(request)
        return {'results': [{'path': item.get('path'), 'ok': True} for item in request.get('files', [])]}


def make_fleet(server):
    primary, extra, nas = Recorder('primary'), Recorder('extra'), Recorder('nas')
    routes = {'': (primary, ''), '/home/me/dl': (extra, '/home/me/dl'),
              '/downloads': (nas, '/downloads'), '/volume3/Download/qbittorrent': (nas, '/volume3/Download/qbittorrent')}
    return server._MultiNASClient(routes), primary, extra, nas


def test_check_only_contacts_hosts_that_own_files(server):
    fleet, primary, extra, nas = make_fleet(server)
    request = {'op': 'check', 'capture_space': True,
               'files': [{'path': '/data/downloads/a.mkv', 'dev': 1, 'ino': 2}],
               'roots': ['/data/downloads', '/home/me/dl', '/volume3/Download/qbittorrent'],
               'excludes': [], 'retained_paths': ['/data/downloads/keep.mkv', '/volume3/Download/qbittorrent/x.mkv']}
    split = fleet._split(request)
    assert set(split) == {''}
    assert split[''][ 'files'] == request['files']
    assert split['']['roots'] == ['/data/downloads']
    assert split[''][ 'capture_space'] is True
    fleet.run(request)
    assert len(primary.calls) == 1 and extra.calls == [] and nas.calls == []


def test_check_splits_files_and_keeps_options_for_each_host(server):
    fleet, primary, extra, nas = make_fleet(server)
    files = [{'path': '/data/downloads/a.mkv', 'dev': 1, 'ino': 2},
             {'path': '/home/me/dl/b.mkv', 'dev': 1, 'ino': 3}]
    request = {'op': 'check', 'capture_space': True, 'files': files,
               'roots': ['/data/downloads', '/home/me/dl', '/volume3/Download/qbittorrent'],
               'excludes': [], 'retained_paths': []}
    split = fleet._split(request)
    assert set(split) == {'', '/home/me/dl'}
    assert [item['path'] for item in split['']['files']] == ['/data/downloads/a.mkv']
    assert [item['path'] for item in split['/home/me/dl']['files']] == ['/home/me/dl/b.mkv']
    for body in split.values():
        assert body['capture_space'] is True
        assert body['roots']
        assert body['files']
    fleet.run(request)
    assert len(primary.calls) == 1 and len(extra.calls) == 1 and nas.calls == []
    assert primary.calls[0]['capture_space'] is True and extra.calls[0]['capture_space'] is True


def test_rmdir_skips_hosts_without_directories(server):
    fleet, primary, extra, nas = make_fleet(server)
    request = {'op': 'rmdir', 'directories': [{'path': '/data/downloads/Empty'}],
               'roots': ['/data/downloads', '/home/me/dl', '/volume3/Download/qbittorrent'],
               'excludes': []}
    split = fleet._split(request)
    assert set(split) == {''}
    assert split['']['directories'] == request['directories']


def test_files_get_all_roots_when_their_own_root_was_routed_to_primary(server):
    fleet, primary, extra, nas = make_fleet(server)
    request = {'op': 'delete',
               'files': [{'path': '/home/me/dl/b.mkv', 'dev': 1, 'ino': 3}],
               'roots': ['/home'], 'excludes': [], 'retained_paths': []}
    split = fleet._split(request)
    assert set(split) == {'/home/me/dl'}
    assert split['/home/me/dl']['roots'] == ['/home']
    assert split['/home/me/dl']['files'] == request['files']


def test_scan_still_routes_roots_without_work_files(server):
    fleet, primary, extra, nas = make_fleet(server)
    request = {'op': 'scan', 'roots': ['/data/downloads', '/home/me/dl'], 'excludes': []}
    split = fleet._split(request)
    assert set(split) == {'', '/home/me/dl'}
    assert split['']['roots'] == ['/data/downloads']
    assert split['/home/me/dl']['roots'] == ['/home/me/dl']


def test_check_space_samples_from_multiple_hosts_are_combined(server):
    class SpaceClient:
        def __init__(self, path, dev, at):
            self.path, self.dev, self.at = path, dev, at

        def run(self, request, timeout=600):
            return {'results': [{'path': item['path'], 'ok': True} for item in request['files']],
                    'space': {'volumes': [{'path': self.path, 'dev': self.dev, 'fsid': 'fs' + str(self.dev),
                                           'total': 100, 'available': 40, 'free': 40, 'checked_at': self.at}],
                              'errors': [], 'checked_at': self.at}}

    fleet = server._MultiNASClient({'': (SpaceClient('/data', 1, 10), ''),
                                    '/home/me/dl': (SpaceClient('/home/me/dl', 2, 20), '/home/me/dl')})
    result = fleet.run({'op': 'check', 'capture_space': True,
                        'files': [{'path': '/data/a', 'dev': 1, 'ino': 1}, {'path': '/home/me/dl/b', 'dev': 2, 'ino': 2}],
                        'roots': ['/data', '/home/me/dl'], 'excludes': [], 'retained_paths': []})
    assert sorted(item['path'] for item in result['space']['volumes']) == ['/data', '/home/me/dl']
    assert result['space']['checked_at'] == 20
    assert len(result['results']) == 2
