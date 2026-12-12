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
        rr=a.post(self.url+f'mappings/{mid}/review/',{'expectedRevision':1,'remoteVersion':'v1'},format='json')
        self.assertEqual(rr.status_code,200);args.update(eventId=str(uuid4()),expectedRevision=2)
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
