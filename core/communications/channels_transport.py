"""Official synchronous transport; no calls until the worker and adapter opt in."""
from http.client import HTTPException
import json
import re
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .channels_protocol import MAX_ATTACHMENT, obj, ref
from .delivery import Outcome, RetryableDelivery


GRAPH="v27.0"
VK_VERSION="5.199"
DOWNLOAD_HOSTS=("fbcdn.net","fbsbx.com","cdninstagram.com","instagram.com","userapi.com")
FILES={"image/png":"image","image/jpeg":"image","application/pdf":"document","text/plain":"document",
       "audio/mpeg":"audio","audio/ogg":"audio","video/mp4":"video"}


class DeliveryUnknown(Exception): pass
class Rejected(Exception): pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, url): return None


def web_call(url,*,data=None,headers=None,limit=256*1024,timeout=7):
    req=Request(url, data=data, headers=headers or {})
    try:
        with build_opener(NoRedirect()).open(req,timeout=timeout) as resp:
            value=resp.read(limit+1)
            mime=resp.headers.get_content_type()
        if len(value)>limit:
            raise Rejected("provider_response_too_large")
        return value,mime
    except HTTPError as err:
        if err.code==429: raise RetryableDelivery("provider_rate_limit") from None
        if err.code in {401,403}: raise Rejected("provider_auth_or_permission") from None
        if 400<=err.code<500: raise Rejected("provider_rejected") from None
        raise DeliveryUnknown("provider_ack_unknown") from None
    except (OSError,URLError,HTTPException,ValueError):
        raise DeliveryUnknown("provider_ack_unknown") from None


def json_call(url,payload=None,token=None,raw=None,ctype="application/json"):
    hdr={"Accept":"application/json"}
    if token: hdr["Authorization"]="Bearer "+token
    data=raw if raw is not None else json.dumps(payload,ensure_ascii=False).encode() if payload is not None else None
    if data is not None: hdr["Content-Type"]=ctype
    reply,_=web_call(url,data=data,headers=hdr)
    try:
        return obj(json.loads(reply))
    except (ValueError,UnicodeError):
        raise DeliveryUnknown("provider_response_invalid") from None


def media_post(url,fields,key,name,mime,content,token=None):
    boundary="allmanager"+uuid.uuid4().hex
    chunks=[]
    for field,value in fields.items():
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode())
    safe=re.sub(r"[^a-zA-Z0-9_.-]","_",name)[:80] or "file"
    chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; filename="{safe}"\r\nContent-Type: {mime}\r\n\r\n'.encode()+content+b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return json_call(url,token=token,raw=b"".join(chunks),ctype=f"multipart/form-data; boundary={boundary}")


def attachment_url(raw,provider):
    try:
        url=urlsplit(raw)
        host=url.hostname or ""
        roots=("userapi.com","vk.com") if provider in {"vk","vk_upload"} else ("fbsbx.com",) if provider=="whatsapp" else DOWNLOAD_HOSTS
        if url.scheme!="https" or url.port not in (None,443) or url.username or url.password or url.fragment:
            return None
        if not any(host.endswith("."+root) or host==root for root in roots):
            return None
        if provider=="vk_upload" and ("upload" not in url.path.lower() or host=="vk.com"):
            return None
        return url.geturl()
    except (TypeError,ValueError):
        return None


def get_media(kind,key,name,token):
    if kind=="telegram":
        data=json_call(f"https://api.telegram.org/bot{token}/getFile",{"file_id":key})
        item=obj(data.get("result"))
        path=item.get("file_path")
        size=item.get("file_size",0)
        if not isinstance(size,int) or size>MAX_ATTACHMENT or not isinstance(path,str) or not re.fullmatch(r"[A-Za-z0-9_/.-]{1,300}",path) or any(part in {"","..","."} for part in path.split("/")):
            raise Rejected("attachment_unavailable")
        url=f"https://api.telegram.org/file/bot{token}/{path}"
        headers={}
        name=name or path.split("/")[-1]
    elif kind=="whatsapp":
        data=json_call(f"https://graph.facebook.com/{GRAPH}/{quote(key,safe='')}",token=token)
        size=data.get("file_size",0)
        if not isinstance(size,int) or size>MAX_ATTACHMENT:
            raise Rejected("attachment_unavailable")
        url=attachment_url(data.get("url"),kind)
        headers={"Authorization":"Bearer "+token}
    else:
        url=attachment_url(key,kind)
        headers={}
    if not url: raise Rejected("attachment_unavailable")
    content,mime=web_call(url,headers=headers,limit=MAX_ATTACHMENT,timeout=5)
    # Servers sometimes respond with generic octet-stream; never infer executable
    # formats from a user-controlled extension. Inbox independently sniffs bytes.
    if mime not in FILES or not content:
        raise Rejected("attachment_type_unsupported")
    ext={"image/png":".png","image/jpeg":".jpg","application/pdf":".pdf","text/plain":".txt","audio/mpeg":".mp3","audio/ogg":".ogg","video/mp4":".mp4"}[mime]
    return {"name":name or "attachment"+ext,"media_type":mime,"content":content}


def accepted(result,provider):
    if result.get("error") or result.get("ok") is False:
        info=obj(result.get("error"))
        if result.get("error_code")==429 or info.get("error_code") in (6,9,29) or info.get("code") in (4,17,613,130429):
            raise RetryableDelivery("provider_rate_limit")
        if result.get("error_code") in (401,403) or info.get("code") in (10,190,200):
            return Outcome.dead("provider_auth_or_permission")
        return Outcome.dead("provider_rejected")
    if provider=="telegram": raw=obj(result.get("result")).get("message_id")
    elif provider=="whatsapp":
        ids=result.get("messages")
        raw=obj(ids[0]).get("id") if isinstance(ids,list) and ids else None
    elif provider=="vk": raw=result.get("response")
    else: raw=result.get("message_id")
    reference=ref(raw)
    return Outcome.accepted("provider_accepted",reference) if reference else Outcome.unknown("provider_ack_missing")


def official_send(provider,account,recipient,body,file,token,job):
    if provider=="telegram":
        base=f"https://api.telegram.org/bot{token}"
        if file:
            result=media_post(base+"/sendDocument",{"chat_id":recipient,"caption":body},"document",*file)
        else:
            result=json_call(base+"/sendMessage",{"chat_id":recipient,"text":body})
    elif provider=="vk":
        def vk_call(method,**params):
            return json_call(f"https://api.vk.com/method/{method}",raw=urlencode({
                **params,"v":VK_VERSION,"access_token":token
            }).encode(),ctype="application/x-www-form-urlencoded")
        stable=(int.from_bytes(job.pk.bytes[:4],"big") & 0x7fffffff) or 1
        payload={"peer_id":recipient,"message":body,"random_id":stable}
        if file:
            upload=obj(vk_call("docs.getMessagesUploadServer",peer_id=recipient,type="doc").get("response"))
            url=attachment_url(upload.get("upload_url"),"vk_upload")
            if not url: return Outcome.blocked("provider_upload_url_unavailable")
            uploaded=media_post(url,{},"file",*file)
            file_key=uploaded.get("file")
            if not isinstance(file_key,str) or not 0<len(file_key)<=2000:
                return Outcome.dead("media_upload_rejected")
            document=obj(obj(vk_call("docs.save",file=file_key,title="Inbox attachment").get("response")).get("doc"))
            owner=str(document.get("owner_id","")); did=str(document.get("id",""))
            if not re.fullmatch(r"-?\d{1,20}",owner) or not re.fullmatch(r"\d{1,20}",did):
                return Outcome.dead("media_upload_rejected")
            access=ref(document.get("access_key"))
            payload["attachment"]=f"doc{owner}_{did}"+f"_{access}" if access else f"doc{owner}_{did}"
        result=vk_call("messages.send",**payload)
    elif provider=="whatsapp":
        base=f"https://graph.facebook.com/{GRAPH}/{account}"
        payload={"messaging_product":"whatsapp","recipient_type":"individual"}
        payload["to" if recipient.isdigit() else "recipient"]=recipient
        if file:
            media=media_post(base+"/media",{"messaging_product":"whatsapp"},"file",*file,token=token)
            media_id=ref(media.get("id"))
            if not media_id: return Outcome.dead("media_upload_rejected")
            typ=FILES[file[1]]
            payload.update(type=typ,**{typ:{"id":media_id}})
            if body and typ in {"image","video","document"}: payload[typ]["caption"]=body
            if body and typ=="audio": return Outcome.blocked("audio_caption_unsupported")
        else:
            payload.update(type="text",text={"body":body,"preview_url":False})
        result=json_call(base+"/messages",payload,token)
    else:
        if provider not in {"facebook","instagram"}: return Outcome.blocked("provider_unconfigured")
        domain="graph.instagram.com" if provider=="instagram" else "graph.facebook.com"
        base=f"https://{domain}/{GRAPH}/{account}"
        payload={"recipient":{"id":recipient},"message":{"text":body}}
        if provider=="facebook":
            payload["messaging_type"]="RESPONSE"
        if file:
            if provider=="instagram" or body: return Outcome.blocked("provider_attachment_unconfigured")
            typ=FILES[file[1]]
            if typ=="document": typ="file"
            media=media_post(base+"/message_attachments",{
                "message":json.dumps({"attachment":{"type":typ,"payload":{"is_reusable":True}}})
            },"filedata",*file,token=token)
            media_id=ref(media.get("attachment_id"))
            if not media_id: return Outcome.dead("media_upload_rejected")
            payload["message"]={"attachment":{"type":typ,"payload":{"attachment_id":media_id}}}
        result=json_call(base+"/messages",payload,token)
    return accepted(result,provider)
