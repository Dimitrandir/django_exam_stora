"""The "What's new" list on the home screen (templates/index.html).

Newest first. Each entry is a date and a few short points written for the
people using the shop screens -- what they will notice, not how it was
built. Source text in English inside gettext_lazy (`_`), the Bulgarian is in
locale/bg/LC_MESSAGES/django.po like every other string (makemessages picks
these up). Adding an entry: put a new dict at the TOP of the list, then run
makemessages/compilemessages (see CLAUDE.md, "Превод на интерфейса"). It
reaches the shops with the normal `git pull` -- no migration, nothing in the
database.
"""
from datetime import date

from django.utils.translation import gettext_lazy as _

# Entries this many days old (or newer) get the "New" mark on the home screen.
RECENT_DAYS = 7

WHATS_NEW = [
    {
        'date': date(2026, 12, 19),
        'points': [
            _('Sales report: a refund now counts on the day it was made, as its own negative row, like on the Z '
              'report. The report for the day of the sale shows the sale as it was then.'),
            _('Sales Quantity report: refunds are also counted in the period they were made.'),
        ],
    },
    {
        'date': date(2026, 12, 16),
        'points': [
            _('Dates are now shown everywhere as day.month.year (16.12.2026). Tables still sort them by date.'),
            _('Date fields (and the delivery date and time) now show day.month.year with a calendar, whatever '
              'the browser language is.'),
            _('New / Edit Order: wider table, like the Products list, with a Full Screen button.'),
            _('A delivery now shows the document it came with: type, number and date.'),
            _('Edits to a delivery, write-off or scrap are now recorded: who changed what and when. A History '
              'button appears on the delivery once it has been edited.'),
            _('In a product\'s History, click a row to open the sale, delivery or revision behind it.'),
            _('In the Stock Balance, Stock as of Date and Sales Quantity reports, click a product row to open '
              'its History for the same period.'),
        ],
    },
    {
        'date': date(2026, 11, 26),
        'points': [
            _('Barcode scanners that end a code with Tab instead of Enter now work everywhere, even when the cursor '
              'is not in the search box.'),
        ],
    },
    {
        'date': date(2026, 11, 22),
        'points': [
            _('Excel import of a delivery: the delivery and sell prices in the file are now used for products that '
              'already exist too, instead of the old prices.'),
        ],
    },
    {
        'date': date(2026, 11, 21),
        'points': [
            _('Products: select products and add them to a new or an existing price list from the "Load into" '
              'menu.'),
        ],
    },
    {
        'date': date(2026, 11, 4),
        'points': [
            _('Tables: shorter price headers ("Del. price", "Sell price"); the hint under the delivery table is now '
              'behind a "?" button.'),
            _('Deliveries, write-offs and scrap: the products table looks like the Products list, keeps its own '
              'scroll, and remembers the columns you chose.'),
            _('After a scan, the table scrolls to that product and it lights up for a moment.'),
            _('The Full Screen button of a delivery works again.'),
            _('Refund a Sale: the keyboard button sits inside the search box again, and the table fits the page.'),
            _('Fiscal reports: a new, clearer screen. The result of each report shows right under it, and the period '
              'report has quick buttons for this month, last month and this year.'),
            _('Deliveries, write-offs and scrap: scanning a barcode while a quantity box is open now adds 1 to that '
              'product, instead of typing the barcode in as the quantity.'),
            _('After you scan a new product, the cursor waits in its quantity box, so you can type the count '
              'straight away.'),
            _('Enter on the last box of a row takes you back to the search box for the next product.'),
            _('The hidden character some barcode scanners send before every code no longer breaks the scan.'),
        ],
    },
    {
        'date': date(2026, 11, 1),
        'points': [
            _('The database is backed up to OneDrive automatically every hour, whenever something has changed.'),
        ],
    },
    {
        'date': date(2026, 10, 31),
        'points': [
            _('New "All refunds" list, showing whether the fiscal receipt of each refund was printed.'),
            _('A refund whose fiscal receipt did not print now says why, and has a button to print it.'),
            _('X report now sends the fiscal device its own "report without reset" command.'),
        ],
    },
    {
        'date': date(2026, 10, 28),
        'points': [
            _('Deliveries, write-offs and scrap: up to 3 open at the same time. Switch between them with the 1/2/3 '
              'buttons next to the title.'),
            _('Closing a delivery or a sale that still has products in it now asks first.'),
            _('Products added from an Excel import stay in the delivery after a failed save or a page reload.'),
        ],
    },
    {
        'date': date(2026, 10, 24),
        'points': [
            _('Products: a "Clear filters" button, so a filter on a hidden column cannot hide products unnoticed.'),
            _('Excel import: new VAT group column. Left empty, the product gets group Б.'),
        ],
    },
    {
        'date': date(2026, 10, 23),
        'points': [
            _('Products: set an attribute (color, size...) for many selected products at once.'),
            _('Products: the actions for selected products fit on one row, and "Load into" is a single menu.'),
            _('Excel import: two new products with the same name or barcode in one file no longer stop the whole '
              'delivery.'),
        ],
    },
    {
        'date': date(2026, 10, 20),
        'points': [
            _('Product attributes can be filled in from the Excel import and edited directly in the Products list.'),
        ],
    },
]


def whats_new_for_display(today):
    """The list for the template, each entry marked `is_recent` when it is
    at most RECENT_DAYS old."""
    return [
        {**entry, 'is_recent': (today - entry['date']).days <= RECENT_DAYS}
        for entry in WHATS_NEW
    ]
