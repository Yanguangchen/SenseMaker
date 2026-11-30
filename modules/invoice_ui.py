"""Invoice generation in the authenticated dashboard."""

import logging
from decimal import ROUND_HALF_UP, Decimal

import streamlit as st

from modules import database, invoice

log = logging.getLogger(__name__)


def _reset_inputs() -> None:
    st.session_state["invoice_date"] = invoice.current_invoice_date()
    st.session_state["invoice_append_date"] = False
    st.session_state["invoice_description"] = invoice.DEFAULT_DESCRIPTION
    st.session_state["invoice_amount"] = invoice.DEFAULT_AMOUNT_CENTS / 100


def _new_invoice() -> None:
    st.session_state.pop("invoice_result", None)
    _reset_inputs()


def _amount_to_cents(amount: float | None) -> int | None:
    if amount is None:
        return None
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def render_invoice_workspace(email: str) -> None:
    st.subheader("Invoice generator")
    st.caption("Create an Oyoshi invoice. The billing and payment details are filled in for you.")
    with st.container(border=True):
        st.markdown(f"**Bill to:** {invoice.CUSTOMER}")
        st.caption("WEB WIZARDS SG · UEN 53490172K · DBS Bank · PayNow 82872532")

    if "invoice_date" not in st.session_state:
        _reset_inputs()
    st.session_state.setdefault("invoice_description", invoice.DEFAULT_DESCRIPTION)
    st.session_state.setdefault("invoice_amount", invoice.DEFAULT_AMOUNT_CENTS / 100)

    raw_description = st.text_input("Description", key="invoice_description",
                                    max_chars=invoice.MAX_DESCRIPTION_LENGTH,
                                    help="Printed as the invoice's line item.")
    raw_amount = st.number_input(f"Amount ({invoice.CURRENCY})", key="invoice_amount",
                                 min_value=invoice.MIN_AMOUNT_CENTS / 100,
                                 max_value=invoice.MAX_AMOUNT_CENTS / 100,
                                 step=1.0, format="%.2f",
                                 help="Used for the line amount, subtotal and total.")
    selected_date = st.date_input("Invoice date", key="invoice_date", format="DD/MM/YYYY",
                                  help="Defaults to today's date in Singapore.")
    append_date = st.checkbox("Append date to invoice number", key="invoice_append_date",
                              help="Adds the selected date as YYYYMMDD, for example A1B2C-20261117.")

    description = amount_cents = None
    try:
        description = invoice.normalize_description(raw_description)
    except ValueError as error:
        st.error(str(error))
    try:
        amount_cents = invoice.validate_amount_cents(_amount_to_cents(raw_amount))
    except ValueError as error:
        st.error(str(error))
    if amount_cents is not None:
        st.metric(f"Total ({invoice.CURRENCY})", invoice.format_amount(amount_cents).removesuffix(
            f" {invoice.CURRENCY}"))
    st.caption("A unique five-character invoice number is assigned when you generate the PDF.")

    result = st.session_state.get("invoice_result")
    if result and (result["date"] != (selected_date.isoformat() if selected_date else "")
                   or result["append_date"] != append_date
                   or result["description"] != description
                   or result["amount_cents"] != amount_cents):
        st.session_state.pop("invoice_result", None)
        result = None

    ready = selected_date is not None and description is not None and amount_cents is not None
    if not result and st.button("Generate invoice", key="invoice_generate", type="primary",
                                disabled=not ready):
        try:
            with st.spinner("Creating invoice…"):
                result = invoice.create_invoice(database.init_db(), email, selected_date, append_date,
                                                description=description, amount_cents=amount_cents)
        except Exception:
            log.exception("Invoice generation failed")
            st.error("The invoice could not be created. Please try again.")
        else:
            st.session_state["invoice_result"] = result
            st.rerun()

    if result:
        st.success(f"Invoice {result['number']} is ready.")
        st.download_button("Download invoice PDF", result["pdf"], f"invoice-{result['number']}.pdf",
                           "application/pdf", key="invoice_download", type="primary")
        st.button("New invoice", key="invoice_new", on_click=_new_invoice)
