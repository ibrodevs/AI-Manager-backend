"""Company catalogue, questionnaire helpers and published-only knowledge API."""
import copy
import re
from uuid import UUID
from decimal import Decimal, InvalidOperation
from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import models as m, services as s
from .business_knowledge_models import KnowledgeEntry
from .knowledge_extract import extract, MAX_TEXT

KINDS = ("service", "product", "price", "faq", "address", "schedule", "rule", "instruction",
         "document", "promotion", "restriction", "dialogue", "handoff")
MAX_ENTRIES = 300
NA_KEY = "_notApplicable"
CONTACT_PATTERN = re.compile(r"(?i)[\w.+-]+@[\w.-]+\.[a-zа-я]{2,}|(?<!\w)\+?\d(?:[ -]?\d){8,14}(?!\d)")
SPHERE_KEYS = {
    "autoservice": {"brands","diagnostics","parts","tow","waiting_area"},
    "salon":{"master_levels","materials","allergy","children"},
    "clinic":{"first_visit","tests","specialists","urgent_route","documents"},
    "dental":{"first_visit","tests","specialists","urgent_route","documents"},
    "polyclinic":{"districts","ticket_release","clinicians","coverage","documents","home_visits","certificates"},
    "service":{"coverage_area","travel_fee","urgent_visits","work_warranty"}, "other":set(),
}


PROMOTION_WINDOWS = "_promotionWindows"
STAFF_TRANSFER = "_staffTransfer"


def promo_period(raw):
    parsed = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\s+(?:—|–|до)\s+(\d{4}-\d{2}-\d{2})", raw) if isinstance(raw,str) else None
    if parsed:
        try:
            start,end = map(date.fromisoformat, parsed.groups())
            if start <= end:
                return start,end
        except ValueError:
            pass
    return None


def promo_visible(raw, today):
    period=promo_period(raw)
    return bool(period and period[0]<=today<=period[1])


def company_date(company):
    try:
        zone=ZoneInfo(company.timezone)
    except ZoneInfoNotFoundError:
        zone=ZoneInfo("UTC")
    return timezone.localdate(timezone=zone)


def staff_snapshot(ctx, fields):
    saved=fields.get(STAFF_TRANSFER) or {}
    return [{"staffId":str(staff.pk),"name":staff.name,**saved[str(staff.pk)]}
            for staff in m.Staff.objects.filter(company=ctx.company,pk__in=list(saved))
            if isinstance(saved.get(str(staff.pk)),dict) and saved[str(staff.pk)].get("enabled")]


def mask_contacts(text):
    return CONTACT_PATTERN.sub("[контакт скрыт]", str(text))


def fields_by_key():
    return {f["key"]:f for b in s.BLOCKS for f in b["fields"]}


def scope_fields(block, fields, sphere):
    if block["key"] != "sphere":
        return block["fields"]
    return [f for f in block["fields"] if f["key"].split(".")[1] in SPHERE_KEYS.get(sphere, set())]


def applicable(field, values, mode):
    return ((field.get("requiredWhen") != "booking" or mode in {"booking","semi"})
            and (field.get("requiredWhen") != "has_promo" or bool(values.get("promo.text"))))


def is_required(field, values, mode):
    return (field["level"] == "required" or field.get("requiredWhen") == "has_promo") and applicable(field, values, mode)


def filled(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(filled(v) for v in value)
    if isinstance(value, dict):
        return any(filled(v) for v in value.values())
    return value is not None


def contradictions(state):
    items=[]
    fields = state["fields"]
    if filled(fields.get("promo.text")) and not promo_period(fields.get("promo.dates")):
        items.append("Для акции укажите корректный период: дата начала и дата окончания.")
    required=fields.get("client.required", "")
    never=fields.get("client.never", "")
    terms=lambda value: set(re.sub(r"\s+"," ",x).strip().casefold() for x in (value if isinstance(value,list) else str(value).splitlines()) if isinstance(x,str) and x.strip())
    if terms(required) & terms(never):
        items.append("Одно и то же поле клиента указано в «Обязательно» и «Не спрашивать».")
    prices={}
    for row in state["services"]:
        k = row["name"].strip().casefold()
        v = (row["priceType"],row.get("priceMin"),row.get("priceMax"),row.get("currency"))
        if k in prices and prices[k]!=v: items.append("Для одинакового названия услуги указаны разные цены: "+row["name"])
        prices[k]=v
    answers={}
    for row in state["faq"]:
        q=row["question"].strip().casefold()
        v = row["shortAnswer"].strip().casefold()
        if q in answers and answers[q]!=v: items.append("Для одинакового вопроса указаны разные ответы: "+row["question"])
        answers[q]=v
        amounts=re.findall(r"(?:^| )(\d{1,9})(?:[,.](\d{1,2}))?\s*(сом|тенге|руб(?:лей)?)",v)
        if len(amounts)==1:
            matched=[service for service in state["services"] if service.get("active") and len(service["name"])>3 and service["name"].casefold() in q]
            if len(matched)==1:
                exact=matched[0]
                integer,minor,currency=amounts[0]
                raw=int(integer)*100+int(minor.ljust(2,"0") or "0")
                if exact["priceType"]=="exact" and exact.get("currency")=={"сом":"KGS","тенге":"KZT","руб":"RUB","рублей":"RUB"}[currency] and raw!=exact.get("priceMin"):
                    items.append("Цена в FAQ отличается от прайса: "+exact["name"])
    selected=[branch for branch in state.get("branches",[]) if branch.get("address")==fields.get("branch.address") and branch.get("hours") and not branch.get("archivedAt")]
    if len(selected)==1 and fields.get("branch.hours") and fields["branch.hours"]!=selected[0]["hours"]:
        items.append("График филиала в анкете отличается от графика этого адреса в настройках.")
    return list(dict.fromkeys(items))[:25]


def serialized_entry(obj, periods=None):
    return {
        "id":str(obj.pk), "kind":obj.kind, "title":obj.title, "category":obj.category,
        "tags":obj.tags, "body":obj.body, "assistantAllowed":obj.assistant_allowed,
        "status":obj.status, "sourceName":obj.source_name, "sourceKind":obj.source_kind,
        "archived":obj.archived_at is not None, "updatedAt":obj.updated_at.isoformat(),
        "promotionPeriod":(periods or {}).get(str(obj.pk)) if obj.kind=="promotion" else None,
    }


def configured_index(entries):
    """Stable bounded text chunks. Vector writer/secrets deliberately absent."""
    return [
        {"sourceId": entry["id"], "offset": offset, "text": entry["body"][offset:offset + 850],
         "kind":entry["kind"], "sourceName":entry["sourceName"]}
        for entry in entries
        for offset in range(0,len(entry["body"]),850)
    ][:4000]


def knowledge_snapshot(ctx, *, draft_fields=None):
    rows = KnowledgeEntry.objects.filter(company=ctx.company, archived_at=None, deleted_at=None, status="ready", assistant_allowed=True).order_by("pk")[:MAX_ENTRIES]
    if draft_fields is None:
        draft_fields = s.draft(ctx.company).fields
    periods = draft_fields.get(PROMOTION_WINDOWS, {})
    entries=[serialized_entry(obj,periods) for obj in rows
             if obj.kind!="promotion" or promo_period(periods.get(str(obj.pk)))]

    if sum(len(value["body"]) for value in entries) > 1_000_000:
        raise ValidationError("Суммарный текст публикуемых записей не должен превышать 1 млн символов.")
    return {"entries":entries, "fragments":configured_index(entries)}


def allowed_snapshot(q):
    src = q.snapshot or {}
    public_keys = set(fields_by_key()) - {"company.requisites", "examples.files", "examples.negative"}
    today = company_date(q.company)
    fields = dict(src.get("fields") or {})
    if not promo_visible(fields.get("promo.dates"),today):
        for key in ("promo.text","promo.dates","promo.discounts"):
            fields.pop(key,None)
    knowledge=src.get("knowledge") or {}
    entries=[entry for entry in knowledge.get("entries",[]) if entry.get("kind")!="promotion" or promo_visible(entry.get("promotionPeriod"), today)]
    ids={entry["id"] for entry in entries}
    return {
        "version":q.version,
        "publishedAt":q.published_at,
        "fields":{k: v for k,v in fields.items() if k in public_keys},
        "services":[{k:row[k] for k in ["id","name","description","priceType","priceMin","priceMax","currency","durationMin","synonyms","knowledgeDetails"] if k in row} for row in src.get("services",[])],
        "faq":[{k:row[k] for k in ["question","shortAnswer","longAnswer","synonyms"] if k in row} for row in src.get("faq",[])],
        "branches":[{k:row[k] for k in ["name","address","landmarks","hours","phones"] if k in row} for row in src.get("branches",[]) if not row.get("archivedAt")],
        "staffTransfer":src.get("staffTransfer",[]),
        "knowledge":{"entries":entries,"fragments":[item for item in knowledge.get("fragments",[]) if item.get("sourceId") in ids]},
    }


def ctx_for(request, *, edit=False, publish=False):
    from .api import context
    ctx = context(request)
    if ctx.member.role not in {"owner","admin"}:
        raise PermissionDenied("Нет доступа к базе знаний.")
    if edit or publish:
        s.demand(ctx, "publish" if publish else "kb")
    return ctx


class EntryInput(serializers.Serializer):
    kind=serializers.ChoiceField(choices=KINDS)
    title=serializers.CharField(max_length=160)
    category=serializers.CharField(max_length=80, required=False, allow_blank=True)
    tags=serializers.ListField(child=serializers.CharField(max_length=40), max_length=12, required=False)
    body=serializers.CharField(max_length=MAX_TEXT, required=False, allow_blank=True)
    assistantAllowed=serializers.BooleanField(required=False)
    promotionPeriod=serializers.CharField(max_length=32,required=False,allow_blank=True)


class FileInput(serializers.Serializer):
    file=serializers.FileField()


class EntryUpload(FileInput):
    requestId=serializers.UUIDField(required=False, help_text="UUID операции, обязателен при background=1.")
    title=serializers.CharField(max_length=160, required=False, allow_blank=True)
    kind=serializers.ChoiceField(choices=("document","dialogue"), default="document")
    category=serializers.CharField(max_length=80, required=False, allow_blank=True)


class MappingUpload(FileInput):
    name=serializers.IntegerField(min_value=0,max_value=39)
    price=serializers.IntegerField(min_value=0,max_value=39)
    duration=serializers.IntegerField(min_value=0,max_value=39,required=False)


class ApplicabilityInput(serializers.Serializer):
    field=serializers.CharField(max_length=100)
    notApplicable=serializers.BooleanField()
    reason=serializers.CharField(max_length=300, allow_blank=True, required=False)


class QuestionnaireUpload(serializers.Serializer):
    fields=serializers.DictField()
    notApplicable=serializers.DictField(child=serializers.CharField(max_length=300),required=False)


def validated(cls, data, **kwargs):
    form = cls(data=data, **kwargs)
    form.is_valid(raise_exception=True)
    return dict(form.validated_data)


def save_entry(ctx, attrs, obj=None, *, source=None):
    m.Company.objects.select_for_update().get(pk=ctx.company.pk)
    if obj is None and KnowledgeEntry.objects.filter(company=ctx.company, deleted_at=None).count() >= MAX_ENTRIES:
        raise ValidationError("Не более 300 записей базы знаний.")
    if obj is None:
        obj=KnowledgeEntry(company=ctx.company)
    period=attrs.pop("promotionPeriod",None)
    for name,v in attrs.items():
        setattr(obj, "assistant_allowed" if name=="assistantAllowed" else name, v)
    obj._promotion_periods = {}
    if obj.kind=="promotion":
        draft=s.draft(ctx.company)
        periods=draft.fields.get(PROMOTION_WINDOWS,{})
        if period is not None:
            canonical=promo_period(period)
            if not canonical:
                raise ValidationError("Укажите корректные даты начала и окончания акции.")
            periods[str(obj.pk)]=" — ".join(value.isoformat() for value in canonical)
            draft.fields[PROMOTION_WINDOWS]=periods
            draft.save(update_fields=["fields"])
        elif obj.assistant_allowed and not promo_period(periods.get(str(obj.pk))):
            raise ValidationError("Перед включением для ассистента укажите даты акции.")
        obj._promotion_periods = periods
    if obj.kind == "dialogue":
        obj.title=mask_contacts(obj.title)
        obj.body=mask_contacts(obj.body)
    if obj.assistant_allowed and (not obj.body.strip() or obj.archived_at):
        raise ValidationError("Для передачи ассистенту нужна активная запись с текстом.")
    if source:
        obj.source_name=mask_contacts(source["name"])
        obj.source_kind=source["format"]
    obj.actor=ctx.user
    obj.save()
    s.audit(ctx,"kb.catalogue.save",obj.pk)
    return obj


def saved_entry(obj):
    return serialized_entry(obj,getattr(obj,"_promotion_periods",None))


class Entries(APIView):
    @extend_schema(parameters=[OpenApiParameter("id", OpenApiTypes.UUID, description="Одна запись каталога.")],
                   responses=OpenApiTypes.OBJECT)
    def get(self,request):
        ctx=ctx_for(request)
        qs=KnowledgeEntry.objects.defer("pending_file").filter(company=ctx.company, deleted_at=None).order_by("-updated_at")
        params=request.query_params
        if "id" in params:
            try:
                qs = qs.filter(pk=UUID(params["id"]))
            except ValueError:
                raise ValidationError({"id": "Нужен идентификатор записи."}) from None
        if params.get("archive")=="1":
            qs=qs.filter(archived_at__isnull=False)
        else:
            qs=qs.filter(archived_at__isnull=True)
        if params.get("kind") in KINDS: qs=qs.filter(kind=params["kind"])
        q=params.get("q","")[:120].casefold()
        category=params.get("category","")[:80].casefold()
        tag=params.get("tag","")[:40].casefold()
        items=[item for item in qs[:MAX_ENTRIES] if
               (not category or item.category.casefold()==category)
               and (not tag or any(str(t).casefold()==tag for t in item.tags))
               and (not q or any(q in value.casefold() for value in (item.title,item.body,item.category)))]
        try:
            page = max(1, min(int(params.get("page","1")), MAX_ENTRIES//25+1))
        except ValueError:
            raise ValidationError("Неверная страница.")
        offset=(page-1)*25
        periods=s.draft(ctx.company).fields.get(PROMOTION_WINDOWS,{})
        return Response({"items":[serialized_entry(x,periods) for x in items[offset:offset+25]],"page":page,"next":page+1 if len(items)>offset+25 else None,"count":len(items)})

    @extend_schema(request=EntryInput,responses={201:OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self,request):
        ctx=ctx_for(request,edit=True)
        return Response(saved_entry(save_entry(ctx,validated(EntryInput,request.data))),status=201)


class Entry(APIView):
    @extend_schema(request=EntryInput,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def patch(self,request,entry_id):
        c=ctx_for(request,edit=True)
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        obj=s.obj(c,KnowledgeEntry,entry_id)
        if obj.deleted_at or obj.archived_at: raise NotFound()
        if obj.status != "ready":
            from .business_knowledge_worker import UploadConflict
            raise UploadConflict("Текст ещё не готов. Дождитесь обработки или загрузите файл заново.")
        return Response(saved_entry(save_entry(c,validated(EntryInput,request.data,partial=True),obj)))

    @extend_schema(responses={204:None})
    @transaction.atomic
    def delete(self,request,entry_id):
        c=ctx_for(request,edit=True)
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        obj=s.obj(c,KnowledgeEntry,entry_id)
        if obj.deleted_at: raise NotFound()
        from .business_knowledge_worker import cancel_upload
        cancel_upload(obj)
        obj.deleted_at=timezone.now()
        obj.assistant_allowed=False
        obj.save(update_fields=["deleted_at","assistant_allowed","updated_at"])
        if obj.kind=="promotion":
            draft=s.draft(c.company)
            if periods:=draft.fields.get(PROMOTION_WINDOWS):
                periods.pop(str(obj.pk),None)
                draft.save(update_fields=["fields"])
        s.audit(c,"kb.catalogue.delete",obj.pk)
        return Response(status=204)


class Archive(APIView):
    @extend_schema(request=None,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request,entry_id):
        c=ctx_for(request,edit=True)
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        obj=s.obj(c,KnowledgeEntry,entry_id)
        if obj.deleted_at: raise NotFound()
        from .business_knowledge_worker import cancel_upload
        cancel_upload(obj)
        obj.archived_at=None if obj.archived_at else timezone.now()
        obj.assistant_allowed=False
        obj.save(update_fields=["archived_at","assistant_allowed","updated_at"])
        s.audit(c,"kb.catalogue.archive",obj.pk)
        return Response(serialized_entry(obj))


class FileView(APIView):
    parser_classes=[MultiPartParser, FormParser]


class Preview(FileView):
    @extend_schema(request={"multipart/form-data":FileInput},responses=OpenApiTypes.OBJECT)
    def post(self,request):
        ctx_for(request,edit=True)
        source=extract(validated(FileInput,request.data)["file"])
        return Response({**source,"status":"ready"})


class Upload(FileView):
    @extend_schema(parameters=[OpenApiParameter("background", OpenApiTypes.INT, enum=[0, 1],
                        description="1: создать черновик в очереди. Статус проверять через entries/?id=UUID.")],
                   request={"multipart/form-data":EntryUpload}, responses={201:OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self,request):
        c=ctx_for(request,edit=True)
        attrs=validated(EntryUpload,request.data)
        background = request.query_params.get("background", "0")
        if background == "1":
            from .business_knowledge_worker import submit
            return Response(saved_entry(submit(c, attrs)), status=201)
        if background != "0" or "requestId" in attrs:
            raise ValidationError({"background": "Для фоновой операции укажите background=1."})
        source=extract(attrs.pop("file"))
        attrs["title"]=attrs.get("title") or source["name"]
        attrs["body"]=source["text"]
        return Response(saved_entry(save_entry(c,attrs,source=source)),status=201)


class ImportServices(FileView):
    @extend_schema(request={"multipart/form-data":MappingUpload},responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request):
        c=ctx_for(request,edit=True)
        attrs=validated(MappingUpload,request.data)
        source=extract(attrs.pop("file"))
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        if source["format"] not in {"csv","xlsx"} or len(source["rows"])<2 or len(set(attrs.values()))!=len(attrs):
            raise ValidationError("Нужна таблица с заголовком и разными столбцами.")
        existing={x.casefold() for x in m.Service.objects.filter(company=c.company).values_list("name",flat=True)}
        imported=[]
        for row_number,row in enumerate(source["rows"][1:],2):
            if not any(cell.strip() for cell in row): continue
            try:
                name=row[attrs["name"]].strip()
                raw=Decimal(row[attrs["price"]].replace(",","."))
                if not raw.is_finite() or raw < 0 or raw > Decimal("100000000") or raw*100 != int(raw*100): raise ValueError()
                duration=int(row[attrs["duration"]]) if "duration" in attrs and row[attrs["duration"]].strip() else None
                if not name or len(name)>120 or (duration is not None and not 1<=duration<=1440) or name.casefold() in existing: raise ValueError()
            except (ValueError, IndexError, InvalidOperation, OverflowError) as exc:
                raise ValidationError(f"Строка {row_number}: проверьте название, цену, длительность или дубликат.") from exc
            existing.add(name.casefold())
            service=m.Service.objects.create(company=c.company,name=name,price_type="exact",price_min=int(raw*100),duration_min=duration,currency=c.company.currency)
            imported.append(str(service.pk))
        if not imported: raise ValidationError("Нет строк для импорта.")
        s.audit(c,"kb.service.import","services",after={"count":len(imported)})
        return Response({"ids":imported,"count":len(imported)},status=201)


class Published(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request):
        c=ctx_for(request)
        q=m.Questionnaire.objects.filter(company=c.company,status="published").order_by("-version").first()
        if not q: raise NotFound("Опубликованной базы знаний ещё нет.")
        return Response(allowed_snapshot(q),headers={"Cache-Control":"private, no-store"})


class History(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request):
        c=ctx_for(request)
        rows=m.Audit.objects.filter(company=c.company,action__startswith="kb.").order_by("-created_at")[:50]
        return Response({"items":[{"id":str(v.pk),"action":v.action,"entity":v.entity,"actor":v.actor_name,"createdAt":v.created_at,"after":v.after} for v in rows]})


class Compare(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request,version):
        c=ctx_for(request)
        old=m.Questionnaire.objects.filter(company=c.company,version=version).exclude(status="draft").first()
        if not old: raise NotFound("Версия не найдена.")
        draft=s.draft(c.company)
        rows={x["id"]:x for x in knowledge_snapshot(c)["entries"]}
        past={x["id"]:x for x in old.snapshot.get("knowledge",{}).get("entries",[])}
        keys=sorted(set(draft.fields)|set(old.fields))
        changes=[{"key":k,"before":old.fields.get(k),"after":draft.fields.get(k)} for k in keys if old.fields.get(k)!=draft.fields.get(k)]
        return Response({"version":version,"fields":changes,"entries":[{"id":k,"title":(rows.get(k) or past[k])["title"],"state":"added" if k not in past else "removed" if k not in rows else "changed"} for k in sorted(set(rows)|set(past)) if rows.get(k)!=past.get(k)]})


def validate_field(key, value):
    field=fields_by_key().get(key)
    if not field: raise ValidationError("Неизвестное поле анкеты.")
    if value in [None,""]: return None
    kind=field["kind"]
    if key=="promo.dates":
        period=promo_period(value)
        if not period:
            raise ValidationError("Укажите даты в формате ГГГГ-ММ-ДД — ГГГГ-ММ-ДД.")
        return " — ".join(item.isoformat() for item in period)
    if kind=="hours":
        if not isinstance(value,dict): raise ValidationError("Неверный график.")
        for day,ranges in value.items():
            if day not in {"mon","tue","wed","thu","fri","sat","sun"} or not isinstance(ranges,list) or len(ranges)>8:
                raise ValidationError("Неверный день или слишком много интервалов.")
            for pair in ranges:
                if not isinstance(pair,list) or len(pair)!=2 or not all(isinstance(x,str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d",x) for x in pair) or pair[0]>=pair[1]:
                    raise ValidationError("Неверное время в интервале.")
            ordered=sorted(ranges)
            if any(a[1]>b[0] for a,b in zip(ordered,ordered[1:])):
                raise ValidationError("Интервалы графика пересекаются.")
        return value
    if key=="style.languages":
        if not isinstance(value,(list,str)) or isinstance(value,list) and not all(isinstance(x,str) for x in value):
            raise ValidationError("Выберите языки из списка.")
        return s.normalize_languages(value)
    if kind=="select":
        if value not in field.get("options",[]): raise ValidationError("Выберите значение из списка.")
        return value
    if kind in {"list","phones"} and isinstance(value,list):
        if len(value)>100 or not all(isinstance(x,str) and len(x)<=250 for x in value):
            raise ValidationError("Недопустимый список.")
        if kind=="phones": return [s.phone(x.strip()) for x in value if x.strip()]
        if key.startswith("examples."): return [mask_contacts(x) for x in value]
        return value
    if not isinstance(value,str) or len(value)>8000 or "\x00" in value:
        raise ValidationError("Требуется текст не более 8000 символов.")
    if kind=="phones":
        return [s.phone(item.strip()) for item in re.split(r"[,\n]",value) if item.strip()]
    if key.startswith("examples."):
        return mask_contacts(value)
    return value


def na_value(ctx, fields, key, skip, reason):
    defn=fields_by_key().get(key)
    if not defn: raise ValidationError("Неизвестное поле анкеты.")
    if skip and is_required(defn,fields,s.assistant(ctx)["mode"]):
        raise ValidationError("Обязательное поле нельзя отметить как неприменимое.")
    if skip and not reason.strip():
        raise ValidationError("Укажите причину отметки «не применимо».")
    values=dict(fields.get(NA_KEY) or {})
    if skip:
        values[key]=reason
        fields.pop(key,None)
    else:
        values.pop(key,None)
    fields[NA_KEY]=values


class Applicability(APIView):
    @extend_schema(request=ApplicabilityInput,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request):
        c=ctx_for(request,edit=True)
        attrs=validated(ApplicabilityInput,request.data)
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        q=s.draft(c.company)
        na_value(c,q.fields,attrs["field"],attrs["notApplicable"],attrs.get("reason",""))
        q.save(update_fields=["fields"])
        s.audit(c,"kb.field.applicability",attrs["field"],after={"notApplicable":attrs["notApplicable"]})
        return Response(s.kb_state(c))


class QuestionnaireTransfer(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request):
        c=ctx_for(request)
        state=s.kb_state(c)
        return Response({"format":"all-manager-questionnaire-v1","fields":{k:v for k,v in state["fields"].items() if k in fields_by_key()},"notApplicable":state["notApplicable"],"completeness":state["draft"]["completeness"],"tableData":{k:state[k] for k in ("services","staff","faq","branches")}},headers={"Cache-Control":"private, no-store"})

    @extend_schema(request=QuestionnaireUpload,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request):
        c=ctx_for(request,edit=True)
        attrs=validated(QuestionnaireUpload,request.data)
        if len(attrs["fields"])>110 or len(attrs.get("notApplicable",{}))>110: raise ValidationError("Слишком много полей.")
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        q=s.draft(c.company)
        old=copy.deepcopy(q.fields)
        for key,raw in attrs["fields"].items():
            value=validate_field(key,raw)
            if value is None: q.fields.pop(key,None)
            else: q.fields[key]=value
            if isinstance(q.fields.get(NA_KEY),dict): q.fields[NA_KEY].pop(key,None)
        for key,reason in attrs.get("notApplicable",{}).items():
            na_value(c,q.fields,key,True,reason)
        q.save(update_fields=["fields"])
        s.audit(c,"kb.questionnaire.import","questionnaire",after={"fields":sorted(k for k in set(old)|set(q.fields) if old.get(k)!=q.fields.get(k))})
        return Response(s.kb_state(c))


class StaffTransferInput(serializers.Serializer):
    enabled=serializers.BooleanField()
    phone=serializers.CharField(max_length=32,required=False,allow_blank=True)
    hours=serializers.DictField(required=False)


class StaffTransfer(APIView):
    @extend_schema(request=StaffTransferInput,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def put(self,request,staff_id):
        ctx=ctx_for(request,edit=True)
        m.Company.objects.select_for_update().get(pk=ctx.company.pk)
        staff=s.obj(ctx,m.Staff,staff_id)
        supplied=validated(StaffTransferInput,request.data)
        value={"enabled":False}
        if supplied["enabled"]:
            phone=s.phone(supplied.get("phone",""))
            hours=validate_field("branch.hours",supplied.get("hours"))
            if not phone or not filled(hours):
                raise ValidationError("Укажите номер и отдельные часы для переадресации.")
            value={"enabled":True,"phone":phone,"hours":hours}
        draft=s.draft(ctx.company)
        by_staff=draft.fields.get(STAFF_TRANSFER,{})
        by_staff[str(staff.pk)]=value
        draft.fields[STAFF_TRANSFER]=by_staff
        draft.save(update_fields=["fields"])
        s.audit(ctx,"kb.staff.transfer",staff.pk,after={"enabled":value["enabled"]})
        return Response(value)
