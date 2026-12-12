"""Populate one existing test tenant with clearly labelled, fictional showcase rows."""

from datetime import datetime, timedelta, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core import models as m
from core import services as s
from core.middleware import set_tenant


MARKER = "showcase-seed-v1"
HOURS = {day: [["09:00", "19:00"]] for day in ("mon", "tue", "wed", "thu", "fri", "sat")}
DEMO_SALES_SCRIPT = (
    "Уточни, какая услуга нужна и когда клиенту удобно приехать. "
    "Предложи подходящую услугу из анкеты, ответь на вопросы и предложи оставить заявку. "
    "Не обещай цену или свободное время без подтверждённых данных."
)

SERVICES = (
    ("Замена масла", 150000, 60),
    ("Компьютерная диагностика", 200000, 60),
    ("Замена тормозных колодок", 250000, 90),
    ("Шиномонтаж", 120000, 60),
    ("Замена фильтров", 50000, 30),
)
FAQ = (
    ("Сколько стоит замена масла?", "Демонстрационная цена — 1 500 сом. Итоговую стоимость подтвердит мастер."),
    ("Нужно ли записываться заранее?", "Да, лучше выбрать время заранее."),
    ("Сколько длится диагностика?", "Обычно около часа; это демонстрационный пример."),
    ("Работаете ли вы в субботу?", "В демо-графике суббота с 09:00 до 19:00."),
    ("Можно ли оплатить картой?", "В демо-сценарии оплата картой доступна."),
    ("Есть ли гарантия на ремонт?", "Условия гарантии уточняет администратор."),
    ("Можно ли перенести запись?", "Да, предупредите администратора заранее."),
    ("Сколько стоит шиномонтаж?", "Демонстрационная цена — от 1 200 сом."),
    ("Работаете ли вы с Toyota?", "Да, в демонстрационном сценарии обслуживаем Toyota."),
    ("Как узнать готовность автомобиля?", "Администратор сообщит о готовности после проверки."),
)
PEOPLE = (
    ("Айман (демо)", "+12025550101", "Toyota Camry"),
    ("Бекзат (демо)", "+12025550102", "Honda Fit"),
    ("Алина (демо)", "+12025550103", "Hyundai Sonata"),
    ("Нурлан (демо)", "+12025550104", "Kia Rio"),
    ("Мээрим (демо)", "+12025550105", "Toyota Prius"),
    ("Тимур (демо)", "+12025550106", "Volkswagen Polo"),
)
LEADS = (
    (0, "Замена масла — Toyota Camry", "booking", "new", "normal"),
    (1, "Диагностика двигателя — Honda Fit", "booking", "in_progress", "normal"),
    (2, "Сроки замены колодок — Hyundai Sonata", "consultation", "waiting", "normal"),
    (3, "Жалоба на ожидание — Kia Rio", "complaint", "new", "urgent"),
    (4, "Шиномонтаж — Toyota Prius", "booking", "won", "normal"),
    (5, "Перенос записи — Volkswagen Polo", "reschedule", "lost", "normal"),
)


class Command(BaseCommand):
    help = "Seed fictional showcase data into ONE existing test company. Dry run by default."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True, help="Existing account email")
        parser.add_argument("--company-id", required=True, help="Exact existing tenant UUID")
        parser.add_argument("--apply", action="store_true", help="Write the data")

    def handle(self, *args, **opts):
        email = opts["email"].strip().lower()
        user = get_user_model().objects.filter(email__iexact=email).first()
        if not user:
            raise CommandError("Account not found.")
        membership = m.Membership.objects.filter(
            user=user, company_id=opts["company_id"], disabled_at=None
        ).select_related("company").first()
        if not membership:
            raise CommandError("This account is not an active member of that company.")
        company = membership.company
        if company.status == "active" and "тест" not in company.name.lower() and "демо" not in company.name.lower():
            raise CommandError("Refusing to seed an active company without a test/demo name.")
        self.stdout.write(f"Target: {company.name} ({company.pk}), member: {email}")
        self.stdout.write("Will add: questionnaire, services, FAQ, contacts, leads, calls, chats, calendar and notice.")
        self.stdout.write("All people and calls are fictional. AI, phone lines, channels and billing stay unchanged.")
        if not opts["apply"]:
            self.stdout.write("Dry run only. Add --apply to write.")
            return
        with transaction.atomic():
            set_tenant(company.pk)
            self._seed(company, user, membership)
        self.stdout.write(self.style.SUCCESS("Showcase seed applied; existing records retained."))

    def _seed(self, company, user, membership):
        tz = ZoneInfo(company.timezone)
        now = timezone.now()
        local_day = now.astimezone(tz).date()

        def at(day_offset, hour, minute=0):
            return datetime.combine(local_day + timedelta(days=day_offset), time(hour, minute), tzinfo=tz)

        branch = m.Branch.objects.filter(company=company).first()
        if not branch:
            branch = m.Branch.objects.create(
                company=company, name="Демо-филиал", address="Бишкек, демонстрационный адрес",
                hours=HOURS, phones=[],
            )
        staff, _ = m.Staff.objects.get_or_create(
            company=company, name="Азамат (демо)",
            defaults={"branch": branch, "specialties": ["диагностика", "техобслуживание"], "hours": HOURS, "languages": ["ru", "ky"]},
        )
        m.Staff.objects.get_or_create(
            company=company, name="Айжан (демо)",
            defaults={"branch": branch, "specialties": ["запись", "консультация"], "hours": HOURS, "languages": ["ru", "ky"]},
        )
        resource, _ = m.Resource.objects.get_or_create(
            company=company, name="Мастер Азамат (демо)", defaults={"branch": branch, "staff": staff}
        )
        service_rows = {}
        for name, amount, duration in SERVICES:
            service_rows[name], _ = m.Service.objects.get_or_create(
                company=company, name=name,
                defaults={"price_type": "exact", "price_min": amount, "duration_min": duration,
                          "description": "Демонстрационная услуга", "branch_ids": [str(branch.pk)]},
            )
        for question, answer in FAQ:
            m.Faq.objects.get_or_create(
                company=company, question=question,
                defaults={"short_answer": answer, "source": MARKER},
            )

        q = s.draft(company)
        fields = {
            "company.name": company.name,
            "company.name_stress": company.name,
            "company.description": "Тестовый автосервис. Все сведения и записи ниже вымышленные.",
            "company.sphere": company.sphere if company.sphere != "other" else "autoservice",
            "company.advantages": ["Запись по времени", "Напоминание о визите"],
            "branch.address": branch.address or "Бишкек, демонстрационный адрес",
            "branch.landmarks": "Демонстрационный адрес, не для посещения",
            "branch.directions": "Ориентир вымышленный. Для реального визита уточните адрес у администратора.",
            "branch.hours": branch.hours or HOURS,
            "branch.holidays": ["Праздничный график уточняет администратор"],
            "branch.phones": branch.phones or ["+12025550100"],
            "booking.order": "Уточнить услугу, имя, телефон и удобное время. Подтверждает администратор.",
            "booking.min_lead_time": "За 2 часа",
            "booking.cancel": "Для отмены свяжитесь с администратором.",
            "booking.late": "При опоздании предупредите администратора.",
            "booking.bring": "Документы на автомобиль при наличии.",
            "booking.reminder": "Демонстрационное напоминание о визите за день.",
            "payment.methods": ["Наличные", "Карта"],
            "payment.warranty": "Условия гарантии подтверждает администратор.",
            "payment.refund": "Возврат рассматривает администратор по документам.",
            # No promotion is offered. A non-empty promo offer requires real dates.
            "promo.text": "",
            "objections.expensive": "Понимаю. Мастер объяснит состав работ и итоговую стоимость до начала ремонта.",
            "objections.cheaper": "Можно сравнить состав работ и условия гарантии.",
            "objections.think": "Конечно. Если решите записаться, подберём время.",
            "objections.complaint": "Извините за неудобство. Передам обращение администратору.",
            "stop.never_promise": ["Точную цену до диагностики", "Гарантированный срок ремонта"],
            "stop.topics": ["Медицинские рекомендации", "Юридические советы"],
            "stop.reply": "Это уточнит администратор.",
            "handoff.who": "Администратор демо-филиала",
            "handoff.when": "Если вопрос требует участия человека или поступила жалоба.",
            "handoff.how": "callback",
            "handoff.no_answer": "Оставьте контакт, и администратор свяжется с вами.",
            "style.assistant_name": "Демо-ассистент",
            "style.greeting": "Здравствуйте! Я AI-ассистент демонстрационного автосервиса. Чем помочь?",
            "style.address": "vy",
            "style.tone": "friendly",
            "style.languages": ["ru", "ky"],
            "client.required": ["Имя", "Телефон", "Услуга", "Удобное время"],
            "client.desired": ["Марка автомобиля"],
            "client.never": ["Банковские данные", "Пароли"],
            "client.regular": "Постоянного клиента можно узнать по номеру после подтверждения согласия.",
            "sphere.brands": ["Toyota", "Honda", "Hyundai", "Kia"],
            "sphere.diagnostics": "Диагностика даёт предварительный результат; ремонт согласуется отдельно.",
            "sphere.parts": "Наличие деталей уточнит мастер.",
        }
        q.fields = {**q.fields, **{k: v for k, v in fields.items() if not q.fields.get(k)}}
        if q.fields.get("style.greeting") == "Здравствуйте! Это демонстрационный автосервис. Чем помочь?":
            q.fields["style.greeting"] = fields["style.greeting"]
        q.save(update_fields=["fields"])
        ctx = SimpleNamespace(company=company, member=membership, user=user, META={})
        q.completeness = s.kb_state(ctx)["draft"]["completeness"]
        q.save(update_fields=["completeness"])
        assistant, _ = m.Assistant.objects.get_or_create(company=company)
        if not assistant.settings:
            assistant.settings = {
                "name": "Демо-ассистент", "mode": "leads",
                "greeting": fields["style.greeting"],
                "farewell": "Спасибо за обращение!",
                "salesScript": DEMO_SALES_SCRIPT,
            }
            assistant.save(update_fields=["settings"])
        elif assistant.settings.get("greeting") == "Здравствуйте! Это демонстрационный автосервис. Чем помочь?":
            assistant.settings = {**assistant.settings, "greeting": fields["style.greeting"]}
            assistant.save(update_fields=["settings"])

        contacts = []
        for name, phone, car in PEOPLE:
            contact, _ = m.Contact.objects.get_or_create(
                company=company, phone=phone,
                defaults={"name": name, "channels": ["phone"],
                          "tags": ["демо"], "notes": f"{MARKER}: {car}; вымышленный контакт", "last_seen_at": now},
            )
            if contact.notes.startswith(MARKER) and contact.channels != ["phone"]:
                contact.channels = ["phone"]
                contact.save(update_fields=["channels"])
            contacts.append(contact)

        lead_rows = []
        for i, title, kind, status, priority in LEADS:
            lead = m.Lead.objects.filter(company=company, payload__showcaseSeed=MARKER, title=title).first()
            if not lead:
                company = m.Company.objects.select_for_update().get(pk=company.pk)
                lead = m.Lead.objects.create(
                    company=company, number=company.next_lead_number, source="demo", channel="demo",
                    type=kind, title=title, status=status, priority=priority, contact=contacts[i],
                    branch=branch, due_at=now + timedelta(hours=2),
                    closed_at=now if status in ("won", "lost") else None,
                    payload={"showcaseSeed": MARKER, "note": "Вымышленная заявка для показа"},
                    created_at=at(-min(i, 4), 10 + i),
                )
                m.LeadEvent.objects.create(company=company, lead=lead, actor_kind="system", action="created", comment="Демонстрационные данные")
                company.next_lead_number += 1
                company.save(update_fields=["next_lead_number"])
            lead_rows.append(lead)

        call_specs = (
            (0, 0, 9, "booking", "lead_created", 160, "Запрос на замену масла"),
            (1, 0, 10, "consultation", "no_result", 85, "Вопрос о диагностике"),
            (2, 0, 11, "booking", "lead_created", 200, "Запись на замену колодок"),
            (3, 0, 12, "complaint", "missed", 0, "Пропущенный звонок"),
            (4, 0, 13, "booking", "lead_created", 140, "Запрос на шиномонтаж"),
            (5, -1, 14, "reschedule", "lead_created", 95, "Перенос записи"),
            (0, -2, 10, "consultation", "no_result", 110, "Вопрос о стоимости"),
            (1, -3, 15, "booking", "lead_created", 180, "Запрос на диагностику"),
            (2, -4, 11, "consultation", "no_result", 75, "Уточнение графика"),
            (3, -5, 12, "complaint", "no_result", 125, "Вопрос по срокам ремонта"),
        )
        for index, day, hour, kind, outcome, duration, summary in call_specs:
            ext = f"{MARKER}-call-{index}-{day}-{hour}"
            call, _ = m.Call.objects.get_or_create(
                company=company, external_id=ext,
                defaults={"contact": contacts[index], "caller": contacts[index].phone,
                          "started_at": at(day, hour), "created_at": at(day, hour),
                          "ended_at": at(day, hour) + timedelta(seconds=duration),
                          "duration_s": duration, "billed_seconds": 0, "type": kind,
                          "outcome": outcome, "summary": f"ДЕМО: {summary}. Вымышленный звонок.",
                          "flags": ["demo"], "state": "ended", "cost_minor": 0,
                          "kb_version": None},
            )
            if call.created_at != call.started_at:
                call.created_at = call.started_at
                call.save(update_fields=["created_at"])

        conv, _ = m.Conversation.objects.get_or_create(
            company=company, external_id=f"{MARKER}-chat-1",
            defaults={"contact": contacts[0], "channel": "widget", "state": "operator", "assignee": user,
                      "last_message_at": now - timedelta(hours=1),
                      "last_message": "Спасибо! Запишите меня на завтра. (Демо)", "tags": ["демо"]},
        )
        if "демо" in conv.tags and conv.state == "closed":
            conv.state = "operator"
            conv.assignee = user
            conv.save(update_fields=["state", "assignee"])
        for n, (direction, author, body) in enumerate((
            ("in", "client", "ДЕМО: Здравствуйте! Сколько стоит замена масла?"),
            ("out", "operator", "ДЕМО: Ориентировочно 1 500 сом. Удобно записаться на завтра?"),
            ("in", "client", "ДЕМО: Да, спасибо!"),
        )):
            m.Message.objects.get_or_create(
                company=company, external_id=f"{MARKER}-message-{n}",
                defaults={"conversation": conv, "direction": direction, "author": author,
                          "body": body, "status": "sent", "created_at": now - timedelta(hours=1, minutes=3-n)},
            )

        for contact in contacts:
            if contact.notes.startswith(MARKER):
                contact.interactions_count = (
                    m.Call.objects.filter(company=company, contact=contact).count()
                    + m.Lead.objects.filter(company=company, contact=contact).count()
                    + m.Conversation.objects.filter(company=company, contact=contact).count()
                )
                contact.save(update_fields=["interactions_count"])

        for n, (contact_index, service_name, day, hour, status) in enumerate((
            (0, "Замена масла", 1, 10, "booked"),
            (1, "Компьютерная диагностика", 1, 12, "booked"),
            (4, "Шиномонтаж", 2, 11, "booked"),
            (2, "Замена тормозных колодок", -1, 15, "done"),
            (3, "Компьютерная диагностика", 0, 17, "booked"),
        )):
            note = f"{MARKER}: вымышленная запись #{n + 1}"
            m.Appointment.objects.get_or_create(
                company=company, note=note,
                defaults={"resource": resource, "service": service_rows[service_name],
                          "contact": contacts[contact_index], "lead": lead_rows[contact_index],
                          "starts_at": at(day, hour), "ends_at": at(day, hour + 1),
                          "status": status, "created_by_ai": False},
            )

        m.Notification.objects.get_or_create(
            company=company, user=user, kind="demo", title="Демонстрационные данные загружены",
            defaults={"body": "Заявки, звонки, чат и записи вымышлены. Телефония и платные каналы не подключены.", "href": "/app"},
        )
