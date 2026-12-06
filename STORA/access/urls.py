from django.urls import path

from .views import (card_brief, card_check, card_extend, card_stop, card_undo, card_staff_entry, desk_reader_card, instructor_check,
                    day_trainings_view, recent_events_view, tapped_card,
                    visits_report)

urlpatterns = [
    path('check/', card_check, name='card_check'),
    path('check/instructor/', instructor_check, name='instructor_check'),
    path('check/extend/', card_extend, name='card_extend'),
    path('check/undo/', card_undo, name='card_undo'),
    path('check/stop/', card_stop, name='card_stop'),
    path('check/staff-entry/', card_staff_entry, name='card_staff_entry'),
    path('check/tapped-card/', tapped_card, name='tapped_card'),
    path('card-brief/', card_brief, name='card_brief'),
    path('check/desk-reader/', desk_reader_card, name='desk_reader_card'),
    path('trainings/', day_trainings_view, name='day_trainings'),
    path('events/', recent_events_view, name='recent_events'),
    path('reports/visits/', visits_report, name='visits_report'),
]
