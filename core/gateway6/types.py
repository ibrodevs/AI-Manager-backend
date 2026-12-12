"""Typed, finite tool registry contract. No provider receives Django model objects."""
from dataclasses import KW_ONLY, dataclass
from datetime import datetime
from typing import Callable
from uuid import UUID

from rest_framework.serializers import Serializer


@dataclass(frozen=True)
class Context:
    company: object
    actor: object
    membership: object
    conversation: object
    session_id: UUID
    now: datetime

    @property
    def company_id(self):
        return self.company.pk

    @property
    def user_id(self):
        return self.actor.pk


@dataclass(frozen=True)
class Operation:
    input_serializer: type[Serializer]
    output_serializer: type[Serializer]
    handler: Callable[[Context, dict], dict]
    _: KW_ONLY
    mutates: bool = False
    capability: str | None = None
