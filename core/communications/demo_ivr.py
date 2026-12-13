"""In-process DTMF adapter for an assigned, synthetic demo line.

A media adapter supplies a normalized *menu* key, never raw audio or free text.
There is no SIP connection, arbitrary dial target, delivery or public endpoint.
One active menu object per call; losing it does not grant a second session.
"""
import hashlib
import os
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from core import models as m
from core.demonstration import services as demo
from core.platform5.access import company_scope

from .models_phone import PhoneLeg
from .phone import ReusedPhoneEvent, synthetic_allowed


# Explicit and stable even if the order of the admin catalogue changes.
ROLE_BY_KEY = {"1": "autoservice", "2": "clinic", "3": "salon",
               "4": "dental", "5": "polyclinic", "6": "general"}
MENU_EVENT = "human.demo_menu"


class SyntheticDemoMenu:
    """Short-lived trusted adapter: its session handle never crosses the boundary."""

    __slots__ = ("_company_id", "_call_id", "_token")

    def __init__(self, company_id, call_id):
        self._company_id = UUID(str(company_id))
        self._call_id = UUID(str(call_id))
        self._token = None

    def _assigned_line(self):
        if not (synthetic_allowed() and settings.DEMONSTRATION_SYNTHETIC_ONLY and
                str(self._company_id) == os.environ.get("STAGE4_PHONE_DEMO_TENANT")):
            raise NotFound()
        demo.enabled()
        leg = PhoneLeg.objects.select_for_update().filter(
            company_id=self._company_id, company__archived_at=None,
            call_id=self._call_id, call__company_id=self._company_id,
            call__number__company_id=self._company_id,
            call__number__phonepolicy__company_id=self._company_id,
            call__number__phonepolicy__pool="demo", call__number__phonepolicy__mode="ivr",
            call__state="active", call__lease_expires_at__gt=timezone.now(),
            source="synthetic", direction="inbound", pool="demo", route="ivr", route_state="assigned",
        ).exclude(company__status__in=("closed", "suspended")).exclude(
            call__number__phonepolicy__asset_ref="").first()
        if not leg:
            raise NotFound()

    def press(self, digit, *, request_id, sequence):
        """Pass a single normalized key and a stable event UUID/ordinal starting at 1.

        1–6: start/change role, 7: one synthetic lead, 8: first synthetic
        slot, #: finish. No key implies consent to send or share a result.
        """
        if (not isinstance(digit, str) or digit not in (*ROLE_BY_KEY, "7", "8", "#") or
                type(sequence) is not int or not 1 <= sequence <= demo.MAX_ACTIONS + 2 or
                not isinstance(request_id, UUID)):
            raise ValidationError("Ожидается одна команда учебного меню.")
        event_id = f"demo-menu:{self._call_id}:{request_id}"
        signature = hashlib.sha256(f"{event_id}:{sequence}:{digit}".encode("ascii")).hexdigest()
        with transaction.atomic(), company_scope(self._company_id):
            self._assigned_line()
            events = m.CallEvent.objects.filter(
                company_id=self._company_id, call_id=self._call_id, kind=MENU_EVENT)
            previous = events.filter(event_id=event_id).first()
            if previous:
                if previous.body_sha256 != signature:
                    raise ReusedPhoneEvent()
                # Redelivery acknowledges the event but never replays a booking
                # or returns previously observed content after expiry/restart.
                return {"duplicate": True, "network": False}
            last = events.order_by("-sequence").values_list("sequence", flat=True).first() or 0
            if sequence != last + 1 or (last and self._token is None):
                raise ReusedPhoneEvent()
            if not last:
                if digit not in ROLE_BY_KEY:
                    raise ValidationError("Сначала выберите учебную роль от 1 до 6.")
                result = demo.start({"mode": "template", "role": ROLE_BY_KEY[digit]})
            else:
                attrs = {"requestId": request_id}
                if digit in ROLE_BY_KEY:
                    attrs.update(action="switch_role", role=ROLE_BY_KEY[digit])
                elif digit == "7":
                    attrs.update(action="create_lead")
                elif digit == "8":
                    with demo.scoped_session(self._token) as (row, _):
                        slots = row.template.get("slots", [])
                        if not slots:
                            raise ValidationError("Нет учебного слота.")
                        attrs.update(action="create_booking", slotId=slots[0]["id"])
                else:
                    attrs.update(action="finish")
                result = demo.action(self._token, attrs)
            session = result["session"]
            events.create(
                company_id=self._company_id, call_id=self._call_id, kind=MENU_EVENT,
                sequence=sequence, event_id=event_id, schema_version=1, occurred_at=timezone.now(),
                body_sha256=signature, payload={}, result="processed")
        if not last:
            self._token = result["token"]
        if session["state"] == "finished":
            self._token = None
        return {"duplicate": False, "network": False, "role": session["role"], "state": session["state"],
                "hasDemoLead": bool(session["lead"]), "hasDemoBooking": bool(session["booking"])}
