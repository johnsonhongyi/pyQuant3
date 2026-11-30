"""Route a persisted Tide signal through the shared ATS voice API."""
import hashlib
import logging

from ats.resonance_funnel import v3_shadow_event_id
from ats.unified_signal_ledger import get_unified_ledger

log = logging.getLogger(__name__)


def announce_confirmation(manager, decision, day, sampled_at):
    message = (f'潮汐影子确认，{decision.name or decision.code}，卖一有量，'
               f'观察价{decision.trigger_price:.2f}元')
    announce_event(manager, message, decision.code, v3_shadow_event_id(day, decision), day,
                   sampled_at + 25)


def announce_event(manager, message, code, event_id, day, deadline):
    if manager.stop_event.is_set() or not manager.enabled or not manager.voice_enabled:
        return
    ledger = get_unified_ledger()
    group_key = hashlib.sha256(event_id.encode('utf-8')).hexdigest()
    owner = 'tk_tide_voice'
    if not ledger.claim_alert(code, group_key, 'voice', owner, priority_tier='P2_WATCH',
                              ttl_sec=86400, trade_date=day):
        return

    def receipt(status, ts, expires, reason):
        row = {
            'event_id': f'{event_id}:voice:{status}', 'trade_date': day,
            'ts': ts, 'code': code, 'source': 'tide_voice', 'route_id': 'voice',
            'signal_kind': status, 'priority_tier': 'VOICE_RECEIPT',
            'detail': {'signal_event_id': event_id, 'status': status, 'deadline': expires, 'reason': reason},
        }
        if not ledger.append_spool_event(owner, row):
            log.error('Tide voice receipt persistence failed: %s %s', event_id, status)

    manager.speak(message, priority=2, key=code, deadline=deadline, receipt=receipt)
