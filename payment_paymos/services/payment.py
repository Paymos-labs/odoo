import hashlib
import hmac
import html
import json
import math
import re
import secrets
import unicodedata
from decimal import Decimal

from odoo.tools import SQL

from . import connect, money, refund, sdk


START_URL = "/payment/paymos/start"
RETURN_URL = "/payment/paymos/return"
SUPPORTED_CURRENCIES = frozenset({
    "AED", "ARS", "AUD", "BDT", "BHD", "BMD", "BRL", "CAD", "CHF", "CLP",
    "CNY", "CZK", "DKK", "EUR", "GBP", "GEL", "HKD", "HUF", "IDR", "ILS",
    "INR", "JPY", "KRW", "KWD", "LKR", "MMK", "MXN", "MYR", "NGN", "NOK",
    "NZD", "PHP", "PKR", "PLN", "RUB", "SAR", "SEK", "SGD", "THB", "TRY",
    "TWD", "UAH", "USD", "VND", "ZAR",
})
_REPLACEABLE = ("cancelled", "expired")
_RESUMABLE = ("prepared", "open")
_OPEN_INVOICES = ("awaiting_client", "awaiting_payment", "confirming", "underpaid_waiting")
_MAX_PRODUCTS = 50
_MAX_TITLE_SCALARS = 200
_MAX_DESCRIPTION_SCALARS = 2000
_MAX_INT32 = 2147483647
_UNIT_AMOUNT_RE = re.compile(r"(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,18})?")
_TAG_RE = re.compile(r"<!--[\s\S]*?-->|</?[A-Za-z!/?][^>]*>")
_BREAK_TAG_RE = re.compile(r"<br\s*/?>|</(?:p|div|li)>", re.IGNORECASE)
_TEMPLATE_OPENERS = ("{{", "${", "#{", "{%", "<%")
_EVENT_ATTR_RE = re.compile(r"""(?<=[\s"'`/])(?P<attr>on[a-z]{3,})\s*=""", re.IGNORECASE | re.ASCII)
_HTML_EVENT_ATTRIBUTES = frozenset({
    "onabort", "onafterprint", "onanimationcancel", "onanimationend", "onanimationiteration", "onanimationstart",
    "onauxclick", "onbeforecopy", "onbeforecut", "onbeforeinput", "onbeforematch", "onbeforepaste",
    "onbeforeprint", "onbeforetoggle", "onbeforeunload", "onbegin", "onblur", "oncancel", "oncanplay",
    "oncanplaythrough", "onchange", "onclick", "onclose", "oncommand", "oncontentvisibilityautostatechange",
    "oncontextlost", "oncontextmenu", "oncontextrestored", "oncopy", "oncuechange", "oncut", "ondblclick",
    "ondrag", "ondragend", "ondragenter", "ondragexit", "ondragleave", "ondragover", "ondragstart", "ondrop",
    "ondurationchange", "onemptied", "onend", "onended", "onerror", "onfocus", "onfocusin", "onfocusout",
    "onformdata", "onfullscreenchange", "onfullscreenerror", "ongotpointercapture", "onhashchange", "oninput",
    "oninvalid", "onkeydown", "onkeypress", "onkeyup", "onlanguagechange", "onload", "onloadeddata",
    "onloadedmetadata", "onloadend", "onloadstart", "onlostpointercapture", "onmessage", "onmessageerror",
    "onmousedown", "onmouseenter", "onmouseleave", "onmousemove", "onmouseout", "onmouseover", "onmouseup",
    "onmousewheel", "onoffline", "ononline", "onpagehide", "onpagereveal", "onpageshow", "onpageswap", "onpaste",
    "onpause", "onplay", "onplaying", "onpointercancel", "onpointerdown", "onpointerenter", "onpointerleave",
    "onpointermove", "onpointerout", "onpointerover", "onpointerrawupdate", "onpointerup", "onpopstate",
    "onprogress", "onratechange", "onrepeat", "onreset", "onresize", "onscroll", "onscrollend", "onscrollsnapchange",
    "onscrollsnapchanging", "onsearch", "onsecuritypolicyviolation", "onseeked", "onseeking", "onselect",
    "onselectionchange", "onselectstart", "onslotchange", "onstalled", "onstorage", "onsubmit", "onsuspend",
    "ontimeupdate", "ontoggle", "ontouchcancel", "ontouchend", "ontouchmove", "ontouchstart", "ontransitioncancel",
    "ontransitionend", "ontransitionrun", "ontransitionstart", "onunhandledrejection", "onunload",
    "onvolumechange", "onwaiting", "onwebkitanimationend", "onwebkitanimationiteration", "onwebkitanimationstart",
    "onwebkittransitionend", "onwheel",
})
_UNSET = object()


class CheckoutError(ValueError):
    def __init__(self, code, *, api_status=None):
        self.code = code
        self.api_status = api_status
        super().__init__(code)


def start_token_values(tx_id, attempt_id, session_id):
    return ("payment_paymos/start/v1", tx_id, attempt_id, session_id)


def valid_invoice_id(value):
    return isinstance(value, str) and re.fullmatch(r"inv_[A-Za-z0-9_-]{1,124}", value) is not None


def credentials_for_attempt(attempt):
    connection = attempt.connection_id
    if (
        not connection
        or connection.company_id != attempt.company_id
        or connection.provider_id != attempt.provider_id
        or connection.environment != attempt.environment
        or connection.project_id != attempt.project_id
    ):
        raise CheckoutError("binding_mismatch")
    try:
        return connect.open_credentials(
            connection.credentials_envelope,
            provider_id=connection.provider_id.id,
            company_id=connection.company_id.id,
            generation=connection.generation,
            source_url=connection.source_url,
            environment=connection.environment,
            project_id=connection.project_id,
        )
    except connect.ConnectError:
        raise CheckoutError("connection_unavailable") from None


def check_invoice_binding(invoice, attempt, *, expected_invoice_id=None):
    if not isinstance(invoice, dict):
        raise CheckoutError("invoice_binding_mismatch")
    invoice_id = invoice.get("invoice_id")
    order = invoice.get("order")
    if (
        not valid_invoice_id(invoice_id)
        or (expected_invoice_id is not None and invoice_id != expected_invoice_id)
        or (attempt.invoice_id and invoice_id != attempt.invoice_id)
        or invoice.get("project_id") != attempt.project_id
        or invoice.get("is_test") is not (attempt.environment == "sandbox")
        or not isinstance(order, dict)
        or order.get("external_id") != attempt.external_order_id
        or order.get("currency") != attempt.currency
    ):
        raise CheckoutError("invoice_binding_mismatch")
    try:
        if money.parse_decimal(order.get("amount")) != money.parse_decimal(attempt.amount):
            raise CheckoutError("invoice_binding_mismatch")
    except money.AmountError:
        raise CheckoutError("invoice_binding_mismatch") from None
    return invoice_id


def _lock_checkout(order, provider):
    if not order.try_lock_for_update(allow_referencing=True):
        raise CheckoutError("checkout_busy")
    # Provider settings updates conflict with this lock; unrelated checkouts can share it.
    if not provider.env.execute_query(SQL(
        "SELECT id FROM %s WHERE id = %s FOR SHARE SKIP LOCKED",
        SQL.identifier(provider._table), provider.id,
    )):
        raise CheckoutError("checkout_busy")


def _checkout_order(transaction):
    order = transaction.sale_order_ids
    if (
        len(order) != 1
        or transaction.operation != "online_redirect"
        or transaction.source_transaction_id
        or transaction.tokenize
        or transaction.token_id
        or transaction.provider_code != "paymos"
    ):
        raise CheckoutError("order_not_payable")
    return order


def _credentials_for_connection(connection):
    try:
        return connect.open_credentials(
            connection.credentials_envelope,
            provider_id=connection.provider_id.id,
            company_id=connection.company_id.id,
            generation=connection.generation,
            source_url=connection.source_url,
            environment=connection.environment,
            project_id=connection.project_id,
        )
    except connect.ConnectError:
        raise CheckoutError("connection_unavailable") from None


def _checkout_snapshot(transaction, order, provider):
    if (
        order.state not in ("draft", "sent")
        or not order.website_id
        or order.website_id.company_id != order.company_id
        or (provider.website_id and provider.website_id != order.website_id)
        or transaction.provider_id != provider
        or transaction.company_id != order.company_id
        or provider.company_id != order.company_id
        or transaction.partner_id != order.partner_invoice_id
        or transaction.currency_id != order.currency_id
        or transaction.payment_method_id.provider_id != provider
        or transaction.payment_method_id.code != "paymos"
        or not transaction.payment_method_id.active
        or transaction.state not in ("draft", "pending")
    ):
        raise CheckoutError("order_not_payable")

    connection = provider._paymos_checkout_connection()
    if not connection or transaction.is_live is not (connection.environment == "live"):
        raise CheckoutError("connection_unavailable")
    credentials = _credentials_for_connection(connection)
    if credentials.refund_contract_version != 1 or "invoice_refunds_v1" not in credentials.capabilities:
        raise CheckoutError("connection_unavailable")
    currency = order.currency_id
    if not currency or currency.name not in SUPPORTED_CURRENCIES:
        raise CheckoutError("unsupported_currency")
    try:
        amount = money.native_amount(transaction.amount, currency)
        total = money.native_amount(order.amount_total, currency)
        paid = money.native_amount(order.amount_paid, currency, allow_zero=True)
        if money.parse_decimal(amount) != money.remaining_amount(total, paid):
            raise CheckoutError("order_changed")
    except money.AmountError:
        raise CheckoutError("invalid_amount") from None
    return connection, amount, currency.name


def _clean_utf8(value):
    if not isinstance(value, str):
        return None
    clean = value.replace("\x00", "")
    try:
        clean.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return clean


def _is_bidi(char):
    code = ord(char)
    return 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069


def _is_control(char, *, allow_multiline):
    if allow_multiline and char in ("\n", "\r", "\t"):
        return False
    return unicodedata.category(char) == "Cc"


def _has_tag_like_markup(normalized):
    start = 0
    length = len(normalized)
    while True:
        idx = normalized.find("<", start)
        if idx < 0 or idx + 1 >= length:
            return False
        nxt = normalized[idx + 1]
        if nxt in "/!?" or unicodedata.category(nxt).startswith("L"):
            return True
        start = idx + 1


def _has_event_attribute_after_quote(normalized):
    first_quote = -1
    for quote in ('"', "'", "`"):
        pos = normalized.find(quote)
        if pos >= 0 and (first_quote < 0 or pos < first_quote):
            first_quote = pos
    if first_quote < 0 or first_quote + 1 >= len(normalized):
        return False
    for match in _EVENT_ATTR_RE.finditer(normalized, first_quote):
        if match.group("attr").lower() in _HTML_EVENT_ATTRIBUTES:
            return True
    return False


def _has_suspicious_line_text(value, *, allow_multiline):
    """Mirror Paymos SuspiciousInputDetector.InspectLineText."""
    if not value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return True
    normalized = unicodedata.normalize("NFKC", value)
    if any(opener in normalized for opener in _TEMPLATE_OPENERS):
        return True
    if _has_tag_like_markup(normalized) or _has_event_attribute_after_quote(normalized):
        return True
    for char in normalized:
        if _is_bidi(char) or _is_control(char, allow_multiline=allow_multiline):
            return True
    return False


def _strip_html_and_controls(clean, *, allow_multiline):
    text = _BREAK_TAG_RE.sub("\n", clean) if allow_multiline else clean
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    if allow_multiline:
        text = _BREAK_TAG_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    if allow_multiline:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    else:
        text = re.sub(r"[\r\n\t]+", " ", text)
    return "".join(
        char for char in text
        if not _is_bidi(char) and not _is_control(char, allow_multiline=allow_multiline)
    )


def _normalize_title(value):
    clean = _clean_utf8(value)
    if clean is None:
        return None
    collapsed = _strip_html_and_controls(clean, allow_multiline=False).strip()
    if (
        not collapsed
        or len(collapsed) > _MAX_TITLE_SCALARS
        or _has_suspicious_line_text(collapsed, allow_multiline=False)
    ):
        return None
    return collapsed


def _normalize_description(value):
    clean = _clean_utf8(value)
    if clean is None:
        return None
    normalized = _strip_html_and_controls(clean, allow_multiline=True).strip()
    if not normalized:
        return None
    if len(normalized) > _MAX_DESCRIPTION_SCALARS:
        normalized = normalized[:_MAX_DESCRIPTION_SCALARS].rstrip()
        if not normalized:
            return None
    if _has_suspicious_line_text(normalized, allow_multiline=True):
        return None
    return normalized


def _normalize_quantity(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 1 <= value <= _MAX_INT32 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0 or not value.is_integer():
            return None
        quantity = int(value)
        return quantity if 1 <= quantity <= _MAX_INT32 else None
    if isinstance(value, Decimal):
        if not value.is_finite() or value <= 0 or value != value.to_integral_value():
            return None
        quantity = int(value)
        return quantity if 1 <= quantity <= _MAX_INT32 else None
    if isinstance(value, str):
        if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
            return None
        quantity = int(value)
        return quantity if 1 <= quantity <= _MAX_INT32 else None
    return None


def _normalize_unit_amount(value, currency=None):
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if "\x00" in value:
            return None
        trimmed = value.strip()
        if len(trimmed) > 39 or not _UNIT_AMOUNT_RE.fullmatch(trimmed):
            return None
        return trimmed
    if isinstance(value, int):
        if value < 0:
            return None
        if currency is not None:
            try:
                formatted = money.native_amount(value, currency, allow_zero=True)
            except money.AmountError:
                formatted = None
            if formatted is not None and len(formatted) <= 39 and _UNIT_AMOUNT_RE.fullmatch(formatted):
                return formatted
        text = str(value)
        return text if len(text) <= 39 and _UNIT_AMOUNT_RE.fullmatch(text) else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        if currency is not None:
            try:
                formatted = money.native_amount(value, currency, allow_zero=True)
            except money.AmountError as error:
                if str(error) != "invalid_minor_units":
                    return None
                formatted = None
            if formatted is not None and len(formatted) <= 39 and _UNIT_AMOUNT_RE.fullmatch(formatted):
                return formatted
        text = format(Decimal(str(value)), "f")
        return text if len(text) <= 39 and _UNIT_AMOUNT_RE.fullmatch(text) else None
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0:
            return None
        text = format(value, "f")
        return text if len(text) <= 39 and _UNIT_AMOUNT_RE.fullmatch(text) else None
    return None


def _normalize_product_line(line, currency):
    product = getattr(line, "product_id", None)
    # Since Odoo 20 line.name is only the extra description, empty for a plain product.
    title = _normalize_title(
        product.with_context(display_default_code=False).display_name if product else getattr(line, "name", None)
    )
    if title is None:
        return None
    quantity = _normalize_quantity(getattr(line, "product_uom_qty", None))
    if quantity is None:
        return None
    unit_amount = _normalize_unit_amount(getattr(line, "price_unit", None), currency)
    if unit_amount is None:
        return None

    item = {
        "title": title,
        "quantity": quantity,
        "unit_amount": unit_amount,
    }
    raw_description = getattr(line, "description_sale", None)
    if not isinstance(raw_description, str) and product:
        raw_description = getattr(product, "description_sale", None)
    description = _normalize_description(raw_description)
    if description is not None:
        item["description"] = description

    return item


def _extract_products(order):
    currency = getattr(order, "currency_id", None)
    items = []
    for line in getattr(order, "order_line", ()) or ():
        if (
            getattr(line, "display_type", False)
            or getattr(line, "is_delivery", False)
            or getattr(line, "is_downpayment", False)
        ):
            continue
        if len(items) >= _MAX_PRODUCTS:
            return None
        normalized = _normalize_product_line(line, currency)
        if normalized is None:
            return None
        items.append(normalized)
    return items or None


def _order_products_json(order):
    items = _extract_products(order)
    if not items:
        return False
    return json.dumps(items, separators=(",", ":"), ensure_ascii=False)


def _products_from_json(raw):
    if not raw:
        return None
    if not isinstance(raw, str):
        raise CheckoutError("order_changed")
    try:
        loaded = json.loads(raw)
    except ValueError:
        raise CheckoutError("order_changed") from None
    # Decode a fresh view; the immutable stored snapshot is never rewritten.
    if isinstance(loaded, list):
        for item in loaded:
            if isinstance(item, dict):
                item.pop("image_url", None)
    if (
        not isinstance(loaded, list)
        or not 1 <= len(loaded) <= _MAX_PRODUCTS
        or any(not isinstance(item, dict) for item in loaded)
    ):
        raise CheckoutError("order_changed")
    return loaded


def _attempt_products(attempt):
    return _products_from_json(getattr(attempt, "products_json", False))


def _assert_attempt_snapshot(attempt, order, provider, connection, amount, currency, products_json=_UNSET):
    if products_json is _UNSET:
        products_json = _order_products_json(order)
    stored_products = _attempt_products(attempt)
    if (
        attempt.disposition not in _RESUMABLE
        or attempt.sale_order_id != order
        or attempt.provider_id != provider
        or attempt.company_id != order.company_id
        or attempt.connection_id != connection
        or attempt.project_id != connection.project_id
        or attempt.environment != connection.environment
        or attempt.amount != amount
        or attempt.currency != currency
        or (
            attempt.transaction_id.state == "draft"
            and not attempt.invoice_id
            # An attempt without a products snapshot (one made by 20.0.1.0.0) is resumed
            # amount-only, as it was first prepared.
            and stored_products is not None
            # JSON equality keeps bool/int/float distinct in the decoded product views.
            and json.dumps(stored_products, sort_keys=True)
            != json.dumps(_products_from_json(products_json), sort_keys=True)
        )
    ):
        raise CheckoutError("order_changed")


def _current_attempt(attempt_model, order):
    return attempt_model.search([
        ("sale_order_id", "=", order.id), ("disposition", "not in", _REPLACEABLE),
    ], limit=1)


def prepare_attempt(transaction):
    """Persist the checkout intent in the native render request, without making an API call."""
    order = _checkout_order(transaction)
    provider = transaction.provider_id
    _lock_checkout(order, provider)
    connection, amount, currency = _checkout_snapshot(transaction, order, provider)
    products_json = _order_products_json(order)

    attempts = transaction.env["paymos.attempt"].sudo()
    current = _current_attempt(attempts, order)
    if current:
        try:
            _assert_attempt_snapshot(current, order, provider, connection, amount, currency, products_json)
            original = current.transaction_id
            if _checkout_order(original) != order:
                raise CheckoutError("order_changed")
            _checkout_snapshot(original, order, provider)
            return current
        except CheckoutError:
            original = current.transaction_id
            if (
                current.disposition != "prepared"
                or current.invoice_id
                or original.state != "draft"
                or original == transaction
            ):
                raise
            current.write({"disposition": "cancelled"})
            if hasattr(original, "_paymos_cancel_draft"):
                original._paymos_cancel_draft()

    if attempts.search_count([("transaction_id", "=", transaction.id)], limit=1):
        # A new generation requires a new native transaction.
        raise CheckoutError("order_changed")
    previous = attempts.search([("sale_order_id", "=", order.id)], order="generation desc", limit=1)
    return attempts.create({
        "company_id": order.company_id.id,
        "provider_id": provider.id,
        "connection_id": connection.id,
        "sale_order_id": order.id,
        "transaction_id": transaction.id,
        "project_id": connection.project_id,
        "environment": connection.environment,
        "generation": previous.generation + 1 if previous else 1,
        "external_order_id": f"odoo_{secrets.token_hex(16)}",
        "amount": amount,
        "currency": currency,
        "products_json": products_json,
    })


def _is_vendor_error(error, name="PaymosError"):
    if isinstance(error, (OSError, sdk.PaymosSdkError)):
        return False
    try:
        error_type = getattr(sdk._vendor(), name, None)
    except sdk.PaymosSdkError:
        return False
    return isinstance(error_type, type) and isinstance(error, error_type)


def _create_invoice_call(client, payload):
    try:
        if callable(getattr(client, "request", None)):
            return client.request("POST", "/v1/invoices", payload)
        return client.invoices.create(**payload)
    except Exception as error:
        if _is_vendor_error(error, "ApiError") and getattr(error, "status", None) in (400, 422):
            raise CheckoutError("invoice_rejected") from None
        raise


def _request_invoice(attempt):
    credentials = credentials_for_attempt(attempt)
    client = _sdk_call(sdk.make_client, credentials)
    if attempt.invoice_id:
        return _sdk_call(client.invoices.get, attempt.invoice_id)
    payload = {
        "project_id": attempt.project_id,
        "external_order_id": attempt.external_order_id,
        "amount": attempt.amount,
        "currency": attempt.currency,
    }
    products = _attempt_products(attempt)
    if products is not None:
        payload["products"] = products
    return _sdk_call(_create_invoice_call, client, payload)


def _checkout_url(invoice, invoice_id):
    try:
        url = sdk.validate_checkout_url(invoice.get("payment_url"))
        parts = sdk.parse_https_url(url)
        if parts.path != f"/invoice/{invoice_id}" or "?" in url:
            raise ValueError("invalid_checkout_url")
    except ValueError:
        raise CheckoutError("invalid_checkout_url") from None
    return url


def assert_accounting_ready(provider, currency):
    """Require the native payment currency and exact company bank method line."""
    if not currency.active:
        raise CheckoutError("accounting_unavailable")
    provider = provider.sudo()
    journal = provider.journal_id
    if not journal or journal.company_id != provider.company_id or journal.type != "bank":
        raise CheckoutError("accounting_unavailable")
    lines = journal.inbound_payment_method_line_ids.filtered(
        lambda line: line.payment_provider_id == provider
    )
    if (
        len(lines) != 1
        or lines.payment_method_id.code != "paymos"
        or lines.payment_method_id.payment_type != "inbound"
        or not lines.payment_account_id
    ):
        raise CheckoutError("accounting_unavailable")


def start_attempt(attempt):
    """Open the durable attempt from the authenticated, CSRF-protected second request."""
    transaction = attempt.transaction_id
    order = _checkout_order(transaction)
    provider = transaction.provider_id

    # Pre-check invariants before outbound HTTPS without holding FOR UPDATE across I/O.
    connection, amount, currency = _checkout_snapshot(transaction, order, provider)
    if _current_attempt(attempt.env["paymos.attempt"], order) != attempt:
        raise CheckoutError("order_changed")
    _assert_attempt_snapshot(attempt, order, provider, connection, amount, currency)
    assert_accounting_ready(provider, transaction.currency_id)

    try:
        invoice = _request_invoice(attempt)
    except CheckoutError as error:
        if error.code == "invoice_rejected":
            raise
        # Outcome is unknown (network/5xx/timeout): lock and mark pending so retries reuse external_order_id.
        _lock_checkout(order, provider)
        if not transaction.try_lock_for_update(allow_referencing=True):
            raise CheckoutError("checkout_busy") from None
        transaction._paymos_monitor_checkout()
        transaction._paymos_mark_checkout_pending()
        raise

    _lock_checkout(order, provider)
    if not transaction.try_lock_for_update(allow_referencing=True):
        raise CheckoutError("checkout_busy")
    connection, amount, currency = _checkout_snapshot(transaction, order, provider)
    if _current_attempt(attempt.env["paymos.attempt"], order) != attempt:
        raise CheckoutError("order_changed")
    _assert_attempt_snapshot(attempt, order, provider, connection, amount, currency)
    assert_accounting_ready(provider, transaction.currency_id)

    transaction._paymos_monitor_checkout()
    transaction._paymos_mark_checkout_pending()
    invoice_id = check_invoice_binding(invoice, attempt)
    try:
        if (
            invoice.get("status") not in _OPEN_INVOICES
            or invoice.get("is_final") is not False
            or invoice.get("paid_late_at") is not None
        ):
            raise CheckoutError("invoice_not_open")
        url = _checkout_url(invoice, invoice_id)
    except CheckoutError as error:
        attempt.write({"invoice_id": invoice_id, "disposition": "review", "review_reason": error.code})
        raise CheckoutError("invoice_review") from None

    attempt.write({"invoice_id": invoice_id, "disposition": "open", "review_reason": False})
    return url


MAX_WEBHOOK_BYTES = 65536
WEBHOOK_URL = "/payment/paymos/webhook"
_PAID_STATUSES = ("paid", "paid_over")
_CLOSED_STATUSES = ("cancelled", "expired")
_INVOICE_STATUSES = (*_OPEN_INVOICES, *_PAID_STATUSES, *_CLOSED_STATUSES, "underpaid")
_INVOICE_EVENTS = tuple(f"invoice.{status}" for status in _INVOICE_STATUSES) + ("invoice.paid_late",)
_WITHDRAWAL_EVENTS = (
    "withdrawal.created", "withdrawal.processing", "withdrawal.completed",
    "withdrawal.failed", "withdrawal.cancelled", "withdrawal.completion_rewound",
)
_HARD_REVIEW = ("paid_late", "previous_attempt_paid", "event_payload_conflict")


class WebhookError(ValueError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Paymos webhook status {status}")


def _is_non_transient_4xx(error):
    if not _is_vendor_error(error, "PaymosError"):
        return False
    status = getattr(error, "status", None)
    if status is None:
        status = getattr(error, "status_code", None)
    return type(status) is int and 400 <= status < 500 and status not in (408, 429)


def _sdk_call(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except (CheckoutError, refund.RefundSnapshotError):
        raise
    except Exception as error:
        if isinstance(error, (OSError, sdk.PaymosSdkError)) or _is_vendor_error(error, "PaymosError"):
            if _is_non_transient_4xx(error):
                status = getattr(error, "status", None)
                if status is None:
                    status = getattr(error, "status_code", None)
                raise CheckoutError("api_permanent_4xx", api_status=status) from None
            raise CheckoutError("connection_unavailable") from None
        raise


def _read_webhook(raw):
    try:
        event = json.loads(
            raw.decode("utf-8"), object_pairs_hook=connect._unique_object,
            parse_constant=connect._invalid_json_constant,
        )
    except (ValueError, RecursionError):
        raise WebhookError(400) from None
    if (
        not isinstance(event, dict)
        or not isinstance(event.get("event_id"), str)
        or not re.fullmatch(r"evt_[A-Za-z0-9_-]{1,124}", event["event_id"])
        or event.get("event_type") not in (*_INVOICE_EVENTS, *_WITHDRAWAL_EVENTS)
        or type(event.get("version")) is not int
        or event["version"] != 1
        or type(event.get("occurred_at")) is not int
        or event["occurred_at"] <= 0
        or not isinstance(event.get("data"), dict)
    ):
        raise WebhookError(400)
    return event


def _webhook_scope(data):
    invoice_id = data.get("invoice_id")
    project_id = data.get("project_id")
    if (
        not valid_invoice_id(invoice_id)
        or not isinstance(project_id, str)
        or not re.fullmatch(r"prj_[A-Za-z0-9_-]{1,128}", project_id)
        or type(data.get("is_test")) is not bool
    ):
        raise WebhookError(400)
    return invoice_id, project_id, "sandbox" if data["is_test"] else "live"


def _webhook_attempt(env, data, *, withdrawal):
    invoice_id, project_id, environment = _webhook_scope(data)
    scope = [
        ("project_id", "=", project_id),
        ("environment", "=", environment),
    ]
    attempts = env["paymos.attempt"].sudo()
    attempt = attempts.search(scope + [("invoice_id", "=", invoice_id)], limit=1)
    if not attempt and not withdrawal:
        order = data.get("order")
        external_id = order.get("external_id") if isinstance(order, dict) else None
        if isinstance(external_id, str) and re.fullmatch(r"odoo_[a-f0-9]{32}", external_id):
            attempt = attempts.search(scope + [
                ("invoice_id", "=", False), ("external_order_id", "=", external_id),
            ], limit=1)
    return attempt, project_id, environment


def _verify_configured_webhook(env, raw, signature, *, project_id=None, environment=None):
    """Verify HMAC against configured Paymos connections (same-project first, then any configured)."""
    connection_model = env["paymos.connection"].sudo()
    seen_ids = set()
    search_domains = []
    if isinstance(project_id, str) and project_id and environment in ("sandbox", "live"):
        search_domains.append(([("project_id", "=", project_id), ("environment", "=", environment)], 16))
    if environment in ("sandbox", "live"):
        search_domains.append(([("environment", "=", environment)], 64))
    else:
        search_domains.append(([], 64))

    for domain, limit in search_domains:
        connections = connection_model.search(domain, order="generation desc", limit=limit)
        for connection in connections:
            conn_id = getattr(connection, "id", None)
            if conn_id is not None and conn_id in seen_ids:
                continue
            if conn_id is not None:
                seen_ids.add(conn_id)
            try:
                credentials = _credentials_for_connection(connection)
                verifier = _sdk_call(sdk.webhook_verifier, credentials)
            except CheckoutError:
                continue
            if verifier.verify(signature, raw):
                return True
    return False


def _verify_project_webhook(env, project_id, environment, raw, signature):
    """Verify HMAC against any configured Paymos connection for this environment (same-project first)."""
    return _verify_configured_webhook(env, raw, signature, project_id=project_id, environment=environment)


def _attempt_lock(attempt):
    if not attempt.sale_order_id.try_lock_for_update(allow_referencing=True):
        raise CheckoutError("checkout_busy")


def _lock_attempt_transaction(attempt):
    _attempt_lock(attempt)
    if not attempt.transaction_id.try_lock_for_update(allow_referencing=True):
        raise CheckoutError("checkout_busy")


def is_attempt_active_environment(attempt):
    """Return True only when the attempt matches the provider's active connection and mode."""
    if not attempt:
        return False
    provider = getattr(attempt, "provider_id", None)
    if not provider:
        return False
    if hasattr(provider, "sudo"):
        provider = provider.sudo()
    active = getattr(provider, "paymos_active_connection_id", None)
    is_live = getattr(provider, "is_live", None)
    if not active or not isinstance(is_live, bool):
        return False
    return (
        attempt.connection_id == active
        and attempt.environment == ("live" if is_live else "sandbox")
    )


def assert_native_attempt(attempt, *, check_order_amount=True, require_active_environment=True):
    """Validate the actual native relations, including links added from the order side."""
    if require_active_environment and not is_attempt_active_environment(attempt):
        raise CheckoutError("environment_mismatch")
    transaction = attempt.transaction_id
    order = attempt.sale_order_id
    if (
        _checkout_order(transaction) != order
        or transaction.provider_id != attempt.provider_id
        or transaction.company_id != attempt.company_id
        or order.company_id != attempt.company_id
        or order.website_id.company_id != attempt.company_id
        or transaction.payment_method_id.provider_id != attempt.provider_id
        or transaction.payment_method_id.code != "paymos"
        or transaction.partner_id != order.partner_invoice_id
        or transaction.currency_id != order.currency_id
        or transaction.currency_id.name != attempt.currency
        or transaction.is_live is not (attempt.environment == "live")
        or (check_order_amount and order.state not in ("draft", "sent", "sale"))
    ):
        raise CheckoutError("native_binding_changed")
    try:
        amount = money.native_amount(transaction.amount, order.currency_id)
        if amount != attempt.amount:
            raise CheckoutError("native_binding_changed")
        if check_order_amount:
            currency = order.currency_id
            total = money.native_amount(order.amount_total, currency)
            paid = money.native_amount(order.amount_paid, currency, allow_zero=True)
            outstanding = money.remaining_amount(total, paid)
            if transaction.state in ("authorized", "done"):
                outstanding += money.parse_decimal(amount)
            if outstanding != money.parse_decimal(amount):
                raise CheckoutError("native_binding_changed")
    except money.AmountError:
        raise CheckoutError("native_binding_changed") from None


def _coverage(invoice):
    data = invoice.get("payment")
    if not isinstance(data, dict):
        raise CheckoutError("insufficient_payment")
    token = data.get("currency")
    network = data.get("network")
    if (
        not isinstance(token, str)
        or not re.fullmatch(r"[A-Z0-9]{2,16}", token)
        or not isinstance(network, str)
        or not re.fullmatch(r"[A-Z0-9_-]{2,24}", network)
    ):
        raise CheckoutError("insufficient_payment")
    # Callers require a final paid/paid_over status: the server already applied its underpayment tolerance.
    try:
        expected = money.parse_decimal(data.get("expected"))
        paid = money.parse_decimal(data.get("paid"), allow_zero=True)
    except money.AmountError:
        raise CheckoutError("insufficient_payment") from None
    return token, network, expected, paid


def _zero_paid(invoice):
    # The Merchant API omits paid/transfers when no confirmed or included money exists.
    data = invoice.get("payment")
    if data is None:
        return True
    if not isinstance(data, dict) or data.get("transfers") not in (None, []):
        return False
    try:
        money.parse_decimal(data.get("expected"))
        paid = data.get("paid")
        return paid is None or money.parse_decimal(paid, allow_zero=True) == 0
    except money.AmountError:
        return False


def _mark_review(attempt, reason):
    values = {"review_reason": reason}
    if attempt.disposition not in (*_REPLACEABLE, "paid"):
        values["disposition"] = "review"
    attempt.write(values)


def _event_marker(attempt, event_id):
    return attempt.env["paymos.event"].sudo().search([
        ("environment", "=", attempt.environment),
        ("project_id", "=", attempt.project_id),
        ("event_id", "=", event_id),
    ], limit=1)


def _existing_event(attempt, event_id, raw_sha256):
    marker = _event_marker(attempt, event_id)
    if marker and (marker.attempt_id != attempt or not hmac.compare_digest(marker.raw_sha256, raw_sha256)):
        _mark_review(attempt, "event_payload_conflict")
        raise CheckoutError("event_conflict")
    return marker


def _has_native_queue(transaction, payload):
    data = transaction.env["payment.data"]
    data.flush_model(["transaction_id", "payload", "errored"])
    return bool(transaction.env.execute_query(SQL(
        "SELECT 1 FROM payment_data WHERE transaction_id = %s AND errored IS NOT TRUE "
        "AND payload = %s::jsonb LIMIT 1", transaction.id, json.dumps(payload),
    )))


def _errored_queue_count(transaction, payload):
    data = transaction.env["payment.data"]
    data.flush_model(["transaction_id", "payload", "errored"])
    rows = transaction.env.execute_query(SQL(
        "SELECT COUNT(*) FROM payment_data WHERE transaction_id = %s AND errored IS TRUE "
        "AND payload = %s::jsonb", transaction.id, json.dumps(payload),
    ))
    return rows[0][0] if rows else 0


def record_projection(
    attempt, *, event_id, raw_sha256, provider_status, target_state, transaction=None,
    kind="invoice", refund_operation_id=0, provider_reference=None, coverage=None,
    invoice_id=None, external_order_id=None, retry=False,
):
    """Atomically store the checked proof and hand only its identity to Odoo."""
    transaction = transaction if transaction is not None else attempt.transaction_id
    existing = _existing_event(attempt, event_id, raw_sha256)
    if existing and (
        existing.transaction_id != transaction or existing.kind != kind
        or existing.refund_operation_id != refund_operation_id
        or existing.target_state != target_state or existing.provider_status != provider_status
    ):
        _mark_review(attempt, "event_payload_conflict")
        raise CheckoutError("event_conflict")
    try:
        with attempt.env.cr.savepoint():
            if existing:
                payload = {"paymos_event_id": existing.id}
                if retry and not existing.consumed and not _has_native_queue(transaction, payload):
                    transaction._record(payload)
                return existing
            if invoice_id is not None:
                attempt.invoice_id = invoice_id
            values = {
                "company_id": attempt.company_id.id,
                "provider_id": attempt.provider_id.id,
                "connection_id": attempt.connection_id.id,
                "attempt_id": attempt.id,
                "transaction_id": transaction.id,
                "project_id": attempt.project_id,
                "environment": attempt.environment,
                "generation": attempt.generation,
                "event_id": event_id,
                "raw_sha256": raw_sha256,
                "kind": kind,
                "refund_operation_id": refund_operation_id,
                "invoice_id": attempt.invoice_id,
                "external_order_id": external_order_id or attempt.external_order_id,
                "provider_reference": provider_reference or attempt.invoice_id,
                "provider_status": provider_status,
                "target_state": target_state,
                "amount": attempt.amount,
                "currency": attempt.currency,
                "consumed": target_state == "observe",
            }
            if coverage:
                token, network, expected, paid = coverage
                values.update(
                    token_currency=token, token_network=network,
                    token_expected=format(expected, "f"), token_paid=format(paid, "f"),
                )
            marker = attempt.env["paymos.event"].sudo().create(values)
            if target_state != "observe":
                transaction._record({"paymos_event_id": marker.id})
            return marker
    except Exception:
        raise CheckoutError("queue_unavailable") from None


def _blocking_refund(client, credentials, attempt, invoice_id):
    if credentials.refund_contract_version is None and not credentials.capabilities:
        return False
    try:
        return _sdk_call(refund.blocking_full_refund, client, credentials, attempt, invoice_id)
    except refund.RefundSnapshotError as error:
        raise CheckoutError(str(error)) from None
    except CheckoutError as error:
        if error.code == "api_permanent_4xx":
            raise
        raise CheckoutError("refund_snapshot_unavailable") from None


def _valid_invoice_progression(fresh, signed, event_type):
    status = fresh.get("status")
    final = fresh.get("is_final")
    if (
        status not in _INVOICE_STATUSES
        or type(final) is not bool
        or final is not (status not in _OPEN_INVOICES)
    ):
        raise CheckoutError("invoice_status_changed")
    late = fresh.get("paid_late_at") is not None
    if event_type == "invoice.paid_late" and not late:
        raise CheckoutError("invoice_status_changed")

    if signed is None:
        if event_type not in (None, "invoice.paid_late") and event_type != f"invoice.{status}":
            raise CheckoutError("invoice_status_changed")
        return status, final, late

    signed_status = signed.get("status")
    signed_final = signed.get("is_final")
    if (
        signed_status not in _INVOICE_STATUSES
        or type(signed_final) is not bool
        or signed_final is not (signed_status not in _OPEN_INVOICES)
        or (event_type not in (None, "invoice.paid_late") and event_type != f"invoice.{signed_status}")
        or (signed.get("paid_late_at") is not None and not late)
    ):
        raise CheckoutError("invoice_status_changed")

    if signed_final:
        if not final:
            raise CheckoutError("invoice_status_changed")
        if signed_status != status and (signed_status, status) != ("paid", "paid_over"):
            raise CheckoutError("invoice_status_changed")
    if signed_status in _PAID_STATUSES and status in _PAID_STATUSES and not late:
        signed_token, signed_network, signed_expected, signed_paid = _coverage(signed)
        fresh_token, fresh_network, fresh_expected, fresh_paid = _coverage(fresh)
        if (
            (signed_token, signed_network, signed_expected) != (fresh_token, fresh_network, fresh_expected)
            or fresh_paid < signed_paid
        ):
            raise CheckoutError("invoice_status_changed")
    return status, final, late


def _invoice_observation(attempt, fresh, signed, event_type, credentials, client, *, blocking_refund=_UNSET):
    status, final, late = _valid_invoice_progression(fresh, signed, event_type)
    current = _current_attempt(attempt.env["paymos.attempt"], attempt.sale_order_id)
    if late or (attempt != current and status in _PAID_STATUSES):
        if current and current != attempt:
            _mark_review(current, "previous_attempt_paid")
        return "observe", "paid_late" if late else "previous_attempt_paid", None
    if attempt.disposition in ("paid", *_REPLACEABLE) or attempt.review_reason in _HARD_REVIEW:
        if attempt.disposition == "paid" and status == "paid_over" and final:
            try:
                return "observe", None, _coverage(fresh)
            except CheckoutError:
                return "observe", None, None
        return "observe", None, None

    if not is_attempt_active_environment(attempt):
        return "observe", "environment_mismatch", None

    if status in _PAID_STATUSES:
        if not final:
            raise CheckoutError("invoice_status_changed")
        try:
            coverage = _coverage(fresh)
            assert_native_attempt(attempt)
        except CheckoutError as error:
            if error.code == "invoice_status_changed":
                raise
            return "observe", error.code, None
        assert_accounting_ready(attempt.provider_id, attempt.transaction_id.currency_id)
        has_blocking = (
            _blocking_refund(client, credentials, attempt, fresh["invoice_id"])
            if blocking_refund is _UNSET else blocking_refund
        )
        if has_blocking:
            return "observe", "external_full_refund", None
        return "done", None, coverage

    if status in _CLOSED_STATUSES:
        if not final:
            raise CheckoutError("invoice_status_changed")
        if not _zero_paid(fresh):
            return "observe", "closed_with_money", None
        try:
            assert_native_attempt(attempt, check_order_amount=False)
        except CheckoutError as error:
            return "observe", error.code, None
        return "cancel", None, None

    if status == "underpaid" and final:
        return "observe", "insufficient_payment", None
    return "observe", None, None


def _prefetch_invoice_blocking_refund(attempt, fresh, signed, event_type, credentials, client):
    """Fetch refund history before acquiring DB locks when the invoice is settleable."""
    status, final, late = _valid_invoice_progression(fresh, signed, event_type)
    if (
        late
        or status not in _PAID_STATUSES
        or not final
        or attempt.disposition in ("paid", *_REPLACEABLE)
        or attempt.review_reason in _HARD_REVIEW
    ):
        return _UNSET
    current = _current_attempt(attempt.env["paymos.attempt"], attempt.sale_order_id)
    if attempt != current:
        return _UNSET
    try:
        _coverage(fresh)
        assert_native_attempt(attempt)
        assert_accounting_ready(attempt.provider_id, attempt.transaction_id.currency_id)
    except CheckoutError:
        return _UNSET
    return _blocking_refund(client, credentials, attempt, fresh["invoice_id"])


def _queue_invoice(
    attempt, fresh, signed, event_type, event_id, raw_sha256, credentials, client, *,
    retry=False, blocking_refund=_UNSET,
):
    if attempt.disposition not in ("paid", *_REPLACEABLE) and not is_attempt_active_environment(attempt):
        target_state, reason, coverage = "observe", "environment_mismatch", None
    else:
        try:
            target_state, reason, coverage = _invoice_observation(
                attempt, fresh, signed, event_type, credentials, client, blocking_refund=blocking_refund,
            )
        except CheckoutError as error:
            if error.code.startswith("refund_") or error.code == "accounting_unavailable":
                attempt.invoice_id = fresh["invoice_id"]
                _mark_review(attempt, error.code)
            raise
    if retry:
        raw_sha256 = hashlib.sha256(f"{raw_sha256}|{target_state}|{reason or ''}".encode("ascii")).hexdigest()
        event_id = f"reconcile_{raw_sha256}"
    marker = record_projection(
        attempt, event_id=event_id, raw_sha256=raw_sha256,
        provider_status=fresh["status"], target_state=target_state, coverage=coverage,
        invoice_id=fresh["invoice_id"], retry=retry,
    )
    if reason:
        _mark_review(attempt, reason)
    elif target_state == "observe" and attempt.disposition == "prepared" and fresh["status"] in _OPEN_INVOICES:
        attempt.disposition = "open"
    return marker


def handle_webhook(env, raw, signature):
    if not raw or len(raw) > MAX_WEBHOOK_BYTES:
        raise WebhookError(413 if raw else 400)
    if not isinstance(signature, str) or not signature or len(signature) > 2048:
        raise WebhookError(401)

    event = _read_webhook(raw)
    data = event["data"]
    event_type = event["event_type"]
    withdrawal = event_type in _WITHDRAWAL_EVENTS

    # Non-refund merchant payouts (withdrawal.* with type != "refund") do not carry an invoice_id:
    # verify HMAC against configured Paymos connections BEFORE requiring invoice_id so valid payouts
    # return HTTP 200 without 400 retry storms while forged requests still fail closed with 401.
    if withdrawal and data.get("type") != "refund":
        is_test = data.get("is_test")
        if is_test is not None and type(is_test) is not bool:
            if not _verify_configured_webhook(env, raw, signature):
                raise WebhookError(401)
            raise WebhookError(400)
        environment = ("sandbox" if is_test else "live") if type(is_test) is bool else None
        if _verify_configured_webhook(env, raw, signature, project_id=data.get("project_id"), environment=environment):
            return "ignored_non_refund_payout"
        raise WebhookError(401)

    attempt, project_id, environment = _webhook_attempt(env, data, withdrawal=withdrawal)
    if not attempt:
        if _verify_configured_webhook(env, raw, signature, project_id=project_id, environment=environment):
            return "ignored_foreign"
        raise WebhookError(401)
    try:
        credentials = credentials_for_attempt(attempt)
        verifier = _sdk_call(sdk.webhook_verifier, credentials)
        if not verifier.verify(signature, raw):
            raise WebhookError(401)
        if not withdrawal:
            try:
                check_invoice_binding(data, attempt, expected_invoice_id=data["invoice_id"])
            except CheckoutError:
                raise WebhookError(400) from None

        raw_sha256 = hashlib.sha256(raw).hexdigest()
        existing = _event_marker(attempt, event["event_id"])
        if existing:
            if existing.attempt_id == attempt and hmac.compare_digest(existing.raw_sha256, raw_sha256):
                return "duplicate"
            _lock_attempt_transaction(attempt)
            _existing_event(attempt, event["event_id"], raw_sha256)
            return "duplicate"
        if withdrawal:
            result = attempt.transaction_id._paymos_process_withdrawal(event | {
                "attempt_id": attempt.id, "raw_sha256": raw_sha256,
            })
            if result not in ("processed", "ignored"):
                raise WebhookError(503)
            return result

        if not is_attempt_active_environment(attempt):
            _lock_attempt_transaction(attempt)
            if _existing_event(attempt, event["event_id"], raw_sha256):
                return "duplicate"
            status = data.get("status")
            provider_status = status if isinstance(status, str) and status in _INVOICE_STATUSES else "unknown"
            record_projection(
                attempt,
                event_id=event["event_id"],
                raw_sha256=raw_sha256,
                provider_status=provider_status,
                target_state="observe",
                invoice_id=data["invoice_id"] if not attempt.invoice_id else None,
            )
            if attempt.disposition not in ("paid", *_REPLACEABLE):
                _mark_review(attempt, "environment_mismatch")
            return "environment_mismatch"

        # Fetch authoritative API state before acquiring DB row locks.
        client = _sdk_call(sdk.make_client, credentials)
        fresh = None
        try:
            fresh = _sdk_call(client.invoices.get, data["invoice_id"])
            check_invoice_binding(fresh, attempt, expected_invoice_id=data["invoice_id"])
            blocking = _prefetch_invoice_blocking_refund(attempt, fresh, data, event_type, credentials, client)
        except CheckoutError as error:
            if error.code in ("api_permanent_4xx", "invoice_binding_mismatch"):
                _lock_attempt_transaction(attempt)
                if _existing_event(attempt, event["event_id"], raw_sha256):
                    return "duplicate"
                status = data.get("status")
                provider_status = status if isinstance(status, str) and status in _INVOICE_STATUSES else "unknown"
                record_projection(
                    attempt,
                    event_id=event["event_id"],
                    raw_sha256=raw_sha256,
                    provider_status=provider_status,
                    target_state="observe",
                    invoice_id=data["invoice_id"] if not attempt.invoice_id else None,
                )
                review_reason = (
                    f"api_error_{error.api_status}"
                    if error.code == "api_permanent_4xx" and error.api_status
                    else error.code
                )
                _mark_review(attempt, review_reason)
                return "manual_review"
            if error.code.startswith("refund_") and fresh is not None:
                _lock_attempt_transaction(attempt)
                attempt.invoice_id = fresh["invoice_id"]
                _mark_review(attempt, error.code)
            raise

        _lock_attempt_transaction(attempt)
        if _existing_event(attempt, event["event_id"], raw_sha256):
            return "duplicate"
        _queue_invoice(
            attempt, fresh, data, event_type, event["event_id"], raw_sha256, credentials, client,
            blocking_refund=blocking,
        )
        return "processed"
    except CheckoutError as error:
        raise WebhookError(409 if error.code == "event_conflict" else 503) from None


def fetch_invoice_marker_snapshot(marker):
    """Fetch fresh invoice and refund snapshot outside DB row locks."""
    attempt = marker.attempt_id
    if (
        not is_attempt_active_environment(attempt)
        or attempt.review_reason in _HARD_REVIEW
        or attempt.disposition in (*_REPLACEABLE, "paid")
    ):
        return None
    credentials = credentials_for_attempt(attempt)
    client = _sdk_call(sdk.make_client, credentials)
    fresh = _sdk_call(client.invoices.get, marker.invoice_id)
    check_invoice_binding(fresh, attempt, expected_invoice_id=marker.invoice_id)
    blocking = _UNSET
    if (
        marker.target_state == "done"
        and marker.provider_status in _PAID_STATUSES
        and fresh.get("status") in _PAID_STATUSES
        and fresh.get("is_final") is True
        and fresh.get("paid_late_at") is None
    ):
        blocking = _blocking_refund(client, credentials, attempt, marker.invoice_id)
    return fresh, blocking


def validate_invoice_marker(marker, *, snapshot=_UNSET, locked=False):
    """Recheck an unconsumed exact marker before native settlement."""
    attempt = marker.attempt_id
    if not is_attempt_active_environment(attempt):
        if not locked:
            _lock_attempt_transaction(attempt)
        if attempt.disposition not in ("paid", *_REPLACEABLE):
            _mark_review(attempt, "environment_mismatch")
        return False
    if snapshot is _UNSET:
        snapshot = fetch_invoice_marker_snapshot(marker)
    if not locked:
        _lock_attempt_transaction(attempt)
    if not is_attempt_active_environment(attempt):
        if attempt.disposition not in ("paid", *_REPLACEABLE):
            _mark_review(attempt, "environment_mismatch")
        return False
    assert_native_attempt(attempt, check_order_amount=marker.target_state == "done")
    if (
        _current_attempt(attempt.env["paymos.attempt"], attempt.sale_order_id) != attempt
        or attempt.review_reason in _HARD_REVIEW
        or attempt.disposition in (*_REPLACEABLE, "paid")
        or snapshot is None
    ):
        return False
    fresh, blocking = snapshot
    fresh_status = fresh.get("status")
    status_matches = (
        fresh_status == marker.provider_status
        or (marker.target_state == "done" and marker.provider_status == "paid" and fresh_status == "paid_over")
    )
    if not status_matches or fresh.get("is_final") is not True:
        raise CheckoutError("invoice_status_changed")
    if fresh.get("paid_late_at") is not None:
        _mark_review(attempt, "paid_late")
        return False

    if marker.target_state == "cancel":
        return marker.provider_status in _CLOSED_STATUSES and _zero_paid(fresh)
    if marker.target_state != "done" or marker.provider_status not in _PAID_STATUSES:
        return False
    fresh_token, fresh_network, fresh_expected, fresh_paid = _coverage(fresh)
    marker_expected = money.parse_decimal(marker.token_expected)
    marker_paid = money.parse_decimal(marker.token_paid)
    if (
        (fresh_token, fresh_network, fresh_expected) != (marker.token_currency, marker.token_network, marker_expected)
        or (fresh_paid != marker_paid if fresh_status == marker.provider_status else fresh_paid < marker_paid)
    ):
        raise CheckoutError("invoice_status_changed")
    assert_accounting_ready(attempt.provider_id, attempt.transaction_id.currency_id)
    if blocking is _UNSET:
        credentials = credentials_for_attempt(attempt)
        client = _sdk_call(sdk.make_client, credentials)
        blocking = _blocking_refund(client, credentials, attempt, marker.invoice_id)
    if blocking:
        _mark_review(attempt, "external_full_refund")
        return False
    return True


def reconcile_attempt(attempt):
    """Re-read a saved invoice through its generation and reuse the native queue."""
    if not is_attempt_active_environment(attempt):
        _lock_attempt_transaction(attempt)
        if attempt.disposition not in ("paid", *_REPLACEABLE):
            _mark_review(attempt, "environment_mismatch")
        return "observed"
    if not attempt.invoice_id:
        return "deferred"
    credentials = credentials_for_attempt(attempt)
    client = _sdk_call(sdk.make_client, credentials)
    fresh = _sdk_call(client.invoices.get, attempt.invoice_id)
    check_invoice_binding(fresh, attempt, expected_invoice_id=attempt.invoice_id)
    try:
        blocking = _prefetch_invoice_blocking_refund(attempt, fresh, None, None, credentials, client)
    except CheckoutError as error:
        if error.code.startswith("refund_"):
            _lock_attempt_transaction(attempt)
            _mark_review(attempt, error.code)
        raise
    _lock_attempt_transaction(attempt)
    token = fresh.get("payment")
    amounts = [token.get(key) for key in ("currency", "network", "expected", "paid")] if isinstance(token, dict) else []
    evidence = json.dumps([
        attempt.id, attempt.invoice_id, fresh.get("status"), fresh.get("is_final"),
        fresh.get("paid_late_at"), amounts,
    ], separators=(",", ":"))
    digest = hashlib.sha256(evidence.encode("utf-8")).hexdigest()
    marker = _queue_invoice(
        attempt, fresh, None, None, f"reconcile_{digest}", digest, credentials, client,
        retry=True, blocking_refund=blocking,
    )
    return "observed" if marker.target_state == "observe" else "queued"


def _marker_is_requeueable(marker):
    if marker.consumed or marker.target_state not in ("done", "cancel"):
        return False
    transaction = marker.transaction_id
    if not transaction or transaction.state in ("done", "cancel"):
        return False
    attempt = marker.attempt_id
    if marker.kind == "invoice":
        if (
            not is_attempt_active_environment(attempt)
            or attempt.disposition in ("paid", *_REPLACEABLE)
            or attempt.review_reason in (*_HARD_REVIEW, "external_full_refund", "environment_mismatch")
        ):
            return False
    else:
        operation = marker.env["paymos.refund"].sudo().browse(marker.refund_operation_id).exists()
        if not operation or operation.state in (*refund._CLOSED_OPERATIONS, "review"):
            return False
    payload = {"paymos_event_id": marker.id}
    return (
        not _has_native_queue(transaction, payload)
        and _errored_queue_count(transaction, payload) < refund.MAX_CHECKS
    )


def stranded_markers(env, *, limit=8):
    """Return unconsumed markers whose native payment.data row errored or is missing."""
    selected = env["paymos.event"]
    if limit <= 0:
        return selected
    batch_size = max(limit * 4, 32)
    last_id = 0
    while len(selected) < limit:
        candidates = env["paymos.event"].sudo().search([
            ("consumed", "=", False),
            ("target_state", "in", ("done", "cancel")),
            ("id", ">", last_id),
        ], order="id", limit=batch_size)
        if not candidates:
            break
        for marker in candidates:
            last_id = marker.id
            if _marker_is_requeueable(marker):
                selected |= marker
                if len(selected) >= limit:
                    break
        if len(candidates) < batch_size:
            break
    return selected


def requeue_marker(marker):
    """Re-enqueue one stranded unconsumed marker under canonical locks."""
    attempt = marker.attempt_id
    child = marker.transaction_id if marker.kind == "refund" else None
    refund._lock_refund(attempt, child)
    if marker.kind == "invoice" and not is_attempt_active_environment(attempt):
        if attempt.disposition not in ("paid", *_REPLACEABLE):
            _mark_review(attempt, "environment_mismatch")
        return
    if _marker_is_requeueable(marker):
        marker.transaction_id._record({"paymos_event_id": marker.id})
