"""Tenant report built on explicit saved evidence; unavailable metrics are null."""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone as UTC
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from core import business_crm as crm, models as m
from core.business_clinic_models import ClinicEvent, ClinicTicket, ClinicWait
from core.communications.models_inbox import InboxAction, InboxRead, InboxThread
from core.communications.models_phone import PhoneLeg

CLOSED_LEAD = {"won", "lost"}
CHAT_CHANNELS = ("widget","telegram","whatsapp","instagram","facebook","vk")
UNAVAILABLE = "Недоступно до подключения"
MAX_RECORDS = 30_000
MAX_MESSAGES = 100_000
LEAD_STATES = {"new":"Новые","in_progress":"В работе","waiting":"Ждут клиента","won":"Успешно закрытые","lost":"Закрытые без результата"}
SOURCES = {"manual":"Вручную","call":"Звонок","chat":"Чат","demo":"Демо"}
CHANNEL_NAMES = {"widget":"Виджет","telegram":"Telegram","whatsapp":"WhatsApp","instagram":"Instagram Direct","facebook":"Messenger","vk":"ВКонтакте"}
TERMINATIONS = {
    "completed":"Звонок завершён","hangup":"Абонент завершил","missed":"Без ответа","busy":"Занято","no_answer":"Без ответа линии",
    "timeout":"Истёк срок","failed":"Ошибка транспорта","cancelled":"Отменён","transferred":"Перевод",
    "caller_hangup":"Абонент завершил","operator_hangup":"Оператор завершил","transfer_failed":"Перевод не состоялся",
    "transport_error":"Ошибка транспорта","no_route":"Нет маршрута","rejected":"Отклонён",
}


def bound(q, cap=MAX_RECORDS):
    records = list(q[:cap + 1])
    if len(records) > cap:
        raise ValidationError("Слишком много событий для точного отчёта. Уменьшите период или выберите филиал.")
    return records


def options(c):
    branches = [{"id": str(b.pk), "name": b.name + (" (в архиве)" if b.archived_at else "")}
                for b in m.Branch.objects.filter(company=c.company).order_by("name","pk")]
    members = list(m.Membership.objects.filter(company=c.company, role__in=("owner","admin","staff"))
                   .select_related("user").order_by("user__first_name","user__last_name","pk"))
    employees = [{"id":str(r.pk), "name":r.user.get_full_name() or "Сотрудник " + str(r.pk)[:8],
                  "active":r.disabled_at is None} for r in members]
    return branches, members, employees


def calendar_day(value):
    if not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValidationError("Укажите дату в формате ГГГГ-ММ-ДД.")
    try:
        normalized = date.fromisoformat(value)
        if not 2000 <= normalized.year <= 2100:
            raise ValueError
        return normalized
    except ValueError:
        raise ValidationError("Некорректная дата отчёта.") from None


def parsed(c, query, now):
    try:
        zone = ZoneInfo(c.company.timezone)
    except ZoneInfoNotFoundError:
        raise ValidationError("Проверьте часовой пояс компании.") from None
    today = now.astimezone(zone).date()
    end_day = calendar_day(query["to"]) if query.get("to") else today
    start_day = calendar_day(query["from"]) if query.get("from") else end_day - timedelta(days=29)
    span = (end_day-start_day).days+1
    if not 1 <= span <= 366:
        raise ValidationError("Выберите период от одного дня до 366 дней.")
    branches, members, employees = options(c)
    branch,wanted = query.get("branch") or None,query.get("employee") or None
    if branch and branch not in {b["id"] for b in branches}:
        raise NotFound("Филиал не найден.")
    employee = next((r for r in members if str(r.pk)==wanted),None) if wanted else None
    if wanted and employee is None:
        raise NotFound("Сотрудник не найден.")
    normalized = {"from":start_day.isoformat(),"to":end_day.isoformat(),"branch":branch,"employee":wanted}
    return normalized, branches,members,employees,employee,zone,start_day,end_day


def average(series):
    return round(sum(series)/len(series),1) if series else None


def measure(key, label, value, unit="", detail=""):
    return dict(key=key,label=label,value=value,unit=unit,detail=detail,
                empty=UNAVAILABLE if detail == UNAVAILABLE else "Недостаточно событий для расчёта")


def group(key,label,rows):
    return dict(key=key,label=label,rows=rows)


def vals(query,*fields,cap=MAX_RECORDS):
    return bound(query.order_by().values(*fields),cap)


def report(c, query, *, now=None):
    now=now or timezone.now()
    applied, branches, members, staff, selected, zone, start_day,end_day=parsed(c,query,now)
    company = c.company
    branch = applied["branch"]
    uid = selected.user_id if selected else None
    start = datetime.combine(start_day,time.min,zone).astimezone(UTC.utc)
    end = datetime.combine(end_day+timedelta(days=1),time.min,zone).astimezone(UTC.utc)

    calls_q = m.Call.objects.filter(company=company,started_at__gte=start,started_at__lt=end)
    # Keep the same tenant selection and current workflow as the Kanban.
    # CRM joins the optional one-to-one stage once, not per lead.
    leads_q = crm.leads(c).filter(created_at__gte=start,created_at__lt=end)
    chat_q = m.Conversation.objects.filter(company=company,channel__in=CHAT_CHANNELS,created_at__gte=start,created_at__lt=end)
    book_q = m.Appointment.objects.filter(company=company,starts_at__gte=start,starts_at__lt=end,
                                         status__in=("held","booked","done","no_show"),resource__company=company)
    # Never count the separate room occupancy row as an additional patient booking.
    book_q = book_q.filter(clinic_room_hold__isnull=True)
    if branch:
        calls_q = calls_q.filter(number__company=company,number__branch_id=branch)
        leads_q = leads_q.filter(branch_id=branch)
        chat_q = chat_q.filter(inbox_thread__company=company,inbox_thread__lead__company=company,inbox_thread__lead__branch_id=branch)
        book_q = book_q.filter(resource__branch_id=branch)
    if uid:
        calls_q,leads_q,chat_q = calls_q.filter(assignee_id=uid),leads_q.filter(assignee_id=uid),chat_q.filter(assignee_id=uid)
        book_q = book_q.filter(lead__company=company,lead__assignee_id=uid)

    calls = vals(calls_q,"id","started_at","connected_at","ended_at","duration_s","outcome","end_reason","transferred","assignee_id")
    leads = vals(leads_q,"id","created_at","source","source_id","assignee_id","status","stage_code","closed_at","due_at")
    chats = vals(chat_q,"id","created_at","channel","assignee_id","state")
    bookings=vals(book_q,"id","lead__assignee_id","status")
    call_ids=[x["id"] for x in calls]
    chat_ids=[x["id"] for x in chats]
    leg_map = dict(PhoneLeg.objects.filter(company=company,call_id__in=call_ids).values_list("call_id","direction"))
    directions = Counter(leg_map.get(x["id"],"unknown") for x in calls)
    reasons = Counter(TERMINATIONS.get(x["end_reason"],"Другая зафиксированная причина") if x["end_reason"] else "Причина не записана" for x in calls)
    answers=[x for x in calls if x["connected_at"] and x["connected_at"] >= x["started_at"]]
    missed=[x for x in calls if x["outcome"]=="missed"]
    lengths=[x["duration_s"] for x in calls if x["ended_at"] and x["ended_at"]>=x["started_at"] and x["duration_s"]>0]
    transfers=[x for x in calls if x["transferred"]]

    msgs = vals(m.Message.objects.filter(company=company,conversation_id__in=chat_ids)
                  .filter(Q(direction="in",author="client")|Q(direction="out",author="operator")),
                "conversation_id","created_at","direction","author_id",cap=MAX_MESSAGES)
    first_in = {}
    for row in msgs:
        if row["direction"]=="in":
            key=row["conversation_id"]; ts=row["created_at"]
            first_in[key]=min(first_in.get(key,ts),ts)
    first_reply={}
    for row in msgs:
        key=row["conversation_id"]
        if row["direction"]!="out" or key not in first_in or row["created_at"]<first_in[key]:
            continue
        matched=first_reply.get(key)
        if matched is None or (row["created_at"],row["author_id"]) < (matched["created_at"],matched["author_id"]):
            first_reply[key]=row
    seconds=[(row["created_at"]-first_in[key]).total_seconds() for key,row in first_reply.items()]
    viewer_reads = dict(InboxRead.objects.filter(company=company,conversation_id__in=chat_ids,user=c.user).values_list("conversation_id","read_at"))
    never=datetime(1900,1,1,tzinfo=UTC.utc)
    unread=sum(1 for row in msgs if row["direction"]=="in" and row["created_at"]>viewer_reads.get(row["conversation_id"],never))
    closed_chats=sum(x["state"]=="closed" for x in chats)
    actions=vals(InboxAction.objects.filter(company=company,conversation_id__in=chat_ids,created_at__gte=start,created_at__lt=end),
                 "actor_id","kind",cap=MAX_MESSAGES)

    # Each source may convert only once; count links to the selected cohorts.
    direct_links=set(m.Lead.objects.filter(company=company).filter(
        Q(source="call",source_id__in=call_ids)|Q(source="chat",source_id__in=chat_ids)
    ).values_list("source","source_id"))
    direct_links.update(("chat",x) for x in InboxThread.objects.filter(company=company,conversation_id__in=chat_ids,lead__company=company)
                        .values_list("conversation_id",flat=True))
    summary_count = len(calls)+len(chats)
    conversion=round(100*len(direct_links)/summary_count,1) if summary_count else None
    closed=[x for x in leads if x["status"] in CLOSED_LEAD]
    handled_s=[(x["closed_at"]-x["created_at"]).total_seconds() for x in closed if x["closed_at"] and x["closed_at"]>=x["created_at"]]
    overdue=[x for x in leads if x["status"] not in CLOSED_LEAD and x["due_at"] and x["due_at"]<now]
    by_state=Counter(x["status"] for x in leads)
    by_stage = Counter(x["stage_code"] for x in leads)
    stage_labels = crm.workflow_config(company)["labels"]
    by_src=Counter(x["source"] for x in leads)
    by_channel=Counter(x["channel"] for x in chats)
    hours=Counter(x["started_at"].astimezone(zone).hour for x in calls)
    peak=max(hours.values(),default=0)

    sections = [
      group("calls","Звонки",[
        measure("total","Всего звонков",len(calls),"шт."),
        measure("incoming","Входящие звонки",directions["inbound"] if len(leg_map) else None,"шт.","Учитываются только события с зафиксированным направлением."),
        measure("outgoing","Исходящие звонки",directions["outbound"] if len(leg_map) else None,"шт."),
        measure("unknown","Звонки без направления",len(calls)-directions["inbound"]-directions["outbound"],"шт."),
        measure("answered","Отвеченные звонки",len(answers),"шт.","Подтверждены сохранённым временем соединения."),
        measure("missed","Пропущенные звонки",len(missed),"шт."),
        measure("average","Средняя длительность завершённых звонков",average(lengths),"сек.","Только положительная записанная длительность."),
        measure("transfers","Звонки с переводом",len(transfers),"шт."),
        measure("peak","Пиковые часы",", ".join(f"{h:02d}:00" for h in sorted(hours) if hours[h]==peak) if peak else None,"","Часовой пояс компании."),
      ]),
      group("reasons","Причины завершения",[
        measure(str(i),name,total,"шт.") for i,(name,total) in enumerate(sorted(reasons.items()))
      ]),
      group("leads","Заявки",[
        measure("total","Всего заявок",len(leads),"шт."),
        measure("converted","Обращения, ставшие заявками",len(direct_links),"шт."),
        measure("conversion","Конверсия обращений в заявки",conversion,"%","Доля звонков и чатов периода со связанной заявкой; одно обращение учитывается один раз."),
        measure("closed","Закрытые заявки",len(closed),"шт.","Текущий статус заявок, созданных в выбранном периоде."),
        measure("overdue","Просроченные открытые заявки",len(overdue),"шт.","По сохранённому сроку SLA на момент отчёта."),
        measure("average","Среднее время обработки закрытой заявки",average(handled_s),"сек.","От создания до сохранённого закрытия; без незаполненной даты."),
      ]),
      group("lead_status","Статусы заявок",[measure(k,name,by_state[k],"шт.") for k,name in LEAD_STATES.items()]),
      group("lead_stage", "Этапы CRM", [
          measure(code, stage_labels[code], by_stage[code], "шт.") for code in crm.STAGES
      ]),
      group("lead_sources","Источники заявок",[measure(k,name,by_src[k],"шт.") for k,name in SOURCES.items()]),
      group("chats","Чаты",[
        measure("total","Всего диалогов",len(chats),"шт."),
        measure("first_response","Среднее время первого ответа оператора",average(seconds),"сек.","От первого входящего до первого записанного ответа оператора; не внешняя доставка."),
        measure("closed","Закрытые диалоги",closed_chats,"шт.","Текущее состояние диалогов когорты."),
        measure("unread","Непрочитанные сообщения для вас",unread,"шт.","Входящие после последней отметки прочтения вами."),
        measure("branch_coverage","Привязка чатов к филиалу",len(chats) if branch else InboxThread.objects.filter(company=company,conversation_id__in=chat_ids,lead__company=company,lead__branch__isnull=False).count(),"шт.",
                "Отдельная привязка чатов ещё не хранится: фильтр использует только филиал связанной заявки. Диалоги без привязки исключаются из филиального отчёта."),
      ]),
      group("chat_channels","Каналы диалогов",[measure(k,name,by_channel[k],"шт.") for k,name in CHANNEL_NAMES.items()]),
    ]
    handled=Counter(x["assignee_id"] for x in answers)
    handled.update(x["assignee_id"] for x in closed)
    activity=Counter(a["actor_id"] for a in actions)
    engaged=Counter(x["assignee_id"] for x in leads if x["status"] not in CLOSED_LEAD)
    engaged.update(x["assignee_id"] for x in chats if x["state"] != "closed")
    booked=Counter(x["lead__assignee_id"] for x in bookings)
    replies=defaultdict(list)
    for key,row in first_reply.items():
        if row["author_id"].isdigit():
            replies[int(row["author_id"])].append((row["created_at"]-first_in[key]).total_seconds())
    handled.update(x["assignee_id"] for x in chats if x["state"]=="closed")
    for row, member in zip(staff,members):
        if uid and uid!=member.user_id:
            continue
        actor=member.user_id
        sections.append(group("employee:"+row["id"],"Сотрудник: "+row["name"],[
            measure("handled","Обработанные обращения и заявки",handled[actor],"шт.","Отвеченные звонки + закрытые заявки/диалоги по ответственному."),
            measure("bookings","Записи, привязанные к сотруднику",booked[actor],"шт.","Ответственный определяется по связанной заявке. Записи без такого источника отдельно."),
            measure("response","Среднее время первого ответа сотрудника",average(replies[actor]),"сек."),
            measure("activity","Действия сотрудника в Inbox",activity[actor],"шт.","Только записанные события в диалогах периода, не время сотрудника онлайн."),
            measure("load","Текущие открытые заявки и диалоги",engaged[actor],"шт.","Назначенная очередь, не процент занятости."),
        ]))
    sections.append(group("bookings","Записи на приём",[
        measure("appointments","Записей на приём",len(bookings),"шт.","Время приёма попадает в период; снятые записи и блоки не учитываются."),
        measure("unknown","Записей без установленного сотрудника",None if uid else booked[None],"шт.","Если нет связанной заявки, сотрудник не выводится из имени ресурса."),
    ]))

    if company.sphere in ("clinic","polyclinic"):
        clinic_rows = []
        clinic_hint="Нет подтверждённой связи врача с пользователем кабинета. Уберите фильтр сотрудника."
        if not uid:
            tickets=ClinicTicket.objects.filter(company=company,ticket__company=company,doctor__company=company,ticket__starts_at__gte=start,ticket__starts_at__lt=end)
            waits=ClinicWait.objects.filter(company=company,created_at__gte=start,created_at__lt=end)
            offered=ClinicEvent.objects.filter(company=company,kind="waitlist.offer",occurred_at__gte=start,occurred_at__lt=end,ticket__company=company)
            if branch:
                tickets=tickets.filter(doctor__room__company=company,doctor__room__branch_id=branch)
                waits=waits.filter(Q(doctor__room__company=company,doctor__room__branch_id=branch)|Q(district__company=company,district__branch_id=branch))
                offered=offered.filter(ticket__doctor__room__company=company,ticket__doctor__room__branch_id=branch)
            tally=Counter(r[0] for r in bound(tickets.order_by().values_list("state")))
            clinic_rows=[sum(tally.values()),tally["confirmed"]+tally["completed"],tally["no_show"],waits.count(),offered.count()]
            clinic_hint="Талоны по дате приёма; новые ожидания и предложения по времени события. При фильтре филиала ожидания без явного участка или врача исключаются."
        sections.append(group("clinic","Отчёт для поликлиники",[
            measure(str(i),label,clinic_rows[i] if clinic_rows else None,"шт.",clinic_hint)
            for i,label in enumerate(("Всего талонов","Подтверждённые и завершённые","Неявки","Новые записи в лист ожидания","Сформированные внутренние предложения"))
        ]))

    sections.append(group("external","Показатели неподключённых источников",[
        measure("quality","AI-оценка качества",None,"",UNAVAILABLE),
        measure("revenue","Оплаченная выручка",None,"",UNAVAILABLE),
        measure("delivery","Подтверждённая доставка по внешним каналам",None,"",UNAVAILABLE),
        measure("occupancy","Процент загруженности сотрудников",None,"",UNAVAILABLE),
        measure("transfer_answer","Подтверждённые ответы сотрудника на перевод",None,"","Отдельный факт ответа на перевод не ведётся для всех звонков."),
    ]))
    byday=defaultdict(Counter)
    for series,field,kind in ((calls,"started_at","calls"),(leads,"created_at","leads"),(chats,"created_at","chats")):
        for row in series: byday[row[field].astimezone(zone).date()][kind]+=1
    trend=[dict(day=(start_day+timedelta(days=i)).isoformat(),**{k:byday[start_day+timedelta(days=i)][k] for k in ("calls","leads","chats")})
           for i in range((end_day-start_day).days+1)]
    sections.extend([
        group("daily","Динамика по дням",[
            measure(f"{d['day']}-{k}",d["day"]+" · "+label,d[k],"шт.") for d in trend for k,label in (("calls","звонки"),("leads","заявки"),("chats","чаты"))
        ]),
        group("hours","Звонки по часам",[measure(str(h),f"{h:02d}:00",hours[h],"шт.") for h in range(24)]),
    ])
    return dict(filters=applied,timezone=str(zone),branches=branches,employees=staff,sections=sections,trend=trend,
                unavailable=UNAVAILABLE,grains=[
                    "Даты в часовом поясе компании, обе включительно. События после полуночи следующего дня не попадают в отчёт.",
                    "Этапы CRM — текущие стадии заявок, созданных за период, с сегодняшними названиями. Это не история переходов. В разделе «Статусы заявок» те же заявки сгруппированы по пяти общим статусам.",
                    "Сотрудник — текущий ответственный звонка, заявки, чата; для записи — ответственный связанной заявки. Имя сотрудника не используется для сопоставления.",
                    "Отчёт показывает текущие состояния отобранных событий. Текущие роли, контакты, тексты переписки, номера и аудиофайлы в отчёт не выгружаются.",
                ])
