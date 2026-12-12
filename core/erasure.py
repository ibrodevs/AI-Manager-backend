"""Target only this contact's delivery state and snapshots. Caller holds a transaction."""
from django.db.models import Q
from . import models as m


def remove_delivery_state(company, contact):
    cid = str(contact.pk)
    affected = Q(payload__contactId=cid)
    snapshots = Q(pk__in=[])
    lead_urls = []
    for key, model in (("lead", m.Lead), ("call", m.Call),
                       ("conversation", m.Conversation), ("appointment", m.Appointment)):
        ids = [str(i) for i in model.objects.filter(company=company, contact=contact)
               .values_list("pk", flat=True)]
        # Events include historical snapshots: an object might have acquired its
        # contact link after it first appeared in a snapshot.
        snapshots |= Q(**{f"payload__{key}__contactId": cid})
        if ids:
            snapshots |= Q(**{f"payload__{key}__id__in": ids})
            affected |= Q(**{f"payload__{key}Id__in": ids})
            if key == "lead":
                lead_urls = [f"/app/leads?open={i}" for i in ids]

    if contact.phone:
        affected |= Q(payload__phone=contact.phone)
        # Snapshot before redacting waitlist rows; some jobs reference only ID.
        wait_ids = [str(i) for i in m.Waitlist.objects.filter(
            company=company, contact_phone=contact.phone).values_list("pk", flat=True)]
        if wait_ids:
            affected |= Q(payload__waitlistId__in=wait_ids)

    if lead_urls:
        snapshots |= Q(payload__notification__href__in=lead_urls)
        m.Notification.objects.filter(company=company, href__in=lead_urls).delete()
    m.RealtimeEvent.objects.filter(company=company).filter(snapshots).delete()

    jobs = m.Outbox.objects.filter(company=company).filter(affected)
    # Keep metadata, idempotency keys and actual delivery history. Never cancel
    # pending work or wipe a live event for a different customer.
    jobs.filter(status__in=("pending", "retry", "unconfigured")).update(
        status="cancelled", payload={})
    jobs.update(payload={})
