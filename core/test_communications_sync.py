from uuid import uuid4
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient
from . import models as m
from .auth import issue_session
from .communications.models_sync import SyncAttempt,SyncMapping
from .communications.sync import wire_preview
from .communications.sync_catalog import SPECS
from .middleware import set_tenant
class SyncTests(TestCase):
    def setUp(self):
        self.clients=[]; self.companies=[]
        for i in range(2):
            c=m.Company.objects.create(name=f'Synthetic {i}',status='active');set_tenant(c.pk)
            u=get_user_model().objects.create_user(username=f'sync{i}@example.invalid')
            m.Membership.objects.create(company=c,user=u,role='owner')
            client=APIClient();client.credentials(HTTP_AUTHORIZATION='Bearer '+issue_session(u,verified=True),HTTP_X_COMPANY_ID=str(c.id))
            self.clients.append(client);self.companies.append(c)
        c=self.companies[0];set_tenant(c.pk)
        self.lead=m.Lead.objects.create(company=c,title='Internal only',type='other',number=1,status='new')
        self.url='/api/v1/communications/sync/google_sheets/'
    def setup_link(self):
        a=self.clients[0];r=a.put(self.url,{'target':'s4-sheet'},format='json');self.assertEqual(r.status_code,201)
        r=a.post(self.url+'mappings/',{'localId':str(self.lead.pk),'remoteId':'row2'},format='json');self.assertEqual(r.status_code,201,r.data)
        return r.data['id']
    def test_server_persists_one_plan_and_never_reports_external_delivery(self):
        mid=self.setup_link();a=self.clients[0];args={'mappingId':mid,'eventId':str(uuid4()),'expectedRevision':1}
        for status in (201,200):
            r=a.post(self.url+'attempts/',args,format='json');self.assertEqual(r.status_code,status,r.data)
            self.assertEqual(r.data['status'],'awaiting_external');self.assertFalse(r.data['externalDelivery'])
            self.assertNotIn('Internal only',str(r.data));self.assertEqual(r.data['plan']['fields']['valueInputOption'],'RAW')
        self.assertEqual(a.get(self.url).data['history'][0]['reason'],'no_approved_test_connection')
        self.assertEqual(a.delete(self.url).status_code,204);self.assertEqual(a.get(self.url).data['history'][0]['status'],'cancelled')
    def test_changed_source_requires_review_before_new_plan(self):
        mid=self.setup_link();a=self.clients[0];self.lead.status='won';self.lead.save(update_fields=['status'])
        args={'mappingId':mid,'eventId':str(uuid4()),'expectedRevision':1}
        self.assertEqual(a.post(self.url+'attempts/',args,format='json').data['status'],'conflict')
        mapping = a.get(self.url).data["mappings"][0]
        self.assertTrue(mapping["canReview"])
        self.assertFalse(mapping["canPlan"])
        self.assertEqual(self._plan(mid).status_code,409)
        rr=a.post(self.url+f'mappings/{mid}/review/',{'expectedRevision':1,'remoteVersion':'v1'},format='json')
        self.assertEqual(rr.status_code,200);args.update(eventId=str(uuid4()),expectedRevision=2)
        reviewed = a.get(self.url).data["mappings"][0]
        self.assertTrue(reviewed["canPlan"])
        self.assertEqual(reviewed["latestAttempt"]["status"],"conflict")
        self.assertEqual(self._plan(mid).status_code,409)
        self.assertEqual(a.post(self.url+'attempts/',args,format='json').data['status'],'awaiting_external')
    def test_configuration_and_selected_objects_stay_in_own_company(self):
        mid=self.setup_link();a,b=self.clients
        self.assertEqual(b.get(self.url).status_code,404)
        b.put(self.url,{'target':'own'},format='json')
        self.assertEqual(b.get(self.url+'sources/').data['items'],[])
        self.assertEqual(b.post(self.url+'mappings/',{'localId':str(self.lead.pk),'remoteId':'row2'},format='json').status_code,404)
        self.assertEqual(b.post(self.url+'attempts/',{'mappingId':mid,'eventId':str(uuid4()),'expectedRevision':1},format='json').status_code,404)
        self.assertEqual(len(a.get(self.url).data['mappings']),1)
    def test_official_catalog_contracts_have_no_implicit_network_or_personal_fields(self):
        from types import SimpleNamespace as N
        obj={'id':str(uuid4()),'number':2,'status':'new','start':'2027-01-01T10:00:00Z','end':'2027-01-01T11:00:00Z'}
        for k in SPECS:
            p=wire_preview(N(provider=k,target='test_target'),N(remote_id='test-id',remote_version='v1'),obj)
            self.assertIn('operation',p);self.assertNotIn('token',str(p))
        self.assertEqual(len(self.clients[0].get('/api/v1/communications/sync/').data['items']),8)

    def test_exchange_requires_matching_tenant_grant_and_records_only_classified_result(self):
        from unittest.mock import Mock
        from .communications.sync import execute_approved_attempt
        from .communications.sync_exchange import Authorization,WireResponse
        mid=self.setup_link();a=self.clients[0];cid=self.companies[0].id
        aid=a.post(self.url+'attempts/',{'mappingId':mid,'eventId':str(uuid4()),'expectedRevision':1},format='json').data['id']
        grant=Authorization('google_sheets','s4-sheet',True)
        wire=Mock(return_value=WireResponse(200,{'values':[['row2','1','new']]},{}))
        self.assertEqual(execute_approved_attempt(cid,aid,authorized_company_id=self.companies[1].id,authorization=grant,transport=wire,sheets_range='Lab!A2:C2'),'awaiting_external')
        wire.assert_not_called()
        # Fixture transport has no HTTP capability and returns only a stable key + two non-personal fields.
        self.assertEqual(execute_approved_attempt(cid,aid,authorized_company_id=cid,authorization=grant,transport=wire,sheets_range='Lab!A2:C2'),'read')
        self.assertEqual(execute_approved_attempt(cid,aid,authorized_company_id=cid,authorization=grant,transport=wire,sheets_range='Lab!A2:C2'),'read')
        self.assertEqual(wire.call_count,1);self.assertFalse(a.get(self.url).data['history'][0]['externalDelivery'])

    def _plan(self, mid, **data):
        return self.clients[0].post(self.url+"attempts/", {
            "mappingId":mid, "eventId":str(uuid4()), "expectedRevision":1, **data
        }, format="json")

    def _execute(self, attempt_id, transport, **kwargs):
        from .communications.sync import execute_approved_attempt
        from .communications.sync_exchange import Authorization
        cid = self.companies[0].pk
        return execute_approved_attempt(cid, attempt_id, authorized_company_id=cid,
            authorization=Authorization("google_sheets", "s4-sheet", True, True),
            transport=transport, sheets_range="Lab!A2:C2", **kwargs)

    def test_latest_reviewed_retry_is_read_only_and_replays_the_same_event(self):
        from unittest.mock import Mock
        from .communications.sync_exchange import WireResponse
        from .communications.delivery_worker import tick
        a, cid = self.clients[0], self.companies[0].pk
        mid = self.setup_link()
        first = self._plan(mid).data
        self.assertEqual(self._plan(mid).status_code, 409)
        transport = Mock(side_effect=TimeoutError("synthetic transport detail"))
        self.assertEqual(self._execute(first["id"], transport), "retry")
        before = a.get(self.url).data
        self.assertNotIn("synthetic transport detail", str(before))
        self.assertIsNone(before["history"][0]["notificationId"])
        self.assertTrue(before["history"][0]["retryAllowed"])
        self.assertEqual(before["history"][0]["reason"], "read_transport_failure")
        self.assertEqual(before["history"][0], before["mappings"][0]["latestAttempt"])
        self.assertFalse(before["mappings"][0]["canPlan"] or before["mappings"][0]["canReview"])
        self.assertEqual(self._plan(mid).status_code, 409)
        self.assertEqual(self._plan(mid, retryOf=first["id"], expectedRevision=2).status_code, 409)
        self.assertEqual(self._plan(mid, retryOf=str(uuid4())).status_code, 409)
        set_tenant(cid)
        self.assertEqual(tick(cid)["failed"], 0)
        receipt = a.get(self.url).data["history"][0]["notificationId"]
        self.assertTrue(receipt)
        set_tenant(cid)
        self.assertEqual(str(m.Notification.objects.get(company_id=cid, kind="integration.error").pk), receipt)
        # A later admin can read integration state, not someone else's receipt.
        viewer = get_user_model().objects.create_user(username="new.admin@example.invalid")
        m.Membership.objects.create(company_id=cid, user=viewer, role="admin", permissions={"integrations":True})
        admin = APIClient()
        admin.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(viewer,verified=True),HTTP_X_COMPANY_ID=str(cid))
        self.assertIsNone(admin.get(self.url).data["history"][0]["notificationId"])

        arg = {"eventId":str(uuid4()), "retryOf":first["id"]}
        retry = self._plan(mid, **arg)
        self.assertEqual(retry.status_code, 201)
        self.assertEqual(retry.data["plan"], {"operation":"reviewed_read_only", "write":False})
        self.assertEqual(retry.data["reason"], "reviewed_read_only")
        self.assertEqual(self._plan(mid, **arg).status_code, 200)
        self.assertEqual(self._plan(mid, eventId=arg["eventId"]).status_code, 409)
        self.assertEqual(self._plan(mid, retryOf=first["id"]).status_code, 409)
        self.assertEqual(self._plan(mid).status_code, 409)
        attempt = retry.data["id"]
        wire = Mock(return_value=WireResponse(200, {"values":[["row2","1","new"]]}))
        self.assertEqual(self._execute(attempt, wire, write=True), "awaiting_external")
        wire.assert_not_called()
        self.assertEqual(self._execute(attempt, wire), "read")
        self.assertEqual(wire.call_count, 1)
        self.assertEqual(wire.call_args.args[0].method, "GET")
        self.assertEqual(self._plan(mid, **arg).data["id"], attempt)
        self.assertEqual(self._plan(mid, retryOf=first["id"]).status_code, 409)
        detail = a.get(self.url).data
        self.assertEqual([x["status"] for x in detail["history"]], ["read","retry"])
        self.assertFalse(any(x["externalDelivery"] or x["retryAllowed"] for x in detail["history"]))
        self.assertEqual(detail["history"][1]["notificationId"], receipt)
        self.assertTrue(detail["mappings"][0]["canPlan"])
        self.assertTrue(all(x["finishedAt"] and x["mappingId"] == mid for x in detail["history"]))
        set_tenant(cid)
        self.assertEqual(m.Audit.objects.filter(company_id=cid, action="integration.sync.plan").count(), 2)
        self.assertTrue(m.Audit.objects.filter(company_id=cid, action="integration.sync.plan",
            after__retryOf=first["id"], after__attempt=attempt, after__revision=1).exists())

    def test_old_failure_outside_history_keeps_its_own_mapping_and_freshness(self):
        from .communications.sync_exchange import WireResponse
        mid = self.setup_link()
        first = self._plan(mid).data
        self.assertEqual(self._execute(first["id"], lambda _: WireResponse(503, {})), "retry")
        cid = self.companies[0].pk
        set_tenant(cid)
        original = SyncMapping.objects.get(pk=mid)
        lead2 = m.Lead.objects.create(company_id=cid, title="Second", type="other", number=2, status="new")
        a = self.clients[0]
        other = a.post(self.url+"mappings/", {"localId":str(lead2.pk), "remoteId":"row3"},format="json").data["id"]
        set_tenant(cid)
        SyncAttempt.objects.bulk_create([SyncAttempt(company_id=cid, connection_id=original.connection_id,
            mapping_id=other, event_id=uuid4(), fingerprint="synthetic", status="read", reason="stable_row_snapshot_read")
            for _ in range(61)])
        data = a.get(self.url).data
        self.assertEqual(len(data["history"]), 60)
        self.assertNotIn(first["id"], [x["id"] for x in data["history"]])
        self.assertTrue(data["mappings"][0]["latestAttempt"]["retryAllowed"])
        self.assertEqual(self._plan(other, retryOf=first["id"]).status_code, 409)
        set_tenant(cid)
        self.lead.status="in_progress"
        self.lead.save(update_fields=["status"])
        changed = a.get(self.url).data["mappings"][0]
        self.assertFalse(changed["latestAttempt"]["retryAllowed"] or changed["canPlan"])
        self.assertTrue(changed["canReview"])
        self.assertEqual(self._plan(mid, retryOf=first["id"]).status_code, 409)

    def test_rate_limit_or_other_non_read_reason_is_not_a_reviewed_retry(self):
        from .communications.sync_exchange import WireResponse
        mid = self.setup_link()
        first = self._plan(mid).data
        self.assertEqual(self._execute(first["id"], lambda _: WireResponse(429, {})), "retry")
        item = self.clients[0].get(self.url).data["history"][0]
        self.assertEqual(item["reason"], "provider_rate_limit")
        self.assertFalse(item["retryAllowed"])
        self.assertEqual(self._plan(mid, retryOf=first["id"]).status_code, 409)
        self.assertEqual(self._plan(mid).status_code, 409)

    def _legacy_pending(self, mid):
        set_tenant(self.companies[0].pk)
        mapping = SyncMapping.objects.get(pk=mid)
        return SyncAttempt.objects.create(company=self.companies[0], connection=mapping.connection,
            mapping=mapping, event_id=uuid4(), fingerprint=mapping.fingerprint,
            expected_remote_version=mapping.remote_version, status="awaiting_external",
            reason="no_approved_test_connection")

    def test_historical_unknown_blocks_all_new_work_after_disconnect_and_reconnect(self):
        from unittest.mock import Mock
        from django.utils import timezone
        a, mid = self.clients[0], self.setup_link()
        old = self._legacy_pending(mid)
        old.status, old.reason, old.finished_at = "unknown", "write_ack_unknown", timezone.now()
        old.save(update_fields=["status","reason","finished_at"])
        newer = self._legacy_pending(mid)
        wire = Mock()
        self.assertEqual(self._execute(newer.pk, wire), "awaiting_external")
        self.assertEqual(self._execute(old.pk, wire), "unknown")
        wire.assert_not_called()
        self.assertEqual(a.delete(self.url).status_code, 204)
        revision = a.put(self.url, {"target":"s4-sheet"}, format="json").data["revision"]
        item = a.get(self.url).data
        self.assertEqual([x["status"] for x in item["history"]], ["cancelled","unknown"])
        self.assertFalse(any(x["retryAllowed"] for x in item["history"]))
        self.assertFalse(item["mappings"][0]["canPlan"] or item["mappings"][0]["canReview"])
        self.assertEqual(self._plan(mid, expectedRevision=revision).status_code, 409)
        self.assertEqual(self._plan(mid, expectedRevision=revision, retryOf=str(old.pk)).status_code, 409)
        detail = self.url+f"mappings/{mid}/"
        self.assertEqual(a.post(detail+"review/", {"remoteVersion":"v2","expectedRevision":revision},format="json").status_code, 409)
        self.assertEqual(a.delete(detail).status_code, 409)
        self.assertEqual(a.get(self.url).data["history"][1]["status"], "unknown")

    def test_legacy_multiple_pending_and_disconnect_during_read_preserve_history(self):
        from unittest.mock import Mock
        from .communications.sync_exchange import WireResponse
        a, mid = self.clients[0], self.setup_link()
        older, newer = self._legacy_pending(mid), self._legacy_pending(mid)
        wire = Mock()
        self.assertEqual(self._execute(older.pk, wire), "cancelled")
        wire.assert_not_called()
        observed = []
        def read(_):
            observed.append(a.get(self.url).data["mappings"][0]["latestAttempt"]["status"])
            observed.append(a.post(self.url+f"mappings/{mid}/review/",
                {"expectedRevision":1,"remoteVersion":"v1"}, format="json").status_code)
            observed.append(self._plan(mid).status_code)
            observed.append(a.delete(self.url).status_code)
            return WireResponse(200, {"values":[["row2","1","new"]]})
        self.assertEqual(self._execute(newer.pk, read), "conflict")
        self.assertEqual(observed, ["processing",409,409,204])
        self.assertEqual([x["reason"] for x in a.get(self.url).data["history"]],
                         ["connection_changed_after_read","superseded_plan"])
