"""Closed deterministic adapter. Only the normal MFA + protected Stage 6 HTTP contract.

Inputs contain reserved synthetic fixture locators, not provider credentials. No ORM,
model, speech, email, external destination, payment, or support impersonation.
"""
import argparse, base64, hashlib, hmac, json, os, ssl, struct, sys, time
from datetime import datetime, timedelta
from pathlib import Path
from urllib import error, request
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

STAGING = 'https://all-manager-preai-audit-api.onrender.com/api/v1'
OWNER = 's6.gateway.owner@example.invalid'
EXPECTED = frozenset("""
get_assistant_config get_knowledge_base get_company_info get_branches get_services
get_prices get_working_hours get_employees get_faq find_customer create_customer
create_lead update_lead get_available_slots create_booking reschedule_booking
cancel_booking add_to_waitlist get_waitlist_status request_callback save_message
save_transcript save_call send_notification transfer_to_operator save_summary finish_conversation
""".split())
EXTENDED = frozenset("""
update_lead reschedule_booking cancel_booking add_to_waitlist get_waitlist_status request_callback
""".split())

class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None

def check(ok, detail):
    if not ok:raise SystemExit('Stage 6 check stopped: '+detail)
def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--api',required=True)
    ap.add_argument('--manifest',type=Path,required=True)
    ap.add_argument('--case',choices=('local','published','reserve'),required=True)
    ap.add_argument('--report',type=Path)
    ap.add_argument('--legacy-core-only', action='store_true',
                    help='Explicit 21-operation compatibility mode for the original non-clinic fixture only.')
    ap.add_argument('--receipt',type=Path,help='New private mode-0600 result for correlating this run with its owner UI; do not publish it.')
    args=ap.parse_args();api=args.api.rstrip('/')
    u=urlsplit(api); local=u.hostname in ('localhost','127.0.0.1','::1')
    check(not u.username and not u.password and not u.query and not u.fragment and u.path=='/api/v1'
          and ((local and u.scheme=='http') or api==STAGING), 'select explicit isolated local or approved staging origin')
    check(os.getenv('STAGE6_SYNTHETIC_ONLY')=='1','opt in to the closed synthetic test')
    check(os.getenv('E2E_S6_OWNER_EMAIL',OWNER)==OWNER and os.environ.get('E2E_S6_OWNER_PASSWORD'), 'reserved owner credentials missing')
    f=json.loads(args.manifest.read_text());check(f.get('contractVersion')==1,'manifest contract')
    cid=str(UUID(f['companyId'])); grant=str(UUID(f['consents'][args.case])); rid=str(UUID(f['resourceId'])); sid=str(UUID(f['serviceId']))
    extended = not args.legacy_core_only
    if extended:
        check(f.get('specialtyId'), 'fresh isolated clinic fixture required for all 27 operations; old snapshots require --legacy-core-only')
        specialty = str(UUID(f['specialtyId']))
    else:
        check('specialtyId' not in f, 'do not skip the six clinic-profile checks on a fresh fixture')
    handlers=[NoRedirect()]
    if local:handlers.append(request.ProxyHandler({}))
    else:handlers.append(request.HTTPSHandler(context=ssl.create_default_context(cafile=os.getenv('SSL_CERT_FILE') or None)))
    http=request.build_opener(*handlers);out=[];bearer=None
    def api_call(path,data=None,*,expect=200):
        headers={'Accept':'application/json','Content-Type':'application/json'}
        if bearer:headers.update({'Authorization':'Bearer '+bearer,'X-Company-ID':cid})
        try:
            req=request.Request(api+path,headers=headers,data=None if data is None else json.dumps(data).encode())
            with http.open(req,timeout=42) as res:code=res.status;payload=res.read(262145)
        except error.HTTPError as exc:
            code=exc.code;payload=exc.read(4000)
        except (OSError,error.URLError): raise SystemExit('Transport failure at '+path+'; no write has been automatically retried.') from None
        try:r=json.loads(payload)
        except (ValueError, UnicodeError):r={}
        if code!=expect:
            reason=r.get('code','unknown') if isinstance(r,dict) else 'unknown'
            raise SystemExit(f'{path}: HTTP {code} (expected {expect}), code={reason if reason in ("gateway_invalid","gateway_not_found","gateway_conflict","gateway_denied","gateway_mode_denied","gateway_plan_denied","gateway_unavailable","gateway_consent_required","gateway_limit") else "not_disclosed"}')
        return r
    auth=api_call('/auth/login/',{'identifier':OWNER,'password':os.environ['E2E_S6_OWNER_PASSWORD']})
    check(auth.get('mfaRequired') and auth.get('challengeId'),'the normal owner MFA challenge was not returned')
    secret=base64.b32decode(os.environ['E2E_S6_OWNER_TOTP'])
    remaining=30-time.time()%30
    if remaining<5:time.sleep(remaining+.25)
    value=hmac.new(secret,struct.pack('>Q',int(time.time()//30)),hashlib.sha1).digest()
    otp=f'{(struct.unpack(">I",value[(value[-1]&15):(value[-1]&15)+4])[0]&0x7fffffff)%1000000:06d}'
    auth=api_call('/auth/mfa/verify/',{'challengeId':auth['challengeId'],'otp':otp});bearer=auth['token']
    status=api_call('/ai-gateway/status/')
    check(status['providerStatus']=='not_connected' and status['syntheticEnabled'] is True,'provider/tenant safety state')
    initial=api_call('/ai-gateway/start/',{'consentId':grant})
    session=initial['sessionId'];dialog=str(UUID(initial['conversationId']))
    check(initial['providerStatus']=='not_connected' and dialog!=grant,'ordinary new dialog from scoped consent')
    second=api_call('/ai-gateway/start/',{'consentId':grant});check(second['sessionId']==session and second['conversationId']==dialog,'idempotent conversation creation')
    writes={};report=out
    def call(name,inputs=None,*,key=None,replay=False,expect=200):
        data={'sessionId':session,'operation':name,'arguments':inputs or {}}
        if key:data['idempotencyKey']='s6_'+args.case+'_'+key
        r=api_call('/ai-gateway/invoke/',data,expect=expect)
        if expect!=200:
            check(r.get('code')=='gateway_conflict','safe business conflict mapping');report.append([name,'expected_conflict']);return
        check(r['mode']=='synthetic' and r['operation']==name and r['replayed'] is replay,'unexpected result from '+name)
        v=r['result']
        if key and replay:check(writes[key]==v,'replayed with different business result')
        elif key:writes[key]=v
        report.append([name,'replayed' if replay else 'ok']);return v
    cfg=call('get_assistant_config');kb=call('get_knowledge_base')
    check(cfg['configurationState']=='published' and cfg['configuration']['configuredMode']=='booking'
          and cfg['providerState']=='not_connected_in_gateway' and cfg['configurationVersion']==1, 'expected pinned synthetic config')
    check(kb['version']==cfg['version'] and any(x['title']=='Разрешённый порядок записи' for x in kb['items'])
          and all(x['title']!='Закрытая заметка' for x in kb['items']), 'allowlisted published facts')
    for name in ('get_company_info','get_branches','get_services','get_prices','get_working_hours','get_employees','get_faq'):call(name)
    initials=call('find_customer');check(not initials['found'],'this case has already been used; choose an unused consented case')
    num={'local':'0116','published':'0117','reserve':'0118'}[args.case]
    customer={'name':'Синтетический посетитель','phone':'+1202555'+num}
    contact=call('create_customer',customer,key='contact');check(contact['created'],'one new contact');call('create_customer',customer,key='contact',replay=True)
    check(call('find_customer')['contactId']==contact['contactId'],'bound contact')
    lead_data={'title':'Синтетическая запись','type':'booking'}
    lead=call('create_lead',lead_data,key='lead');check(lead['created'],'one new lead');call('create_lead',lead_data,key='lead',replay=True)
    # The caller may not reinterpret an already-consumed business idempotency key.
    call('create_lead',{'title':'Другая синтетическая запись','type':'booking'},key='lead',expect=409)
    if extended:
        change = {'leadId':lead['leadId'],'status':'in_progress'}
        updated = call('update_lead',change,key='update')
        call('update_lead',change,key='update',replay=True)
        ordinary = api_call('/business/crm/leads/'+lead['leadId']+'/')
        check(updated['status']==ordinary['status']=='in_progress' and ordinary['contactId']==contact['contactId'],
              'change not visible in the real lead card')
    d=(datetime.now(ZoneInfo(f['timezone'])).date()+timedelta(days=2)).isoformat()
    available=call('get_available_slots',{'resourceId':rid,'serviceId':sid,'date':d})
    check(available['configured'] and available['slots'],'ordinary calendar returned no free synthetic slot')
    booking={'resourceId':rid,'serviceId':sid,'startsAt':available['slots'][0]['startsAt'],'leadId':lead['leadId']}
    appt=call('create_booking',booking,key='booking');call('create_booking',booking,key='booking',replay=True)
    check(appt['status']=='held','calendar did not record held booking')
    # The normal human calendar has the same immutable booking and status.
    entry=api_call('/business/calendar/bookings/'+appt['bookingId']+'/')
    check(str(entry.get('id') or entry.get('bookingId') or '')==appt['bookingId'] and entry.get('status')=='held','normal calendar and gateway disagree')
    if extended:
        # Select an actual *free* alternative from the same calendar after
        # placing the first hold. Never invent an interval or another resource.
        def instant(value):
            return datetime.fromisoformat(value.replace('Z','+00:00'))
        later = call('get_available_slots',{'resourceId':rid,'serviceId':sid,'date':d})['slots']
        check(later and all(instant(x['startsAt'])!=instant(appt['startsAt']) for x in later),'initial hold did not block its slot')
        new_slot = later[-1]
        move={'bookingId':appt['bookingId'],'startsAt':new_slot['startsAt']}
        moved=call('reschedule_booking',move,key='move')
        call('reschedule_booking',move,key='move',replay=True)
        entry=api_call('/business/calendar/bookings/'+appt['bookingId']+'/')
        check(moved['bookingId']==appt['bookingId'] and instant(moved['startsAt'])==instant(entry['startsAt'])==instant(move['startsAt'])
              and instant(appt['startsAt'])!=instant(moved['startsAt']), 'calendar did not move the same booking')
        cancel={'bookingId':appt['bookingId']}
        cancelled=call('cancel_booking',cancel,key='cancel')
        call('cancel_booking',cancel,key='cancel',replay=True)
        entry=api_call('/business/calendar/bookings/'+appt['bookingId']+'/')
        check(cancelled['status']==entry['status']=='cancelled','ordinary calendar did not cancel the booking')
        reopened=call('get_available_slots',{'resourceId':rid,'serviceId':sid,'date':d})['slots']
        available_times={instant(x['startsAt']) for x in reopened}
        check({instant(appt['startsAt']),instant(moved['startsAt'])} <= available_times,'released slots did not reopen')
        window={'specialtyId':specialty,'startsAt':new_slot['startsAt'],'endsAt':new_slot['endsAt'],
                'consent':True,'contactPreference':'callback'}
        waiting=call('add_to_waitlist',window,key='join')
        call('add_to_waitlist',window,key='join',replay=True)
        current=call('get_waitlist_status',{'waitlistId':waiting['waitlistId']})
        cabinet=api_call('/business/clinic/overview/')
        matching=[r for r in cabinet['waiting'] if r['id']==waiting['waitlistId']]
        check(len(matching)==1 and current==waiting and current['state']==matching[0]['state']=='waiting'
              and current['position']==matching[0]['position'] and matching[0]['consentAt']
              and matching[0]['specialtyId']==specialty,'clinic did not record the consented wait')
        callback=call('request_callback',key='callback')
        call('request_callback',key='callback',replay=True)
        same=call('request_callback',key='callback_second')
        check(same==callback and not same['externalDelivery'] and same['state']=='saved_local'
              and same['objectId']!=lead['leadId'],'callback must be a distinct, deduplicated local task')
        ordinary=api_call('/business/crm/leads/'+same['objectId']+'/')
        check(ordinary['type']=='callback' and ordinary['contactId']==contact['contactId'],'callback absent from CRM')
    note=call('save_message',{'body':'Вымышленная служебная заметка.'},key='message')
    check(note['state']=='saved_local' and not note['externalDelivery'],'synthetic message falsely delivered')
    call('save_transcript',{'messageId':note['objectId'],'text':'Переданный тестовый текст.'},key='transcript')
    artifact=call('save_call',{'direction':'incoming','durationSeconds':0},key='call')
    check(artifact['state']=='synthetic_metadata_saved' and not artifact['externalDelivery'],'synthetic metadata')
    offline=call('send_notification',{'channel':'email'},key='offline');call('send_notification',{'channel':'email'},key='offline',replay=True)
    check(offline['state']=='external_unavailable' and not offline['externalDelivery'],'external channel not attested')
    notice=call('send_notification',{'channel':'in_app'},key='notice');call('send_notification',{'channel':'in_app'},key='notice',replay=True)
    check(not notice['externalDelivery'] and notice['state'] not in ('delivered','accepted'),'pretended external delivery')
    handover=call('transfer_to_operator',{},key='take');check(handover['state']=='operator','manual handover')
    call('save_summary',{'callId':artifact['objectId'],'text':'Передан вымышленный итог.'},key='summary')
    finished=call('finish_conversation',{},key='finish');call('finish_conversation',{},key='finish',replay=True)
    check(finished['state']=='closed' and not finished['externalDelivery'],'final disposition')
    final=api_call('/ai-gateway/status/');check(final['providerStatus']=='not_connected','provider status regressed')
    seen = {name for name,state in report if state=='ok'}
    check(seen==(EXPECTED if extended else EXPECTED-EXTENDED), 'incomplete HTTP operation coverage')
    observed = [event['kind'] for event in final['events'] if event['correlationId']==session]
    check('conversation.ended' in observed,'missing end event for this authenticated run')
    if extended:
        for name in ('lead.updated','booking.created','booking.rescheduled','booking.cancelled'):
            check(observed.count(name)==1,'wrong count for '+name)
        check(observed.count('slot.released')==2 and observed.count('lead.created')==2,
              'expected two released windows and two independent CRM leads')
    data={'contractVersion':1,'case':args.case,'distinctOperations':len(seen),'sessionEventTypes':sorted(set(observed)),'layer':'hosted application API' if not local else 'local HTTP','checks':report,
          'sameCalendarRecord':True,'scope':'owner MFA + explicitly consented synthetic conversation','state':'closed',
          'provider':'not_connected','unconfiguredExternalChannel':offline['state'],'internalNotification':notice['state'],
          'newBusinessRecords':{'conversation':1,'contact':1,'lead':2 if extended else 1,'booking':1,'wait':int(extended)},
          'bookingFinalState':'cancelled' if extended else 'held','externalDeliveries':0,'paidRequests':0}
    if args.receipt:
        # Session correlation is a private opaque identifier, not authorization.
        # Never print or include it in the public results summary.
        with os.fdopen(os.open(args.receipt,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as fh:
            json.dump({'case':args.case,'correlationId':str(UUID(session))},fh)
    if args.report:args.report.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')
    print('Gateway v1 synthetic normal HTTP:',len(report),'operation assertions,',len(seen),'distinct operations; CRM, same calendar, manual handover, replay, honest unavailable external channel and completion passed; no providers.')
if __name__=='__main__':main()
