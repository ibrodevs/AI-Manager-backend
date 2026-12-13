"""Fixed official API protocols. No network, credential lookup or public enqueue by default.

Callers pass a tenant-approved grant and a transport pre-bound to that grant.
Only the safe Calendar update uses a provider-side compare-and-set.
"""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
from collections.abc import Callable, Mapping
from urllib.parse import quote
from uuid import UUID

PROVIDERS={"google_calendar", "google_sheets", "bitrix24", "amocrm"}
OPAQUE=re.compile(r"^[A-Za-z0-9_@.+-]{1,120}$")
REMOTE_ID=re.compile(r"^[A-Za-z0-9_.@-]{1,120}$")
HOST=re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,40}[a-z0-9])?$")
STRONG_ETAG=re.compile(r'^"[A-Za-z0-9_./:=+\-]{1,120}"$')
CURSOR=re.compile(r"^[A-Za-z0-9_.:+=/\-]{1,1024}$")
SHEETS_RANGE=re.compile(r"^'?([A-Za-zА-Яа-яЁё0-9_ -]{1,60})'?!A([1-9][0-9]{0,6}):C([1-9][0-9]{0,6})$")


@dataclass(frozen=True)
class Authorization:
    provider: str
    target: str
    read_approved: bool
    write_approved: bool = False


@dataclass(frozen=True)
class WireRequest:
    provider: str
    method: str
    host: str
    path: str
    query: Mapping[str,str] | None = None
    headers: Mapping[str,str] | None = None
    data: Mapping | None = None


@dataclass(frozen=True)
class WireResponse:
    status: int
    data: Mapping
    headers: Mapping[str,str] | None = None


@dataclass(frozen=True)
class ExchangeResult:
    status: str
    reason: str
    remote_version: str = ""
    changed: bool = False
    remote_fingerprint: str = ""
    retry_after: int | None = None


@dataclass(frozen=True)
class CursorResult:
    status: str
    reason: str
    next_page: str = ""
    next_cursor: str = ""
    items: tuple = ()


Transport = Callable[[WireRequest], WireResponse]


def obj(value):
    return value if isinstance(value,Mapping) else {}


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()


def blocked(reason):
    return ExchangeResult("blocked",reason)


def read_cursor(value):
    return value if isinstance(value,str) and CURSOR.fullmatch(value) else ""


def valid_grant(auth,provider,target,transport):
    return (isinstance(auth,Authorization) and auth.provider==provider and auth.target==target
            and auth.read_approved is True and callable(transport))


def call(transport, request, *, mutation=False):
    """Do not expose raw bodies, transport errors, URLs or credentials in results."""
    try:
        reply=transport(request)
    except Exception:
        return ExchangeResult("unknown" if mutation else "retry", "write_ack_unknown" if mutation else "read_transport_failure")
    if not isinstance(reply,WireResponse) or type(reply.status) is not int:
        return ExchangeResult("unknown" if mutation else "retry","provider_response_invalid")
    if 200<=reply.status<300 and isinstance(reply.data, Mapping):
        err=reply.data.get("error")
        if isinstance(err,str): # Bitrix reports protocol errors inside HTTP 200.
            if err in {"QUERY_LIMIT_EXCEEDED","OPERATION_TIME_LIMIT","TOO_MANY_REQUESTS"}:
                return ExchangeResult("retry","provider_rate_limit")
            if err in {"NO_AUTH_FOUND","INVALID_CREDENTIALS","ACCESS_DENIED"}:
                return ExchangeResult("blocked","provider_auth_or_scope")
            return ExchangeResult("blocked","provider_rejected")
        return reply
    if reply.status==429:
        raw=next((v for k,v in obj(reply.headers).items() if isinstance(k,str) and k.lower()=="retry-after"),"")
        delay=min(3600,int(raw)) if isinstance(raw,str) and re.fullmatch(r"[0-9]{1,6}",raw) else None
        return ExchangeResult("retry","provider_rate_limit",retry_after=delay)
    if reply.status in {401,403}:
        if not mutation and reply.status==403:
            report=obj(obj(reply.data).get("error"))
            errors=report.get("errors")
            if isinstance(errors,list) and any(obj(item).get("reason") in ("usageLimits","userRateLimitExceeded","rateLimitExceeded","quotaExceeded") for item in errors[:10]):
                return ExchangeResult("retry","provider_rate_limit")
        return ExchangeResult("blocked","provider_auth_or_scope")
    if reply.status in {404,410}:
        return ExchangeResult("conflict","remote_deleted_or_cursor_gone" if reply.status==410 else "remote_missing")
    if reply.status in {409,412,428}:
        return ExchangeResult("conflict","remote_version_changed")
    if reply.status>=500:
        return ExchangeResult("unknown" if mutation else "retry","write_ack_unknown" if mutation else "provider_read_failed")
    return ExchangeResult("blocked","provider_rejected")


def valid_target(value):
    return isinstance(value,str) and OPAQUE.fullmatch(value) is not None and value.lower() not in {"primary","me","default"}


def calendar_path(target,remote=""):
    resource=f"/calendar/v3/calendars/{quote(target,safe='')}/events"
    return f"{resource}/{quote(remote,safe='')}" if remote else resource


def instant(value):
    if not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)",value):
        return None
    try:
        date=datetime.fromisoformat(value)
        return date if date.tzinfo is not None else None
    except ValueError:
        return None


def base_object_matches(raw,remote):
    return obj(raw).get("id")==remote and obj(raw).get("status")!="cancelled"


def calendar_exchange(plan,auth,transport,write):
    target,remote=plan.get("target"),plan.get("remoteId")
    fields=obj(plan.get("fields"))
    local=obj(obj(fields.get("extendedProperties")).get("private")).get("allManagerId")
    if not valid_target(target) or not isinstance(remote,str) or not REMOTE_ID.fullmatch(remote):
        return blocked("calendar_resource_invalid")
    try:
        if not isinstance(local,str) or str(UUID(local))!=local:
            return blocked("calendar_mapping_invalid")
    except (ValueError,TypeError):
        return blocked("calendar_mapping_invalid")
    version=plan.get("ifVersion","")
    if write and (not isinstance(version,str) or not STRONG_ETAG.fullmatch(version)):
        return blocked("approved_etag_required")
    path=calendar_path(target,remote)
    selected="id,etag,status,visibility,eventType,attendees,attendeesOmitted,conferenceData,recurrence,recurringEventId,extendedProperties(private),start,end"
    latest=call(transport,WireRequest(auth.provider,"GET","www.googleapis.com",path,{"fields":selected}))
    if isinstance(latest,ExchangeResult): return latest
    live=latest.data
    etag=live.get("etag")
    if not base_object_matches(live,remote):
        return ExchangeResult("conflict","remote_resource_mismatch")
    if not isinstance(etag,str) or not STRONG_ETAG.fullmatch(etag):
        return blocked("provider_etag_missing")
    marker=obj(obj(live.get("extendedProperties")).get("private")).get("allManagerId")
    if marker!=local:
        return ExchangeResult("conflict","remote_mapping_marker_mismatch")
    before=(instant(obj(live.get("start")).get("dateTime")),instant(obj(live.get("end")).get("dateTime")))
    if None in before or before[0]>=before[1]:
        return blocked("remote_time_interval_unsupported")
    fingerprint=digest([value.isoformat() for value in before])
    if version and not secretsafe(version,etag):
        return ExchangeResult("conflict","remote_version_changed",etag,remote_fingerprint=fingerprint)
    if not write:
        return ExchangeResult("read","remote_snapshot_read",etag,remote_fingerprint=fingerprint)
    if (live.get("visibility")!="private" or live.get("eventType","default")!="default" or
        live.get("attendeesOmitted") or live.get("attendees") or live.get("conferenceData") or
        live.get("recurrence") or live.get("recurringEventId")):
        return blocked("calendar_event_outside_private_test_scope")
    start=obj(fields.get("start")).get("dateTime")
    end=obj(fields.get("end")).get("dateTime")
    desired=instant(start),instant(end)
    if None in desired or desired[0]>=desired[1]:
        return blocked("calendar_time_interval_invalid")
    if desired==before:
        return ExchangeResult("unchanged","remote_already_matches",etag,remote_fingerprint=fingerprint)
    # Never rewrite properties, text, invites, confirmation state or contacts.
    request=WireRequest(auth.provider,"PATCH","www.googleapis.com",path,
        {"sendUpdates":"none","fields":"id,etag,status,start,end"},{"If-Match":etag},
        {"start":{"dateTime":start},"end":{"dateTime":end}})
    result=call(transport,request,mutation=True)
    if isinstance(result,ExchangeResult): return result
    payload=result.data
    returned=payload.get("etag")
    if (not base_object_matches(payload,remote) or not isinstance(returned,str) or not STRONG_ETAG.fullmatch(returned)
            or returned==etag or (instant(obj(payload.get("start")).get("dateTime")),instant(obj(payload.get("end")).get("dateTime")))!=desired):
        return ExchangeResult("unknown","write_confirmation_incomplete")
    return ExchangeResult("updated","calendar_patch_acknowledged",returned,True,digest([dt.isoformat() for dt in desired]))


def secretsafe(first,second):
    # Version values are public provider concurrency tokens, not credentials.
    return isinstance(first,str) and first==second


def sheets_exchange(plan,auth,transport,sheets_range):
    target,key=plan.get("target"),plan.get("stableRowKey")
    if not valid_target(target) or not isinstance(key,str) or not REMOTE_ID.fullmatch(key):
        return blocked("spreadsheet_mapping_invalid")
    parsed=SHEETS_RANGE.fullmatch(sheets_range) if isinstance(sheets_range,str) else None
    if not parsed or not 0<=int(parsed[3])-int(parsed[2])<200:
        return blocked("explicit_bounded_sheet_range_required")
    sheet=f"'{parsed[1]}'!A{parsed[2]}:C{parsed[3]}"
    url=f"/v4/spreadsheets/{quote(target,safe='')}/values/{quote(sheet,safe='')}"
    reply=call(transport,WireRequest(auth.provider,"GET","sheets.googleapis.com",url,{"valueRenderOption":"UNFORMATTED_VALUE","majorDimension":"ROWS"}))
    if isinstance(reply,ExchangeResult): return reply
    rows=reply.data.get("values",[])
    if not isinstance(rows,list) or len(rows)>200 or any(not isinstance(row,list) or len(row)>3 for row in rows):
        return blocked("spreadsheet_response_invalid")
    matching=[row for row in rows if row and row[0]==key]
    if len(matching)!=1:
        return ExchangeResult("conflict","spreadsheet_row_missing_or_ambiguous")
    if not all(isinstance(v,(str,int,float,bool)) and len(str(v))<=500 for v in matching[0]):
        return blocked("spreadsheet_response_invalid")
    data_hash=digest(matching[0])
    return ExchangeResult("read","stable_row_snapshot_read",data_hash,remote_fingerprint=data_hash)


def crm_exchange(plan,auth,transport):
    target,remote=plan.get("target"),plan.get("remoteId")
    if not isinstance(remote,str) or not re.fullmatch(r"[1-9][0-9]{0,17}",remote):
        return blocked("crm_resource_invalid")
    if not isinstance(target,str):
        return blocked("crm_target_invalid")
    # Target is a provider hostname or a single slug, never a URL; egress
    # transport must bind the approved host and not follow redirects.
    if auth.provider=="bitrix24":
        m=re.fullmatch(r"([a-z0-9-]+)(?:\.(bitrix24\.(?:com|ru)))?",target)
        prepare=lambda host:WireRequest(auth.provider,"POST",host,"/rest/crm.item.get.json",data={"entityTypeId":2,"id":int(remote)})
        suffix_default="bitrix24.com"
    else:
        m=re.fullmatch(r"([a-z0-9-]+)(?:\.(amocrm\.ru|kommo\.com))?",target)
        prepare=lambda host:WireRequest(auth.provider,"GET",host,f"/api/v4/leads/{remote}")
        suffix_default="amocrm.ru"
    if not m or not HOST.fullmatch(m[1]):
        return blocked("crm_target_invalid")
    reply=call(transport,prepare(f"{m[1]}.{m[2] or suffix_default}"))
    if isinstance(reply,ExchangeResult): return reply
    row=obj(obj(reply.data.get("result")).get("item")) if auth.provider=="bitrix24" else reply.data
    raw_id=row.get("id")
    if type(raw_id) not in {str,int} or str(raw_id)!=remote:
        return ExchangeResult("conflict","remote_resource_mismatch")
    version=row.get("updatedTime") if auth.provider=="bitrix24" else row.get("updated_at")
    if (auth.provider=="amocrm" and (type(version) is not int or version<=0)
            or auth.provider=="bitrix24" and not instant(version)):
        return blocked("crm_revision_unavailable")
    hashed=digest([remote,version])
    return ExchangeResult("read","mapped_crm_resource_read",hashed,remote_fingerprint=hashed)


def run_exchange(plan, *, authorization=None, transport=None, write=False, sheets_range=""):
    plan=obj(plan)
    provider=getattr(authorization,"provider",None)
    if not isinstance(provider,str) or provider not in PROVIDERS:
        return blocked("official_provider_not_authorized")
    if not valid_grant(authorization,provider,plan.get("target"),transport):
        return blocked("authorized_transport_required")
    if write and authorization.write_approved is not True:
        return blocked("write_not_approved")
    if write and provider!="google_calendar":
        return blocked("provider_atomic_precondition_unavailable")
    expects={
        "google_calendar":"calendar.events.patch",
        "google_sheets":"spreadsheets.values.batchUpdate",
        "bitrix24":"crm.item.update",
        "amocrm":"PATCH /api/v4/leads/{id}",
    }
    if plan.get("operation")!=expects[provider]:
        return blocked("prepared_operation_mismatch")
    if provider=="google_calendar":
        return calendar_exchange(plan,authorization,transport,write)
    result=(sheets_exchange(plan,authorization,transport,sheets_range) if provider=="google_sheets"
            else crm_exchange(plan,authorization,transport))
    expected=plan.get("ifVersion")
    if result.status=="read" and expected and expected!=result.remote_version:
        return ExchangeResult("conflict","remote_version_changed",result.remote_version,remote_fingerprint=result.remote_fingerprint)
    return result


def calendar_page(target, *, authorization=None, transport=None, cursor="", page=""):
    """Read incremental batches without doing local resets or writes."""
    if not valid_target(target) or not valid_grant(authorization,"google_calendar",target,transport):
        return CursorResult("blocked","authorized_transport_required")
    if (cursor and not read_cursor(cursor)) or (page and not read_cursor(page)):
        return CursorResult("blocked","cursor_invalid")
    query={"showDeleted":"true","singleEvents":"false","maxResults":"100",
           "fields":"items(id,etag,status),nextPageToken,nextSyncToken"}
    if cursor: query["syncToken"]=cursor
    if page: query["pageToken"]=page
    reply=call(transport,WireRequest("google_calendar","GET","www.googleapis.com",calendar_path(target),query))
    if isinstance(reply,ExchangeResult):
        if reply.reason=="remote_deleted_or_cursor_gone" and cursor:
            return CursorResult("reset_required","cursor_expired_review_required")
        return CursorResult(reply.status,reply.reason)
    result=reply.data
    items=result.get("items",[])
    next_page=read_cursor(result.get("nextPageToken"))
    next_cursor=read_cursor(result.get("nextSyncToken"))
    if (not isinstance(items,list) or len(items)>100 or bool(next_page)==bool(next_cursor)):
        return CursorResult("blocked","provider_cursor_response_invalid")
    compact=[]
    for raw in items:
        item=obj(raw)
        key,version=item.get("id"),item.get("etag")
        if not isinstance(key,str) or not REMOTE_ID.fullmatch(key):
            return CursorResult("blocked","provider_cursor_item_invalid")
        compact.append((key,version if isinstance(version,str) and STRONG_ETAG.fullmatch(version) else "",item.get("status")=="cancelled"))
    return CursorResult("read","calendar_page_read",next_page,next_cursor,tuple(compact))
