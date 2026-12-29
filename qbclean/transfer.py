"""Safe qBittorrent -> Transmission torrent transfer engine with 100% verify gate."""
from __future__ import annotations

import base64
import posixpath
import re
import time
from contextlib import suppress
from typing import Iterable

from .models import Connection, TransferPathRule
from .qbit import BatchRejected
from .transfer_contract import normalize_report

TR_STATUS_STOPPED = 0
TR_STATUS_CHECK_WAIT = 1
TR_STATUS_CHECK = 2
TR_STATUS_SEED = 6
HANDOVER_FIELDS = ['id', 'hashString', 'status', 'percentDone', 'leftUntilDone', 'error', 'errorString', 'addedDate', 'downloadDir']
STOP_GRACE_SEC = 5.0

QB_COMPLETE_STATES = frozenset({
    'uploading', 'stalledUP', 'forcedUP', 'queuedUP', 'pausedUP', 'stoppedUP',
})

DEAD_TRACKER_KEYWORDS = (
    'not exist',
    'not registered',
    'unregistered',
    'deleted',
    'banned',
    '种子不存在',
    '种子已被删除',
)


def _match_dead_message(msg: str) -> bool:
    low = str(msg or '').lower()
    return bool(low) and any(kw in low for kw in DEAD_TRACKER_KEYWORDS)


def _extract_dead_reason(row: dict) -> str:
    if not isinstance(row, dict):
        return ''
    for anom in row.get('anomalies') or ():
        if not isinstance(anom, dict):
            continue
        msg = str(anom.get('message') or '').strip()
        if msg and _match_dead_message(msg):
            return msg
        if anom.get('type') == 'removed':
            return msg or str(anom.get('label') or '站点返回种子不存在')
    for tr_item in row.get('trackers') or ():
        if not isinstance(tr_item, dict):
            continue
        msg = str(tr_item.get('message') or tr_item.get('msg') or '').strip()
        if msg and _match_dead_message(msg):
            return msg
    for field in ('tracker_msg', 'tracker_message', 'tracker_error', 'error_string', 'msg', 'message'):
        msg = str(row.get(field) or '').strip()
        if msg and _match_dead_message(msg):
            return msg
    return ''


def _bdecode_at(buf: bytes, idx: int):
    token = buf[idx:idx + 1]
    if token == b'i':
        end = buf.index(b'e', idx + 1)
        return int(buf[idx + 1:end]), end + 1
    if token == b'l':
        items = []
        pos = idx + 1
        while buf[pos:pos + 1] != b'e':
            val, pos = _bdecode_at(buf, pos)
            items.append(val)
        return items, pos + 1
    if token == b'd':
        out = {}
        pos = idx + 1
        while buf[pos:pos + 1] != b'e':
            key, pos = _bdecode_at(buf, pos)
            val, pos = _bdecode_at(buf, pos)
            out[key] = val
        return out, pos + 1
    if token and token.isdigit():
        colon = buf.index(b':', idx)
        length = int(buf[idx:colon])
        start = colon + 1
        return buf[start:start + length], start + length
    raise ValueError('invalid bencode')


def inspect_torrent_bytes(raw: bytes) -> dict:
    """Extract info.name and tracker URLs from a raw .torrent payload."""
    try:
        root, _ = _bdecode_at(raw, 0)
        if not isinstance(root, dict):
            return {'name': '', 'trackers': []}
        info = root.get(b'info')
        name = ''
        if isinstance(info, dict):
            raw_name = info.get(b'name.utf-8') or info.get(b'name') or b''
            if isinstance(raw_name, bytes):
                name = raw_name.decode('utf-8', errors='replace')
        trackers = []
        ann = root.get(b'announce')
        if isinstance(ann, bytes) and ann:
            trackers.append(ann.decode('utf-8', errors='replace').strip())
        ann_list = root.get(b'announce-list')
        if isinstance(ann_list, list):
            for tier in ann_list:
                if isinstance(tier, list):
                    for item in tier:
                        if isinstance(item, bytes) and item:
                            trackers.append(item.decode('utf-8', errors='replace').strip())
        return {'name': name, 'trackers': list(dict.fromkeys(t for t in trackers if t))}
    except Exception:
        return {'name': '', 'trackers': []}


def parse_qb_version(version_text: str) -> tuple[int, int, int] | None:
    m = re.search(r'(\d+)\.(\d+)(?:\.(\d+))?', str(version_text or ''))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def _norm_prefix(value: str) -> str:
    text = str(value or '').strip().replace('\\', '/')
    if text == '/':
        return '/'
    return text.rstrip('/')


def convert_path(path: str, rules: Iterable[TransferPathRule | dict]) -> str:
    """Convert a source save_path into a target download-dir using first-match prefix rules."""
    normalized = _norm_prefix(path)
    if not normalized:
        return ''
    for item in rules or ():
        rule = item if isinstance(item, TransferPathRule) else TransferPathRule(**item)
        mode = rule.mode
        src = _norm_prefix(rule.source_prefix)
        dst = _norm_prefix(rule.target_prefix)
        if mode == 'eq':
            if not src or normalized == src or normalized.startswith(src + '/'):
                return normalized
        elif mode == 'replace':
            if not src:
                continue
            if normalized == src:
                return dst or '/'
            if src == '/':
                return (dst + normalized) if dst else normalized
            if normalized.startswith(src + '/'):
                rest = normalized[len(src):]
                return (dst + rest) if dst else (rest or '/')
        elif mode == 'add':
            if not dst:
                continue
            if not src or normalized == src or normalized.startswith(src + '/'):
                return dst + '/' + normalized.lstrip('/')
        elif mode == 'sub':
            if not src:
                continue
            if normalized == src:
                return '/'
            if normalized.startswith(src + '/'):
                return normalized[len(src):] or '/'
    return normalized


def list_transfer_endpoints(connection: Connection) -> dict:
    sources = []
    targets = []
    if connection.qb_enabled and connection.qb_url:
        sources.append({'id': 'qb', 'kind': 'qb', 'name': 'qBittorrent (主)', 'url': connection.qb_url})
    if connection.transmission_enabled and connection.transmission_url:
        targets.append({'id': 'transmission', 'kind': 'transmission', 'name': 'Transmission (主)', 'url': connection.transmission_url})
    for dl in connection.extra_downloaders:
        if not dl.enabled or not dl.url:
            continue
        entry = {'id': dl.id, 'kind': dl.kind, 'name': dl.name or dl.id, 'url': dl.url}
        if dl.kind == 'qb':
            sources.append(entry)
        elif dl.kind == 'transmission':
            targets.append(entry)
    return {'sources': sources, 'targets': targets}


def resolve_endpoint_connection(connection: Connection, endpoint_id: str, expected_kind: str) -> Connection:
    if endpoint_id == 'qb':
        if expected_kind != 'qb' or not (connection.qb_enabled and connection.qb_url):
            raise ValueError('未启用主 qBittorrent 下载器')
        return Connection(
            qb_enabled=True, qb_url=connection.qb_url,
            qb_username=connection.qb_username, qb_password=connection.qb_password,
        )
    if endpoint_id == 'transmission':
        if expected_kind != 'transmission' or not (connection.transmission_enabled and connection.transmission_url):
            raise ValueError('未启用主 Transmission 下载器')
        return Connection(
            transmission_enabled=True, transmission_url=connection.transmission_url,
            transmission_username=connection.transmission_username,
            transmission_password=connection.transmission_password,
        )
    for dl in connection.extra_downloaders:
        if dl.id == endpoint_id and dl.enabled and dl.url:
            if dl.kind != expected_kind:
                raise ValueError(f'下载器 {dl.name or dl.id} 类型不是 {expected_kind}')
            return dl.as_connection()
    raise ValueError(f'未找到已启用的下载器：{endpoint_id}')


def strip_client_prefix(ident: str, client_id: str) -> str:
    text = str(ident or '').strip()
    if client_id == 'qb' and ':' not in text:
        return text.lower()
    if text.startswith(client_id + ':'):
        return text[len(client_id) + 1:].lower()
    if ':' in text:
        return text.split(':', 1)[1].lower()
    return text.lower()


def _matches_source_ident(ident: str, source_id: str) -> bool:
    text = str(ident or '').strip()
    if not text:
        return False
    if source_id == 'qb':
        return ':' not in text or text.startswith('qb:')
    return text.startswith(source_id + ':') or ':' not in text


def ledger_key(source_id: str, target_id: str, raw_hash: str) -> str:
    return f'{source_id}->{target_id}:{str(raw_hash).lower()}'


def _parse_tags(raw_tags) -> list[str]:
    if isinstance(raw_tags, list):
        return [str(x).strip() for x in raw_tags if str(x).strip()]
    return [x.strip() for x in str(raw_tags or '').split(',') if x.strip()]


def _complete(progress, remaining):
    return (type(progress) in (int, float) and progress == 1
            and type(remaining) is int and remaining == 0)


def source_ready(task):
    return (_complete(task.get('progress'), task.get('amount_left'))
            and task.get('state') in QB_COMPLETE_STATES)


def target_ready(row, *, paused=False, allow_tracker_errors=False):
    return (bool(row) and _complete(row.get('percent_done'), row.get('left_until_done'))
            and type(row.get('status')) is int and type(row.get('error')) is int
            and row.get('status') == (TR_STATUS_STOPPED if paused else TR_STATUS_SEED)
            and row.get('error') in ((0, 1, 2) if allow_tracker_errors else (0,)))


def _target_owned(row, added, path, rpc_id=None):
    return (bool(row) and type(added) is int and added > 0 and type(row.get('added_date')) is int and row['added_date'] == added
            and (rpc_id is None or (type(row.get('id')) is int and row['id'] == rpc_id))
            and bool(_norm_prefix(path)) and _norm_prefix(row.get('download_dir')) == _norm_prefix(path))


def _valid_task_id(value):
    return type(value) is int and value > 0


def _target_cleanup_eligible(row, added, path, rpc_id):
    return (_valid_task_id(rpc_id) and _target_owned(row, added, path, rpc_id)
            and type(row.get('status')) is int and row['status'] == TR_STATUS_STOPPED
            and type(row.get('percent_done')) in (int, float) and type(row.get('left_until_done')) is int
            and type(row.get('error')) is int
            and not target_ready(row, paused=True, allow_tracker_errors=True))


def _source_owned(row, added, path):
    return (bool(row) and _valid_task_id(added) and type(row.get('added_on')) is int and row['added_on'] == added
            and bool(path) and row.get('save_path') == path)


def _source_paused_owned(row, added, path):
    return (_source_owned(row, added, path) and source_ready(row) and row['state'] in ('pausedUP', 'stoppedUP'))


def _handover_rows(rows):
    observed = {}
    for row in rows:
        ident = str(row.get('hash_string') or '').lower()
        if not ident or ident in observed:
            raise RuntimeError('TR 任务列表不完整或重复')
        observed[ident] = row
    return observed


def handover_states(client, hashes, *, cancel_event, poll_interval, initial=None, paused=False,
                    allow_tracker_errors=False, identities=None):
    """Allow asynchronous startup to settle, without resending any write."""
    identifiers = ['tr:' + ident for ident in hashes]
    if not identifiers:
        return {}
    observed = {}
    locked = {}
    rejected = set()
    for attempt in range(6):
        if cancel_event is not None and cancel_event.is_set():
            break
        if attempt and poll_interval > 0:
            if cancel_event is None:
                time.sleep(poll_interval)
            elif cancel_event.wait(poll_interval):
                break
        rows = initial if not attempt and initial is not None else client.torrent_rows(HANDOVER_FIELDS, identifiers)
        observed = _handover_rows(rows)
        if identities is not None:
            for ident in hashes:
                row = observed.get(ident)
                added, path, *ids = identities[ident]
                expected_id = locked.get(ident) if not ids else ids[0]
                if row:
                    rpc_id = row.get('id')
                    if not _valid_task_id(rpc_id) or not _target_owned(row, added, path, expected_id):
                        rejected.add(ident)
                    else:
                        locked[ident] = rpc_id
                elif ident in locked:
                    rejected.add(ident)
            for ident in rejected:
                observed.pop(ident, None)
            if len(rejected) == len(hashes):
                break
        if all(target_ready(observed.get(ident), paused=paused, allow_tracker_errors=allow_tracker_errors)
               for ident in hashes):
            break
    return observed


def _live_sources(client):
    rows = client.infos()
    current = {}
    for row in rows:
        ident = row['hash'].lower()
        if not ident or ident in current:
            raise RuntimeError('qB 任务列表不完整或重复')
        current[ident] = row
    return current


def remove_sources(qb, tr, hashes, expected, expected_targets, *, cancel_event=None, poll_interval=0.2,
                   allow_tracker_errors=False, fallback=False, require_all=False):
    """Check both ends per dispatch. Only an observed disappearance counts as removal."""
    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    if not hashes or cancelled():
        return [], None
    current = _live_sources(qb)
    paused = [ident for ident in hashes if _source_paused_owned(
        current.get(ident), expected[ident].get('added_on'), expected[ident].get('save_path'))]
    observed = handover_states(tr, paused, cancel_event=cancel_event, poll_interval=poll_interval,
                               allow_tracker_errors=allow_tracker_errors, identities={
                                   ident: expected_targets[ident] for ident in paused})
    eligible = [ident for ident in paused if target_ready(observed.get(ident), allow_tracker_errors=allow_tracker_errors)
                and _target_owned(observed[ident], *expected_targets[ident])]
    if eligible and not cancelled():
        current = _live_sources(qb)
        eligible = [ident for ident in eligible if _source_paused_owned(
            current.get(ident), expected[ident].get('added_on'), expected[ident].get('save_path'))]
    if not eligible or (require_all and eligible != hashes) or cancelled():
        return [], None
    failure = None
    try:
        qb.delete_tasks(eligible)
    except BatchRejected as exc:
        if not fallback or len(eligible) == 1:
            return [], exc
        confirmed = []
        for ident in eligible:
            if cancelled():
                break
            removed, error = remove_sources(qb, tr, [ident], expected, expected_targets, cancel_event=cancel_event,
                                            poll_interval=poll_interval, allow_tracker_errors=allow_tracker_errors)
            confirmed.extend(removed)
            if error:
                failure = error
        return confirmed, failure
    except Exception as exc:
        failure = exc
    remaining = set(eligible)
    for attempt in range(4):
        if attempt and poll_interval > 0:
            if cancel_event is None:
                time.sleep(poll_interval)
            elif cancel_event.wait(poll_interval):
                break
        try:
            remaining.intersection_update(_live_sources(qb))
        except Exception as exc:
            failure = failure or exc
            break
        if not remaining or cancelled():
            break
    return [ident for ident in eligible if ident not in remaining], failure if remaining else None


def preview_transfer(
    *,
    connection: Connection,
    source_id: str,
    target_id: str,
    path_rules: list[TransferPathRule],
    qb_factory,
    tr_factory,
    ledger: dict | None = None,
    hashes: list[str] = (),
    resource_ids: list[str] = (),
    site_id: str = '',
    tag_filter: str = '',
    dir_filter: str = '',
    min_idle_days: int = 0,
    data_view: dict | None = None,
    skip_transferred: bool = True,
    skip_dead: bool = True,
) -> dict:
    src_conn = resolve_endpoint_connection(connection, source_id, 'qb')
    dst_conn = resolve_endpoint_connection(connection, target_id, 'transmission')
    ledger = ledger or {}

    # Build optional filter set from hashes / resource_ids / site_id using current data_view.
    selected_hashes: set[str] | None = None
    site_name_by_hash: dict[str, str] = {}
    dead_reason_by_hash: dict[str, str] = {}
    if data_view:
        for t in (*(data_view.get('tasks') or ()), *(data_view.get('torrents') or ())):
            th = str(t.get('hash', ''))
            if not th or not _matches_source_ident(th, source_id):
                continue
            raw_h = strip_client_prefix(th, source_id)
            if not raw_h:
                continue
            if raw_h not in site_name_by_hash and t.get('site_name'):
                site_name_by_hash[raw_h] = t.get('site_name', '')
            if raw_h not in dead_reason_by_hash:
                dead_msg = _extract_dead_reason(t)
                if dead_msg:
                    dead_reason_by_hash[raw_h] = dead_msg

    if hashes or resource_ids or site_id:
        selected_hashes = set()
        for h in hashes or ():
            if _matches_source_ident(h, source_id):
                selected_hashes.add(strip_client_prefix(h, source_id))
        if data_view and (resource_ids or site_id):
            rid_set = set(resource_ids or ())
            for t in data_view.get('torrents') or ():
                th = str(t.get('hash', ''))
                if not _matches_source_ident(th, source_id):
                    continue
                if rid_set and t.get('resource_id') in rid_set:
                    selected_hashes.add(strip_client_prefix(th, source_id))
                elif site_id and (t.get('site_id') == site_id or t.get('site_name') == site_id):
                    selected_hashes.add(strip_client_prefix(th, source_id))

    qb = qb_factory(src_conn)
    tr = tr_factory(dst_conn)
    warnings = []
    try:
        qb_version = qb.login()
        parsed_ver = parse_qb_version(qb_version)
        if parsed_ver and parsed_ver < (4, 5, 0):
            warnings.append(f'源 qBittorrent 版本为 {qb_version}（低于 4.5.0），可能不支持 Web API 导出 .torrent 文件。')
        qb_tasks = qb.infos()

        tr.login()
        tr_rows = tr.torrent_rows(['hashString', 'name', 'downloadDir', 'status', 'error', 'labels', 'totalSize'])
        tr_by_hash = {str(r.get('hash_string', '')).lower(): r for r in tr_rows if r.get('hash_string')}
        tr_hashes = set(tr_by_hash.keys())
    finally:
        qb.close()
        tr.close()

    # Live per-downloader task counts (total / active / paused / error)
    def _qb_stats(tasks):
        st = {'total': len(tasks), 'active': 0, 'paused': 0, 'error': 0, 'size': 0}
        for t in tasks:
            st['size'] += int(t.get('size') or t.get('total_size') or 0)
            s = str(t.get('state') or '')
            if s in ('error', 'missingFiles'):
                st['error'] += 1
            elif s in ('pausedUP', 'pausedDL', 'stoppedUP', 'stoppedDL'):
                st['paused'] += 1
            else:
                st['active'] += 1
        return st

    def _tr_stats(rows):
        st = {'total': len(rows), 'active': 0, 'paused': 0, 'error': 0, 'size': 0}
        for r in rows:
            st['size'] += int(r.get('total_size') or 0)
            if int(r.get('error') or 0) != 0:
                st['error'] += 1
            elif int(r.get('status') or 0) == TR_STATUS_STOPPED:
                st['paused'] += 1
            else:
                st['active'] += 1
        return st

    client_stats = {'source': _qb_stats(qb_tasks), 'target': _tr_stats(tr_rows)}

    tag_q = str(tag_filter or '').strip().lower()
    dir_q = _norm_prefix(dir_filter)
    now_ts = time.time()
    min_idle_sec = max(0, int(min_idle_days or 0)) * 86400
    items = []
    counts = {'total': 0, 'ready': 0, 'skip_exists': 0, 'skip_incomplete': 0, 'skip_transferred': 0, 'skip_dead': 0}
    ready_bytes = 0
    seen_dirs = set()

    for task in qb_tasks:
        raw_h = str(task.get('hash', '')).lower()
        if not raw_h:
            continue
        save_path = str(task.get('save_path', '') or '').strip()
        if save_path:
            seen_dirs.add(_norm_prefix(save_path))
        if selected_hashes is not None and raw_h not in selected_hashes:
            continue
        tags = _parse_tags(task.get('tags', ''))
        category = str(task.get('category', '') or '').strip()
        if tag_q and not any(tag_q in x.lower() for x in [*tags, category]):
            continue
        norm_save = _norm_prefix(save_path)
        if dir_q and not (norm_save == dir_q or norm_save.startswith(dir_q + '/')):
            continue
        last_act = int(task.get('last_activity') or task.get('completion_on') or task.get('added_on') or 0)
        if min_idle_sec > 0 and last_act > 0 and (now_ts - last_act) < min_idle_sec:
            continue

        target_path = convert_path(save_path, path_rules)
        progress = float(task.get('progress') or 0.0)
        state_name = str(task.get('state', '') or '')
        size = int(task.get('size') or task.get('total_size') or 0)

        status = 'ready'
        reason = '可自动转种（校验 100% 后自动切到 TR）'
        if raw_h in tr_hashes:
            status = 'skip_exists'
            reason = '目标 Transmission 已存在同 Hash 任务'
        elif skip_transferred and ledger.get(ledger_key(source_id, target_id, raw_h), {}).get('status') == 'ok':
            status = 'skip_transferred'
            reason = '迁移账本已记录成功（如需重跑可取消“跳过已迁移”）'
        elif not source_ready(task):
            status = 'skip_incomplete'
            reason = f'源任务未完成或正在忙碌（进度 {progress * 100:.1f}%，状态 {state_name or "-"}）'
        elif skip_dead and raw_h in dead_reason_by_hash:
            status = 'skip_dead'
            reason = f'疑似红种/已被站点删除（{dead_reason_by_hash[raw_h][:80]}）'

        counts['total'] += 1
        counts[status] += 1
        if status == 'ready':
            ready_bytes += size
        items.append({
            'hash': raw_h,
            'name': str(task.get('name', '') or raw_h),
            'size': size,
            'progress': progress,
            'state': state_name,
            'site_name': site_name_by_hash.get(raw_h, ''),
            'tags': tags,
            'tr_labels': list((tr_by_hash.get(raw_h) or {}).get('labels') or ()),
            'category': category,
            'source_path': save_path,
            'target_path': target_path,
            'last_activity': last_act,
            'status': status,
            'reason': reason,
        })

    # Also include already-transferred torrents that now live ONLY in TR (source deleted from qB!)
    qb_hash_set = {str(t.get('hash', '')).lower() for t in qb_tasks if t.get('hash')}
    transferred_only = []
    for r in tr_rows:
        rh = str(r.get('hash_string', '')).lower()
        if not rh or rh in qb_hash_set:
            continue
        led = ledger.get(ledger_key(source_id, target_id, rh))
        tr_labels = list(r.get('labels') or ())
        st_code = int(r.get('status') or 0)
        err_code = int(r.get('error') or 0)
        tr_state = '错误' if err_code else ('暂停' if st_code == TR_STATUS_STOPPED else '做种中')
        transferred_only.append({
            'hash': rh,
            'name': str(r.get('name', '') or rh),
            'size': int(r.get('total_size') or 0),
            'progress': 1.0,
            'state': tr_state,
            'site_name': site_name_by_hash.get(rh, ''),
            'tags': tr_labels,
            'tr_labels': tr_labels,
            'category': '',
            'source_path': (led or {}).get('source_path') or str(r.get('download_dir', '') or ''),
            'target_path': str(r.get('download_dir', '') or ''),
            'status': 'transferred_in_tr',
            'reason': f'已在 TR（{tr_state}）' + (' · 由 SeedHarbor 转入' if led else ''),
        })

    return {
        'source_id': source_id,
        'target_id': target_id,
        'qb_version': qb_version,
        'warnings': warnings,
        'client_stats': client_stats,
        'counts': {**counts, 'in_tr_total': len(tr_rows)},
        'ready_bytes': ready_bytes,
        'directories': sorted(seen_dirs)[:40],
        'items': items,
        'transferred_items': transferred_only,
    }


def _compute_labels(task: dict, *, sync_tags: bool, sync_category_as_label: bool, extra_label: str) -> list[str]:
    labels = []
    if sync_tags:
        labels.extend(_parse_tags(task.get('tags', '')))
    if sync_category_as_label:
        cat = str(task.get('category', '') or '').strip()
        if cat:
            labels.append(cat)
    extra = str(extra_label or '').strip()
    if extra:
        labels.append(extra)
    return list(dict.fromkeys(labels))


def execute_transfer(
    *,
    connection: Connection,
    source_id: str,
    target_id: str,
    hashes: list[str],
    path_rules: list[TransferPathRule],
    switch_mode: str,
    sync_tags: bool,
    sync_category_as_label: bool,
    extra_label: str,
    verify_concurrency: int,
    skip_transferred: bool,
    qb_factory,
    tr_factory,
    ledger: dict,
    save_ledger,
    progress,
    cancel_event=None,
    poll_interval: float = 0.4,
    stall_timeout: float = 600.0,
    stop_grace_sec: float | None = None,
    on_report=None,
    checkpoint=None,
) -> dict:
    src_conn = resolve_endpoint_connection(connection, source_id, 'qb')
    dst_conn = resolve_endpoint_connection(connection, target_id, 'transmission')
    requested = [strip_client_prefix(h, source_id) for h in hashes if str(h or '').strip()]
    requested = list(dict.fromkeys(requested))
    if not requested:
        raise ValueError('请至少选择一个要迁移的任务')

    qb = qb_factory(src_conn)
    tr = None
    restore_incomplete_dir = False
    incomplete_dir_unconfirmed = False
    ledger_dirty = 0
    started_at = time.time()
    results = []
    failed_tr_hashes = []
    target_added = {}
    target_ids = {}
    target_paths = {}
    pending_targets = {}
    qb_by_hash = {}
    paused_source_hashes = []
    pending_source = set()
    source_paths = {}
    originally_paused = set()
    recovery_errors = []
    cancelled = False
    counts_before = None
    counts_after = None
    summary = {'ok': 0, 'skip': 0, 'verify_failed': 0, 'error': 0, 'total': len(requested)}
    phase = 'prepare'

    def cancel_requested():
        return cancel_event is not None and cancel_event.is_set()

    def _flush_ledger(force: bool = False):
        nonlocal ledger_dirty
        if ledger_dirty and (force or ledger_dirty >= 10):
            save_ledger(ledger)
            ledger_dirty = 0

    def _build_report() -> dict:
        return normalize_report({
            'phase': phase,
            'source_id': source_id,
            'target_id': target_id,
            'switch_mode': switch_mode,
            'started_at': started_at,
            'finished_at': time.time(),
            'cancelled': bool(cancelled or (cancel_event is not None and cancel_event.is_set())),
            'summary': dict(summary),
            'counts_before': counts_before,
            'counts_after': counts_after,
            'failed_tr_hashes': list(failed_tr_hashes),
            'target_added': dict(target_added),
            'target_ids': dict(target_ids),
            'target_paths': dict(target_paths),
            'pending_target_hashes': sorted(pending_targets),
            'paused_source_hashes': list(paused_source_hashes),
            'source_added': {ident: qb_by_hash[ident].get('added_on') for ident in source_paths},
            'source_paths': dict(source_paths),
            'pending_source_hashes': sorted(pending_source),
            'originally_paused_hashes': sorted(originally_paused & pending_source),
            'recovery_errors': [*recovery_errors, *(['请核对 Transmission 未完成目录设置'] if incomplete_dir_unconfirmed else [])],
            'items': [*results, *pending_targets.values()],
        })

    def _checkpoint():
        if checkpoint is not None:
            checkpoint(_build_report())

    try:
        phase = 'connect'
        progress(0, len(requested), '正在连接源 qBittorrent 与目标 Transmission...')
        tr = tr_factory(dst_conn)
        qb.login()
        qb_by_hash = _live_sources(qb)
        tr.login()
        tr_existing = {
            str(r.get('hash_string', '')).lower()
            for r in tr.torrent_rows(['hashString'])
            if r.get('hash_string')
        }
        counts_before = {'source': len(qb_by_hash), 'target': len(tr_existing)}
        # If TR has incomplete-dir-enabled=True, temporarily disable it while verifying
        # existing completed files in download-dir, then restore it in finally.
        had_incomplete_dir = bool(getattr(tr, 'session', None) and tr.session.get('incomplete_dir_enabled'))
        queue = []
        for raw_h in requested:
            task = qb_by_hash.get(raw_h)
            if not task:
                summary['error'] += 1
                results.append({'hash': raw_h, 'name': raw_h, 'status': 'error', 'message': '源 qBittorrent 中未找到该任务'})
                continue
            name = str(task.get('name', '') or raw_h)
            if raw_h in tr_existing:
                summary['skip'] += 1
                results.append({'hash': raw_h, 'name': name, 'status': 'skip', 'message': '目标 Transmission 已存在，已跳过'})
                continue
            if skip_transferred and ledger.get(ledger_key(source_id, target_id, raw_h), {}).get('status') == 'ok':
                summary['skip'] += 1
                results.append({'hash': raw_h, 'name': name, 'status': 'skip', 'message': '迁移账本已记录成功，已跳过'})
                continue
            prog_val = float(task.get('progress') or 0.0)
            if not source_ready(task):
                summary['skip'] += 1
                results.append({'hash': raw_h, 'name': name, 'status': 'skip', 'message': f'源任务未完成或忙碌（{prog_val * 100:.1f}%）'})
                continue
            queue.append((raw_h, task))

        if queue and had_incomplete_dir and hasattr(tr, 'rpc') and not cancel_requested():
            incomplete_dir_unconfirmed = True
            _checkpoint()
            restore_incomplete_dir = True
            try:
                tr.rpc('session-set', {'incomplete-dir-enabled': False})
            except Exception:
                if tr.rpc('session-get').get('incomplete_dir_enabled') is not False:
                    raise RuntimeError('无法确认 Transmission 未完成目录设置，已停止转种') from None

        phase = 'verify'
        done_count = summary['skip'] + summary['error']
        active: dict[str, dict] = {}
        pending_switch: list[dict] = []
        window = max(1, min(4, int(verify_concurrency or 2)))

        def _record_switch_ok(item: dict):
            nonlocal done_count, ledger_dirty
            raw_h = item['hash']
            pending_source.discard(raw_h)
            ctx = item['ctx']
            name = ctx['name']
            if switch_mode == 'delete_source':
                note = '校验 100%，已先停 qB 汇报下线并移除旧任务（保留文件），已启动 TR 做种'
            else:
                paused_source_hashes.append(raw_h)
                note = '校验 100%，已暂停 qB 汇报下线并启动 TR 做种'
            summary['ok'] += 1
            entry = {
                'hash': raw_h, 'name': name, 'status': 'ok',
                'source_path': ctx['source_path'], 'target_path': ctx['target_path'],
                'percent_done': 1.0, 'message': note, 'at': time.time(),
            }
            results.append(entry)
            ledger[ledger_key(source_id, target_id, raw_h)] = {
                'status': 'ok', 'name': name, 'source_path': ctx['source_path'],
                'target_path': ctx['target_path'], 'at': entry['at'], 'switch_mode': switch_mode,
            }
            ledger_dirty += 1
            done_count += 1
            _checkpoint()

        def _record_switch_err(item: dict, exc: Exception):
            nonlocal done_count
            raw_h = item['hash']
            ctx = item['ctx']
            summary['error'] += 1
            results.append({
                'hash': raw_h, 'name': ctx['name'], 'status': 'error',
                'source_path': ctx['source_path'], 'target_path': ctx['target_path'],
                'percent_done': 1.0, 'message': f'校验已通过，但切换状态失败：{exc}',
            })
            done_count += 1
            _checkpoint()

        def _start_batch(items):
            if not items or cancel_requested():
                return []
            current_targets = _handover_rows(tr.torrent_rows(HANDOVER_FIELDS, ['tr:' + item['hash'] for item in items]))
            current_sources = _live_sources(qb)
            startable = []
            for item in items:
                ident = item['hash']
                original = qb_by_hash[ident]
                target = current_targets.get(ident)
                if not _source_paused_owned(current_sources.get(ident), original.get('added_on'), original.get('save_path')):
                    _record_switch_err(item, RuntimeError('未确认 qB 源任务仍完整暂停，未启动目标任务'))
                elif not _target_owned(target, target_added[ident], target_paths[ident], target_ids[ident]) or not target_ready(target, paused=True):
                    _record_switch_err(item, RuntimeError('未确认 TR 目标仍为已校验且暂停的任务，未启动目标任务'))
                else:
                    startable.append(item)
            if not startable or cancel_requested():
                return []
            try:
                tr.start_torrents([target_ids[item['hash']] for item in startable])
            except BatchRejected as exc:
                if len(startable) == 1:
                    _record_switch_err(startable[0], exc)
                    return []
                return [started for item in startable for started in _start_batch([item])]
            except Exception:
                pass
            return startable

        def _complete_pending_switches(force_wait: bool = False):
            nonlocal phase
            if not pending_switch or cancel_requested():
                return
            if force_wait:
                earliest = min(item['ready_at'] for item in pending_switch)
                wait_s = earliest - time.time()
                if wait_s > 0:
                    if cancel_event is None:
                        time.sleep(wait_s)
                    elif cancel_event.wait(wait_s):
                        return
            now_t = time.time()
            due = []
            remaining = []
            for item in pending_switch:
                if now_t >= item['ready_at']:
                    due.append(item)
                else:
                    remaining.append(item)
            pending_switch[:] = remaining
            if not due:
                return

            started = _start_batch(due)
            if not started or cancel_requested():
                return
            batch = [item['hash'] for item in started]
            expected_targets = {item['hash']: (target_added.get(item['hash']), item['ctx']['target_path'], item['ctx']['target_rpc_id'])
                                for item in started}
            if switch_mode == 'delete_source':
                phase = 'handover'
                removed, _ = remove_sources(qb, tr, batch, qb_by_hash, expected_targets, cancel_event=cancel_event,
                                            poll_interval=poll_interval, fallback=True)
                confirmed = set(removed)
            else:
                current = handover_states(tr, batch, cancel_event=cancel_event, poll_interval=poll_interval,
                                          identities=expected_targets)
                if cancel_requested():
                    return
                current_sources = _live_sources(qb)
                confirmed = {ident for ident in batch if target_ready(current.get(ident))
                             and _source_paused_owned(current_sources.get(ident), qb_by_hash[ident].get('added_on'),
                                                      qb_by_hash[ident].get('save_path'))}
            for item in started:
                if item['hash'] in confirmed:
                    _record_switch_ok(item)
                elif not cancel_requested():
                    _record_switch_err(item, RuntimeError('未确认 TR 接管或 qB 移除结果，请核对两端任务'))
            _flush_ledger()
            progress(done_count, len(requested), f'已处理 {done_count}/{len(requested)} · 成功 {summary["ok"]} / 校验失败 {summary["verify_failed"]}')

        def _finish_verified(raw_h: str, ctx: dict, tr_row: dict):
            nonlocal done_count, ledger_dirty, phase
            pct = float(tr_row.get('percent_done') or 0.0)
            err_str = str(tr_row.get('error_string') or '').strip()
            name = ctx['name']
            if cancel_requested():
                return
            if not _target_owned(tr_row, tr_row.get('added_date'), ctx['target_path'], ctx['target_rpc_id']):
                pending_targets[raw_h]['message'] = 'TR 任务身份、添加时间或目录未确认，未改动源任务'
                summary['error'] += 1
                done_count += 1
                _checkpoint()
                return
            target_added[raw_h] = tr_row.get('added_date')
            if target_ready(tr_row, paused=True):
                if switch_mode in ('pause_source', 'delete_source'):
                    expected = qb_by_hash[raw_h]
                    current = _live_sources(qb).get(raw_h)
                    if not _source_owned(current, expected.get('added_on'), expected.get('save_path')) or not source_ready(current):
                        pending_targets[raw_h]['message'] = '源任务身份或状态已变化，未暂停源任务或启动目标任务'
                        summary['error'] += 1
                        done_count += 1
                        _checkpoint()
                        return
                    phase = 'handover'
                    pending_source.add(raw_h)
                    pending_targets.pop(raw_h, None)
                    source_paths[raw_h] = qb_by_hash[raw_h].get('save_path')
                    if qb_by_hash[raw_h].get('state') in ('pausedUP', 'stoppedUP'):
                        originally_paused.add(raw_h)
                    _checkpoint()
                    if cancel_requested():
                        return
                    try:
                        qb.pause_tasks([raw_h])
                        grace_val = STOP_GRACE_SEC if stop_grace_sec is None else stop_grace_sec
                        grace = max(0.0, float(grace_val)) if poll_interval > 0 else 0.0
                        pending_switch.append({'hash': raw_h, 'ctx': ctx, 'ready_at': time.time() + grace})
                        if grace > 0:
                            progress(done_count, len(requested), f'已暂停 qB 等待站点下线（{len(pending_switch)} 个待启 TR）：{name[:36]}')
                        _checkpoint()
                    except Exception as exc:
                        summary['error'] += 1
                        done_count += 1
                        results.append({
                            'hash': raw_h, 'name': name, 'status': 'error',
                            'source_path': ctx['source_path'], 'target_path': ctx['target_path'],
                            'percent_done': pct, 'message': f'校验已通过，但暂停 qB 失败：{exc}',
                        })
                    return
                # verify_only mode
                pending_targets.pop(raw_h, None)
                summary['ok'] += 1
                entry = {
                    'hash': raw_h, 'name': name, 'status': 'ok',
                    'source_path': ctx['source_path'], 'target_path': ctx['target_path'],
                    'percent_done': 1.0, 'message': '校验 100%，TR 保持暂停、qB 未改动（仅校验模式）', 'at': time.time(),
                }
                results.append(entry)
                ledger[ledger_key(source_id, target_id, raw_h)] = {
                    'status': 'ok', 'name': name, 'source_path': ctx['source_path'],
                    'target_path': ctx['target_path'], 'at': entry['at'], 'switch_mode': switch_mode,
                }
                ledger_dirty += 1
                _flush_ledger()
            else:
                pending_targets.pop(raw_h, None)
                summary['verify_failed'] += 1
                failed_tr_hashes.append(raw_h)
                hint = ''
                if ctx.get('renamed_hint'):
                    hint = f'（检测到 qB 路径名与种子原名不一致：{ctx["renamed_hint"]}）'
                elif pct == 0:
                    hint = '（请检查目标路径映射或 TR 容器文件读取权限）'
                err_part = f'；TR 报错：{err_str}' if err_str else ''
                results.append({
                    'hash': raw_h, 'name': name, 'status': 'verify_failed',
                    'source_path': ctx['source_path'], 'target_path': ctx['target_path'],
                    'percent_done': pct,
                    'message': f'TR 未通过完整性或暂停状态核对（{pct * 100:.6g}%），未动 qB{err_part}{hint}',
                })
            done_count += 1
            progress(done_count, len(requested), f'已处理 {done_count}/{len(requested)} · 成功 {summary["ok"]} / 校验失败 {summary["verify_failed"]}')

        idx = 0
        while idx < len(queue) or active or pending_switch:
            _complete_pending_switches(force_wait=False)
            if cancel_requested():
                cancelled = True
                break

            # Fill verification window if not cancelled.
            while not cancel_requested() and idx < len(queue) and len(active) < window:
                raw_h, task = queue[idx]
                idx += 1
                name = str(task.get('name', '') or raw_h)
                src_path = str(task.get('save_path', '') or '').strip()
                dst_path = convert_path(src_path, path_rules)
                progress(done_count, len(requested), f'导出并推入 TR：{name[:48]}')
                if cancel_requested():
                    break
                try:
                    raw_bytes = qb.export_torrent(raw_h)
                    meta = inspect_torrent_bytes(raw_bytes)
                    renamed_hint = ''
                    content_path = str(task.get('content_path', '') or '').strip().replace('\\', '/').rstrip('/')
                    src_norm = src_path.replace('\\', '/').rstrip('/')
                    if content_path and meta['name']:
                        rel = content_path[len(src_norm) + 1:] if src_norm and content_path.startswith(src_norm + '/') else posixpath.basename(content_path)
                        top_segment = rel.split('/', 1)[0]
                        if top_segment and top_segment != meta['name']:
                            renamed_hint = f'{meta["name"]} → {top_segment}'

                    labels = _compute_labels(
                        task,
                        sync_tags=sync_tags,
                        sync_category_as_label=sync_category_as_label,
                        extra_label=extra_label,
                    )
                    b64 = base64.b64encode(raw_bytes).decode('ascii')
                    if cancel_requested():
                        break
                    pending_targets[raw_h] = {
                        'hash': raw_h, 'name': name, 'status': 'pending', 'source_path': src_path,
                        'target_path': dst_path, 'message': '目标添加回执未确认，请核对 TR，未改动源任务',
                    }
                    target_paths[raw_h] = dst_path
                    _checkpoint()
                    if cancel_requested():
                        break
                    receipt = tr.add_torrents(files=[(raw_h + '.torrent', b64)], save_path=dst_path, tags=labels, paused=True)
                    if receipt.get('added_hashes') != [raw_h]:
                        if receipt.get('added') == 0:
                            pending_targets.pop(raw_h)
                        raise RuntimeError('TR 未确认新建对应任务，停止处理此项')
                    target_rpc_id = receipt.get('added_ids', {}).get(raw_h)
                    if not _valid_task_id(target_rpc_id):
                        raise RuntimeError('TR 未确认新建任务的编号，停止处理此项')
                    target_ids[raw_h] = target_rpc_id
                    pending_targets[raw_h]['message'] = 'TR 已添加，尚未确认校验结果，请核对目标任务'
                    _checkpoint()
                    # Transmission 4.0.x torrent-add may ignore labels; set directly via torrent-set in 1 RPC.
                    if labels and not cancel_requested():
                        try:
                            if hasattr(tr, 'rpc'):
                                tr.rpc('torrent-set', {'ids': [target_rpc_id], 'labels': labels})
                            elif hasattr(tr, 'update_labels'):
                                tr.update_labels(['tr:' + raw_h], action='set', tags=labels)
                        except Exception:
                            pass

                    # Only fetch qB trackers if .torrent lacked announce/trackers (saves 1 HTTP call per torrent)
                    if not meta['trackers'] and not cancel_requested():
                        try:
                            qb_trackers = qb.raw_trackers(raw_h)
                            if qb_trackers and not cancel_requested():
                                tr.add_trackers([target_rpc_id], qb_trackers)
                        except Exception:
                            pass

                    if cancel_requested():
                        break
                    tr.verify_torrents([target_rpc_id])
                    pending_targets[raw_h]['message'] = 'TR 已请求校验，结果待核对，未改动源任务'
                    _checkpoint()
                    now = time.time()
                    active[raw_h] = {
                        'target_rpc_id': target_rpc_id,
                        'name': name,
                        'source_path': src_path,
                        'target_path': dst_path,
                        'renamed_hint': renamed_hint,
                        'seen_checking': False,
                        'started_at': now,
                        'last_progress': -1.0,
                        'last_change_at': now,
                    }
                except Exception as exc:
                    summary['error'] += 1
                    done_count += 1
                    if raw_h not in pending_targets:
                        results.append({
                            'hash': raw_h, 'name': name, 'status': 'error',
                            'source_path': src_path, 'target_path': dst_path,
                            'message': f'导出或推送失败：{exc}',
                        })
                    progress(done_count, len(requested), f'处理失败：{name[:40]}')

            if cancel_requested():
                break
            if not active:
                if pending_switch:
                    _complete_pending_switches(force_wait=True)
                continue

            if poll_interval > 0:
                time.sleep(poll_interval)

            states = tr.torrent_verify_states(['tr:' + h for h in active.keys()])
            if cancel_requested():
                break
            now = time.time()
            finished_keys = []
            for raw_h, ctx in active.items():
                row = states.get(raw_h)
                if not row:
                    summary['error'] += 1
                    done_count += 1
                    pending_targets[raw_h]['message'] = '推入 TR 后未能查询到任务状态，请核对目标任务'
                    _checkpoint()
                    finished_keys.append(raw_h)
                    continue
                st = int(row.get('status') or 0)
                recheck = float(row.get('recheck_progress') or 0.0)
                if recheck != ctx['last_progress']:
                    ctx['last_progress'] = recheck
                    ctx['last_change_at'] = now
                if st in (TR_STATUS_CHECK_WAIT, TR_STATUS_CHECK):
                    ctx['seen_checking'] = True
                    if now - ctx['last_change_at'] > stall_timeout:
                        if not _target_owned(row, row.get('added_date'), ctx['target_path'], ctx['target_rpc_id']):
                            summary['error'] += 1
                            done_count += 1
                            pending_targets[raw_h]['message'] = '校验超时且目标身份未确认，未改动源任务'
                            _checkpoint()
                            finished_keys.append(raw_h)
                            continue
                        summary['verify_failed'] += 1
                        pending_targets.pop(raw_h, None)
                        failed_tr_hashes.append(raw_h)
                        target_added[raw_h] = row.get('added_date')
                        done_count += 1
                        results.append({
                            'hash': raw_h, 'name': ctx['name'], 'status': 'verify_failed',
                            'source_path': ctx['source_path'], 'target_path': ctx['target_path'],
                            'percent_done': float(row.get('percent_done') or 0.0),
                            'message': 'TR 校验长时间无进度已超时，已保持 TR 暂停且未动 qB',
                        })
                        _checkpoint()
                        finished_keys.append(raw_h)
                    continue
                # Guard against async verify startup lag: if TR hasn't entered CHECK yet and
                # still reports 0% within the first ~2.5s, give it another poll cycle.
                pct_now = float(row.get('percent_done') or 0.0)
                if (
                    not ctx['seen_checking']
                    and pct_now < 0.0001
                    and int(row.get('error') or 0) == 0
                    and poll_interval > 0
                    and (now - ctx['started_at']) < max(2.5, poll_interval * 2.5)
                ):
                    continue
                _finish_verified(raw_h, ctx, row)
                finished_keys.append(raw_h)

            for k in finished_keys:
                active.pop(k, None)
            _complete_pending_switches(force_wait=False)

            if active:
                names = '、'.join(ctx['name'][:20] for ctx in list(active.values())[:2])
                progress(done_count, len(requested), f'正在校验 ({len(active)} 个进行中)：{names}')
        try:
            counts_after = {
                'source': len(qb.infos()),
                'target': len(tr.torrent_rows(['hashString'])),
            }
        except Exception:
            pass
    finally:
        try:
            _flush_ledger(force=True)
        finally:
            if restore_incomplete_dir:
                with suppress(Exception):
                    tr.rpc('session-set', {'incomplete-dir-enabled': True})
                with suppress(Exception):
                    incomplete_dir_unconfirmed = tr.rpc('session-get').get('incomplete_dir_enabled') is not True
            if on_report is not None:
                with suppress(Exception):
                    on_report(_build_report())
            with suppress(Exception):
                qb.close()
            if tr is not None:
                with suppress(Exception):
                    tr.close()

    return _build_report()


def cleanup_failed_tr(*, connection, report, hashes, tr_factory):
    tr_ids = ['tr:' + ident for ident in hashes]
    tr = tr_factory(resolve_endpoint_connection(connection, report['target_id'], 'transmission'))
    try:
        rows = tr.torrent_rows(HANDOVER_FIELDS, tr_ids)
        current = _handover_rows(rows)
        if set(current) != set(hashes):
            return []
        for ident, row in current.items():
            created = report.get('target_added', {}).get(ident)
            if not _target_cleanup_eligible(row, created, report.get('target_paths', {}).get(ident),
                                            report.get('target_ids', {}).get(ident)):
                return []
        with suppress(Exception):
            tr.delete_tasks([current[ident]['id'] for ident in hashes])
        remaining = _handover_rows(tr.torrent_rows(['hashString'], tr_ids))
        return [ident for ident in hashes if ident not in remaining]
    finally:
        tr.close()


def cleanup_source_qb(*, connection, report, hashes, qb_factory, tr_factory):
    expected = {ident: {'added_on': report.get('source_added', {}).get(ident),
                        'save_path': report.get('source_paths', {}).get(ident)} for ident in hashes}
    expected_targets = {ident: (report.get('target_added', {}).get(ident),
                                report.get('target_paths', {}).get(ident),
                                report.get('target_ids', {}).get(ident)) for ident in hashes}
    if report.get('switch_mode') != 'pause_source' or any(not _valid_task_id(row[2]) for row in expected_targets.values()):
        return []
    qb = qb_factory(resolve_endpoint_connection(connection, report['source_id'], 'qb'))
    try:
        qb.login()
        tr = tr_factory(resolve_endpoint_connection(connection, report['target_id'], 'transmission'))
        try:
            tr.login()
            removed, _ = remove_sources(qb, tr, hashes, expected, expected_targets, require_all=True,
                                        allow_tracker_errors=bool(report.get('fast_mode')))
            return removed
        finally:
            tr.close()
    finally:
        qb.close()


def reconcile_transfer(*, connection, report, hashes, qb_factory, tr_factory):
    if not hashes:
        return {'report_id': report.get('report_id', ''), 'state': report.get('state', ''), 'items': []}
    if any(not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', ident) for ident in hashes):
        raise ValueError('存在无效的任务 hash')

    qb = qb_factory(resolve_endpoint_connection(connection, report['source_id'], 'qb'))
    tr = None
    try:
        tr = tr_factory(resolve_endpoint_connection(connection, report['target_id'], 'transmission'))
        qb.login()
        tr.login()
        source_rows = _live_sources(qb)
        target_rows = {}
        for offset in range(0, len(hashes), 128):
            batch = hashes[offset:offset + 128]
            target_rows.update(_handover_rows(tr.torrent_rows(HANDOVER_FIELDS, ['tr:' + ident for ident in batch])))
        report_items = {item.get('hash'): item for item in report.get('items', ()) if item.get('hash')}
        failed_targets = set(report.get('failed_tr_hashes', ()))
        paused_sources = set(report.get('paused_source_hashes', ()))
        output = []
        for ident in hashes:
            source = source_rows.get(ident)
            target = target_rows.get(ident)
            expected_item = report_items.get(ident) or {}
            source_added = report.get('source_added', {}).get(ident)
            source_path = report.get('source_paths', {}).get(ident)
            target_added = report.get('target_added', {}).get(ident)
            target_path = report.get('target_paths', {}).get(ident)
            target_id = report.get('target_ids', {}).get(ident)
            source_owned = _source_owned(source, source_added, source_path)
            source_ready_now = _source_paused_owned(source, source_added, source_path)
            target_owned = _valid_task_id(target_id) and _target_owned(target, target_added, target_path, target_id)
            target_ready_now = target_owned and target_ready(target, allow_tracker_errors=bool(report.get('fast_mode')))
            target_failed_now = _target_cleanup_eligible(target, target_added, target_path, target_id)
            safe_actions = []
            if not report.get('interrupted') and ident in failed_targets and target_failed_now:
                safe_actions.append('cleanup_target')
            if (not report.get('interrupted') and ident in paused_sources and report.get('switch_mode') == 'pause_source'
                    and source_ready_now and target_ready_now):
                safe_actions.append('cleanup_source')
            if 'cleanup_source' in safe_actions:
                recommendation = '目标任务已确认做种，可核对后移除源任务'
            elif 'cleanup_target' in safe_actions:
                recommendation = '目标任务未完成或校验失败，可移除目标任务保留文件'
            elif not target:
                recommendation = '目标任务不存在，不建议自动修改源任务'
            else:
                recommendation = '两端状态未满足安全条件，仅建议人工核对'
            output.append({
                'hash': ident,
                'name': expected_item.get('name') or (source or target or {}).get('name') or ident,
                'report_status': expected_item.get('status', 'pending'),
                'source_present': bool(source),
                'source_owned': source_owned,
                'source_ready': source_ready_now,
                'target_present': bool(target),
                'target_owned': target_owned,
                'target_ready': target_ready_now,
                'target_failed': target_failed_now,
                'safe_actions': safe_actions,
                'recommendation': recommendation,
            })
        return {'report_id': report.get('report_id', ''), 'state': report.get('state', ''), 'items': output}
    finally:
        with suppress(Exception):
            qb.close()
        if tr is not None:
            with suppress(Exception):
                tr.close()
