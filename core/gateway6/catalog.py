"""Public, provider-neutral type catalog. Built solely from declared serializers, never a database."""
from rest_framework import serializers


def field_schema(field):
    if isinstance(field, serializers.ListSerializer):
        out={"type":"array","items":field_schema(field.child)}
    elif isinstance(field, serializers.Serializer):
        out={"type":"object","additionalProperties":False,
             "properties":{k:field_schema(v) for k,v in field.fields.items()}}
        required=[k for k,v in field.fields.items() if v.required]
        if required: out["required"]=required
    elif isinstance(field,serializers.ListField):
        out={"type":"array","items":field_schema(field.child)}
    elif isinstance(field,serializers.DictField):
        out={"type":"object","additionalProperties":field_schema(field.child)}
    elif isinstance(field,serializers.ChoiceField):
        vals=list(field.choices)
        out={"type":"integer" if vals and all(type(v) is int for v in vals) else "string","enum":vals}
    elif isinstance(field,serializers.BooleanField):out={"type":"boolean"}
    elif isinstance(field,serializers.IntegerField):out={"type":"integer"}
    elif isinstance(field,(serializers.FloatField,serializers.DecimalField)):out={"type":"number"}
    elif isinstance(field,(serializers.UUIDField,serializers.DateTimeField,serializers.DateField,serializers.EmailField)):
        typ=next(v for k,v in ((serializers.UUIDField,"uuid"),(serializers.DateTimeField,"date-time"),(serializers.DateField,"date"),(serializers.EmailField,"email")) if isinstance(field,k))
        out={"type":"string","format":typ}
    elif isinstance(field,serializers.CharField):out={"type":"string"}
    else:out={}
    if getattr(field,'allow_null',False):out["nullable"]=True
    for attr,key in (('min_value','minimum'),('max_value','maximum'),('min_length','minLength'),('max_length','maxLength')):
        v=getattr(field,attr,None)
        if type(v) is int: out[key.replace('Length','Items') if out.get('type')=='array' else key]=v
    default=getattr(field,'default',serializers.empty)
    if default is not serializers.empty and isinstance(default,(str,int,bool)): out['default']=default
    return out


def contract():
    from .gateway import operations
    return {"version":1,"tenant":"X-Company-ID","realProvider":"not_connected",
        "identity":"owner MFA, authorized tenant, individual unexpired consent, scoped session",
        "mutations":"Require idempotencyKey. Replay rechecks live permissions. Unknown external delivery is never replayed.",
        "functions":{name:{"mutates":op.mutates,"planFeature":op.capability,
            "arguments":field_schema(op.input_serializer()),"result":field_schema(op.output_serializer())}
            for name,op in sorted(operations().items())}}
