"""Invoice generation in the authenticated dashboard."""

import logging
from decimal import ROUND_HALF_UP, Decimal

import streamlit as st

from modules import database, invoice

log = logging.getLogger(__name__)


def _amount_key(code: str) -> str:
    # One input per currency, so dollars and riel never share a value or step.
    return f"invoice_amount_{code}"


def _default_amount(spec: invoice.Currency) -> float | int | None:
    if spec.default_minor is None:
        return None
    return spec.default_minor / 10 ** spec.decimals if spec.decimals else spec.default_minor


def _reset_inputs() -> None:
    st.session_state["invoice_date"] = invoice.current_invoice_date()
    st.session_state["invoice_append_date"] = False
    st.session_state["invoice_description"] = invoice.DEFAULT_DESCRIPTION
    st.session_state["invoice_currency"] = invoice.DEFAULT_CURRENCY
    for spec in invoice.CURRENCIES.values():
        st.session_state[_amount_key(spec.code)] = _default_amount(spec)


def _new_invoice() -> None:
    st.session_state.pop("invoice_result", None)
    _reset_inputs()


def _to_minor(amount: float | int | None, spec: invoice.Currency) -> int | None:
    if amount is None:
        return None
    scaled = Decimal(str(amount)) * 10 ** spec.decimals
    return int(scaled.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _amount_input(spec: invoice.Currency) -> float | int | None:
    key = _amount_key(spec.code)
    # Streamlit drops the state of an input that was hidden, e.g. after switching
    # currency, so restore its default before drawing it again.
    st.session_state.setdefault(key, _default_amount(spec))
    common = {"key": key, "placeholder": f"Enter an amount in {spec.code}",
              "help": "Used for the line amount, subtotal and total."}
    if spec.decimals:
        scale = 10 ** spec.decimals
        return st.number_input(f"Amount ({spec.code})", min_value=1 / scale,
                               max_value=spec.max_minor / scale, step=1.0,
                               format=f"%.{spec.decimals}f", **common)
    return st.number_input(f"Amount ({spec.code})", min_value=1, max_value=spec.max_minor,
                           step=1000, format="%d", **common)


def render_invoice_workspace(email: str) -> None:
    st.subheader("Invoice generator")
    st.caption("Create an Oyoshi invoice. The billing and payment details are filled in for you.")
    with st.container(border=True):
        st.markdown(f"**Bill to:** {invoice.CUSTOMER}")
        st.caption("WEB WIZARDS SG · UEN 53490172K · DBS Bank · PayNow 82872532")

    if "invoice_date" not in st.session_state:
        _reset_inputs()
    st.session_state.setdefault("invoice_description", invoice.DEFAULT_DESCRIPTION)
    st.session_state.setdefault("invoice_currency", invoice.DEFAULT_CURRENCY)

    raw_description = st.text_input("Description", key="invoice_description",
                                    max_chars=invoice.MAX_DESCRIPTION_LENGTH,
                                    help="Printed as the invoice's line item.")
    currency = st.radio("Currency", list(invoice.CURRENCIES), key="invoice_currency", horizontal=True,
                        format_func=lambda code: f"{invoice.CURRENCIES[code].name} "
                                                 f"({invoice.CURRENCIES[code].symbol} {code})")
    spec = invoice.CURRENCIES[currency]
    raw_amount = _amount_input(spec)
    selected_date = st.date_input("Invoice date", key="invoice_date", format="DD/MM/YYYY",
                                  help="Defaults to today's date in Singapore.")
    append_date = st.checkbox("Append date to invoice number", key="invoice_append_date",
                              help="Adds the selected date as YYYYMMDD, for example A1B2C-20261117.")

    description = amount_minor = None
    try:
        description = invoice.normalize_description(raw_description)
    except ValueError as error:
        st.error(str(error))
    if raw_amount is None:
        st.info(f"Enter an amount in {spec.code} to generate the invoice.")
    else:
        try:
            amount_minor = invoice.validate_amount(_to_minor(raw_amount, spec), currency)
        except ValueError as error:
            st.error(str(error))
    if amount_minor is not None:
        st.metric(f"Total ({currency})",
                  invoice.format_amount(amount_minor, currency).removesuffix(f" {currency}"))
    st.caption("A unique five-character invoice number is assigned when you generate the PDF.")

    result = st.session_state.get("invoice_result")
    if result and (result["date"] != (selected_date.isoformat() if selected_date else "")
                   or result["append_date"] != append_date
                   or result["description"] != description
                   or result["currency"] != currency
                   or result["amount_minor"] != amount_minor):
        st.session_state.pop("invoice_result", None)
        result = None

    ready = selected_date is not None and description is not None and amount_minor is not None
    if not result and st.button("Generate invoice", key="invoice_generate", type="primary",
                                disabled=not ready):
        try:
            with st.spinner("Creating invoice…"):
                result = invoice.create_invoice(database.init_db(), email, selected_date, append_date,
                                                description=description, amount_minor=amount_minor,
                                                currency=currency)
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
