"""Parse verified official provider events into strictly bounded internal data."""
from dataclasses import dataclass
import re
from datetime import UTC, datetime, timedelta

PROVIDERS = ("telegram","whatsapp","instagram","facebook","vk")
META = {"whatsapp","instagram","facebook"}
MAX_BODY=256*1024
MAX_ATTACHMENT=1024*1024
REF=re.compile(r"^[A-Za-z0-9_.:/=+\-$]{1,160}$")
PEER=re.compile(r"^[A-Za-z0-9_.:\-]{1,100}$")


@dataclass(frozen=True)
class Incoming:
    peer: str
    event_id: str
    body: str
    when: datetime|None
    attachment: tuple=()


@dataclass(frozen=True)
class Receipt:
    ref: str
    peer: str
    status: str


def peer(value):
    s=str(value) if isinstance(value,(str,int)) and not isinstance(value,bool) else ""
    return s if PEER.fullmatch(s) else ""


def ref(value):
    s=str(value) if isinstance(value,(str,int)) and not isinstance(value,bool) else ""
    return s if REF.fullmatch(s) else ""


def when(value, ms=False, now=None):
    try:
        ts=datetime.fromtimestamp(int(value)/(1000 if ms else 1),UTC)
        return ts if not now or ts <= now+timedelta(minutes=5) else None
    except (ValueError,TypeError,OverflowError,OSError):
        return None


def obj(value): return value if isinstance(value,dict) else {}
def many(value): return value[:50] if isinstance(value,list) else []
def text(value): return value.replace("\x00","").strip()[:4000] if isinstance(value,str) else ""


def attachment(data,kind):
    data=obj(data)
    if not data: return ()
    size=data.get("file_size",0)
    if not isinstance(size,int) or not 0<=size<=MAX_ATTACHMENT: return ()
    if kind=="telegram": value=ref(data.get("file_id"))
    elif kind=="whatsapp": value=ref(data.get("id"))
    else: value=data.get("url")
    if not isinstance(value,str) or not value or len(value)>2048: return ()
    return (kind,value,text(data.get("file_name") or data.get("filename"))[:100])


def normalize(provider,account,payload,now):
    """Only inputs belonging to the bound account are admitted. No group broadcast."""
    if provider=="telegram":
        m=obj(payload.get("message"))
        chat=obj(m.get("chat"))
        sender=obj(m.get("from"))
        pid=peer(chat.get("id"))
        eid=ref(payload.get("update_id"))
        if not pid or not eid or chat.get("type")!="private" or sender.get("is_bot") or not peer(sender.get("id")): return
        file=next((attachment(m[k],provider) for k in ("document","audio","voice","video") if k in m),())
        photos=many(m.get("photo"))
        if not file and photos: file=attachment(photos[-1],provider)
        yield Incoming(pid,eid,text(m.get("text") or m.get("caption")),when(m.get("date"),now=now),file)
        return
    if provider=="vk":
        if peer(payload.get("group_id"))!=account or payload.get("type")!="message_new": return
        m=obj(obj(payload.get("object")).get("message"))
        pid=peer(m.get("peer_id"))
        eid=ref(payload.get("event_id") or (str(pid)+"_"+str(m.get("conversation_message_id","")) if m.get("conversation_message_id") else ""))
        if not eid or not pid or not pid.isdigit() or int(pid)>=2000000000 or m.get("out"): return
        fil=next(iter(many(m.get("attachments"))),{})
        typ=text(obj(fil).get("type"))
        part=obj(obj(fil).get(typ))
        file=attachment(part,provider)
        if typ=="photo":
            photos=[obj(x) for x in many(part.get("sizes"))]
            file=attachment(next((x for x in reversed(photos) if x.get("url")),{}),provider)
        yield Incoming(pid,eid,text(m.get("text")),when(m.get("date"),now=now),file)
        return
    expected={"whatsapp":"whatsapp_business_account","facebook":"page","instagram":"instagram"}.get(provider)
    if payload.get("object")!=expected: return
    for entry in map(obj,many(payload.get("entry"))):
        if provider=="whatsapp":
            for change in map(obj,many(entry.get("changes"))):
                if change.get("field")!="messages": continue
                value=obj(change.get("value"))
                if peer(obj(value.get("metadata")).get("phone_number_id"))!=account: continue
                for m in map(obj,many(value.get("messages"))):
                    pid=peer(m.get("from_user_id") or m.get("from"))
                    eid=ref(m.get("id"))
                    if not pid or not eid: continue
                    typ=text(m.get("type"))
                    media=obj(m.get(typ)) if typ in {"image","video","audio","document","sticker"} else {}
                    body=text(obj(m.get("text")).get("body") or media.get("caption"))
                    yield Incoming(pid,eid,body,when(m.get("timestamp"),now=now),attachment(media,provider))
                for m in map(obj,many(value.get("statuses"))):
                    eid=ref(m.get("id"))
                    status={"sent":"accepted","delivered":"delivered","read":"delivered","failed":"dead"}.get(text(m.get("status")))
                    if eid and status:
                        # Provider may omit the recipient for failed receipts.
                        yield Receipt(eid,peer(m.get("recipient_user_id") or m.get("recipient_id")),status)
            continue
        if peer(entry.get("id"))!=account: continue
        for m in map(obj,many(entry.get("messaging"))):
            pid=peer(obj(m.get("sender")).get("id"))
            if peer(obj(m.get("recipient")).get("id"))!=account or not pid or pid==account: continue
            delivery=obj(m.get("delivery"))
            for mid in many(delivery.get("mids")):
                if (eid:=ref(mid)): yield Receipt(eid,pid,"delivered")
            if provider=="instagram":
                seen=obj(m.get("read"))
                if (eid:=ref(seen.get("mid"))): yield Receipt(eid,pid,"delivered")
            msg=obj(m.get("message"))
            if msg.get("is_echo") or not (eid:=ref(msg.get("mid"))): continue
            file=next(iter(many(msg.get("attachments"))),{})
            yield Incoming(pid,eid,text(msg.get("text")),when(m.get("timestamp"),True,now),attachment(obj(file).get("payload"),provider))
