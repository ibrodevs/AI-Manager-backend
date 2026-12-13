"""Configuration and replay-safe sync preparation, without implicit third-party calls.

Stages 4 deployments have no verified customer accounts. The cabinet prepares a
versioned, minimal transfer and records the work that is blocked. An adapter may
complete a run only with explicit acknowledgement of the mapped external object.
"""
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
from .sync_review import MANUAL, attempt_row, fingerprint, local_receipts, policies, source_payload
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
    retryOf=serializers.UUIDField(required=False,help_text='Only for a reviewed read of the latest eligible attempt.')
    expectedRevision=serializers.IntegerField(min_value=1)
class Decision(StrictSerializer):
    expectedRevision=serializers.IntegerField(min_value=1)
    remoteVersion=serializers.RegexField(r'^[A-Za-z0-9_."-]{1,120}$',allow_blank=True)


class SyncAttemptState(serializers.Serializer):
    id = serializers.UUIDField()
    eventId = serializers.UUIDField()
    mappingId = serializers.UUIDField(allow_null=True)
    status = serializers.CharField()
    reason = serializers.CharField()
    createdAt = serializers.DateTimeField()
    finishedAt = serializers.DateTimeField(allow_null=True)
    retryAllowed = serializers.BooleanField()
    notificationId = serializers.UUIDField(allow_null=True)
    externalDelivery = serializers.BooleanField()


class SyncPlanState(SyncAttemptState):
    plan = serializers.DictField()


class SyncMappingState(serializers.Serializer):
    id = serializers.UUIDField()
    entity = serializers.CharField()
    localId = serializers.UUIDField()
    remoteId = serializers.CharField()
    remoteVersion = serializers.CharField(allow_blank=True)
    canPlan = serializers.BooleanField()
    canReview = serializers.BooleanField()
    latestAttempt = SyncAttemptState(allow_null=True)


class SyncConnectionState(serializers.Serializer):
    provider = serializers.CharField()
    name = serializers.CharField()
    entity = serializers.CharField()
    target = serializers.CharField()
    state = serializers.CharField()
    revision = serializers.IntegerField()
    verified = serializers.BooleanField()
    externalDelivery = serializers.BooleanField()
    required = serializers.CharField()
    mappings = SyncMappingState(many=True)
    history = SyncAttemptState(many=True)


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
    model = m.Appointment if entity == "appointment" else m.Lead
    return source_payload(entity, record(model, company=company, pk=pk))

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

def connection_detail(c, con):
    mappings = list(con.mappings.filter(company=c.company).order_by("created_at", "pk")[:100])
    history = list(con.attempts.filter(company=c.company).order_by("-created_at", "-pk")[:60])
    states = policies(con, mappings)
    links = local_receipts(c, history + [s.latest for s in states.values() if s.latest])

    def display(row):
        state = states.get(row.mapping_id)
        eligible = bool(state and state.retry_allowed and state.latest == row)
        return attempt_row(row, eligible, links.get(row.pk))

    return {**serialize(con),
            "mappings": [{**mapping_row(x), "canPlan": states[x.pk].can_plan,
                          "canReview": states[x.pk].can_review,
                          "latestAttempt": display(states[x.pk].latest) if states[x.pk].latest else None}
                         for x in mappings],
            "history": [display(x) for x in history]}

class Catalog(APIView):
    @extend_schema(operation_id="stage4_sync_list",responses=OpenApiTypes.OBJECT)
    def get(self,request):
        c=ctx(request);saved={v.provider:v for v in SyncConnection.objects.filter(company=c.company)}
        return Response({'items':[serialize(saved[k]) if k in saved else dict(provider=k,name=v[0],entity=v[1],target='',state='not_configured',revision=0,verified=False,externalDelivery=False,required=v[4]) for k,v in SPECS.items()]})

class ConnectionView(APIView):
    @extend_schema(responses=SyncConnectionState)
    def get(self,request,key):
        c=ctx(request);conn=connection_for(c,key)
        return Response(connection_detail(c, conn), headers={"Cache-Control": "private, no-store"})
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

def prepare_attempt(c, con, mapping, event_id, revision, retry_of=None):
    obj = data_source(c.company, mapping.entity, mapping.local_id)
    fp = fingerprint(obj)
    old = con.attempts.filter(company=c.company, event_id=event_id).first()
    if old:
        # Exact replays are harmless even after completion; never reinterpret the
        # same event as a different mapping, ordinary plan or reviewed retry.
        decision = m.Audit.objects.filter(company=c.company, action="integration.sync.plan",
            entity=con.provider, after__attempt=str(old.pk)).values_list("after", flat=True).first() or {}
        if (old.mapping_id != mapping.id or old.fingerprint != fp
                or decision.get("retryOf") != (str(retry_of) if retry_of else None)
                or decision.get("revision", revision) != revision):
            raise Conflict()
        return old, False, obj
    if con.status != "prepared" or con.revision != revision:
        raise Conflict()

    state = policies(con, [mapping])[mapping.pk]
    changed = mapping.fingerprint != fp
    if retry_of:
        if (not state.retry_allowed or state.latest.pk != retry_of or changed
                or state.latest.fingerprint != fp):
            raise Conflict()
        reason = "reviewed_read_only"
    else:
        if not state.can_plan:
            raise Conflict()
        reason = "local_revision_changed" if changed else "no_approved_test_connection"
    rec = SyncAttempt.objects.create(company=c.company, connection=con, mapping=mapping, event_id=event_id,
          fingerprint=fp, expected_remote_version=mapping.remote_version,
          status="conflict" if changed else "awaiting_external", reason=reason,
          finished_at=timezone.now() if changed else None)
    decision = {"attempt": str(rec.pk), "state": rec.status, "revision": revision}
    if retry_of:
        decision["retryOf"] = str(retry_of)
    services.audit(c, "integration.sync.plan", con.provider, after=decision)
    return rec, True, obj

class Attempts(APIView):
    @extend_schema(request=AttemptInput, responses={200: SyncPlanState, 201: SyncPlanState, 409: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self,request,key):
        c=ctx(request);con=connection_for(c,key,True);d=prepare(AttemptInput,c.data)
        mapping=record(SyncMapping,company=c.company,connection=con,pk=d['mappingId'])
        rec,created,obj=prepare_attempt(c,con,mapping,d['eventId'],d['expectedRevision'],d.get('retryOf'))
        plan = {"operation": "reviewed_read_only", "write": False} if d.get("retryOf") else wire_preview(con,mapping,obj)
        eligible, receipt = False, None
        if not created:
            state = policies(con, [mapping])[mapping.pk]
            eligible = state.retry_allowed and state.latest == rec
            receipt = local_receipts(c, [rec]).get(rec.pk)
        return Response({**attempt_row(rec, eligible, receipt), "plan": plan}, status=201 if created else 200)

class ReviewMapping(APIView):
    @extend_schema(request=Decision,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request,key,pk):
        c=ctx(request);con=connection_for(c,key,True);d=prepare(Decision,c.data)
        if con.revision!=d['expectedRevision'] or con.status=='disconnected':raise Conflict()
        mapping=record(SyncMapping,company=c.company,connection=con,pk=pk)
        state = policies(con, [mapping])[mapping.pk]
        if not state.can_review:
            raise Conflict()
        con.attempts.filter(company=c.company, mapping=mapping, status="awaiting_external").update(
            status="cancelled", reason="mapping_reviewed", finished_at=timezone.now())
        mapping.fingerprint=fingerprint(data_source(c.company,mapping.entity,mapping.local_id));mapping.remote_version=d['remoteVersion']
        mapping.save(update_fields=['fingerprint','remote_version']);con.revision+=1;con.save(update_fields=['revision'])
        services.audit(c,'integration.sync.review',key,after={'mapping':str(mapping.id),'state':'reviewed_not_sent',
            'reviewOf':str(state.latest.pk) if state.latest else None})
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
        if con.attempts.filter(company=c.company, mapping=mapping, status__in=MANUAL).exists():
            raise Conflict()
        con.attempts.filter(company=c.company,mapping=mapping,status='awaiting_external').update(status='cancelled',reason='mapping_removed',finished_at=timezone.now())
        services.audit(c,'integration.sync.unmap',key,after={'mapping':str(mapping.pk)})
        mapping.delete();con.revision+=1;con.save(update_fields=['revision']);return Response(status=204)


def _lock_attempt(company_id, attempt_id):
    """Lock in cabinet order after company admission, never across transport."""
    matches = SyncAttempt.objects.filter(company_id=company_id, pk=attempt_id)
    cid = matches.values_list("connection_id", flat=True).first()
    if not cid:
        return None
    con = SyncConnection.objects.select_for_update().filter(company_id=company_id, pk=cid).first()
    if not con:
        return None
    row = matches.filter(connection=con).select_for_update(of=("self",)).select_related("mapping").first()
    if row:
        row.connection = con
    return row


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
        row = _lock_attempt(company_id, attempt_id)
        if not row:return 'not_found'
        if row.status!='awaiting_external':return row.status
        con,mp=row.connection,row.mapping
        try:
            ensure_capability(company_id,"integrations",con.provider,lock=False)
        except PlanDenied:
            return "plan_integration_unavailable"
        if not mp or con.company_id!=row.company_id or mp.company_id!=row.company_id or con.status=='disconnected':return 'cancelled'
        if authorization.provider!=con.provider or authorization.target!=con.target or (write and not authorization.write_approved):return 'awaiting_external'
        if write and row.reason == "reviewed_read_only":
            return "awaiting_external"
        siblings = con.attempts.filter(company_id=company_id, mapping=mp)
        if siblings.filter(status__in=MANUAL).exists():
            return "awaiting_external"
        # Before the one-pending rule, multiple plans could be waiting. No old
        # plan can run after a newer decision. Preserve its record, not its claim.
        if siblings.order_by("-created_at", "-pk").values_list("pk", flat=True).first() != row.pk:
            row.status, row.reason, row.finished_at = "cancelled", "superseded_plan", timezone.now()
            row.save(update_fields=["status", "reason", "finished_at"])
            return row.status
        if row.reason == "reviewed_read_only" and not m.Audit.objects.filter(
            company_id=company_id, action="integration.sync.plan", entity=con.provider,
            after__attempt=str(row.pk), after__revision=con.revision, after__retryOf__isnull=False
        ).exists():
            row.status, row.reason, row.finished_at = "conflict", "connection_revision_changed", timezone.now()
            row.save(update_fields=["status", "reason", "finished_at"])
            return row.status
        obj=data_source(con.company,mp.entity,mp.local_id)
        if fingerprint(obj)!=row.fingerprint or mp.remote_version!=row.expected_remote_version:
            row.status='conflict';row.reason='local_revision_changed';row.finished_at=timezone.now()
            row.save(update_fields=['status','reason','finished_at']);return row.status
        attempt_revision=con.revision;plan=wire_preview(con,mp,obj);row.status='processing';row.save(update_fields=['status'])
    out=run_exchange(plan,authorization=authorization,transport=transport,write=write,sheets_range=sheets_range)
    # The adapter exposes status/typed reason only; do not retain third-party data here.
    with transaction.atomic():
        set_tenant(company_id)
        # No second entitlement check here: a disabled plan cannot erase an
        # already-started result. Re-read the connection under the same locks.
        m.Company.objects.select_for_update().get(pk=company_id)
        row = _lock_attempt(company_id, attempt_id)
        if row is None:
            return "not_found"
        if row.status!='processing':return row.status
        row.status=out.status;row.reason=out.reason;row.finished_at=timezone.now()
        if row.connection.revision!=attempt_revision or row.connection.status=='disconnected':
            row.status='unknown' if write else 'conflict';row.reason='connection_changed_after_read'
        elif out.remote_version and row.mapping_id and out.status in {'read','updated','unchanged'}:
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
