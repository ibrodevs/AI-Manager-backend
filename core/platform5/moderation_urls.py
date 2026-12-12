from django.urls import path
from . import moderation as v
urlpatterns=[
 path('owner/',v.OwnerReview.as_view()),path('queue/',v.Queue.as_view()),
 path('<uuid:company_id>/open/',v.ReviewDetail.as_view()),path('<uuid:company_id>/decision/',v.Decision.as_view()),
]
