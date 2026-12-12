"""Managed clinic metadata. Existing Ticket/Waitlist data are not mutated by migration."""
from django.db import models
from django.db.models import F, Q
from .models import TenantModel


class ClinicSpecialty(TenantModel):
    name = models.CharField(max_length=100)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company", "name"], name="clinic_specialty_name")]


class ClinicRoom(TenantModel):
    branch = models.ForeignKey("core.Branch", on_delete=models.PROTECT)
    resource = models.OneToOneField("core.Resource", on_delete=models.PROTECT)
    name = models.CharField(max_length=100)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company", "branch", "name"], name="clinic_room_name")]


class ClinicDistrict(TenantModel):
    branch = models.ForeignKey("core.Branch", on_delete=models.PROTECT)
    name = models.CharField(max_length=100)
    coverage = models.CharField(max_length=240, blank=True)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company", "branch", "name"], name="clinic_district_name")]


class ClinicDoctor(TenantModel):
    name = models.CharField(max_length=100)
    specialty = models.ForeignKey(ClinicSpecialty, on_delete=models.PROTECT)
    room = models.ForeignKey(ClinicRoom, on_delete=models.PROTECT)
    district = models.ForeignKey(ClinicDistrict, null=True, blank=True, on_delete=models.PROTECT)
    resource = models.OneToOneField("core.Resource", on_delete=models.PROTECT)
    hours = models.JSONField(default=dict)
    active = models.BooleanField(default=True)

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [models.Index(fields=["company", "specialty", "active"], name="clinic_doc_spec_active")]


class ClinicPolicy(TenantModel):
    branch = models.OneToOneField("core.Branch", on_delete=models.PROTECT)
    attachment_required = models.BooleanField(default=False)
    booking_notice_minutes = models.PositiveSmallIntegerField(default=0)
    confirm_minutes = models.PositiveSmallIntegerField(default=15)


class ClinicTicket(TenantModel):
    ticket = models.OneToOneField("core.Ticket", on_delete=models.PROTECT, related_name="clinic")
    doctor = models.ForeignKey(ClinicDoctor, on_delete=models.PROTECT)
    appointment = models.OneToOneField("core.Appointment", on_delete=models.PROTECT, related_name="clinic_doctor_hold")
    room_appointment = models.OneToOneField("core.Appointment", on_delete=models.PROTECT, related_name="clinic_room_hold")
    contact = models.ForeignKey("core.Contact", null=True, blank=True, on_delete=models.SET_NULL)
    state = models.CharField(max_length=12, default="scheduled", choices=[(x, x) for x in ("scheduled", "open", "offered", "reserved", "confirmed", "withdrawn", "completed", "no_show")])
    attachment_checked = models.BooleanField(default=False)

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [models.Index(fields=["company", "state", "doctor"], name="clinic_ticket_state_doc")]
        constraints = [models.CheckConstraint(condition=~Q(appointment=F("room_appointment")), name="clinic_distinct_holds")]


class ClinicWait(TenantModel):
    wait = models.OneToOneField("core.Waitlist", on_delete=models.PROTECT, related_name="clinic")
    specialty = models.ForeignKey(ClinicSpecialty, null=True, blank=True, on_delete=models.PROTECT)
    doctor = models.ForeignKey(ClinicDoctor, null=True, blank=True, on_delete=models.PROTECT)
    district = models.ForeignKey(ClinicDistrict, null=True, blank=True, on_delete=models.PROTECT)
    contact = models.ForeignKey("core.Contact", null=True, blank=True, on_delete=models.SET_NULL)
    contact_key = models.UUIDField()
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    consent_at = models.DateTimeField()
    contact_preference = models.CharField(max_length=10, choices=[("sms", "sms"), ("callback", "callback")])
    attachment_checked = models.BooleanField(default=False)
    priority = models.PositiveSmallIntegerField(default=0)

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [models.Index(fields=["company", "specialty", "doctor", "priority", "created_at"], name="clinic_wait_fifo")]
        constraints = [
            models.CheckConstraint(condition=Q(ends_at__gt=F("starts_at")), name="clinic_wait_positive_period"),
            models.CheckConstraint(condition=Q(specialty__isnull=False, doctor__isnull=True) | Q(specialty__isnull=True, doctor__isnull=False), name="clinic_wait_exact_preference"),
            models.CheckConstraint(condition=Q(priority__lte=1), name="clinic_wait_priority_bounds"),
        ]


class ClinicEvent(TenantModel):
    ticket = models.ForeignKey(ClinicTicket, null=True, blank=True, on_delete=models.PROTECT)
    wait = models.ForeignKey(ClinicWait, null=True, blank=True, on_delete=models.PROTECT)
    kind = models.CharField(max_length=40)
    delivery = models.CharField(max_length=32, default="not_applicable")
    occurred_at = models.DateTimeField()

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [
            models.Index(fields=["company", "ticket", "occurred_at"], name="clinic_event_ticket_time"),
            models.Index(fields=["company", "wait", "occurred_at"], name="clinic_event_wait_time"),
        ]
