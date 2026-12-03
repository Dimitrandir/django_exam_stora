from django.urls import path

from .views import card_check

urlpatterns = [
    path('check/', card_check, name='card_check'),
]
