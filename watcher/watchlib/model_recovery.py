"""Recover transient model-capacity stops without changing model or replaying tools.

Detection consumes first-party transcript errors, or a rendered terminal error line
from an exact-session screen supplied by the caller. It never sends anything.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import re

from . import transcript_cache, typed_ledger

_DENY = re.compile(r'quota|billing|credits?|payment|insufficient|usage limit|session limit|weekly limit|five.hour|resets?\b|authentication|unauthori[sz]ed|permission|api.?key|model not found|unsupported model|not supported|aborted|cancelled|canceled', re.I)
_ABORT = re.compile(r"^(?:please\s+)?(?:stop|cancel|abort)(?:\b|[.!])|^(?:do not|don't)\s+(?:continue|proceed|retry)\b|^(?:やめて|中止して|停止して)",re.I)
_UI_ERROR = re.compile(r'^\s*(?:■\s*|ERROR:\s*|API Error:\s*)(.+?)\s*$',re.I)
# Legacy `[nudge] RECOVERY <id>` heading, or the plain typed form `(retry <id>) Continue ...`.
_RECOVERY_HEADER = re.compile(r'^\s*(?:[›❯>]\s*)?(?:\[nudge\]\s+RECOVERY\s+|\(retry\s+)([A-Za-z0-9_-]{8,80})(?:\)|\s|$)', re.I)
_NOISE = ('<skill>','# AGENTS.md','<environment_context>','<system-reminder>','<user_instructions>','/nudge','$nudge')


def _key(record, text=''):
    return str(record.get('uuid') or record.get('id') or record.get('timestamp') or hashlib.sha256(text.encode()).hexdigest())


def _text(content):
    if isinstance(content,str):return content
    if not isinstance(content,list):return ''
    return '\n'.join(str(b.get('text','')) for b in content or [] if isinstance(b,dict) and b.get('type') in ('text','input_text','output_text'))


def _reason(message, code='', status=None, quota=None):
    message=str(message or ''); code=str(code or '')
    if _DENY.search(message+' '+code) or quota:
        return None
    blob=(message+' '+code).lower()
    if 'selected model is at capacity' in blob or 'model_capacity' in blob or 'model is at capacity' in blob:
        return 'model_capacity'
    if 'overloaded' in blob or 'serveroverloaded' in blob or 'server_overloaded' in blob or status==529:
        return 'provider_overloaded'
    if ('temporarily unavailable' in blob or 'temporarily_unavailable' in blob) and ('model' in blob or 'service' in blob or status==503):
        return 'model_temporarily_unavailable'
    if ('rate_limit' in blob or 'rate limit' in blob or 'too many requests' in blob) and (status==429 or 'retry' in blob):
        return 'transient_rate_limit'
    return None


def _screen_error(screen):
    """Only a trailing first-party error row; not ordinary rendered user prose."""
    lines=re.sub(r'\x1b\[[0-9;]*m','',str(screen or '')).splitlines()
    for index in range(len(lines)-1,max(-1,len(lines)-18),-1):
        match=_UI_ERROR.match(lines[index])
        if not match:continue
        tail='\n'.join(lines[index+1:])
        if re.search(r'esc to interrupt|^\s*[•·✻]*\s*(?:Working|Thinking)\s*\(',tail,re.I|re.M):
            return None
        # The canonical capacity message can wrap in a narrow split pane.
        after=[line.strip() for line in lines[index+1:] if line.strip()]
        message=' '.join(match[1].split())
        canonical='Selected model is at capacity. Please try a different model.'
        while after and canonical.casefold().startswith((message+' '+after[0]).casefold()):
            message+=' '+after.pop(0)
        # A real message below an old error makes that old screen line stale.
        footer=re.compile(r'^(?:[›❯>]\s*(?:Ask Codex|Send a message|Type a message|$)|[?].*shortcuts|(?:GPT-|gpt-|Claude|claude|Opus|Sonnet|Haiku|model:|~[/\s])|[─━│┌┐└┘╭╮╰╯┬┴├┤┼\s]+$|(?:\d+% context left|context left|Tip:|Press .*(?:retry|continue)))',re.I)
        if any(not footer.search(line) for line in after):
            return None
        reason=_reason(message,status=529 if re.match(r'529\b',message) else None)
        if reason:return reason,message,index
    return None


def recovery_signal(host, path: Path, screen_text=None, own=frozenset()):
    """Return current stopped-provider signal, or None after progress/cancellation.

    `in_flight` blocks delivery while a tool or already-retried turn is running.
    Errors repeated on the same unfinished request retain the same episode, so
    they do not reset backoff. [nudge] continuation messages, and texts the officer typed (`own`:
    typed_ledger keys, no heading), are not new requests.
    """
    parsed=_transcript_state(host,path,frozenset(own or ()))
    if parsed is None:
        return None
    request,progress,candidate,pending,running,cancelled,control_pending,untrusted,last_recovery_id=parsed
    pending=set(pending);untrusted=list(untrusted);candidate=dict(candidate) if candidate else None
    return _with_screen(host,request,progress,candidate,pending,running,cancelled,control_pending,untrusted,last_recovery_id,screen_text)


@transcript_cache.per_file(1)
def _transcript_state(host, path, own=frozenset()):
    """The transcript-only part of recovery_signal, parsed once per file version. The screen is
    applied on top every pass, so new screen text is seen with an unchanged transcript."""
    request=None; progress=''; candidate=None; pending=set(); running=False; cancelled=False; control_pending=False; untrusted=[]; last_recovery_id=None
    try:
        records=Path(path).open(errors='replace')
    except OSError:
        return None
    with records:
        for line in records:
            try:r=json.loads(line)
            except ValueError:continue
            if not isinstance(r,dict) or r.get('isSidechain'):continue
            body=r.get('message' if host=='claude' else 'payload') or {}
            if not isinstance(body,dict):body={}
            kind=r.get('type'); typ=body.get('type'); role=kind if host=='claude' else body.get('role')
            text=_text(body.get('content'))
            first_party=(host=='claude' and bool(r.get('isApiErrorMessage'))) or kind in ('error','turn.failed') or (kind=='event_msg' and typ in ('error','turn_failed'))
            if first_party:
                if cancelled:
                    candidate=None;running=False
                    continue
                err=r.get('error') or body.get('error') or {}
                if not isinstance(err,dict):err={'code':str(err)}
                message=err.get('message') or body.get('message') or r.get('message') if host!='claude' else text
                if not isinstance(message,str):message=text
                reason=_reason(message,err.get('code') or err.get('type') or body.get('codexErrorInfo'),r.get('apiErrorStatus') or err.get('status'),r.get('quotaLimits'))
                candidate={'reason':reason,'message':str(message)[:300],'error_key':_key(r,str(message)),'source':'transcript'} if reason else None
                running=bool(body.get('willRetry') or body.get('will_retry') or r.get('willRetry') or err.get('willRetry'));cancelled=reason is None
                if candidate:candidate['native_retry']=running
                continue
            if host!='claude' and kind=='event_msg':
                if typ in ('turn_aborted','task_aborted'):
                    candidate=None;cancelled=True;running=False
                elif typ in ('task_started','turn_started'):running=True
                elif typ in ('task_complete','turn_complete'):running=False
                continue
            if host!='claude' and kind!='response_item':continue
            if text and not first_party:
                untrusted=(untrusted+[text[-12000:]])[-12:]
            officer=text.lstrip().startswith('[nudge]') or (bool(own) and role=='user' and typed_ledger.key(text) in own)
            if role=='user' and officer:
                control_pending=True
                header=_RECOVERY_HEADER.match(text)
                if header:last_recovery_id=header[1]
            if role=='user' and text and not officer and not text.lstrip().startswith(_NOISE):
                request=_key(r,text);candidate=None;running=False;cancelled=bool(_ABORT.search(text.strip()));pending.clear();control_pending=False;last_recovery_id=None
                continue
            if host=='claude':
                for block in (body.get('content') if isinstance(body.get('content'),list) else []):
                    if not isinstance(block,dict):continue
                    if block.get('type')=='tool_use':pending.add(block.get('id'))
                    elif block.get('type')=='tool_result':pending.discard(block.get('tool_use_id'));untrusted=(untrusted+[str(block.get('content') or '')[-12000:]])[-12:]
            elif typ in ('function_call','custom_tool_call'):pending.add(body.get('call_id') or body.get('id'))
            elif typ in ('function_call_output','custom_tool_call_output'):
                pending.discard(body.get('call_id'));untrusted=(untrusted+[str(body.get('output') or '')[-12000:]])[-12:]
            # Real model output or tool results mean the capacity stop is over.
            real_progress=(role=='assistant' and bool(text) and not text.lstrip().startswith('[nudge]')) or typ in ('function_call','custom_tool_call','function_call_output','custom_tool_call_output')
            if host=='claude':real_progress=real_progress or any(isinstance(b,dict) and b.get('type') in ('tool_use','tool_result') for b in (body.get('content') if isinstance(body.get('content'),list) else []))
            if real_progress:
                progress=_key(r,text or str(typ));candidate=None;control_pending=False;last_recovery_id=None
    return request,progress,candidate,pending,running,cancelled,control_pending,untrusted,last_recovery_id


def _with_screen(host,request,progress,candidate,pending,running,cancelled,control_pending,untrusted,last_recovery_id,screen_text):
    screen=_screen_error(screen_text)
    screen_busy=bool(re.search(r'esc to interrupt|^\s*[•·✻]*\s*(?:Working|Thinking)\s*\(',str(screen_text or ''),re.I|re.M))
    if screen and any(screen[1] in text for text in untrusted):screen=None
    if screen and not cancelled:
        native_retry=bool(candidate and candidate.get('native_retry'))
        candidate={'reason':screen[0],'message':screen[1][:300],'error_key':'screen:'+screen[0],'source':'screen'}
        # A receipt-specific header rendered before the trailing provider error
        # proves this retry failed, even when failure was faster than one poll.
        lines=re.sub(r'\x1b\[[0-9;]*m','',str(screen_text or '')).splitlines()
        visible_ids=[match[1] for line in lines[:screen[2]] if (match:=_RECOVERY_HEADER.match(line))]
        proven=bool(last_recovery_id and visible_ids and visible_ids[-1]==last_recovery_id
                    and not pending and not screen_busy and not native_retry)
        if proven:
            candidate.update(confirmed_stopped=True,retry_receipt_id=last_recovery_id)
        running=running and (control_pending or native_retry) and not proven
    if not request or cancelled:return None
    if not candidate:
        if not (running or pending or screen_busy):return None
        candidate={'reason':None,'source':'observation','error_key':None}
    candidate.update(request_key=request,progress_key=progress,in_flight=bool(pending or running or screen_busy),screen_busy=screen_busy,screen_stopped=bool(screen),pending_tools=len(pending),running=running)
    candidate['stopped']=bool(candidate.get('reason') and not candidate['in_flight'])
    candidate['episode']=hashlib.sha256((request+'\n'+progress).encode()).hexdigest()[:24]
    return candidate


def recovery_due(state, signal, now):
    """First failure is due immediately; never queue a duplicate continuation.

    After an accepted retry, require a fresh structured error, observed busy→error
    transition, or caller-provided confirmed_stopped evidence. A stale screen line
    alone cannot establish that the accepted retry itself failed.
    """
    if signal is None:
        state.pop('model_recovery',None)
        return False
    previous=state.get('model_recovery') or {}
    same=previous.get('episode')==signal['episode']
    if previous and not same:
        state.pop('model_recovery',None);previous={}
    confirmed=bool(signal.get('confirmed_stopped'))
    if signal.get('retry_receipt_id'):
        confirmed=confirmed and previous.get('expected_recovery_id')==signal['retry_receipt_id']
    if signal.get('in_flight') and not (confirmed and not signal.get('pending_tools')):
        if same and signal.get('screen_busy'):previous['screen_busy_seen']=True
        return False
    if not signal.get('reason'):return False
    if same and previous.get('awaiting_retry'):
        fresh=(signal.get('error_key')!=previous.get('error_key') or confirmed
               or (previous.get('screen_busy_seen') and signal.get('screen_stopped')
                   and not previous.get('expected_recovery_id')))
        if not fresh:return False
        previous['awaiting_retry']=False
    return not same or now>=float(previous.get('next_at',0))


def record_attempt(state, signal, now, accepted=True, recovery_id=None):
    previous=state.get('model_recovery') or {}
    attempts=int(previous.get('attempts',0)) + 1 if previous.get('episode')==signal['episode'] else 1
    delay=min(60,8*(2**min(attempts-1,4)))
    state['model_recovery']={'episode':signal['episode'],'attempts':attempts,'last_attempt':now,'next_at':now+delay,'error_key':signal.get('error_key'),'reason':signal['reason'],'awaiting_retry':bool(accepted),'screen_busy_seen':False,'expected_recovery_id':recovery_id}
    return state['model_recovery']


def schedule_persona_retry(state, result, trigger, now, brief_text=None):
    """Keep a consumed reviewer trigger when a configured route is overloaded.

    Inspect each failed route separately: exhausted Claude allowance must not
    mask a transient Codex failure. Successful output is never retried.
    """
    if result.get('status') == 'ok':
        if (state.get('persona_retry') or {}).get('trigger') == trigger:
            state.pop('persona_retry', None)
        return None
    rows = list(result.get('attempts') or [])
    rows += list((result.get('fallback') or {}).get('skipped') or [])
    reasons = [_reason(row.get('stderr_tail') or row.get('stderr') or row.get('message') or row.get('output_text'),
                       row.get('category') or row.get('reason') or '') for row in rows]
    if not any(reasons):
        state.pop('persona_retry', None)
        return None
    previous = state.get('persona_retry') or {}
    attempts = previous.get('attempts', 0) + 1 if previous.get('trigger') == trigger else 1
    delay = min(60, 8 * 2 ** min(attempts - 1, 4))
    retry = dict(trigger=trigger, attempts=attempts, next_at=now + delay,
                 brief_text=brief_text, reason=next(reason for reason in reasons if reason))
    row = next(row for row, reason in zip(rows, reasons) if reason)
    if row.get('provider') and row.get('model'):
        retry['route'] = row['provider'] + ':' + row['model']
    state['persona_retry'] = retry
    return retry
