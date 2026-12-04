from django.urls import path

from .views import (card_brief, card_check, card_extend, card_staff_entry, desk_reader_card, instructor_check,
                    recent_events_view, tapped_card, visits_report)

urlpatterns = [
    path('check/', card_check, name='card_check'),
    path('check/instructor/', instructor_check, name='instructor_check'),
    path('check/extend/', card_extend, name='card_extend'),
    path('check/staff-entry/', card_staff_entry, name='card_staff_entry'),
    path('check/tapped-card/', tapped_card, name='tapped_card'),
    path('card-brief/', card_brief, name='card_brief'),
    path('check/desk-reader/', desk_reader_card, name='desk_reader_card'),
    path('events/', recent_events_view, name='recent_events'),
    path('reports/visits/', visits_report, name='visits_report'),
]
