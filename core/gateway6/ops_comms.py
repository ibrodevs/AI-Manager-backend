"""Synthetic communication operations; none can dial, deliver externally or generate text."""
from uuid import NAMESPACE_URL, uuid4, uuid5

from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from core import models as m, services as svc
from core.organization import StrictSerializer
from core.communications import inbox, phone
from core.communications.notifications import publish_notification
from core.platform5.plans_guard import ensure_capability
from .ops_business import _scope
from .types import Operation


class Empty(StrictSerializer):
    pass


class TransferInput(StrictSerializer):
    assigneeId = serializers.IntegerField(min_value=1, required=False)


class MessageInput(StrictSerializer):
    body = serializers.CharField(min_length=1, max_length=4000)


class CallInput(StrictSerializer):
    direction = serializers.ChoiceField(choices=("incoming", "outgoing"), default="incoming")
    durationSeconds = serializers.IntegerField(min_value=0, max_value=14400, default=0)


class TranscriptInput(StrictSerializer):
    messageId = serializers.UUIDField()
    text = serializers.CharField(min_length=1, max_length=8000)


class SummaryInput(StrictSerializer):
    text = serializers.CharField(min_length=1, max_length=3000)
    callId = serializers.UUIDField(required=False)


class NotificationInput(StrictSerializer):
    channel = serializers.ChoiceField(choices=("in_app", "email", "sms", "telegram", "whatsapp"),
                                      default="in_app")


class ConversationResult(serializers.Serializer):
    conversationId = serializers.UUIDField()
    state = serializers.CharField()
    assigneeId = serializers.IntegerField(allow_null=True)
    externalDelivery = serializers.BooleanField()


class ArtifactResult(serializers.Serializer):
    objectId = serializers.UUIDField(allow_null=True)
    state = serializers.CharField()
    externalDelivery = serializers.BooleanField()


def _guard(ctx, *, finished=False):
    c, conv = _scope(ctx, write=True)
    if conv.assignee_id and conv.assignee_id != c.user.pk:
        raise PermissionDenied("Диалог находится у назначенного оператора.")
    if conv.state == "closed" and not finished:
        raise PermissionDenied("Диалог закрыт.")
    return c, conv


def _ack(pk, state):
    return dict(objectId=pk, state=state, externalDelivery=False)


def _dialog(conv):
    return dict(conversationId=conv.pk, state=conv.state, assigneeId=conv.assignee_id,
                externalDelivery=False)


def transfer_to_operator(ctx, data):
    c, conv = _guard(ctx)
    assignee = data.get("assigneeId", c.user.pk)
    if c.member.role == "staff" and assignee != c.user.pk and conv.assignee_id != c.user.pk:
        raise PermissionDenied("Передать можно только назначенный вам диалог.")
    if conv.state == "operator" and conv.assignee_id == assignee:
        return _dialog(conv)
    return _dialog(inbox.change_conversation(c, conv, "transfer" if assignee != c.user.pk else "take",
                                           assignee_id=assignee))


def request_callback(ctx, data):
    c, conv = _guard(ctx)
    if inbox.customer_opted_out(conv, inbox.thread_for(conv)):
        raise PermissionDenied("Клиент отказался от исходящих сообщений.")
    ensure_capability(c.company.pk, "features", "crm", lock=False)
    call = m.Call.objects.filter(company=c.company, conversation=conv, number_id__isnull=False).order_by("-created_at").first()
    if call:
        callback = phone.callback_for(c.company, call)
        return _ack(callback.pk, callback.state)
    if not conv.contact_id:
        raise ValidationError("Сначала привяжите контакт к диалогу.")
    existing = m.Lead.objects.filter(company=c.company, source="chat", source_id=conv.pk, type="callback").first()
    if existing:
        return _ack(existing.pk, "saved_local")
    lead = svc.new_lead(c, dict(title="Обратный звонок", type="callback", contactId=str(conv.contact_id),
                               channel=conv.channel), source="chat", source_id=conv.pk, staff_manual=True, staff_chat=True)
    return _ack(lead.pk, "saved_local")


def save_message(ctx, data):
    c, conv = _guard(ctx)
    if inbox.customer_opted_out(conv, inbox.thread_for(conv)):
        raise PermissionDenied("Клиент отказался от исходящих сообщений.")
    ensure_capability(c.company.pk, "features", "inbox" if conv.channel != "widget" else "widget", lock=False)
    # Deliberately not staff_reply: there is no approval to enqueue a visitor/provider reply.
    body, files = inbox.clean_message(data["body"], ())
    token = inbox.key("gateway6", ctx.session_id, uuid4())
    # Direction "out" with an internal status and no receipt. This is never a
    # message.sent event; widget history filters synthetic artifacts below.
    msg, _ = inbox.create_message(conv, token=token, body=body, files=files, direction="out",
                                  author="system", actor=c.user)
    msg.status = "draft"
    msg.meta = {"synthetic_gateway_artifact": True}
    msg.save(update_fields=["status", "meta"])
    return _ack(msg.pk, "saved_local")


def save_call(ctx, data):
    c, conv = _guard(ctx)
    # Store the synthetic artifact on the authorized conversation, not in
    # real Call rows, carrier usage, phone listings or billing analytics.
    state = dict(conv.dialog_state or {})
    artifact = dict(id=str(uuid5(NAMESPACE_URL, f"allmanager:gateway6:call:{conv.pk}")),
                    direction=data["direction"], durationSeconds=data["durationSeconds"])
    current = state.get("gateway6_synthetic_call")
    if current and any(current.get(k) != v for k,v in artifact.items()):
        raise ValidationError("Синтетические метаданные этого диалога уже сохранены.")
    if not current:
        state["gateway6_synthetic_call"] = artifact
        conv.dialog_state = state
        conv.save(update_fields=["dialog_state"])
    return _ack(artifact["id"], "synthetic_metadata_saved")


def save_transcript(ctx, data):
    c, conv = _guard(ctx, finished=True)
    msg = m.Message.objects.filter(company=c.company, conversation=conv, pk=data["messageId"],
                                   meta__synthetic_gateway_artifact=True).first()
    if not msg:
        raise NotFound()
    msg.transcript = data["text"]
    msg.save(update_fields=["transcript"])
    return _ack(msg.pk, "synthetic_text_saved")


def save_summary(ctx, data):
    c, conv = _guard(ctx, finished=True)
    state = dict(conv.dialog_state or {})
    target = conv.pk
    if data.get("callId"):
        artifact = state.get("gateway6_synthetic_call")
        if not artifact or artifact.get("id") != str(data["callId"]):
            raise NotFound()
        state["gateway6_synthetic_call"] = {**artifact, "summary":data["text"]}
        target = data["callId"]
    else:
        state["gateway6_synthetic_summary"] = data["text"]
    conv.dialog_state = state
    conv.save(update_fields=["dialog_state"])
    return _ack(target, "synthetic_text_saved")


def send_notification(ctx, data):
    _, conv = _guard(ctx)
    if data["channel"] != "in_app":
        return _ack(None, "external_unavailable")
    # Self-recipient only; ordinary notification preference and rule checks
    # still run in the original worker, and queued is not sent/delivered.
    job = publish_notification(ctx.company_id, "system", f"gateway6:{ctx.session_id}:{conv.pk}",
                               entity_id=conv.pk, recipient_id=ctx.user_id)
    return _ack(job.pk, job.status)


def finish_conversation(ctx, data):
    c, conv = _guard(ctx, finished=True)
    if conv.state != "closed":
        inbox.cancel_automatic_drafts(conv)
        inbox.change_conversation(c, conv, "close")
    return _dialog(conv)


OPERATIONS = {
    "transfer_to_operator": Operation(TransferInput, ConversationResult, transfer_to_operator, mutates=True),
    "request_callback": Operation(Empty, ArtifactResult, request_callback, mutates=True, capability="crm"),
    "save_message": Operation(MessageInput, ArtifactResult, save_message, mutates=True),
    "save_call": Operation(CallInput, ArtifactResult, save_call, mutates=True),
    "save_transcript": Operation(TranscriptInput, ArtifactResult, save_transcript, mutates=True),
    "save_summary": Operation(SummaryInput, ArtifactResult, save_summary, mutates=True),
    "send_notification": Operation(NotificationInput, ArtifactResult, send_notification, mutates=True),
    "finish_conversation": Operation(Empty, ConversationResult, finish_conversation, mutates=True),
}
