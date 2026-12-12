from django.urls import path
from . import sync
urlpatterns=[
 path('',sync.Catalog.as_view()),
 path('<str:key>/',sync.ConnectionView.as_view()),
 path('<str:key>/sources/',sync.Sources.as_view()),
 path('<str:key>/mappings/<uuid:pk>/',sync.MappingDetail.as_view()),
 path('<str:key>/mappings/',sync.Mappings.as_view()),
 path('<str:key>/mappings/<uuid:pk>/review/',sync.ReviewMapping.as_view()),
 path('<str:key>/attempts/',sync.Attempts.as_view()),
]
