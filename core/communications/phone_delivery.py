"""A worker receipt for persisted phone events, not evidence of a customer delivery."""
from .delivery import Outcome, handler


@handler("phone.event")
def persist_phone_event(job):
    return Outcome.saved()
