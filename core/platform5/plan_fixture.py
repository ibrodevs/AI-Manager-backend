"""Reserved synthetic fixture only; called by the guarded Stage 5 seed command."""
from .plans_models import PlanDefinition, PlanVersion


DEFAULT_LIMITS = {
    "users":3,"branches":1,"numbers":1,"lines":1,"minutes":10,"dialogs":5,
    "audioRetentionDays":30,"apiAccess":False,
    "channels":["widget"],"assistantModes":["off","leads"],"integrations":[],"features":["crm","calendar","inbox","widget"],
}


def seed_plan_fixture(company, platform_owner):
    """Creates internal, unpriced plan only. Browser exercises real initial assignment."""
    plan, _ = PlanDefinition.objects.get_or_create(code="start")
    version,_=PlanVersion.objects.get_or_create(plan=plan,version=1,defaults={
        "label":"Старт","description":"Вымышленный сценарий лимитов Stage 5.",
        "limits":DEFAULT_LIMITS,"state":"draft","author":platform_owner,
    })
    return version
