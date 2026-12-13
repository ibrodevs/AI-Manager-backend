from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from rest_framework.test import APIClient
from core import models as m
from core.auth import issue_session
from core.middleware import set_tenant
from core.platform_access import PREFIX
from core.platform5.moderation_fixture import seed_moderation
from core.platform5.moderation_models import ModerationReviewEvent,ModerationQueue
from core.platform5.access_models import PlatformOperationAudit
from core.platform5 import moderation
BASE='/api/v1/platform-management/moderation/'
class ModerationLifecycle(TestCase):
    def setUp(self):
        U=get_user_model();self.owner=U.objects.create_user('s5.owner@example.invalid')
        self.mod=U.objects.create_user('s5.mod@example.invalid',is_staff=True);self.mod.groups.add(Group.objects.get(name=PREFIX+'moderator'))
        other=U.objects.create_user('s5.sales@example.invalid',is_staff=True);other.groups.add(Group.objects.get(name=PREFIX+'sales'))
        self.c=m.Company.objects.create(name='Synthetic review',sphere='service',timezone='Asia/Bishkek',country='KG',contact_email='review@example.invalid')
        set_tenant(self.c.pk);m.Membership.objects.create(user=self.owner,company=self.c,role='owner')
        seed_moderation(self.c,self.owner)
        self.own=self.client_for(self.owner,True);self.staff=self.client_for(self.mod,True);self.denied=self.client_for(other,True)
    def client_for(self,user,mfa=False):
        client=APIClient();client.credentials(HTTP_AUTHORIZATION='Bearer '+issue_session(user,verified=mfa),HTTP_X_COMPANY_ID=str(self.c.pk));return client
    def send(self,client,path,data,code=200):
        r=client.post(BASE+path,data,format='json');self.assertEqual(r.status_code,code, getattr(r,'data',{}) if code!=403 else 'Access denied');return r.data
    def submit(self):
        first=self.own.get(BASE+'owner/');self.assertEqual(first.status_code,200)
        self.assertEqual(first.data['missing'],[]);self.assertEqual(first.data['state'],'draft')
        first=self.send(self.own,'owner/',{'action':'prepare','revision':0})
        return self.send(self.own,'owner/',{'action':'submit','revision':first['revision']})
    def dec(self,v,decision,code=200,checks=None):
        return self.send(self.staff,f'{self.c.pk}/decision/',{'reason':'Review case 005','decision':decision,'note':'Тестовое решение собственнику','revision':v['revision'],'checklist':checks or {}},code)
    def test_versioned_feedback_resubmit_and_approval_without_external_activation(self):
        v=self.submit();self.assertEqual(v['state'],'queued')
        v=self.dec(v,'changes_requested');proposed=self.send(self.own,'owner/',{'action':'correct','revision':v['revision'],'contactEmail':'corrected@example.invalid','note':'Исправлен рабочий контакт'})
        self.assertEqual(proposed['material']['contactEmail'],'corrected@example.invalid')
        self.send(self.own,'owner/',{'action':'submit','revision':v['revision']},409)
        q=self.send(self.own,'owner/',{'action':'submit','revision':proposed['revision']})
        self.dec(q,'approved',400);result=self.dec(q,'approved',checks=dict.fromkeys(q['checks'],True))
        self.assertEqual(result['state'],'approved');self.assertFalse(result['externalActivation']);self.c.refresh_from_db()
        self.assertEqual((self.c.status,self.c.ai_mode),('active','off'));self.assertFalse(m.PhoneNumber.objects.filter(company=self.c).exists())
        self.assertFalse(m.Integration.objects.filter(company=self.c,status='connected').exists());self.assertEqual([x['event'] for x in result['history']],['decision','submitted','corrected','decision','submitted','prepared'])
        self.assertTrue(PlatformOperationAudit.objects.filter(actor=self.mod,action='moderation.approved',reason='Review case 005').exists())
        self.assertIn('не подтверждена',result['notice']);self.assertEqual(result['history'][0]['knowledgeVersion'],1)
    def test_current_internal_department_reason_and_queue_are_enforced(self):
        self.submit();data={'reason':'Review case 010'}
        self.send(self.denied,'queue/',data,403);self.send(self.denied,f'{self.c.pk}/open/',data,403)
        self.send(self.staff,'queue/',{'reason':'no'},400)
        directory=self.send(self.staff,'queue/',data)['items'];self.assertEqual(len(directory),1);self.assertNotIn('material',directory[0])
        detail=self.send(self.staff,f'{self.c.pk}/open/',data);self.assertEqual(detail['material']['name'],self.c.name)
        self.mod.groups.clear();self.send(self.staff,f'{self.c.pk}/open/',data,403)
    def test_sensitive_review_and_changed_material_fail_closed(self):
        v=self.submit();self.c.contact_email='new@example.invalid';self.c.save(update_fields=['contact_email'])
        preview=self.send(self.staff,f'{self.c.pk}/open/',{'reason':'Review case 011'})
        self.assertEqual(preview['material']['contactEmail'],'review@example.invalid')
        self.dec(v,'approved',409,dict.fromkeys(v['checks'],True))
        self.c.sphere='polyclinic';self.assertIn('sensitive',moderation.required(self.c))
    def test_block_reopen_never_activates_external_account(self):
        q=self.submit();q=self.dec(q,'rejected');self.assertEqual(q['state'],'rejected')
        self.send(self.own,'owner/',{'action':'submit','revision':q['revision']},409)
        q=self.dec(q,'blocked');self.assertEqual(q['state'],'blocked');self.c.refresh_from_db();self.assertEqual(self.c.status,'suspended')
        q=self.dec(q,'reopen');self.c.refresh_from_db();self.assertEqual((q['state'],self.c.status),('changes_requested','onboarding'))

    def test_single_company_activation_cap_suspension_and_recovery(self):
        from core.identity_models import VerifiedContact
        from .plan_fixture import DEFAULT_LIMITS
        from core.auth import cipher
        import base64, secrets
        self.owner.email=self.owner.username;self.owner.save(update_fields=['email'])
        VerifiedContact.objects.create(user=self.owner,channel='email',value=self.owner.email)
        m.MFADevice.objects.create(user=self.owner,confirmed=True,encrypted_secret=cipher().encrypt(base64.b32encode(secrets.token_bytes(20))).decode())
        new=self.own.post('/api/v1/org/companies/',{'name':'Изолированная сквозная компания','sphere':'service','country':'KG','timezone':'Asia/Bishkek','contactEmail':'s5.case@example.invalid'},format='json')
        self.assertEqual(new.status_code,201,new.data);self.c=m.Company.objects.get(pk=new.data['id'])
        seed_moderation(self.c,self.owner);self.own=self.client_for(self.owner,True)
        queued=self.submit();approved=self.dec(queued,'approved',checks=dict.fromkeys(queued['checks'],True))
        self.assertEqual(approved['state'],'approved')
        user=get_user_model().objects.create_user('s5.release@example.invalid',is_staff=True,is_superuser=True)
        platform=self.client_for(user,True);plans='/api/v1/platform-management/plans/'
        v=platform.post(plans,{'code':'start','label':'Синтетический сквозной тариф','limits':{**DEFAULT_LIMITS,'branches':1},'state':'draft','reason':'Сквозная проверка доступа','expectedVersion':0},format='json')
        self.assertEqual(v.status_code,201,v.data)
        assign=platform.put(plans+f'assignments/{self.c.pk}/',{'versionId':v.data['id'],'expectedRevision':0,'active':True,'reason':'Ручная активация в стендовом примере'},format='json')
        self.assertEqual(assign.status_code,200,assign.data)
        branches='/api/v1/org/branches/';set_tenant(self.c.pk);first=m.Branch.objects.filter(company=self.c).first();self.assertIsNotNone(first)
        over=self.own.post(branches,{'name':'Сверх лимита'},format='json');self.assertEqual(over.status_code,409,over.data)
        updated=self.own.patch(branches+str(first.pk)+'/',{'name':'Разрешённое изменение'},format='json');self.assertEqual(updated.status_code,200,updated.data)
        target=f'/api/v1/platform-management/control/companies/{self.c.pk}/'
        for state,expect in [('suspended',404),('active',200)]:
            changed=platform.patch(target,{'status':state,'reason':'Плановая проверка доступности кабинета'},format='json');self.assertEqual(changed.status_code,200,changed.data)
            actual=self.own.get('/api/v1/read/getCompany/');self.assertEqual(actual.status_code,expect,actual.data)
            if expect==200:self.assertEqual(str(actual.data['id']),str(self.c.pk))
            else:self.assertNotIn('name',actual.data)
        self.c.refresh_from_db();self.assertEqual(self.c.ai_mode,'off')
        self.assertEqual(PlatformOperationAudit.objects.filter(actor=user,action='company.status').count(),2)
