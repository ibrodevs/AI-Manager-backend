"""Synthetic official protocol fixtures. This test transport never opens a socket."""
from unittest import TestCase
from .sync_exchange import Authorization, WireResponse, calendar_page, run_exchange

UID="00000000-0000-4000-8000-000000000010"
CALENDAR="disposable-calendar@group.calendar.google.com"
REMOTE="test-event-001"
START="2026-12-12T10:15:00+06:00"
END="2026-12-12T10:45:00+06:00"

def plan(**changes):
    return {
        "operation":"calendar.events.patch","target":CALENDAR,"remoteId":REMOTE,"ifVersion":'"before"',
        "fields":{"start":{"dateTime":START},"end":{"dateTime":END},"extendedProperties":{"private":{"allManagerId":UID}}},
        **changes,
    }

def event(**changes):
    return {"id":REMOTE,"etag":'"before"',"status":"confirmed","visibility":"private","eventType":"default",
            "extendedProperties":{"private":{"allManagerId":UID,"foreignSetting":"preserve"}},
            "start":{"dateTime":"2026-12-12T10:00:00+06:00"},"end":{"dateTime":"2026-12-12T10:30:00+06:00"},**changes}

class FixtureTransport:
    def __init__(self,*replies):
        self.replies=list(replies)
        self.calls=[]

    def __call__(self,request):
        self.calls.append(request)
        if not self.replies:
            raise AssertionError("No additional request allowed by fixture")
        value=self.replies.pop(0)
        if isinstance(value,Exception):
            raise value
        return value

class SyncExchangeTests(TestCase):
    auth=Authorization("google_calendar",CALENDAR,True,True)

    def test_calendar_reads_and_then_patches_only_after_strong_etag_matches(self):
        changed=event(etag='"after"',start={"dateTime":START},end={"dateTime":END})
        t=FixtureTransport(WireResponse(200,event()),WireResponse(200,changed))
        result=run_exchange(plan(),authorization=self.auth,transport=t,write=True)
        self.assertEqual((result.status,result.changed,result.remote_version),("updated",True,'"after"'))
        self.assertEqual([r.method for r in t.calls],["GET","PATCH"])
        update=t.calls[1]
        self.assertEqual(update.host,"www.googleapis.com")
        self.assertEqual(update.path,"/calendar/v3/calendars/disposable-calendar%40group.calendar.google.com/events/test-event-001")
        self.assertEqual(update.headers,{"If-Match":'"before"'})
        self.assertEqual(update.query["sendUpdates"],"none")
        self.assertEqual(update.data,{"start":{"dateTime":START},"end":{"dateTime":END}})
        self.assertNotIn("foreignSetting",str(update))
        self.assertEqual(len(result.remote_fingerprint),64)

    def test_calendar_read_and_stable_replay_do_not_write(self):
        live=event(start={"dateTime":"2026-12-12T04:15:00Z"},end={"dateTime":"2026-12-12T04:45:00Z"})
        for mode,status in [(False,"read"),(True,"unchanged")]:
            t=FixtureTransport(WireResponse(200,live))
            result=run_exchange(plan(),authorization=self.auth,transport=t,write=mode)
            self.assertEqual(result.status,status)
            self.assertEqual([r.method for r in t.calls],["GET"])

    def test_no_authorization_or_precondition_means_no_call(self):
        read_only=Authorization("google_calendar",CALENDAR,True)
        for auth,p in [(read_only,plan()),(self.auth,plan(ifVersion="")),(self.auth,plan(ifVersion='W/"legacy"')),(self.auth,plan(target="primary"))]:
            t=FixtureTransport()
            result=run_exchange(p,authorization=auth,transport=t,write=True)
            self.assertEqual(result.status,"blocked")
            self.assertFalse(t.calls)
        self.assertEqual(run_exchange(plan()).status,"blocked")

    def test_calendar_never_overwrites_conflict_or_unmapped_event(self):
        for custom,expected in [({"etag":'"different"'},"remote_version_changed"),
                               ({"extendedProperties":{}},"remote_mapping_marker_mismatch"),
                               ({"attendees":[{"responseStatus":"accepted"}]},"calendar_event_outside_private_test_scope"),
                               ({"visibility":"default"},"calendar_event_outside_private_test_scope")]:
            t=FixtureTransport(WireResponse(200,event(**custom)))
            result=run_exchange(plan(),authorization=self.auth,transport=t,write=True)
            self.assertEqual(result.reason,expected)
            self.assertEqual([r.method for r in t.calls],["GET"])

    def test_provider_race_after_read_and_unknown_ack_never_retries(self):
        for response,state in [(WireResponse(412,{"error":{"message":"not for reporting"}}),"conflict"),
                               (TimeoutError("never include this text"),"unknown"),(WireResponse(200,{}),"unknown")]:
            t=FixtureTransport(WireResponse(200,event()),response)
            outcome=run_exchange(plan(),authorization=self.auth,transport=t,write=True)
            self.assertEqual(outcome.status,state)
            self.assertEqual([r.method for r in t.calls],["GET","PATCH"])
            self.assertNotIn("never include",outcome.reason)
        t=FixtureTransport(WireResponse(429,{},{"Retry-After":"180"}))
        outcome=run_exchange(plan(),authorization=self.auth,transport=t)
        self.assertEqual((outcome.status,outcome.retry_after),("retry",180))

    def test_calendar_cursor_expiry_and_pagination_never_delete_local_records(self):
        t=FixtureTransport(WireResponse(200,{"items":[{"id":REMOTE,"status":"cancelled"}],"nextPageToken":"page-safe"}))
        result=calendar_page(CALENDAR,authorization=self.auth,transport=t,cursor="cursor-safe")
        self.assertEqual((result.status,result.next_page,result.items),("read","page-safe",((REMOTE,"",True),)))
        self.assertEqual(t.calls[0].query["syncToken"],"cursor-safe")
        t=FixtureTransport(WireResponse(410,{}))
        self.assertEqual(calendar_page(CALENDAR,authorization=self.auth,transport=t,cursor="expired").status,"reset_required")
        self.assertEqual([r.method for r in t.calls],["GET"])

    def test_sheets_stable_key_and_crm_scope_read_only(self):
        target="isolated-spreadsheet"
        sheet={"operation":"spreadsheets.values.batchUpdate","target":target,"stableRowKey":"existing"}
        auth=Authorization("google_sheets",target,True,True)
        t=FixtureTransport(WireResponse(200,{"values":[["different","42","new"],["existing","31","won"]]}))
        self.assertEqual(run_exchange(sheet,authorization=auth,transport=t,sheets_range="'Тест лист'!A1:C20").status,"read")
        self.assertEqual(t.calls[0].host,"sheets.googleapis.com")
        self.assertTrue(t.calls[0].path.endswith("A1%3AC20"))
        duplicate=FixtureTransport(WireResponse(200,{"values":[["existing"],["existing"]]}))
        self.assertEqual(run_exchange(sheet,authorization=auth,transport=duplicate,sheets_range="Sandbox!A1:C20").status,"conflict")
        fixture=[
            ("google_sheets",sheet,"isolated-spreadsheet",{}, ""),
            ("bitrix24",{"operation":"crm.item.update","target":"sandbox.bitrix24.com","remoteId":"11"},
             "sandbox.bitrix24.com",{"result":{"item":{"id":11,"updatedTime":"2026-10-01T00:00:00+00:00","title":"not copied"}}},"sandbox.bitrix24.com"),
            ("amocrm",{"operation":"PATCH /api/v4/leads/{id}","target":"sandbox.amocrm.ru","remoteId":"12"},
             "sandbox.amocrm.ru",{"id":12,"updated_at":1700000000,"name":"not copied"},"sandbox.amocrm.ru"),
        ]
        for provider,p,target,response,host in fixture:
            with self.subTest(provider=provider):
                grant=Authorization(provider,target,True,True)
                t=FixtureTransport(WireResponse(200,response))
                self.assertEqual(run_exchange(p,authorization=grant,transport=t,write=True).reason,"provider_atomic_precondition_unavailable")
                self.assertEqual(t.calls,[])
                if host:
                    result=run_exchange(p,authorization=grant,transport=t)
                    self.assertEqual(result.status,"read")
                    self.assertEqual(t.calls[0].host,host)
                    self.assertNotIn("not copied",str(result))
