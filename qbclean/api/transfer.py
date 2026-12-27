"""qBittorrent -> Transmission transfer API routes."""
import hashlib
import json
import re
import threading
import time
import uuid
from fastapi import APIRouter, HTTPException

from ..models import (TransferCleanupFailedRequest, TransferCleanupSourceRequest,
                      TransferExecuteRequest, TransferPreviewRequest, TransferReconcileRequest,
                      TransferResetLedgerRequest)
from .. import transfer as transfer_engine
from .. import fast_transfer as fast_transfer_engine
from ..downloaders import source_manifest
from ..qbit import redact_message
from ..transfer_contract import normalize_report, pending_hashes, review_hashes, validate_identity


def _route_scope(connection, request):
    endpoints = source_manifest(connection)
    route = [endpoints.get(request.source_id), endpoints.get(request.target_id)]
    return hashlib.sha256(json.dumps(route).encode()).hexdigest()


def create_router(*, current_state, idle_required, start_job, data_view, save, qb_factory, tr_factory):
    router = APIRouter()

    def append_audit(state, report, event, **details):
        entry = {'id': uuid.uuid4().hex, 'at': time.time(), 'report_id': report['report_id'],
                 'event': event, 'state': report['state'], **details}
        records = [entry, *state.transfer_audit][:100]
        save('transfer-audit.json', records, durable=True)
        state.transfer_audit = records

    @router.get('/api/transfer/endpoints')
    def transfer_endpoints():
        state = current_state()
        with state.lock:
            endpoints = transfer_engine.list_transfer_endpoints(state.connection)
            return {
                **endpoints,
                'last_report': state.transfer_report,
                'running': bool(state.job and state.job.get('kind') == 'transfer'
                                and state.job.get('status') == 'running'),
                'history_count': len(state.transfer_history),
                'audit_count': len(state.transfer_audit),
                'ledger_count': len(state.transfer_ledger),
                'path_maps': list(state.policy.path_maps or ()),
            }

    @router.get('/api/transfer/history')
    def transfer_history():
        state = current_state()
        with state.lock:
            return {'records': list(state.transfer_history)}

    @router.get('/api/transfer/audit')
    def transfer_audit():
        state = current_state()
        with state.lock:
            return {'records': list(state.transfer_audit)}

    @router.get('/api/transfer/fast-probe')
    def transfer_fast_probe(source_id: str = 'qb', target_id: str = 'transmission'):
        state = current_state()
        with state.lock:
            connection = state.connection.model_copy(deep=True)
        return fast_transfer_engine.probe_fast_transfer_env(
            connection=connection,
            source_id=source_id,
            target_id=target_id,
            qb_factory=qb_factory(),
            tr_factory=tr_factory(),
        )

    @router.post('/api/transfer/preview')
    def transfer_preview(req: TransferPreviewRequest):
        state = current_state()
        with state.lock:
            connection = state.connection.model_copy(deep=True)
            ledger = dict(state.transfer_ledger)
            view = data_view()
        return transfer_engine.preview_transfer(
            connection=connection,
            source_id=req.source_id,
            target_id=req.target_id,
            path_rules=req.path_rules,
            qb_factory=qb_factory(),
            tr_factory=tr_factory(),
            ledger=ledger,
            hashes=req.hashes,
            resource_ids=req.resource_ids,
            site_id=req.site_id,
            tag_filter=req.tag_filter,
            dir_filter=req.dir_filter,
            min_idle_days=req.min_idle_days,
            data_view=view,
            skip_transferred=req.skip_transferred,
            skip_dead=req.skip_dead,
        )

    @router.post('/api/transfer/execute')
    def transfer_execute(req: TransferExecuteRequest):
        state = current_state()
        with state.lock:
            idle_required()
            connection = state.connection.model_copy(deep=True)
            cancel_event = threading.Event()
            identity = {
                'report_id': uuid.uuid4().hex,
                'route_scope': _route_scope(connection, req),
                'started_at': time.time(),
            }

            initial_report = normalize_report({
                **identity,
                'source_id': req.source_id,
                'target_id': req.target_id,
                'switch_mode': req.switch_mode,
                'fast_mode': req.fast_mode,
                'phase': 'prepare',
                'summary': {'ok': 0, 'skip': 0, 'verify_failed': 0, 'error': 0, 'total': len(req.hashes)},
                'interrupted': False,
            }, running=True)
            save('transfer-checkpoint.json', initial_report, durable=True)
            state.transfer_report = initial_report
            state.transfer_cancel = cancel_event

            def save_ledger(updated):
                with state.lock:
                    save('transfer-ledger.json', updated, durable=True)
                    state.transfer_ledger = dict(updated)

            def checkpoint(rep):
                with state.lock:
                    checkpoint_report = normalize_report(
                        {**rep, **identity, 'finished_at': None}, running=True)
                    save('transfer-checkpoint.json', checkpoint_report, durable=True)
                    state.transfer_report = checkpoint_report

            def work(progress):
                partial_report = None
                persisted = False

                def _capture_report(rep):
                    nonlocal partial_report
                    partial_report = rep

                def _persist_report(rep):
                    nonlocal persisted
                    if persisted or not rep:
                        return state.transfer_report
                    with state.lock:
                        normalized = normalize_report({**rep, **identity, 'finished_at': time.time()},
                                                      state=rep.get('state') if rep.get('interrupted') else None)
                        save('transfer-last-report.json', normalized, durable=True)
                        state.transfer_report = normalized
                        entry = {
                            'id': f"tr-{normalized.get('report_id') or int(normalized.get('started_at', 0))}",
                            'report_id': normalized.get('report_id'),
                            'state': normalized.get('state'),
                            'source_id': normalized.get('source_id'),
                            'target_id': normalized.get('target_id'),
                            'switch_mode': normalized.get('switch_mode'),
                            'started_at': normalized.get('started_at'),
                            'finished_at': normalized.get('finished_at'),
                            'cancelled': bool(normalized.get('cancelled')),
                            'interrupted': bool(normalized.get('interrupted')),
                            'pending_source_hashes': normalized.get('pending_source_hashes', []),
                            'pending_target_hashes': normalized.get('pending_target_hashes', []),
                            'pending_tr_hashes': normalized.get('pending_tr_hashes', []),
                            'recovery_errors': normalized.get('recovery_errors', []),
                            'summary': normalized.get('summary') or {},
                            'counts_before': normalized.get('counts_before'),
                            'counts_after': normalized.get('counts_after'),
                            'items': (normalized.get('items') or [])[:100],
                        }
                        history = [entry, *(record for record in state.transfer_history
                                            if record.get('report_id') != normalized['report_id'])][:50]
                        save('transfer-history.json', history, durable=True)
                        state.transfer_history = history
                        outcomes = {item['hash']: item['status'] for item in normalized['items']
                                    if item.get('hash') and item.get('status')}
                        outcomes.update(dict.fromkeys(pending_hashes(normalized), 'pending'))
                        append_audit(state, normalized, 'transfer_finished', phase=normalized['phase'],
                                     duration_seconds=round(normalized['finished_at'] - normalized['started_at'], 3),
                                     summary=normalized['summary'], pending_count=len(pending_hashes(normalized)),
                                     tasks=outcomes)
                        persisted = True
                        return normalized

                try:
                    if req.fast_mode:
                        report = fast_transfer_engine.execute_fast_transfer(
                            connection=connection,
                            source_id=req.source_id,
                            target_id=req.target_id,
                            hashes=req.hashes,
                            path_rules=req.path_rules,
                            tr_config_dir=req.tr_config_dir,
                            tr_stop_cmd=req.tr_stop_cmd,
                            tr_start_cmd=req.tr_start_cmd,
                            switch_mode=req.switch_mode,
                            sync_tags=req.sync_tags,
                            sync_category_as_label=req.sync_category_as_label,
                            extra_label=req.extra_label,
                            skip_transferred=req.skip_transferred,
                            qb_factory=qb_factory(),
                            tr_factory=tr_factory(),
                            ledger=dict(state.transfer_ledger),
                            save_ledger=save_ledger,
                            progress=progress,
                            cancel_event=cancel_event,
                            on_report=_capture_report,
                            checkpoint=checkpoint,
                        )
                    else:
                        report = transfer_engine.execute_transfer(
                            connection=connection,
                            source_id=req.source_id,
                            target_id=req.target_id,
                            hashes=req.hashes,
                            path_rules=req.path_rules,
                            switch_mode=req.switch_mode,
                            sync_tags=req.sync_tags,
                            sync_category_as_label=req.sync_category_as_label,
                            extra_label=req.extra_label,
                            verify_concurrency=req.verify_concurrency,
                            skip_transferred=req.skip_transferred,
                            qb_factory=qb_factory(),
                            tr_factory=tr_factory(),
                            ledger=dict(state.transfer_ledger),
                            save_ledger=save_ledger,
                            progress=progress,
                            cancel_event=cancel_event,
                            on_report=_capture_report,
                            checkpoint=checkpoint,
                        )
                    with state.lock:
                        state.job['finalizing'] = True
                        if cancel_event.is_set():
                            report['cancelled'] = True
                    report = _persist_report(report)
                    s = report['summary']
                    recovery_pending = report['needs_review']
                    has_fail = recovery_pending or (s.get('verify_failed', 0) + s.get('error', 0)) > 0
                    title = 'SeedHarbor 转种完成（有失败项）' if has_fail else 'SeedHarbor 转种迁移完成'
                    if report.get('cancelled'):
                        title = 'SeedHarbor 转种已中断'
                    body = (
                        f"成功 {s.get('ok', 0)} 个，跳过 {s.get('skip', 0)} 个，"
                        f"校验未通过 {s.get('verify_failed', 0)} 个，错误 {s.get('error', 0)} 个"
                        + ('（已中途取消）' if report.get('cancelled') else '')
                        + ('，请核对两端恢复状态' if recovery_pending else '')
                    )
                    state.notifier.dispatch(state.notifications, 'transfer', title=title, body=body, is_error=has_fail)
                    return {'cancelled': bool(report.get('cancelled'))}
                except Exception as exc:
                    with state.lock:
                        state.job['finalizing'] = True
                        base = partial_report or state.transfer_report or initial_report
                    failure = normalize_report({
                        **base,
                        **identity,
                        'cancelled': bool(base.get('cancelled') or cancel_event.is_set()),
                        'interrupted': True,
                        'recovery_errors': [*base.get('recovery_errors', []),
                                            f'转种执行或收尾未完成：{type(exc).__name__}'],
                        'error': f'转种执行失败：{type(exc).__name__}',
                    })
                    try:
                        _persist_report(failure)
                    except Exception as save_exc:
                        # Keep live reconciliation available even when the disk remains
                        # unwritable. A separate checkpoint preserves this diagnosis
                        # without replacing the previous complete report.
                        failure = normalize_report({
                            **failure,
                            'recovery_errors': [*failure['recovery_errors'],
                                                f'报告保存未完成：{type(save_exc).__name__}'],
                        })
                        with state.lock:
                            state.transfer_report = failure
                            try:
                                save('transfer-checkpoint.json', normalize_report(
                                    {**failure, 'finished_at': None}, running=True), durable=True)
                            except Exception:
                                pass
                    if isinstance(exc, (ValueError, RuntimeError)):
                        raise RuntimeError(redact_message(exc)) from None
                    raise
                finally:
                    with state.lock:
                        if state.transfer_cancel is cancel_event:
                            state.transfer_cancel = None

            return start_job('执行 qB → TR 转种迁移', work, kind='transfer')

    @router.post('/api/transfer/cancel')
    def transfer_cancel():
        state = current_state()
        with state.lock:
            ev = state.transfer_cancel
            if not ev or (state.job and state.job.get('finalizing')):
                raise HTTPException(409, '当前没有正在运行的转种任务')
            ev.set()
            if state.job:
                state.job['cancelling'] = True
            return {'ok': True, 'message': '已请求中断，等待当前操作和服务恢复完成'}

    def cleanup_report_tasks(req, *, source):
        state = current_state()
        field = 'paused_source_hashes' if source else 'failed_tr_hashes'
        hashes = list(dict.fromkeys(ident.strip().lower() for ident in req.hashes))
        with state.lock:
            idle_required()
            report = state.transfer_report or {}
            if (not validate_identity(report, report_id=req.report_id, source_id=req.source_id,
                                      target_id=req.target_id, route_scope=_route_scope(state.connection, req))
                    or report.get('interrupted') or not hashes or not set(hashes).issubset(report.get(field, ()))
                    or any(not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', ident) for ident in hashes)):
                raise HTTPException(409, '转种报告、下载器或清单已变化，请重新核对')
            connection = state.connection.model_copy(deep=True)
            event = 'cleanup_source' if source else 'cleanup_target'
            append_audit(state, report, event + '_requested', tasks=dict.fromkeys(hashes, 'requested'))
            state.transfer_cleanup_active = True
        try:
            try:
                if source:
                    removed = transfer_engine.cleanup_source_qb(connection=connection, report=report, hashes=hashes,
                                                                  qb_factory=qb_factory(), tr_factory=tr_factory())
                else:
                    removed = transfer_engine.cleanup_failed_tr(connection=connection, report=report, hashes=hashes,
                                                                  tr_factory=tr_factory())
            except Exception:
                with state.lock:
                    append_audit(state, report, event + '_unconfirmed', tasks=dict.fromkeys(hashes, 'unconfirmed'))
                raise HTTPException(409, '无法确认两端任务或移除结果，请核对下载器后再操作') from None
            if not removed:
                with state.lock:
                    append_audit(state, report, event + '_unconfirmed', tasks=dict.fromkeys(hashes, 'unconfirmed'))
                raise HTTPException(409, '任务状态已变化或未确认移除，请核对两端任务')
            with state.lock:
                completed = set(removed)
                updated = {**report, field: [ident for ident in report[field] if ident not in completed]}
                save('transfer-last-report.json', updated, durable=True)
                state.transfer_report = updated
                append_audit(state, updated, event + '_checked', tasks={
                    ident: 'removed' if ident in completed else 'unconfirmed' for ident in hashes})
            return {'ok': len(removed) == len(hashes), 'removed': len(removed), 'removed_hashes': removed}
        finally:
            with state.lock:
                state.transfer_cleanup_active = False

    @router.post('/api/transfer/cleanup-failed')
    def transfer_cleanup_failed(req: TransferCleanupFailedRequest):
        return cleanup_report_tasks(req, source=False)

    @router.post('/api/transfer/reconcile')
    def transfer_reconcile(req: TransferReconcileRequest):
        state = current_state()
        with state.lock:
            idle_required()
            report = state.transfer_report or {}
            if (not validate_identity(report, report_id=req.report_id, source_id=req.source_id,
                                      target_id=req.target_id, route_scope=_route_scope(state.connection, req))):
                raise HTTPException(409, '转种报告、下载器或清单已变化，请重新核对')
            allowed = review_hashes(report)
            hashes = sorted({ident.strip().lower() for ident in req.hashes} if req.hashes else allowed)
            if not set(hashes).issubset(allowed):
                raise HTTPException(409, '只能核对当前报告中的待核对任务')
            connection = state.connection.model_copy(deep=True)
        try:
            result = transfer_engine.reconcile_transfer(
                connection=connection, report=report, hashes=hashes,
                qb_factory=qb_factory(), tr_factory=tr_factory())
        except Exception:
            raise HTTPException(409, '无法读取两端实时状态，请核对下载器连接') from None
        with state.lock:
            if (state.transfer_report is not report or state.transfer_cleanup_active
                    or _route_scope(state.connection, req) != report['route_scope']):
                raise HTTPException(409, '核对期间报告或下载器已变化，请重新核对')
        return result

    @router.post('/api/transfer/cleanup-source')
    def transfer_cleanup_source(req: TransferCleanupSourceRequest):
        return cleanup_report_tasks(req, source=True)

    @router.post('/api/transfer/reset-ledger')
    def transfer_reset_ledger(req: TransferResetLedgerRequest):
        state = current_state()
        with state.lock:
            idle_required()
            removed = 0
            if req.hashes:
                for h in req.hashes:
                    raw_h = transfer_engine.strip_client_prefix(h, req.source_id)
                    key = transfer_engine.ledger_key(req.source_id, req.target_id, raw_h)
                    if key in state.transfer_ledger:
                        state.transfer_ledger.pop(key, None)
                        removed += 1
            else:
                prefix = f'{req.source_id}->{req.target_id}:'
                for key in list(state.transfer_ledger.keys()):
                    if key.startswith(prefix):
                        state.transfer_ledger.pop(key, None)
                        removed += 1
            if removed:
                save('transfer-ledger.json', state.transfer_ledger)
            return {'ok': True, 'removed': removed}

    return router
