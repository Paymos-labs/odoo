from __future__ import annotations

import json
import random
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from http.client import HTTPMessage
from typing import IO, Any, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import BaseHandler, HTTPRedirectHandler, OpenerDirector, Request, build_opener

from .errors import ConfigurationError, PaymosError, api_error
from .models import (
    Balance,
    Catalog,
    Invoice,
    InvoiceListItem,
    InvoicePage,
    InvoiceProduct,
    InvoiceStatus,
    PaymentChannel,
    PaymentChannelDeposit,
    PaymentChannelDepositFeedPage,
    PaymentChannelPage,
    PaymentChannelStatus,
    ProjectPaymentMethods,
    Rates,
    Refund,
    RefundMode,
    RefundPage,
    ServerTime,
    SimulateDepositStage,
    Withdrawal,
    WithdrawalEstimate,
    WithdrawalOptions,
    WithdrawalPage,
    WithdrawalStatus,
)
from .signing import authorization_header, build_query, encode_path_segment
from .version import VERSION


@dataclass(frozen=True)
class Response:
    status: int
    body: str
    headers: Mapping[str, str]


class Transport(Protocol):
    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> Response: ...


class _RejectRedirects(HTTPRedirectHandler):
    """Return a 3xx to the caller instead of following it.

    urllib's default redirect handler re-sends the request headers, the signed
    Authorization header included, to whatever URL the Location header names, and
    accepts an https -> http downgrade. The base URL check in _validate_base_url only
    holds if the request never leaves that URL, so a redirect surfaces as an API error.
    """

    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage, newurl: str
    ) -> Request | None:
        return None


def _build_opener(*handlers: BaseHandler) -> OpenerDirector:
    return build_opener(_RejectRedirects, *handlers)


_OPENER = _build_opener()


def _default_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> Response:
    request = Request(url, data=body, headers=dict(headers), method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return Response(
                response.status,
                response.read().decode("utf-8", errors="replace"),
                dict(response.headers.items()),
            )
    except HTTPError as error:
        return Response(
            error.code,
            error.read().decode("utf-8", errors="replace"),
            dict(error.headers.items()),
        )


def _validate_base_url(value: str) -> str:
    """Reject a base URL that would put the API secret on the wire in the clear or drift paths.

    The secret signs every request, so the base URL decides both whether that credential is
    readable in transit and whether the signed path matches the request target. HTTPS is the
    only acceptable answer in production; plain HTTP is allowed solely against a loopback host,
    which is what a local integration test points at. Mirrors the Rust SDK's validate_base_url
    — same rule, same wording, in every language.
    """
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError("base_url must be a non-empty string.")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch in "%?#@\\;" for ch in value):
        raise ConfigurationError(
            "base_url must contain only scheme and authority without userinfo, query, fragment, or percent-encoding."
        )
    lower = value.lower()
    if not (lower.startswith("https://") or lower.startswith("http://")):
        raise ConfigurationError("base_url must use HTTPS (HTTP is allowed only for loopback tests).")

    rest = value[value.index("://") + 3 :]
    slash_index = rest.find("/")
    raw_authority = rest if slash_index == -1 else rest[:slash_index]
    raw_path = "" if slash_index == -1 else rest[slash_index:]
    if not raw_authority or raw_authority.endswith(":"):
        raise ConfigurationError("base_url must contain a non-empty host.")
    if raw_path not in {"", "/"}:
        raise ConfigurationError("base_url must contain only scheme and authority without a path.")

    try:
        parsed = urlparse(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ConfigurationError("base_url is not a valid URL.") from error

    if (
        not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ConfigurationError("base_url must contain only scheme and authority.")
    if port is not None and not (1 <= port <= 65535):
        raise ConfigurationError("base_url port must be between 1 and 65535.")

    host = hostname.lower()
    loopback = host in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ConfigurationError("base_url must use HTTPS (HTTP is allowed only for loopback tests).")
    return value[:-1] if value.endswith("/") else value


class Paymos:
    """Paymos API client.

    ``timeout`` (seconds) is passed to ``urllib`` and bounds each blocking socket operation of the default
    transport — connecting and every read — not the whole request; a slow, steady response can make one
    attempt last longer. ``max_retries`` adds further attempts on retryable answers.
    """

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        base_url: str = "https://api.paymos.io",
        timeout: float = 30,
        max_retries: int = 2,
        base_delay: float = 0.150,
        transport: Transport = _default_transport,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not api_key or not api_secret:
            raise ConfigurationError("api_key and api_secret are required.")
        if timeout <= 0 or max_retries < 0 or base_delay < 0:
            raise ConfigurationError("timeout, max_retries, and base_delay are invalid.")
        self.api_key, self.api_secret = api_key, api_secret
        self.base_url, self.timeout = _validate_base_url(base_url), timeout
        self.max_retries, self.base_delay = max_retries, base_delay
        self.transport, self.clock, self.sleep = transport, clock, sleep
        self.invoices = Invoices(self)
        self.withdrawals = Withdrawals(self)
        self.refunds = Refunds(self)
        self.payment_channels = PaymentChannels(self)
        self.payment_channel_deposits = PaymentChannelDeposits(self)
        self.balances = Balances(self)
        self.system = System(self)
        self.catalog = CatalogResource(self)
        self.rates = RatesResource(self)
        self.projects = Projects(self)

    def request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        query: str = "",
        *,
        authenticated: bool = True,
    ) -> Any:
        body_text = "" if payload is None else json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        body = body_text.encode("utf-8") if body_text else None
        url = self.base_url + path + query
        for attempt in range(self.max_retries + 1):
            headers: dict[str, str] = {
                "Accept": "application/json",
                "User-Agent": f"paymos-python/{VERSION}",
            }
            if authenticated:
                timestamp = str(int(self.clock()))
                headers["Authorization"] = authorization_header(
                    self.api_key, self.api_secret, timestamp, method, path, query, body_text
                )
                headers["X-Request-Timestamp"] = timestamp
                headers["Content-Type"] = "application/json"
            elif body is not None:
                headers["Content-Type"] = "application/json"
            try:
                response = self.transport(method, url, headers, body, self.timeout)
            except (OSError, URLError) as error:
                if attempt >= self.max_retries or method.upper() not in {"GET", "HEAD", "OPTIONS"}:
                    raise PaymosError(f"Paymos request failed: {error}") from error
                self._wait(attempt, None)
                continue
            if attempt < self.max_retries and (
                response.status == 429 or (response.status >= 500 and method.upper() in {"GET", "HEAD", "OPTIONS"})
            ):
                self._wait(attempt, response.headers.get("Retry-After") or response.headers.get("retry-after"))
                continue
            if not 200 <= response.status < 300:
                raise api_error(response.status, response.body, response.headers)
            if not response.body:
                return {}
            try:
                return json.loads(response.body)
            except json.JSONDecodeError as error:
                raise PaymosError("Paymos API returned invalid JSON.") from error
        raise AssertionError("unreachable")

    def _wait(self, attempt: int, retry_after: str | None) -> None:
        delay = self.base_delay * (2**attempt) + random.uniform(0, self.base_delay)
        if retry_after and retry_after.isdigit():
            delay = max(delay, float(retry_after))
        self.sleep(delay)


class Invoices:
    def __init__(self, client: Paymos):
        self.client = client

    def create(
        self,
        *,
        project_id: str,
        amount: str,
        currency: str,
        external_order_id: str,
        network: str | None = None,
        customer_fee_percent: int | None = None,
        client_id: str | None = None,
        products: Sequence[InvoiceProduct] | None = None,
    ) -> Invoice:
        payload: dict[str, object] = {
            "project_id": project_id,
            "amount": amount,
            "currency": currency,
            "external_order_id": external_order_id,
        }
        _optional(payload, "network", network)
        _optional(payload, "customer_fee_percent", customer_fee_percent)
        _optional(payload, "client_id", client_id)
        if products is not None:
            payload["products"] = [_serialize_product(item) for item in products]
        return cast(Invoice, self.client.request("POST", "/v1/invoices", payload))

    def get(self, invoice_id: str) -> Invoice:
        encoded_id = _require_id(invoice_id, "invoice_id")
        return cast(Invoice, self.client.request("GET", f"/v1/invoices/{encoded_id}"))

    def list(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        status: Sequence[InvoiceStatus] | None = None,
        external_order_id: str | None = None,
        project_id: str | None = None,
        created_from: int | None = None,
        created_to: int | None = None,
    ) -> InvoicePage:
        filters = _filters(
            limit=limit,
            cursor=cursor,
            status=status,
            external_order_id=external_order_id,
            project_id=project_id,
            created_from=created_from,
            created_to=created_to,
        )
        return cast(InvoicePage, self.client.request("GET", "/v1/invoices", query=build_query(filters)))

    def iterate(
        self,
        max_pages: int = 100,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        status: Sequence[InvoiceStatus] | None = None,
        external_order_id: str | None = None,
        project_id: str | None = None,
        created_from: int | None = None,
        created_to: int | None = None,
    ) -> Iterator[InvoiceListItem]:
        filters = _filters(
            limit=limit,
            cursor=cursor,
            status=status,
            external_order_id=external_order_id,
            project_id=project_id,
            created_from=created_from,
            created_to=created_to,
        )
        yield from _iterate(self.list, max_pages, filters)

    def cancel(self, invoice_id: str, reason: str) -> Invoice:
        encoded_id = _require_id(invoice_id, "invoice_id")
        _reason(reason)
        return cast(
            Invoice,
            self.client.request("POST", f"/v1/invoices/{encoded_id}/cancel", {"reason": reason}),
        )

    def confirm_payment(self, invoice_id: str, currency: str, network: str) -> Invoice:
        encoded_id = _require_id(invoice_id, "invoice_id")
        return cast(
            Invoice,
            self.client.request(
                "POST",
                f"/v1/invoices/{encoded_id}/confirm-payment",
                {"currency": currency, "network": network},
            ),
        )

    def simulate_payment(self, invoice_id: str, stage: str) -> Invoice:
        encoded_id = _require_id(invoice_id, "invoice_id")
        if stage not in {"paid", "overpaid", "underpay", "cancel", "paid_late"}:
            raise ValueError("Invalid simulation stage.")
        return cast(
            Invoice,
            self.client.request("POST", f"/v1/sandbox/invoices/{encoded_id}/simulate-payment", {"stage": stage}),
        )


class Withdrawals:
    def __init__(self, client: Paymos):
        self.client = client

    def options(self) -> WithdrawalOptions:
        return cast(WithdrawalOptions, self.client.request("GET", "/v1/withdrawals/options"))

    def estimate(
        self,
        *,
        currency: str,
        network: str,
        destination_address: str | None = None,
        amount: str | None = None,
    ) -> WithdrawalEstimate:
        if amount is not None and not isinstance(amount, str):
            raise TypeError("amount must be a decimal string.")
        payload: dict[str, object] = {
            "currency": currency,
            "network": network,
        }
        _optional(payload, "destination_address", destination_address)
        _optional(payload, "amount", amount)
        return cast(WithdrawalEstimate, self.client.request("POST", "/v1/withdrawals/estimate", payload))

    def create(
        self,
        *,
        destination_address: str,
        network: str,
        currency: str,
        amount: str,
        external_order_id: str,
        max_fee: str | None = None,
    ) -> Withdrawal:
        if max_fee is not None and not isinstance(max_fee, str):
            raise TypeError("max_fee must be a decimal string.")
        payload: dict[str, object] = {
            "destination_address": destination_address,
            "network": network,
            "currency": currency,
            "amount": amount,
            "external_order_id": external_order_id,
        }
        _optional(payload, "max_fee", max_fee)
        return cast(Withdrawal, self.client.request("POST", "/v1/withdrawals", payload))

    def get(self, withdrawal_id: str) -> Withdrawal:
        encoded_id = _require_id(withdrawal_id, "withdrawal_id")
        return cast(Withdrawal, self.client.request("GET", f"/v1/withdrawals/{encoded_id}"))

    def list(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        status: Sequence[WithdrawalStatus] | None = None,
        external_order_id: str | None = None,
        created_from: int | None = None,
        created_to: int | None = None,
    ) -> WithdrawalPage:
        filters = _filters(
            limit=limit,
            cursor=cursor,
            status=status,
            external_order_id=external_order_id,
            created_from=created_from,
            created_to=created_to,
        )
        return cast(WithdrawalPage, self.client.request("GET", "/v1/withdrawals", query=build_query(filters)))

    def iterate(
        self,
        max_pages: int = 100,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        status: Sequence[WithdrawalStatus] | None = None,
        external_order_id: str | None = None,
        created_from: int | None = None,
        created_to: int | None = None,
    ) -> Iterator[Withdrawal]:
        filters = _filters(
            limit=limit,
            cursor=cursor,
            status=status,
            external_order_id=external_order_id,
            created_from=created_from,
            created_to=created_to,
        )
        yield from _iterate(self.list, max_pages, filters)

    def cancel(self, withdrawal_id: str, reason: str) -> Withdrawal:
        encoded_id = _require_id(withdrawal_id, "withdrawal_id")
        _reason(reason)
        return cast(
            Withdrawal,
            self.client.request("POST", f"/v1/withdrawals/{encoded_id}/cancel", {"reason": reason}),
        )

    def simulate_completion(self, withdrawal_id: str) -> Withdrawal:
        encoded_id = _require_id(withdrawal_id, "withdrawal_id")
        return cast(
            Withdrawal,
            self.client.request("POST", f"/v1/sandbox/withdrawals/{encoded_id}/simulate-completion"),
        )


class Refunds:
    def __init__(self, client: Paymos):
        self.client = client

    def create(self, *, invoice_id: str, mode: RefundMode, external_order_id: str) -> Refund:
        return cast(
            Refund,
            self.client.request(
                "POST",
                "/v1/refunds",
                {"invoice_id": invoice_id, "mode": mode, "external_order_id": external_order_id},
            ),
        )

    def get(self, refund_id: str) -> Refund:
        encoded_id = _require_id(refund_id, "refund_id")
        return cast(Refund, self.client.request("GET", f"/v1/refunds/{encoded_id}"))

    def simulate(self, refund_id: str, status: str) -> Refund:
        encoded_id = _require_id(refund_id, "refund_id")
        if status not in {"completed", "failed", "cancelled"}:
            raise ValueError("A refund ID and terminal simulation status are required.")
        return cast(
            Refund,
            self.client.request("POST", f"/v1/sandbox/refunds/{encoded_id}/simulate", {"status": status}),
        )

    def list(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        invoice_id: str | None = None,
        status: Sequence[WithdrawalStatus] | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> RefundPage:
        filters = _filters(
            limit=limit,
            cursor=cursor,
            invoice_id=invoice_id,
            status=status,
            created_from=created_from,
            created_to=created_to,
        )
        return cast(RefundPage, self.client.request("GET", "/v1/refunds", query=build_query(filters)))

    def iterate(
        self,
        max_pages: int = 100,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        invoice_id: str | None = None,
        status: Sequence[WithdrawalStatus] | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> Iterator[Refund]:
        filters = _filters(
            limit=limit,
            cursor=cursor,
            invoice_id=invoice_id,
            status=status,
            created_from=created_from,
            created_to=created_to,
        )
        yield from _iterate(self.list, max_pages, filters)


class PaymentChannels:
    def __init__(self, client: Paymos):
        self.client = client

    def create(self, *, project_id: str, external_id: str) -> PaymentChannel:
        """Create — or fetch.

        The same project plus external id answers 200 with the channel that already exists
        instead of 201 with a duplicate. Both bodies are a channel, so a caller never inspects
        the status: calling this on every checkout is safe.
        """
        return cast(
            PaymentChannel,
            self.client.request(
                "POST",
                "/v1/payment-channels",
                {"project_id": project_id, "external_id": external_id},
            ),
        )

    def get(self, payment_channel_id: str) -> PaymentChannel:
        encoded_id = _require_id(payment_channel_id, "payment_channel_id")
        return cast(PaymentChannel, self.client.request("GET", f"/v1/payment-channels/{encoded_id}"))

    def list(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        status: Sequence[PaymentChannelStatus] | None = None,
        external_id: str | None = None,
        project_id: str | None = None,
    ) -> PaymentChannelPage:
        filters = _filters(
            limit=limit,
            cursor=cursor,
            status=status,
            external_id=external_id,
            project_id=project_id,
        )
        return cast(PaymentChannelPage, self.client.request("GET", "/v1/payment-channels", query=build_query(filters)))

    def iterate(
        self,
        max_pages: int = 100,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        status: Sequence[PaymentChannelStatus] | None = None,
        external_id: str | None = None,
        project_id: str | None = None,
    ) -> Iterator[PaymentChannel]:
        filters = _filters(
            limit=limit,
            cursor=cursor,
            status=status,
            external_id=external_id,
            project_id=project_id,
        )
        yield from _iterate(self.list, max_pages, filters)

    def block(self, payment_channel_id: str) -> PaymentChannel:
        encoded_id = _require_id(payment_channel_id, "payment_channel_id")
        return cast(
            PaymentChannel,
            self.client.request("POST", f"/v1/payment-channels/{encoded_id}/block"),
        )

    def unblock(self, payment_channel_id: str) -> PaymentChannel:
        encoded_id = _require_id(payment_channel_id, "payment_channel_id")
        return cast(
            PaymentChannel,
            self.client.request("POST", f"/v1/payment-channels/{encoded_id}/unblock"),
        )

    def simulate_deposit(
        self,
        payment_channel_id: str,
        *,
        amount: str,
        currency: str,
        network: str,
        stage: SimulateDepositStage | None = None,
    ) -> PaymentChannelDeposit:
        """Sandbox only — a production credential gets an error, not a deposit.

        ``network`` is required. ``stage`` is omitted from the body entirely when unset, which
        the API reads as ``confirmed``; sending it empty or null is an unknown value.
        """
        encoded_id = _require_id(payment_channel_id, "payment_channel_id")
        if stage is not None and stage not in {"confirming", "reorged", "confirmed"}:
            raise ValueError("Invalid simulation stage.")
        payload: dict[str, object] = {"amount": amount, "currency": currency, "network": network}
        _optional(payload, "stage", stage)
        return cast(
            PaymentChannelDeposit,
            self.client.request(
                "POST",
                f"/v1/sandbox/payment-channels/{encoded_id}/simulate-deposit",
                payload,
            ),
        )


class PaymentChannelDeposits:
    def __init__(self, client: Paymos):
        self.client = client

    def get(self, deposit_id: str) -> PaymentChannelDeposit:
        encoded_id = _require_id(deposit_id, "deposit_id")
        return cast(PaymentChannelDeposit, self.client.request("GET", f"/v1/payment-channel-deposits/{encoded_id}"))

    def read(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        project_id: str | None = None,
        payment_channel_id: str | None = None,
        confirmed_from: int | None = None,
    ) -> PaymentChannelDepositFeedPage:
        """Read ONE page of the confirmed-deposit feed.

        Deliberately not called ``list`` and deliberately without an ``iterate`` companion: the
        feed has no last page, and a helper that loops until the cursor is empty would either
        spin forever or stop on the first quiet page and leave a merchant's reconciliation
        silently behind. Store ``next_cursor`` — it is always present, even on an empty page —
        and pass it back on the next poll. ``confirmed_from`` is the initial-sync lower bound
        for the very first call only; it is not how you resume.
        """
        filters = _filters(
            limit=limit,
            cursor=cursor,
            project_id=project_id,
            payment_channel_id=payment_channel_id,
            confirmed_from=confirmed_from,
        )
        return cast(
            PaymentChannelDepositFeedPage,
            self.client.request("GET", "/v1/payment-channel-deposits", query=build_query(filters)),
        )


class Balances:
    def __init__(self, client: Paymos):
        self.client = client

    def get(self) -> list[Balance]:
        return cast(list[Balance], self.client.request("GET", "/v1/balances"))


class System:
    def __init__(self, client: Paymos):
        self.client = client

    def time(self) -> ServerTime:
        """Fetch server time anonymously (no Authorization or X-Request-Timestamp headers)."""
        return cast(ServerTime, self.client.request("GET", "/v1/time", authenticated=False))


class CatalogResource:
    def __init__(self, client: Paymos):
        self.client = client

    def get(self) -> Catalog:
        """Fetch the public asset catalog anonymously (no Authorization or X-Request-Timestamp headers)."""
        return cast(Catalog, self.client.request("GET", "/v1/catalog", authenticated=False))


class RatesResource:
    def __init__(self, client: Paymos):
        self.client = client

    def get(
        self,
        *,
        currency: str | Sequence[str] | None = None,
        fiat: str | Sequence[str] | None = None,
    ) -> Rates:
        filters = _filters(currency=currency, fiat=fiat)
        return cast(Rates, self.client.request("GET", "/v1/rates", query=build_query(filters)))


class Projects:
    def __init__(self, client: Paymos):
        self.client = client

    def payment_methods(self, project_id: str) -> ProjectPaymentMethods:
        encoded_id = _require_id(project_id, "project_id")
        return cast(ProjectPaymentMethods, self.client.request("GET", f"/v1/projects/{encoded_id}/payment-methods"))


def _require_id(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string.")
    if value.strip() in {".", ".."}:
        raise ValueError(f"{name} must not be a dot path segment.")
    return encode_path_segment(value)


def _optional(target: dict[str, object], key: str, value: object | None) -> None:
    if value is not None:
        target[key] = value


def _serialize_product(item: InvoiceProduct) -> dict[str, object]:
    product: dict[str, object] = {
        "title": item["title"],
        "quantity": item["quantity"],
        "unit_amount": item["unit_amount"],
    }
    _optional(product, "description", item.get("description"))
    return product


def _filters(**values: object | None) -> dict[str, object]:
    return {key: value for key, value in values.items() if value is not None}


def _reason(reason: str) -> None:
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise ValueError("Cancellation reason must contain 1 to 500 characters.")


def _iterate(fetch: Callable[..., Any], max_pages: int, filters: dict[str, object]) -> Iterator[Any]:
    if not isinstance(max_pages, int) or max_pages < 1:
        raise ValueError("max_pages must be a positive integer.")
    cursor = filters.get("cursor")
    seen_cursors: set[str] = set()
    if isinstance(cursor, str) and cursor:
        seen_cursors.add(cursor)
    for _ in range(max_pages):
        page = fetch(**filters)
        yield from page.get("items", [])
        next_cursor = page.get("next_cursor")
        if not next_cursor:
            return
        if next_cursor in seen_cursors:
            raise PaymosError("Paymos API returned the same pagination cursor twice.")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
        filters["cursor"] = cursor
