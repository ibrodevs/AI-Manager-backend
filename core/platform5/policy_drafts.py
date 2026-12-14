"""Platform-only drafts. No public, consent-capture or retention reader uses them."""
from django.conf import settings
from django.db import IntegrityError, models, transaction
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import UUIDModel
from ..organization import StrictSerializer, prepare
from .access import audit_internal, require_internal


class PolicyDraft(UUIDModel):
    version = models.PositiveIntegerField(unique=True)
    public_text = models.TextField(blank=True)
    consent_text = models.TextField(blank=True)
    data_retention_days = models.PositiveSmallIntegerField(null=True)
    recording_retention_days = models.PositiveSmallIntegerField(null=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)


class DraftInput(StrictSerializer):
    expectedVersion = serializers.IntegerField(min_value=0, max_value=2147483646)
    reason = serializers.CharField(min_length=8, max_length=150)
    publicText = serializers.CharField(max_length=20000, allow_blank=True)
    consentText = serializers.CharField(max_length=20000, allow_blank=True)
    dataRetentionDays = serializers.IntegerField(min_value=1, max_value=3650, allow_null=True)
    recordingRetentionDays = serializers.IntegerField(min_value=1, max_value=3650, allow_null=True)


class DraftOutput(serializers.Serializer):
    version = serializers.IntegerField()
    state = serializers.ChoiceField(choices=("draft",))
    publicText = serializers.CharField(allow_blank=True)
    consentText = serializers.CharField(allow_blank=True)
    dataRetentionDays = serializers.IntegerField(allow_null=True)
    recordingRetentionDays = serializers.IntegerField(allow_null=True)


def output(draft):
    return {
        "version": draft.version if draft else 0,
        "state": "draft",
        "publicText": draft.public_text if draft else "",
        "consentText": draft.consent_text if draft else "",
        "dataRetentionDays": draft.data_retention_days if draft else None,
        "recordingRetentionDays": draft.recording_retention_days if draft else None,
    }


def conflict():
    return Response(
        {"code": "policy_draft_version_conflict", "detail": "Черновик обновился. Загрузите последнюю версию."},
        status=409,
    )


class Drafts(APIView):
    @extend_schema(responses=DraftOutput, tags=["Policy drafts"])
    def get(self, request):
        require_internal(request, "policy_drafts.manage")
        return Response(output(PolicyDraft.objects.order_by("-version").first()))

    @extend_schema(request=DraftInput, responses={201: DraftOutput}, tags=["Policy drafts"])
    @transaction.atomic
    def post(self, request):
        data = prepare(DraftInput, request.data)
        actor = require_internal(request, "policy_drafts.manage", reason=data["reason"], sensitive=True)
        current = PolicyDraft.objects.order_by("-version").values_list("version", flat=True).first() or 0
        if data["expectedVersion"] != current:
            return conflict()
        try:
            with transaction.atomic():
                draft = PolicyDraft.objects.create(
                    author=actor, version=current + 1,
                    public_text=data["publicText"], consent_text=data["consentText"],
                    data_retention_days=data["dataRetentionDays"], recording_retention_days=data["recordingRetentionDays"],
                )
        except IntegrityError:
            # Unique version prevents lost updates between different authorized owners.
            if PolicyDraft.objects.filter(version=current + 1).exists():
                return conflict()
            raise
        audit_internal(actor, "policy_drafts.version.create", target_type="policy_draft",
                       target_id=draft.pk, metadata={"version": draft.version})
        return Response(output(draft), status=201)
