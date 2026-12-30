# Changelog

## [Unreleased]

## [1.2.14] - 2026-12-31

- fix(cms-plugins): align php-sdk floor to ^1.14.2 and add standalone CI to all 11 Tier-1 CMS repos
- chore: rebuild canonical CMS package

## [1.2.13] - 2026-12-30

- fix(plugins,sdks): harden webhook env parity, retry storms, SSRF, redirects & release scripts (Waves 3-10)
- chore: bundle Paymos Python SDK v1.8.1
- chore: rebuild canonical CMS package

## [1.2.12] - 2026-12-28

- security(plugins): enforce active-environment isolation and strict boolean is_test across 26 packages

## [1.2.11] - 2026-12-27

- chore: bundle Paymos Python SDK v1.8.0

## [1.2.10] - 2026-12-26

- fix(odoo): list the order's products on the invoice, accept webhooks without Content-Length

### Fixed

- The invoice lists the order's products. Odoo 20 keeps the product name outside the order line's description, which is empty for a plain product, so such orders were always sent amount-only. The title is the product name without its internal reference.
- A webhook delivered without a `Content-Length` header, as some reverse proxies forward it, is accepted instead of failing with a server error.

## [1.2.9] - 2026-12-26

- fix(odoo): allow a full refund of a payment accepted slightly below its total

### Fixed

- A payment accepted within the underpayment tolerance can be refunded in full: Paymos returns the received amount, and the refund transaction reverses the order amount.

## [1.2.8] - 2026-12-26

- chore: rebuild canonical CMS package

## [1.2.7] - 2026-12-08

- chore: bundle Paymos Python SDK v1.7.4
- chore: rebuild canonical CMS package

## [1.2.6] - 2026-11-30

- chore: rebuild canonical CMS package

## [1.2.5] - 2026-11-30

- fix(plugins): harden all 12 CMS plugins, SDKs, and WordPress live CI gate to 10/10
- chore: bundle Paymos Python SDK v1.7.3
- chore: rebuild canonical CMS package

## [1.2.4] - 2026-11-29

- chore: rebuild canonical CMS package

## [1.2.3] - 2026-11-28

- fix(odoo): refuse tolerance refunds early, review definitive refusals

### Changed

- The module description and the Odoo Apps page say that invoice requests also carry the order's product lines (title, quantity, unit price, optional description).

### Fixed

- A full refund of a payment accepted within the underpayment tolerance is refused at once, before a refund transaction is created: Paymos refunds no invoice paid below its expected amount, and the refund transaction used to stay pending for good.
- A refund request Paymos refuses for good (400, 404, 409, 410 or 422) goes to review with its reason at once instead of twelve retries as an unknown result. 401, 403, 408, 429 and 5xx are still retried.
- An unsent checkout prepared by 20.0.1.0.0, which has no product snapshot, no longer fails as a changed order after the update; it is resumed amount-only.

## [1.2.2] - 2026-11-26

- docs(plugins): add 6-language READMEs (EN/zh-CN/ru/es/de/tr) and YouTube walkthrough previews across all 25 Paymos-labs repos
- chore: bundle Paymos Python SDK v1.7.2
- chore: rebuild canonical CMS package

### Added

- Optional checkout `products[]` line-item payloads with all-or-nothing amount-only fallback and retry snapshot replay.

### Changed

- Dynamically bundle and verify any stable Paymos Python SDK `1.x` release (`>= 1.6.0`) at build and runtime.

## [1.2.1] - 2026-11-25

- chore: rebuild canonical CMS package

### Added

- Optional checkout `products[]` line-item payloads with all-or-nothing amount-only fallback and retry snapshot replay.

### Changed

- Dynamically bundle and verify any stable Paymos Python SDK `1.x` release (`>= 1.6.0`) at build and runtime.

## [1.2.0] - 2026-11-23

- feat(platform): integrate pending main WIP — drop fiat_exchange_rates/VES, blockchain/worker fix batches 1-7, compact auth email layout, status-worker, plugins, forge and docs
- chore: rebuild canonical CMS package

### Added

- Optional checkout `products[]` line-item payloads with all-or-nothing amount-only fallback and retry snapshot replay.

### Changed

- Dynamically bundle and verify any stable Paymos Python SDK `1.x` release (`>= 1.6.0`) at build and runtime.

## [1.1.1] - 2026-11-22

- chore: bundle Paymos Python SDK v1.7.2
- chore: rebuild canonical CMS package

### Added

- Optional checkout `products[]` line-item payloads with all-or-nothing amount-only fallback and retry snapshot replay.

### Changed

- Dynamically bundle and verify any stable Paymos Python SDK `1.x` release (`>= 1.6.0`) at build and runtime.

## [1.1.0] - 2026-11-21

- feat(release): automate Odoo 20.0 and GiveWP releases across all 21 ecosystem mirrors
- refactor(checkout): remove product images from invoice products
- feat(plugins): add products[] to Odoo 20.0.1.1.0 over pinned sdk 1.6.0 (10.2)
- chore: bundle Paymos Python SDK v1.7.1
- chore: rebuild canonical CMS package

### Added

- Optional checkout `products[]` line-item payloads with all-or-nothing amount-only fallback and retry snapshot replay.

### Changed

- Dynamically bundle and verify any stable Paymos Python SDK `1.x` release (`>= 1.6.0`) at build and runtime.

## [1.0.1] - 2026-11-16

### Added

- Paymos Connect and hosted checkout for Odoo 20.0 website orders.
- Signed webhook verification, scheduled reconciliation and native sales accounting.
- Full refunds through the original payment and a separate action for returning overpayments.

