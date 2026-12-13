"""Invented catalogues; no actual offers, employees, locations, or appointment slots."""

CATALOG = {
    "autoservice": ("Автосервис", "Осмотр автомобиля", "Демо-мастер", 900),
    "clinic": ("Клиника", "Учебная запись на первичный визит", "Демо-администратор", 1100),
    "salon": ("Салон красоты", "Консультация по уходу", "Демо-стилист", 800),
    "dental": ("Стоматология", "Учебная запись на осмотр", "Демо-администратор", 1200),
    "polyclinic": ("Поликлиника", "Учебная запись по талону", "Демо-регистратор", 0),
    "general": ("Универсальная роль", "Вводная консультация", "Демо-оператор", 500),
}


ROLES = tuple(CATALOG)


def catalogue():
    for slug, (name, service, staff, price) in CATALOG.items():
        yield slug, {
            "companyName": f"{name} · демокомпания",
            "description": f"Учебный сценарий «{name}». Здесь нет реальных клиентов или услуг.",
            "services": [{"name": service}],
            "prices": [{"name": service, "amount": price, "currency": "KGS"}],
            "staff": [{"name": staff}],
            "schedule": "Учебный график: понедельник–пятница, 09:00–18:00.",
            "faq": [{"question": "Это настоящая запись?", "answer": "Нет, запись видна только внутри этой демосессии."}],
            "bookingRules": "Доступна одна вымышленная запись на демосессию. Данные клиента не запрашиваются.",
            "slots": [{"id": "demo-morning", "label": "Следующий учебный день, 10:00", "service": service},
                      {"id": "demo-afternoon", "label": "Следующий учебный день, 15:00", "service": service}],
            "assistantSettings": {"greeting": "Вы в демонстрационном режиме.", "tone": "нейтральный"},
        }
