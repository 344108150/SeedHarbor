"""Shared report contract for qBittorrent to Transmission transfers."""
from __future__ import annotations

REPORT_SCHEMA_VERSION = 1
REPORT_STATES = frozenset({'running', 'done', 'cancelled', 'pending_review', 'failed'})
PENDING_FIELDS = ('pending_source_hashes', 'pending_target_hashes', 'pending_tr_hashes', 'removing_hashes')
REVIEW_FIELDS = (*PENDING_FIELDS, 'failed_tr_hashes', 'paused_source_hashes')


def review_hashes(report: dict) -> set[str]:
    return {ident for field in REVIEW_FIELDS for ident in report.get(field, ())}


def pending_hashes(report: dict) -> set[str]:
    return {ident for field in PENDING_FIELDS for ident in report.get(field, ())}


def derive_state(report: dict, *, running: bool = False) -> str:
    if running:
        return 'running'
    if pending_hashes(report) or report.get('recovery_errors') or report.get('interrupted'):
        return 'pending_review'
    if report.get('cancelled'):
        return 'cancelled'
    summary = report.get('summary') or {}
    if summary.get('error', 0) or summary.get('verify_failed', 0):
        return 'failed'
    return 'done'


def normalize_report(report: dict | None, *, running: bool = False, state: str | None = None) -> dict:
    normalized = dict(report or {})
    normalized['schema_version'] = REPORT_SCHEMA_VERSION
    normalized.setdefault('report_id', '')
    normalized.setdefault('route_scope', '')
    normalized.setdefault('source_id', 'qb')
    normalized.setdefault('target_id', 'transmission')
    normalized.setdefault('started_at', None)
    normalized.setdefault('finished_at', None)
    normalized.setdefault('phase', 'prepare')
    normalized.setdefault('cancelled', False)
    normalized.setdefault('interrupted', False)
    normalized['summary'] = {**dict.fromkeys(('ok', 'skip', 'verify_failed', 'error', 'total'), 0),
                             **(normalized.get('summary') or {})}
    for field in (*REVIEW_FIELDS, 'originally_paused_hashes', 'recovery_errors', 'items'):
        value = normalized.get(field)
        normalized[field] = list(value) if isinstance(value, (list, tuple, set)) else []
    for field in ('target_added', 'target_ids', 'target_paths', 'source_added', 'source_paths'):
        value = normalized.get(field)
        normalized[field] = dict(value) if isinstance(value, dict) else {}
    normalized['state'] = state if state in REPORT_STATES else derive_state(normalized, running=running)
    normalized['needs_review'] = normalized['state'] == 'pending_review'
    return normalized


def load_reports(final, checkpoint):
    final = final if isinstance(final, dict) else None
    if (isinstance(checkpoint, dict) and checkpoint.get('schema_version') == REPORT_SCHEMA_VERSION
            and checkpoint.get('report_id') and checkpoint.get('state') == 'running'
            and (not final or checkpoint['report_id'] != final.get('report_id')
                 or (checkpoint.get('interrupted') and checkpoint.get('recovery_errors')))):
        return normalize_report({**checkpoint, 'interrupted': True, 'finished_at': None})
    return final


def validate_identity(report: dict, *, report_id: str, source_id: str, target_id: str,
                      route_scope: str) -> bool:
    return bool(
        report_id
        and report.get('schema_version') == REPORT_SCHEMA_VERSION
        and report.get('state') in REPORT_STATES - {'running'}
        and report.get('report_id') == report_id
        and report.get('source_id') == source_id
        and report.get('target_id') == target_id
        and report.get('route_scope') == route_scope
    )
