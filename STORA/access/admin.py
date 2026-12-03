from django.contrib import admin

from .models import AccessPackage, CardChange, DeskReaderTap, InstructorCheck, InstructorService, Trainer


@admin.register(Trainer)
class TrainerAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'is_active', 'mist_person_id')
    list_filter = ('is_active',)
    search_fields = ('code', 'name')


@admin.register(InstructorService)
class InstructorServiceAdmin(admin.ModelAdmin):
    list_display = ('name', 'mist_price_list_id')
    filter_horizontal = ('trainers',)


@admin.register(AccessPackage)
class AccessPackageAdmin(admin.ModelAdmin):
    list_display = ('name', 'kind', 'product', 'visits', 'days', 'instructor_service', 'trainer_addon',
                    'trainer_price', 'is_active')
    list_filter = ('kind', 'is_active')
    search_fields = ('name',)
    autocomplete_fields = ('product',)


@admin.register(InstructorCheck)
class InstructorCheckAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'card_code', 'trainer_name', 'service_name', 'checked_by', 'unlocked')
    list_filter = ('trainer', 'service')
    search_fields = ('card_code', 'trainer_name')

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(DeskReaderTap)
class DeskReaderTapAdmin(admin.ModelAdmin):
    list_display = ('read_at', 'code')
    search_fields = ('code',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(CardChange)
class CardChangeAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'card_code', 'kind', 'old_valid_to', 'new_valid_to', 'visits_left', 'made_by')
    list_filter = ('kind',)
    search_fields = ('card_code',)

    def has_change_permission(self, request, obj=None):
        return False
