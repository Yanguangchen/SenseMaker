"""Oyoshi invoice template with editable description, amount and currency, and
globally unique, persisted invoice numbers."""

from __future__ import annotations

import io
import re
import secrets
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from google.api_core.exceptions import AlreadyExists
from pypdf import PdfReader, PdfWriter
from reportlab.pdfbase.pdfmetrics import registerFont, stringWidth
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from modules.saved_links import library_owner_id

ASSETS = Path(__file__).parent / "invoice_assets"
TEMPLATE_PATH = ASSETS / "invoice-template.pdf"

# Helvetica has no riel sign (U+17DB), so that one glyph is drawn with Noto Sans
# Khmer (SIL Open Font License, see invoice_assets/fonts/OFL.txt). Only the glyphs
# used are embedded in each PDF.
KHMER_FONT, KHMER_FONT_BOLD = "NotoSansKhmer", "NotoSansKhmer-Bold"
registerFont(TTFont(KHMER_FONT, str(ASSETS / "fonts" / "NotoSansKhmer-Regular.ttf")))
registerFont(TTFont(KHMER_FONT_BOLD, str(ASSETS / "fonts" / "NotoSansKhmer-Bold.ttf")))


class Currency(NamedTuple):
    code: str
    name: str
    symbol: str
    decimals: int           # Amounts are stored as integers in units of 10**-decimals.
    max_minor: int          # Largest amount that still fits the subtotal and total boxes.
    default_minor: int | None
    symbol_font: str | None = None       # None: the symbol is in Helvetica.
    symbol_font_bold: str | None = None
    symbol_scale: float = 1.0            # Matches the symbol's height to Helvetica digits.


CURRENCIES = {
    "SGD": Currency("SGD", "Singapore dollar", "$", 2, 99_999_999, 8500),
    # Other currencies have no default amount: the SGD price is never converted.
    "USD": Currency("USD", "US dollar", "$", 2, 99_999_999, None),
    # Riel is invoiced in whole riel.
    "KHR": Currency("KHR", "Cambodian riel", "\u17db", 0, 999_999_999, None,
                    KHMER_FONT, KHMER_FONT_BOLD, 1.4),
}
DEFAULT_CURRENCY = "SGD"
DEFAULT_DESCRIPTION = "CrisisRadar with Browserbase Pro - Oyoshi - Monthly"
DEFAULT_AMOUNT_MINOR = CURRENCIES[DEFAULT_CURRENCY].default_minor
MAX_DESCRIPTION_LENGTH = 100
DESCRIPTION_FONT_SIZES = (14, 13, 12, 11, 10)
CUSTOMER = "MSA MARKETING SOLUTIONS ASIA LTD."
NUMBER_COLLECTION = "sensemaker_invoice_numbers"
MAX_NUMBER_ATTEMPTS = 32
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December")


def current_invoice_date() -> date:
    return datetime.now(ZoneInfo("Asia/Singapore")).date()


def normalize_description(description: str) -> str:
    """Return the single-line description that will be printed, or raise ValueError."""
    if not isinstance(description, str):
        raise ValueError("Enter a description.")
    text = " ".join(description.split())
    if not text:
        raise ValueError("Enter a description.")
    if len(text) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(f"Keep the description to {MAX_DESCRIPTION_LENGTH} characters or fewer.")
    try:
        # The PDF uses the standard Helvetica font, which only has WinAnsi glyphs;
        # anything else would print as a blank box.
        text.encode("cp1252")
    except UnicodeEncodeError:
        raise ValueError("The description contains characters that cannot be printed on the invoice.") from None
    if any(not char.isprintable() for char in text):
        raise ValueError("The description contains characters that cannot be printed on the invoice.")
    if description_font_size(text) is None:
        raise ValueError("The description is too long to fit on one line. Please shorten it.")
    return text


def description_font_size(text: str) -> int | None:
    """Largest font size at which the description fits its line, or None."""
    # The description starts at x=25 and must stay clear of the widest possible
    # line amount, which is right-aligned at x=570.
    widest_amount = max(_amount_width(currency.max_minor, currency.code, bold=False)
                        for currency in CURRENCIES.values())
    for size in DESCRIPTION_FONT_SIZES:
        if stringWidth(text, "Helvetica", size) <= 570 - 25 - widest_amount - 15:
            return size
    return None


def get_currency(code: str) -> Currency:
    if not isinstance(code, str) or code not in CURRENCIES:
        raise ValueError("Choose a supported currency.")
    return CURRENCIES[code]


def validate_amount(amount_minor: int, currency: str = DEFAULT_CURRENCY) -> int:
    """Check an amount in the currency's smallest invoiced unit (cents, whole riel)."""
    spec = get_currency(currency)
    if type(amount_minor) is not int:
        raise ValueError("Enter a valid amount.")
    if not 1 <= amount_minor <= spec.max_minor:
        raise ValueError(f"Enter an amount between {_format_number(1, spec)} "
                         f"and {_format_number(spec.max_minor, spec)} {spec.code}.")
    return amount_minor


def _format_number(amount_minor: int, spec: Currency) -> str:
    whole, fraction = divmod(amount_minor, 10 ** spec.decimals)
    return f"{whole:,}.{fraction:0{spec.decimals}d}" if spec.decimals else f"{whole:,}"


def _amount_parts(amount_minor: int, currency: str, bold: bool) -> list[tuple[str, str, float]]:
    """(text, font, size scale) runs for an amount such as "$85.00 SGD" or "៛350,000 KHR"."""
    spec = get_currency(currency)
    text_font = "Helvetica-Bold" if bold else "Helvetica"
    number = f"{_format_number(validate_amount(amount_minor, currency), spec)} {spec.code}"
    if spec.symbol_font is None:
        return [(spec.symbol + number, text_font, 1.0)]
    return [(spec.symbol, spec.symbol_font_bold if bold else spec.symbol_font, spec.symbol_scale),
            (number, text_font, 1.0)]


def _amount_width(amount_minor: int, currency: str, bold: bool, size: float = 10) -> float:
    return sum(stringWidth(text, font, size * scale)
               for text, font, scale in _amount_parts(amount_minor, currency, bold))


def _draw_amount(pdf: canvas.Canvas, right: float, y: float, amount_minor: int, currency: str,
                 bold: bool = False, size: float = 10) -> None:
    x = right - _amount_width(amount_minor, currency, bold, size)
    for text, font, scale in _amount_parts(amount_minor, currency, bold):
        pdf.setFont(font, size * scale)
        pdf.drawString(x, y, text)
        x += stringWidth(text, font, size * scale)


def format_amount(amount_minor: int, currency: str = DEFAULT_CURRENCY) -> str:
    """Amount as printed on the invoice, e.g. "$85.00 SGD" or "៛350,000 KHR"."""
    return "".join(text for text, _, _ in _amount_parts(amount_minor, currency, bold=False))


def invoice_number(code: str, invoice_date: date, append_date: bool = False) -> str:
    if not isinstance(code, str) or not re.fullmatch(r"[0-9A-F]{5}", code):
        raise ValueError("Invoice code must contain five uppercase hexadecimal characters.")
    if type(invoice_date) is not date:
        raise ValueError("Choose a valid invoice date.")
    if type(append_date) is not bool:
        raise ValueError("Choose whether to append the date.")
    return f"{code}-{invoice_date:%Y%m%d}" if append_date else code


def render_invoice_pdf(code: str, invoice_date: date, append_date: bool = False, *,
                       description: str = DEFAULT_DESCRIPTION,
                       amount_minor: int = DEFAULT_AMOUNT_MINOR,
                       currency: str = DEFAULT_CURRENCY) -> bytes:
    """Preserve the supplied artwork; replace only number, date, description and amounts."""
    number = invoice_number(code, invoice_date, append_date)
    description = normalize_description(description)
    validate_amount(amount_minor, currency)
    writer = PdfWriter(clone_from=TEMPLATE_PATH)
    page = writer.pages[0]
    overlay = io.BytesIO()
    pdf = canvas.Canvas(overlay, pagesize=(float(page.mediabox.width), float(page.mediabox.height)))

    # Coordinates are in PDF points, measured against 85-updated.pdf. The source
    # is raster artwork, so all changed fields must be fully covered, including
    # all three occurrences of the previous $400.00 amount.
    pdf.setFillColorRGB(1, 1, 1)
    for x, top, width, height in (
        (360, 138, 218, 22),       # Invoice number
        (16, 199, 562, 29),       # Date
        (17, 282, 561, 29),       # Description and line amount
        (480, 335, 97, 18),       # Subtotal
        (480, 357, 97, 17),       # Total
    ):
        pdf.rect(x, float(page.mediabox.height) - top - height, width, height, fill=1, stroke=0)

    pdf.setFillColorRGB(0.36, 0.44, 0.53)
    pdf.setFont("Helvetica", 14)
    pdf.drawRightString(575, 688, number)
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(17, 623.5, "DATE:")
    pdf.setFont("Helvetica", 18)
    pdf.drawString(78, 623.5, f"{invoice_date.day} {MONTHS[invoice_date.month - 1]} {invoice_date.year}")
    pdf.setFillColorRGB(0.2, 0.2, 0.2)
    pdf.setFont("Helvetica", description_font_size(description))
    pdf.drawString(25, 541, description)
    _draw_amount(pdf, 570, 542, amount_minor, currency)
    _draw_amount(pdf, 572, 493.3, amount_minor, currency)
    _draw_amount(pdf, 572, 472, amount_minor, currency, bold=True)
    pdf.save()
    overlay.seek(0)
    page.merge_page(PdfReader(overlay).pages[0])
    writer.add_metadata({"/Title": f"Invoice {number}", "/Author": "WEB WIZARDS SG"})
    result = io.BytesIO()
    writer.write(result)
    return result.getvalue()


def create_invoice(db: Any, email: str, invoice_date: date, append_date: bool = False, *,
                   description: str = DEFAULT_DESCRIPTION,
                   amount_minor: int = DEFAULT_AMOUNT_MINOR,
                   currency: str = DEFAULT_CURRENCY) -> dict:
    """Return a PDF only after an atomic create reserves its five-character code.

    The registry is global to this Firestore database, across users and date
    suffixes. Never delete its entries or fall back to an unreserved number.
    Rendering before reservation also avoids consuming codes for invalid PDFs.
    """
    # Validate up front so a bad description, amount or currency never reserves a code.
    description = normalize_description(description)
    amount_minor = validate_amount(amount_minor, currency)
    owner = library_owner_id(email)
    for _ in range(MAX_NUMBER_ATTEMPTS):
        code = secrets.token_hex(3)[:5].upper()
        number = invoice_number(code, invoice_date, append_date)
        document = render_invoice_pdf(code, invoice_date, append_date,
                                      description=description, amount_minor=amount_minor,
                                      currency=currency)
        record = {
            "code": code, "number": number, "date": invoice_date.isoformat(),
            "append_date": append_date, "owner": owner,
            "created_at": datetime.now(timezone.utc).isoformat(),
            # amount_minor is in the currency's smallest invoiced unit:
            # cents for SGD, whole riel for KHR.
            "description": description, "amount_minor": amount_minor,
            "currency": currency, "template_version": 1,
        }
        try:
            # create() has an exists=false precondition. A prior read followed by
            # set() would race when two users draw the same random code.
            db.collection(NUMBER_COLLECTION).document(code).create(record, timeout=15, retry=None)
        except AlreadyExists:
            continue
        return {**record, "pdf": document}
    raise RuntimeError("Could not reserve a unique invoice number. Please try again.")
