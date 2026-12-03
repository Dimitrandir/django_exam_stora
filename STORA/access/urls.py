from django.urls import path

from .views import card_check, desk_reader_card, instructor_check, tapped_card

urlpatterns = [
    path('check/', card_check, name='card_check'),
    path('check/instructor/', instructor_check, name='instructor_check'),
    path('check/tapped-card/', tapped_card, name='tapped_card'),
    path('check/desk-reader/', desk_reader_card, name='desk_reader_card'),
]
