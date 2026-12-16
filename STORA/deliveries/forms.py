from django import forms
from django.forms import inlineformset_factory
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from STORA.deliveries.models import DeliveryAttributes, DeliveryItems, DocumentType, ScrapReason


class DeliveryForms(forms.ModelForm):
    class Meta:
        model = DeliveryAttributes
        fields = [
            'receiver', 'supplier', 'time_of_delivery', 'document_type', 'document_number', 'document_date',
            'comment',
        ]
        labels = {
            'receiver': _('Receiver'),
            'time_of_delivery': _('Delivery Date'),
            'document_type': _('Document Type'),
            'document_number': _('Document Number'),
            'document_date': _('Document Date'),
            'supplier': _('Supplier'),
            'comment': _('Comment'),
        }
        widgets = {
            'document_date': forms.DateInput(attrs={'type': 'date'}),
            # Shown as day.month.year hh:mm by static/js/date-inputs.js; the
            # submitted value stays "YYYY-MM-DD HH:MM" (no seconds).
            'time_of_delivery': forms.DateTimeInput(format='%Y-%m-%d %H:%M', attrs={'data-datetime-picker': '1'}),
            # Rendered as a plain <select> by default -- the template swaps
            # this for a search+popup picker in JS, same as `supplier` below.
            'supplier': forms.HiddenInput(),
            'comment': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, current_user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if current_user is not None:
            self.fields['receiver'].disabled = True
            self.fields['receiver'].initial = current_user


class WriteOffForm(forms.ModelForm):
    """Simplified sibling of DeliveryForms for movement_type=WRITE_OFF --
    no document_type (there's no incoming invoice to classify), and
    document_number is optional: DeliveryAttributes.save() auto-generates an
    internal number (e.g. "WO-20260910-001") when left blank, since the
    point of asking for one at all is only to tell apart several write-offs
    to the same supplier on the same day."""

    class Meta:
        model = DeliveryAttributes
        fields = ['receiver', 'supplier', 'time_of_delivery', 'document_number', 'document_date', 'comment']
        labels = {
            'receiver': _('Receiver'),
            'time_of_delivery': _('Write-off Date'),
            'document_number': _('Internal Number'),
            'document_date': _('Document Date'),
            'supplier': _('Supplier'),
            'comment': _('Comment'),
        }
        widgets = {
            'document_date': forms.DateInput(attrs={'type': 'date'}),
            # Shown as day.month.year hh:mm by static/js/date-inputs.js; the
            # submitted value stays "YYYY-MM-DD HH:MM" (no seconds).
            'time_of_delivery': forms.DateTimeInput(format='%Y-%m-%d %H:%M', attrs={'data-datetime-picker': '1'}),
            'supplier': forms.HiddenInput(),
            'document_number': forms.TextInput(attrs={'placeholder': _('Leave blank to auto-generate')}),
            'comment': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, current_user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if current_user is not None:
            self.fields['receiver'].disabled = True
            self.fields['receiver'].initial = current_user
        self.fields['document_number'].required = False
        if not self.initial.get('document_date'):
            self.initial['document_date'] = timezone.localdate()


class ScrapForm(forms.ModelForm):
    """Simplified sibling of DeliveryForms for movement_type=SCRAP -- no
    supplier (scrap has none) and no document_type, same optional
    auto-numbered document_number as WriteOffForm."""

    class Meta:
        model = DeliveryAttributes
        fields = ['receiver', 'time_of_delivery', 'document_number', 'document_date', 'comment']
        labels = {
            'receiver': _('Receiver'),
            'time_of_delivery': _('Scrap Date'),
            'document_number': _('Internal Number'),
            'document_date': _('Document Date'),
            'comment': _('Comment'),
        }
        widgets = {
            'document_date': forms.DateInput(attrs={'type': 'date'}),
            # Shown as day.month.year hh:mm by static/js/date-inputs.js; the
            # submitted value stays "YYYY-MM-DD HH:MM" (no seconds).
            'time_of_delivery': forms.DateTimeInput(format='%Y-%m-%d %H:%M', attrs={'data-datetime-picker': '1'}),
            'document_number': forms.TextInput(attrs={'placeholder': _('Leave blank to auto-generate')}),
            'comment': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, current_user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if current_user is not None:
            self.fields['receiver'].disabled = True
            self.fields['receiver'].initial = current_user
        self.fields['document_number'].required = False
        if not self.initial.get('document_date'):
            self.initial['document_date'] = timezone.localdate()


class DocumentTypeForm(forms.ModelForm):
    class Meta:
        model = DocumentType
        fields = '__all__'
        labels = {'name': _('Document Type Name')}


class ScrapReasonForm(forms.ModelForm):
    class Meta:
        model = ScrapReason
        fields = '__all__'
        labels = {'name': _('Scrap Reason Name')}


class DeliveryItemForm(forms.ModelForm):
    """Every visible cell of a delivery item row is rendered by the
    Tabulator grid in delivery_add.html/delivery_edit.html, not by this
    form -- these fields only exist so the grid's JS has somewhere to write
    the real model values into before a normal Django form POST. See
    `_delivery_items_table.html`."""

    class Meta:
        model = DeliveryItems
        fields = ['delivery_item', 'delivery_quantity', 'price_at_delivery', 'total_price_row', 'expiry_date',
                  'source_item', 'scrap_reason']
        widgets = {
            'delivery_item': forms.HiddenInput(),
            'delivery_quantity': forms.HiddenInput(),
            'price_at_delivery': forms.HiddenInput(),
            'total_price_row': forms.HiddenInput(),
            'expiry_date': forms.HiddenInput(),
            'source_item': forms.HiddenInput(),
            'scrap_reason': forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['delivery_quantity'].required = True
        self.fields['delivery_item'].required = True


class BaseDeliveryItemFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()

        has_valid_item = False

        for form in self.forms:
            if not hasattr(form, 'cleaned_data'):
                continue

            if form.cleaned_data.get('DELETE'):
                continue

            delivery_item = form.cleaned_data.get('delivery_item')
            delivery_quantity = form.cleaned_data.get('delivery_quantity')

            if delivery_item and delivery_quantity:
                has_valid_item = True
                break

        if not has_valid_item:
            raise forms.ValidationError(_('You must add at least one delivery item.'))


DeliveryItemFormSet = inlineformset_factory(
    DeliveryAttributes,
    DeliveryItems,
    form=DeliveryItemForm,
    formset=BaseDeliveryItemFormSet,
    extra=1,
    can_delete=True,
)


