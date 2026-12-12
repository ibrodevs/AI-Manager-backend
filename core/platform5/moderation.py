"""Manually review only the material the owner submitted; never grant tenant access to platform staff."""
import hashlib, json
from types import SimpleNamespace
from django.db import connection,transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError, APIException
from rest_framework.response import Response
from rest_framework.views import APIView
from core import business_onboarding as wizard, models as m
from core.business_onboarding_models import BusinessOnboarding
from core.organization import StrictSerializer, owner_context, prepare
from .access import require_internal, audit_internal, company_scope, company_directory
from .moderation_models import ModerationQueue, ModerationReviewEvent as Event

STATES=('draft','preparing','queued','changes_requested','approved','rejected','blocked')
CHECKS={'profile':'Сведения и рабочий контакт компании','knowledge':'Опубликованная база знаний и действующие услуги',
        'bounds':'Границы обслуживания и передача человеку','no_activation':'Каналы и AI не включаются решением'}
SENSITIVE_CHECK='sensitive'
REASONS_LABEL={'draft':'Черновик','preparing':'Готовится к проверке','queued':'На модерации','changes_requested':'Требуются исправления','approved':'Одобрено','rejected':'Отклонено','blocked':'Заблокировано'}
class Conflict(APIException):
    status_code=409
    default_detail='Карточка уже изменилась. Обновите её перед действием.'
class OwnerInput(StrictSerializer):
    action=serializers.ChoiceField(choices=('prepare','correct','submit'))
    revision=serializers.IntegerField(min_value=0)
    note=serializers.CharField(max_length=1500,required=False,allow_blank=True)
    contactEmail=serializers.EmailField(required=False)
class ReasonInput(StrictSerializer):
    reason=serializers.CharField(max_length=150)
class DecideInput(ReasonInput):
    decision=serializers.ChoiceField(choices=('changes_requested','approved','rejected','blocked','reopen'))
    revision=serializers.IntegerField(min_value=1)
    note=serializers.CharField(min_length=3,max_length=1500)
    checklist=serializers.DictField(child=serializers.BooleanField(),required=False)
class ReviewHistoryOutput(serializers.Serializer):
    revision=serializers.IntegerField()
    event=serializers.CharField()
    state=serializers.CharField()
    stateLabel=serializers.CharField()
    note=serializers.CharField(allow_blank=True)
    actor=serializers.CharField()
    at=serializers.DateTimeField()
    checklist=serializers.DictField(child=serializers.BooleanField())
    knowledgeVersion=serializers.IntegerField(allow_null=True)
class SubmittedMaterialOutput(serializers.Serializer):
    contactEmail=serializers.CharField(allow_blank=True)
    knowledgeVersion=serializers.IntegerField(allow_null=True)
    name=serializers.CharField(required=False)
    sphere=serializers.CharField(required=False)
    contactPhone=serializers.CharField(required=False,allow_blank=True)
    services=serializers.IntegerField(required=False)
    branches=serializers.IntegerField(required=False)
    serviceNames=serializers.ListField(child=serializers.CharField(),required=False)
    summary=serializers.CharField(required=False,allow_blank=True)
    stopTopics=serializers.ListField(child=serializers.CharField(),required=False)
    handoff=serializers.CharField(required=False,allow_blank=True)
class ModerationStateOutput(serializers.Serializer):
    companyId=serializers.UUIDField()
    name=serializers.CharField()
    state=serializers.CharField()
    stateLabel=serializers.CharField()
    revision=serializers.IntegerField()
    checks=serializers.DictField(child=serializers.CharField())
    missing=serializers.ListField(child=serializers.CharField())
    material=SubmittedMaterialOutput()
    history=ReviewHistoryOutput(many=True)
    notice=serializers.CharField()
    externalActivation=serializers.BooleanField()
class QueueItem(serializers.Serializer):
    companyId=serializers.UUIDField();name=serializers.CharField();state=serializers.CharField()
    label=serializers.CharField();revision=serializers.IntegerField();at=serializers.DateTimeField()
class ModerationQueueOutput(serializers.Serializer):
    items=QueueItem(many=True)
def events(company):
    return Event.objects.filter(company=company).order_by('-revision')
def required(company):
    sphere=company if isinstance(company,str) else company.sphere
    return {**CHECKS,**({SENSITIVE_CHECK:'Чувствительная сфера: проверены ограничения и маршрутизация к человеку'} if sphere in wizard.SENSITIVE else {})}
def snapshot(company):
    ctx=SimpleNamespace(company=company)
    saved=BusinessOnboarding.objects.filter(company=company).first()
    state=wizard.resolved_state(ctx,saved)
    missing=[x['label'] for row in state['steps'][:10] for x in row['missing']]
    published=m.Questionnaire.objects.filter(company=company,status='published').order_by('-version').first()
    fields=published.fields if published and isinstance(published.fields,dict) else {}
    stops=fields.get('stop.never_promise') or []
    if company.sphere in wizard.SENSITIVE and not stops:missing.append('Опубликуйте запреты обещаний и ограничения чувствительной сферы.')
    material={'name':company.name,'sphere':company.sphere,'contactEmail':company.contact_email,
              'contactPhone':company.contact_phone,'knowledgeVersion':published.version if published else None,
              'services':state['counts']['services'],'branches':state['counts']['branches'],
              'serviceNames':[x.get('name','') for x in ((published.snapshot or {}).get('services',[]) if published else [])][:30],
              'summary':str(fields.get('company.description',''))[:800],'stopTopics':stops[:20] if isinstance(stops,list) else [],
              'handoff':str(fields.get('handoff.how',''))[:160]}
    protected={'material':material,'snapshot':published.snapshot if published else None,'company':state['company'],
               'assistant':state['assistant'],'plan':state['connectionPlan']}
    protected['company']=dict(protected['company']);protected['company'].pop('status',None)
    fingerprint=hashlib.sha256(json.dumps(protected,sort_keys=True,default=str,ensure_ascii=False).encode()).hexdigest()
    return missing,material,fingerprint
def event(company,user,kind,state,note='',checks=None,kv=None,digest='',material=None):
    latest=events(company).first()
    label=(user.get_full_name().strip() or user.get_username())[:150]
    return Event.objects.create(company=company,actor=user,actor_label=label,event=kind,state=state,
            revision=(latest.revision if latest else 0)+1,submitted_material=material or {},note=note,checklist=checks or {},knowledge_version=kv,submission_digest=digest)
def enrol_submission(company,actor,legacy_review):
    """Join the existing stage-three submission in the same locked transaction."""
    latest=events(company).first()
    if latest and latest.state=='queued' and latest.submission_digest:return latest
    missing,material,digest=snapshot(company)
    if missing:raise ValidationError({'missing':missing})
    new=event(company,actor,'submitted','queued',kv=material['knowledgeVersion'],digest=digest,material=material)
    ModerationQueue.objects.update_or_create(company=company,defaults={'state':'queued','revision':new.revision})
    return new
def present(company, *, material_included=False):
    rows=list(events(company)[:60]); latest=rows[0] if rows else None
    if material_included:
        packet=events(company).filter(event='submitted').first()
        material=(packet.submitted_material if packet else {}) or {'name':'Заявка до версионирования','contactEmail':'','knowledgeVersion':None}
        missing=[] if packet and packet.submitted_material else ['Попросите собственника повторно отправить актуальную версию.']
    else:
        missing,material,_=snapshot(company)
    state=latest.state if latest else 'draft'
    return {'companyId':str(company.pk),'name':material.get('name',company.name),'state':state,'stateLabel':REASONS_LABEL[state],
        'revision':latest.revision if latest else 0,'checks':required(material.get('sphere','') if material_included else company),'missing':missing,
        'material':material if material_included else {'contactEmail':company.contact_email,'knowledgeVersion':material['knowledgeVersion']},
        'history':[{'revision':r.revision,'event':r.event,'state':r.state,'stateLabel':REASONS_LABEL[r.state],
          'note':r.note,'actor':r.actor_label,'at':r.created_at,'checklist':r.checklist,'knowledgeVersion':r.knowledge_version} for r in rows],
        'notice':'Решение сохранено в кабинете; внешняя доставка не подтверждена.','externalActivation':False}
def secure_company(pk):
    c=m.Company.objects.select_for_update().filter(pk=pk,archived_at=None).first()
    if not c:raise NotFound()
    row=ModerationQueue.objects.select_for_update().filter(company_id=pk).first()
    if row is None:raise NotFound()
    return row,c
class OwnerReview(APIView):
    @extend_schema(responses=ModerationStateOutput)
    def get(self,request): return Response(present(owner_context(request).company))
    @extend_schema(request=OwnerInput,responses=ModerationStateOutput)
    @transaction.atomic
    def post(self,request):
        ctx=owner_context(request,lock=True);c=ctx.company;d=prepare(OwnerInput,request.data)
        last=events(c).first();state=last.state if last else 'draft'
        if d['revision']!=(last.revision if last else 0):raise Conflict()
        if c.status in ('closed','suspended') or (state not in ('draft','preparing','changes_requested') and not (state=='queued' and last.event=='historical' and d['action']=='submit')):raise Conflict('Действие недоступно на текущем шаге.')
        act=d['action'];note=d.get('note','')
        if act=='prepare':
            if state!='draft':raise Conflict()
            event(c,ctx.user,'prepared','preparing',note=note)
        elif act=='correct':
            if state!='changes_requested' or len(note.strip())<3:raise ValidationError('Добавьте описание внесённого исправления.')
            if 'contactEmail' in d:
                c.contact_email=d['contactEmail'];c.save(update_fields=['contact_email'])
            event(c,ctx.user,'corrected',state,note=note)
        else:
            if state=='changes_requested' and (not last or last.event!='corrected'):
                raise Conflict('Сначала сохраните пояснение к исправлениям.')
            missing,mat,digest=snapshot(c)
            if missing:raise ValidationError({'missing':missing})
            c.status='moderation';c.save(update_fields=['status'])
            q=m.Moderation.objects.create(company=c,status='queued')
            saved,_=BusinessOnboarding.objects.get_or_create(company=c)
            saved.current_step=12;saved.submitted_at=timezone.now();saved.revision+=1;saved.save()
            enrol_submission(c,ctx.user,q)
        return Response(present(c))
class Queue(APIView):
    @extend_schema(request=ReasonInput,responses=ModerationQueueOutput)
    @transaction.atomic
    def post(self,request):
        d=prepare(ReasonInput,request.data);actor=require_internal(request,'moderation.review',reason=d['reason'],sensitive=True)
        if connection.vendor=='postgresql':
            with connection.cursor() as cur:cur.execute("SELECT set_config('app.platform5_review_directory','true',true)")
        raw=list(ModerationQueue.objects.order_by('-updated_at').values('company_id','state','revision','updated_at')[:100])
        if connection.vendor=='postgresql':
            with connection.cursor() as cur:cur.execute("SELECT set_config('app.platform5_review_directory','false',true)")
        audit_internal(actor,'moderation.queue',target_type='queue',target_id='moderation',reason=d['reason'])
        with company_directory():names=dict(m.Company.objects.filter(pk__in=[x['company_id'] for x in raw]).values_list('pk','name'))
        return Response({'items':[{'companyId':str(x['company_id']),'name':names.get(x['company_id'],''),'state':x['state'],'label':REASONS_LABEL[x['state']],'revision':x['revision'],'at':x['updated_at']} for x in raw]})
class ReviewDetail(APIView):
    @extend_schema(request=ReasonInput,responses=ModerationStateOutput)
    @transaction.atomic
    def post(self,request,company_id):
        d=prepare(ReasonInput,request.data);actor=require_internal(request,'moderation.review',reason=d['reason'],sensitive=True)
        with company_scope(company_id):
            _,c=secure_company(company_id)
            audit_internal(actor,'moderation.read',target_type='company',target_id=c.pk,reason=d['reason'])
            return Response(present(c,material_included=True))
class Decision(APIView):
    @extend_schema(request=DecideInput,responses=ModerationStateOutput)
    @transaction.atomic
    def post(self,request,company_id):
        d=prepare(DecideInput,request.data);actor=require_internal(request,'moderation.review',reason=d['reason'],sensitive=True)
        with company_scope(company_id):
            row,c=secure_company(company_id);last=events(c).first()
            if not last or last.revision!=d['revision'] or row.revision!=d['revision']:raise Conflict()
            action=d['decision']
            permitted={'queued':{'approved','changes_requested','rejected','blocked'},'approved':{'blocked'},'changes_requested':{'blocked'},'rejected':{'reopen','blocked'},'blocked':{'reopen'}}
            if action not in permitted.get(row.state,set()):raise Conflict('Переход недоступен в текущем состоянии.')
            checks=d.get('checklist',{}); needed=required(c)
            if set(checks)-set(needed):raise ValidationError({'checklist':'Неизвестный пункт проверки.'})
            missing,material,digest=snapshot(c)
            if action=='approved':
                if missing or last.submission_digest!=digest:raise Conflict('Опубликованные сведения изменились или неполны. Верните на исправление.')
                if set(checks)!=set(needed) or not all(checks.values()):raise ValidationError({'checklist':'Проверьте все обязательные пункты.'})
                from core.communications.models_channels import ChannelBinding
                from core.communications.models_widget import WidgetInstallation
                if (c.ai_mode!='off' or ChannelBinding.objects.filter(company=c,disconnected_at__isnull=True).exists()
                    or m.PhoneNumber.objects.filter(company=c).exists() or WidgetInstallation.objects.filter(company=c,enabled=True).exists()
                    or m.Integration.objects.filter(company=c,status__in=('connected','ready')).exists()):
                    raise Conflict('До одобрения отключите активные внешние каналы и номера. Решение их не активирует.')
            state='changes_requested' if action=='reopen' else action
            c.status={'approved':'active','changes_requested':'onboarding','rejected':'onboarding','blocked':'suspended'}[state]
            c.save(update_fields=['status'])
            m.Moderation.objects.create(company=c,status='needs_changes' if state=='changes_requested' else state,reason=d['note'],decided_by=actor)
            reviewed=event(c,actor,'reopened' if action=='reopen' else 'decision',state,note=d['note'],checks=checks,kv=material['knowledgeVersion'],digest=digest)
            row.state=state;row.revision=reviewed.revision;row.save()
            audit_internal(actor,'moderation.'+action,target_type='company',target_id=c.pk,reason=d['reason'],metadata={'revision':reviewed.revision,'state':state})
            return Response(present(c,material_included=True))
