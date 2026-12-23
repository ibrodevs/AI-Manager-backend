"""Creates or updates the SIP route inside LiveKit: `python -m voice_gateway.provision`. Safe to repeat.

- inbound trunk: accepts calls only from the PBX (address list and password);
- dispatch rule: one new room per call, named after the called number, so a caller's number is not in room names;
- outbound trunk: staff legs back to the PBX (only when VOICE_OUTBOUND_ADDRESS is set)."""

import asyncio
import os

from livekit import api

from .config import ConfigError, load
from .media import ROOM_PREFIX, TRUNK_ATTRIBUTE, http_url

INBOUND_NAME, RULE_NAME = "allmanager-inbound", "allmanager-calls"


def _list(name):
    return [x.strip() for x in os.getenv(name, "").split(",") if x.strip()]


async def provision(config, numbers=(), addresses=(), username="", password="", out_username="", out_password=""):
    lk = api.LiveKitAPI(http_url(config.livekit_url), config.livekit_key, config.livekit_secret)
    try:
        if not addresses and not (username and password):
            raise ConfigError("Нужны VOICE_SIP_ALLOWED_ADDRESSES или VOICE_SIP_USERNAME и VOICE_SIP_PASSWORD: открытый транк не создаётся")
        info = api.SIPInboundTrunkInfo(
            name=INBOUND_NAME, numbers=list(numbers), allowed_addresses=list(addresses),
            auth_username=username, auth_password=password, headers_to_attributes={"X-Trunk-Id": TRUNK_ATTRIBUTE},
        )
        found = [t for t in (await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())).items if t.name == INBOUND_NAME]
        if found:
            await lk.sip.update_inbound_trunk(found[0].sip_trunk_id, info)
            trunk = found[0].sip_trunk_id
        else:
            trunk = (await lk.sip.create_inbound_trunk(api.CreateSIPInboundTrunkRequest(trunk=info))).sip_trunk_id
        rules = [r for r in (await lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())).items if r.name == RULE_NAME]
        if not any(list(r.trunk_ids) == [trunk] for r in rules):
            for rule in rules:
                await lk.sip.delete_dispatch_rule(api.DeleteSIPDispatchRuleRequest(sip_dispatch_rule_id=rule.sip_dispatch_rule_id))
            await lk.sip.create_dispatch_rule(api.CreateSIPDispatchRuleRequest(
                name=RULE_NAME, trunk_ids=[trunk],
                rule=api.SIPDispatchRule(dispatch_rule_callee=api.SIPDispatchRuleCallee(room_prefix=ROOM_PREFIX, randomize=True)),
            ))
        outbound = None
        if config.outbound_address:
            info = api.SIPOutboundTrunkInfo(
                name=config.outbound_trunk_name, address=config.outbound_address, numbers=[config.outbound_number or "allmanager"],
                auth_username=out_username, auth_password=out_password,
            )
            found = [t for t in (await lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())).items if t.name == config.outbound_trunk_name]
            if found:
                await lk.sip.update_outbound_trunk(found[0].sip_trunk_id, info)
                outbound = found[0].sip_trunk_id
            else:
                outbound = (await lk.sip.create_outbound_trunk(api.CreateSIPOutboundTrunkRequest(trunk=info))).sip_trunk_id
        return {"inbound": trunk, "outbound": outbound}
    finally:
        await lk.aclose()


def main():
    try:
        result = asyncio.run(provision(
            load(), numbers=_list("VOICE_SIP_NUMBERS"), addresses=_list("VOICE_SIP_ALLOWED_ADDRESSES"),
            username=os.getenv("VOICE_SIP_USERNAME", ""), password=os.getenv("VOICE_SIP_PASSWORD", ""),
            out_username=os.getenv("VOICE_OUTBOUND_USERNAME", ""), out_password=os.getenv("VOICE_OUTBOUND_PASSWORD", ""),
        ))
    except ConfigError as exc:
        raise SystemExit(str(exc))
    print(f"inbound trunk: {result['inbound']}\noutbound trunk: {result['outbound'] or 'не создан (VOICE_OUTBOUND_ADDRESS не задан)'}")


if __name__ == "__main__":
    main()
