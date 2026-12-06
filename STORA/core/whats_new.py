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
        'date': date(2026, 12, 6),
        'points': [
            _('Card check: today\'s instructor check or entry can be undone from the History tab (the child did '
              'not swim after all). The training or visit goes back onto the card and does not count for the '
              'trainer.'),
            _('Trainings of the day: the list to read through with a trainer at the end of the day, per trainer, '
              'with hints where a check may be missing (two children on one card). Sales menu.'),
            _('A new pass can no longer be sold over a pass that still runs on the card. Stop the old one on Card '
              'check first ("Stop the service"), or refund it. A renewal after it ends is fine.'),
        ],
    },
    {
        'date': date(2026, 12, 5),
        'points': [
            _('Card check: "Extend" is now "Change period" and has a start date too. A card loaded from the wrong '
              'day can be moved before it is first used, without a storno. The change shows in the card history.'),
        ],
    },
    {
        'date': date(2026, 12, 4),
        'points': [
            _('Last turnstile events: the newest 30 entries, exits and denials on every turnstile and at the '
              'desk, with the card, the holder and the visits left. Updates by itself; Sales menu or Card check.'),
            _('Pool reports: trainings per trainer, visits per client and per service for any period. '
              'Reports, card "Pool".'),
            _('Storno of a pool card: refund the card line of the receipt as usual and the card is switched off '
              'on the turnstile at once. Card check shows it as "Refunded".'),
            _('Card check: the rights and the history show the holder of the card for every line, so a card that '
              'was lost and sold again shows who had it before.'),
            _('Card check has a new look: one box at the top says if the card can go in, whose it is, what pass '
              'it has and how many visits are left. The instructor buttons come right under it when needed.'),
            _('Card check: the tables are in tabs (Rights, History, Holders). Rights shows only what still runs; '
              'the old ones are one tap away. Holders lists everyone who has had the card.'),
        ],
    },
    {
        'date': date(2026, 12, 3),
        'points': [
            _('The register has a "Card check" button at the bottom. It opens over the cart, so the sale you '
              'are working on stays as it is.'),
            _('Card check: "Extend" moves the end date of the card, "Renew" puts the same package for the next '
              'period into the cart, and "Staff entry" takes one visit off without the turnstile.'),
            _('A card package can offer a trainer: tick "Add a trainer" in the card window and the line becomes '
              '"MULTISPORT + trainer" with the trainer\'s price added. One line on the receipt.'),
            _('New product kind "Service" (a tick on the product form): no stock and no delivery price, like '
              'the pool cards. It can still use other products, the way a recipe does.'),
            _('Card check: a forgotten card can be found by the name. Type part of the name, in any order, and tap '
              'the right card in the list.'),
            _('Pool cards are sold at the register: tap the "Посещения" shortcut, pick a package, touch the card to '
              'the reader and write the name if the package needs one. The card and anything else, like water, go '
              'on one receipt.'),
            _('Selling a card: the period starts today and lasts as long as the package, but you can set your own '
              'dates. Group packages add their instructor trainings by themselves.'),
            _('New "Card check" screen (Sales menu): scan a pool card and see its passes, visits left and its '
              'whole history of entries, exits and instructor checks. It needs the turnstile program to be running.'),
            _('Card check: touch a card to the reader on the desk and the screen opens it by itself, no typing. '
              'Next to the code box you see whether the reader is ready.'),
            _('Card check: a card with an instructor service shows its trainers as buttons. One tap checks the '
              'trainer in, takes off one training and opens the turnstile for that card until the end of the day.'),
            _('Card check: the history now opens with the "History" button, and "Tap the card on the turnstile" '
              'finds the card without typing its number.'),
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
