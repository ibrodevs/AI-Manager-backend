"""Configuration and replay-safe sync preparation, without implicit third-party calls.

Stages 4 deployments have no verified customer accounts. The cabinet prepares a
versioned, minimal transfer and records the work that is blocked. An adapter may
complete a run only with explicit acknowledgement of the mapped external object.
"""
import hashlib, json, re
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema, OpenApiTypes
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from .. import models as m, services
from ..api import context
from ..organization import StrictSerializer, prepare
from .sync_catalog import SPECS
from .models_sync import SyncConnection, SyncMapping, SyncAttempt

class Conflict(APIException):
    status_code=409
    default_detail="Состояние изменилось. Проверьте сопоставление, не перезаписывая изменения."
    default_code="sync_conflict"

class Setup(StrictSerializer):
    target=serializers.RegexField(r"^[A-Za-z0-9_@.+-]{1,120}$",max_length=120)
class MappingInput(StrictSerializer):
    localId=serializers.UUIDField()
    remoteId=serializers.RegexField(r"^[A-Za-z0-9_.@-]{1,120}$",max_length=120)
    remoteVersion=serializers.RegexField(r'^[A-Za-z0-9_."-]{1,120}$',required=False,allow_blank=True)
class AttemptInput(StrictSerializer):
    mappingId=serializers.UUIDField()
    eventId=serializers.UUIDField()
    expectedRevision=serializers.IntegerField(min_value=1)
class Decision(StrictSerializer):
    expectedRevision=serializers.IntegerField(min_value=1)
    remoteVersion=serializers.RegexField(r'^[A-Za-z0-9_."-]{1,120}$',allow_blank=True)

def ctx(request):
    c=context(request)
    if c.member.role!='owner' and not (c.member.role=='admin' and c.member.permissions.get('integrations') is True):
        raise PermissionDenied("Требуется владелец или администратор интеграций.")
    return c

def provider(key):
    if key not in SPECS:raise NotFound()
    return SPECS[key]

def record(model, **filters):
    row=model.objects.filter(**filters).first()
    if not row:raise NotFound()
    return row

def connection_for(c,key,lock=False):
    if lock and c.method!="DELETE":
        from ..platform5.plans_guard import ensure_api, ensure_capability
        ensure_capability(c.company.pk,"integrations",key)
        ensure_api(c.company.pk,lock=False)
    provider(key); q=SyncConnection.objects.filter(company=c.company,provider=key)
    conn=(q.select_for_update() if lock else q).first()
    if not conn:raise NotFound("Сначала подготовьте подключение.")
    return conn

def data_source(company, entity, pk):
    if entity=='appointment':
        row=record(m.Appointment,company=company,pk=pk)
        return dict(id=str(row.pk),start=row.starts_at.isoformat(),end=row.ends_at.isoformat(),status=row.status)
    row=record(m.Lead,company=company,pk=pk)
    return dict(id=str(row.pk),number=row.number,status=row.status)

def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def wire_preview(connection, mapping, obj):
    """A bounded, non-sending description. Never copy names, contact lines, free text or medical information."""
    k=connection.provider; tag=connection.target; dest=mapping.remote_id
    if k=='google_calendar':
        return {'operation':'calendar.events.patch','target':tag,'remoteId':dest,'ifVersion':mapping.remote_version,
            'fields':{'start':{'dateTime':obj['start']},'end':{'dateTime':obj['end']},
                   'extendedProperties':{'private':{'allManagerId':obj['id']}}}}
    if k=='google_sheets':
        return {'operation':'spreadsheets.values.batchUpdate','target':tag,'stableRowKey':dest,'fields':{'valueInputOption':'RAW','values':[[obj['id'],str(obj['number']),obj['status']]]},
                'requires':'pinned_range_and_readback'}
    if k=='bitrix24':return {'operation':'crm.item.update','target':tag,'remoteId':dest,'schema':{'entityTypeId':2,'id':dest,'fields':{'title':f"ALL {obj['number']}"}}}
    if k=='amocrm':return {'operation':'PATCH /api/v4/leads/{id}','target':tag,'remoteId':dest,'fields':{'name':f"ALL {obj['number']}"}}
    if k=='altegio':return {'operation':'map.location.appointment','location':tag,'appointment':dest,'fields':{'externalId':obj['id'],'start':obj['start'],'end':obj['end']},'requires':'approved_product_and_staff_service_mapping'}
    if k=='medical':return {'operation':'map.Appointment','institution':tag,'appointment':dest,'fields':{'start':obj['start'],'end':obj['end']},'requires':'institution_contract'}
    return {'operation':'mapped.event.v1' if k=='webhook' else 'mapped.resource.v1','target':tag,'remoteId':dest,'fields':obj}

def serialize(conn):
    spec=SPECS[conn.provider];return dict(provider=conn.provider,name=spec[0],entity=spec[1],target=conn.target,
        state=conn.status,revision=conn.revision,verified=False,externalDelivery=False,required=spec[4])
def mapping_row(x):return dict(id=str(x.id),entity=x.entity,localId=str(x.local_id),remoteId=x.remote_id,remoteVersion=x.remote_version)
def attempt_row(x):return dict(id=str(x.id),eventId=str(x.event_id),status=x.status,reason=x.reason,createdAt=x.created_at,externalDelivery=False)

class Catalog(APIView):
    @extend_schema(operation_id="stage4_sync_list",responses=OpenApiTypes.OBJECT)
    def get(self,request):
        c=ctx(request);saved={v.provider:v for v in SyncConnection.objects.filter(company=c.company)}
        return Response({'items':[serialize(saved[k]) if k in saved else dict(provider=k,name=v[0],entity=v[1],target='',state='not_configured',revision=0,verified=False,externalDelivery=False,required=v[4]) for k,v in SPECS.items()]})

class ConnectionView(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request,key):
        c=ctx(request);conn=connection_for(c,key)
        return Response({**serialize(conn),'mappings':[mapping_row(x) for x in conn.mappings.filter(company=c.company).order_by('created_at')[:100]],
          'history':[attempt_row(x) for x in conn.attempts.filter(company=c.company).order_by('-created_at')[:60]]})
    @extend_schema(request=Setup,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def put(self,request,key):
        c=ctx(request);provider(key);target=prepare(Setup,c.data)['target']
        from ..platform5.plans_guard import ensure_api, ensure_capability
        ensure_capability(c.company.pk,"integrations",key)
        ensure_api(c.company.pk,lock=False)
        # Serialize creation to handle the first connection, too.
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        con,new=SyncConnection.objects.get_or_create(company=c.company,provider=key,defaults={'target':target})
        if not new and con.target!=target and con.mappings.filter(company=c.company).exists():raise Conflict("Удалите старое сопоставление или выберите исходную цель перед сменой.")
        if not new and (con.target!=target or con.status=='disconnected'):
            con.target=target;con.status='prepared';con.revision+=1;con.save(update_fields=['target','revision','status'])
        services.audit(c,'integration.sync.prepare',key,after={'state':'prepared'})
        return Response(serialize(con),status=201 if new else 200)
    @extend_schema(responses={204:None})
    @transaction.atomic
    def delete(self,request,key):
        c=ctx(request);con=connection_for(c,key,True);con.revision+=1;con.status='disconnected';con.save(update_fields=['revision','status'])
        con.attempts.filter(company=c.company,status='awaiting_external').update(status='cancelled',reason='operator_disconnected',finished_at=timezone.now())
        services.audit(c,'integration.sync.disconnect',key);return Response(status=204)

class Mappings(APIView):
    @extend_schema(request=MappingInput,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request,key):
        c=ctx(request);con=connection_for(c,key,True);arg=prepare(MappingInput,c.data)
        if con.status=='disconnected':raise Conflict()
        entity=SPECS[key][1];obj=data_source(c.company,entity,arg['localId'])
        old=SyncMapping.objects.filter(company=c.company,connection=con,remote_id=arg['remoteId']).first()
        if old and old.local_id!=arg['localId']:raise Conflict()
        mapping,created=SyncMapping.objects.get_or_create(company=c.company,connection=con,entity=entity,local_id=arg['localId'],defaults={'remote_id':arg['remoteId'],'remote_version':arg.get('remoteVersion',''),'fingerprint':fingerprint(obj)})
        if not created and (mapping.remote_id!=arg['remoteId'] or ('remoteVersion' in arg and mapping.remote_version!=arg['remoteVersion'])):raise Conflict()
        if created:services.audit(c,'integration.sync.map',key,after={'mapping':str(mapping.id)})
        return Response(mapping_row(mapping),status=201 if created else 200)

def prepare_attempt(c,con,mapping,event_id,revision):
    obj=data_source(c.company,mapping.entity,mapping.local_id); fp=fingerprint(obj)
    old=con.attempts.filter(company=c.company,event_id=event_id).first()
    if old:
        if old.mapping_id!=mapping.id or old.fingerprint!=fp:raise Conflict()
        return old,False,obj
    if con.status=='disconnected' or con.revision!=revision:raise Conflict()
    changed=mapping.fingerprint!=fp
    rec=SyncAttempt.objects.create(company=c.company,connection=con,mapping=mapping,event_id=event_id,
          fingerprint=fp,expected_remote_version=mapping.remote_version,status='conflict' if changed else 'awaiting_external',
          reason='local_revision_changed' if changed else 'no_approved_test_connection')
    services.audit(c,'integration.sync.plan',con.provider,after={'attempt':str(rec.id),'state':rec.status})
    return rec,True,obj

class Attempts(APIView):
    @extend_schema(request=AttemptInput,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request,key):
        c=ctx(request);con=connection_for(c,key,True);d=prepare(AttemptInput,c.data)
        mapping=record(SyncMapping,company=c.company,connection=con,pk=d['mappingId'])
        rec,created,obj=prepare_attempt(c,con,mapping,d['eventId'],d['expectedRevision'])
        return Response({**attempt_row(rec),'plan':wire_preview(con,mapping,obj)},status=201 if created else 200)

class ReviewMapping(APIView):
    @extend_schema(request=Decision,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request,key,pk):
        c=ctx(request);con=connection_for(c,key,True);d=prepare(Decision,c.data)
        if con.revision!=d['expectedRevision'] or con.status=='disconnected':raise Conflict()
        mapping=record(SyncMapping,company=c.company,connection=con,pk=pk)
        mapping.fingerprint=fingerprint(data_source(c.company,mapping.entity,mapping.local_id));mapping.remote_version=d['remoteVersion']
        mapping.save(update_fields=['fingerprint','remote_version']);con.revision+=1;con.save(update_fields=['revision'])
        services.audit(c,'integration.sync.review',key,after={'mapping':str(mapping.id),'state':'reviewed_not_sent'})
        return Response({'mapping':mapping_row(mapping),'revision':con.revision,'externalDelivery':False})

class Sources(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request,key):
        c=ctx(request);entity=provider(key)[1]
        if entity=='lead':
            data=[{'id':str(x.pk),'label':f'Заявка №{x.number}: {x.title}'} for x in m.Lead.objects.filter(company=c.company).order_by('-created_at')[:100]]
        else:
            data=[{'id':str(x.pk),'label':x.starts_at.isoformat()+' · '+x.status} for x in m.Appointment.objects.filter(company=c.company).order_by('-starts_at')[:100]]
        return Response({'items':data})

class MappingDetail(APIView):
    @extend_schema(responses={204:None})
    @transaction.atomic
    def delete(self,request,key,pk):
        c=ctx(request);con=connection_for(c,key,True); mapping=record(SyncMapping,company=c.company,connection=con,pk=pk)
        con.attempts.filter(company=c.company,mapping=mapping,status='awaiting_external').update(status='cancelled',reason='mapping_removed',finished_at=timezone.now())
        services.audit(c,'integration.sync.unmap',key,after={'mapping':str(mapping.pk)})
        mapping.delete();con.revision+=1;con.save(update_fields=['revision']);return Response(status=204)


def execute_approved_attempt(company_id, attempt_id, *, authorized_company_id=None, authorization=None, transport=None, write=False, sheets_range=""):
    """Internal seam for a future approved test installation; never called by public cabinet or default worker.

    No ambient credentials: caller must provide a transport AND an authorization for this precise tenant,
    target and permitted operation. No request/response body, header, cursor or token enters the ledger.
    Ambiguous network writes are not replayed by the function. A single attempt can be claimed only once.
    """
    from .sync_exchange import run_exchange
    from django.db import connection as db
    if db.vendor=="postgresql":
        from ..middleware import set_tenant
    else:
        def set_tenant(_):pass
    if str(authorized_company_id)!=str(company_id) or authorization is None or transport is None or not getattr(authorization,"read_approved",False):
        return "awaiting_external"
    with transaction.atomic():
        set_tenant(company_id)
        from ..platform5.plans_guard import PlanDenied, ensure_api, ensure_capability
        try:
            ensure_api(company_id)
        except PlanDenied:
            return "plan_access_unavailable"
        row=SyncAttempt.objects.select_for_update(of=('self',)).select_related('connection','mapping').filter(company_id=company_id,pk=attempt_id).first()
        if not row:return 'not_found'
        if row.status!='awaiting_external':return row.status
        con,mp=row.connection,row.mapping
        try:
            ensure_capability(company_id,"integrations",con.provider,lock=False)
        except PlanDenied:
            return "plan_integration_unavailable"
        if not mp or con.company_id!=row.company_id or mp.company_id!=row.company_id or con.status=='disconnected':return 'cancelled'
        if authorization.provider!=con.provider or authorization.target!=con.target or (write and not authorization.write_approved):return 'awaiting_external'
        obj=data_source(con.company,mp.entity,mp.local_id)
        if fingerprint(obj)!=row.fingerprint or mp.remote_version!=row.expected_remote_version:
            row.status='conflict';row.reason='local_revision_changed';row.save(update_fields=['status','reason']);return row.status
        attempt_revision=con.revision;plan=wire_preview(con,mp,obj);row.status='processing';row.save(update_fields=['status'])
    out=run_exchange(plan,authorization=authorization,transport=transport,write=write,sheets_range=sheets_range)
    # The adapter exposes status/typed reason only; do not retain third-party data here.
    with transaction.atomic():
        set_tenant(company_id)
        row=SyncAttempt.objects.select_for_update(of=('self',)).select_related('connection','mapping').get(company_id=company_id,pk=attempt_id)
        if row.status!='processing':return row.status
        row.status=out.status;row.reason=out.reason;row.finished_at=timezone.now()
        if row.connection.revision!=attempt_revision or row.connection.status=='disconnected':
            row.status='unknown' if write else 'conflict';row.reason='connection_changed_after_read';row.save(update_fields=['status','reason','finished_at']);return row.status
        if out.remote_version and row.mapping_id and out.status in {'read','updated','unchanged'}:
            current=SyncMapping.objects.select_for_update().get(company_id=company_id,pk=row.mapping_id)
            if current.remote_version!=row.expected_remote_version:
                row.status='unknown' if write else 'conflict';row.reason='mapping_changed_after_read'
            else:
                current.remote_version=out.remote_version;current.save(update_fields=['remote_version'])
        row.save(update_fields=['status','reason','finished_at'])
        if row.status in ("unknown", "retry", "failed", "error"):
            from core.gateway6.events import domain_emit
            from .notifications import publish_notification

            domain_emit(company_id,"integration.failed",row.pk,key=row.pk,occurred_at=row.finished_at)
            # Persist a single scoped notification job alongside the classified failure.
            # The established worker applies membership/rules/opt-in and never infers an external receipt.
            publish_notification(company_id, "integration.error", f"sync-attempt:{row.pk}", entity_id=row.pk)
        return row.status
