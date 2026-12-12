"""Bounded versioned-API lists and opt-in search on explicitly allowed fields."""
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import LimitOffsetPagination


SEARCH_PARAMETER = OpenApiParameter(
    "search", OpenApiTypes.STR, OpenApiParameter.QUERY,
    description="Case-insensitive substring in this collection's supported fields (max 100 characters).",
)


class CorePagination(LimitOffsetPagination):
    default_limit = 25
    max_limit = 100
    max_offset = 100_000

    def get_limit(self, request):
        return self._integer(request, self.limit_query_param, self.default_limit, 1, self.max_limit)

    def get_offset(self, request):
        return self._integer(request, self.offset_query_param, 0, 0, self.max_offset)

    @staticmethod
    def _integer(request, key, default, minimum, maximum):
        value = request.query_params.get(key)
        if value is None:
            return default
        if not value.isascii() or not value.isdecimal() or len(value) > len(str(maximum)):
            raise ValidationError({key: f"Укажите целое число от {minimum} до {maximum}."})
        number = int(value)
        if not minimum <= number <= maximum:
            raise ValidationError({key: f"Укажите целое число от {minimum} до {maximum}."})
        return number

    def get_next_link(self):
        if self.offset + self.limit > self.max_offset:
            return None
        return super().get_next_link()


def search_rows(request, queryset, fields):
    term = request.query_params.get("search", "").strip()
    if len(term) > 100:
        raise ValidationError({"search": "Не более 100 символов."})
    if not term:
        return queryset
    if not fields:
        raise ValidationError({"search": "Поиск не поддерживается для этой коллекции."})
    query = Q()
    for field in fields:
        query |= Q(**{f"{field}__icontains": term})
    return queryset.filter(query)
