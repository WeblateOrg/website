# Hosted service synchronization

Send `POST /api/hosted/` with a form field named `payload`. Produce the
field with Django signing's `dumps(snapshot, key=PAYMENT_SECRET,
salt="weblate.hosted")`. Sign each delivery no more than five minutes
before sending it.

Every snapshot, including a deletion, requires all fields in this example.
Optional fields include `registration` (default `"create"`), `deleted`
(default `false`) and `website_checkout_service` (omit unless reserved,
see step 06). A deletion must explicitly select
`"existing"` or `"if_present"` and send the full snapshot with `state` set to
`"terminated"`, `paid` set to `false`, and an empty administrator list.

```json
{
  "billing": 42,
  "payment_ids": [],
  "workspace_id": "a8171a76-f3fa-48aa-8082-89e010185d82",
  "workspace_name": "Example Workspace",
  "customer_name": "Example Customer",
  "plan": "10k",
  "administrators": ["123"],
  "state": "active",
  "payment_mode": "local",
  "paid": true,
  "version": "2026.10.dev0",
  "snapshot_at": "2026-10-01T12:00:00.000001Z",
  "usage": {
    "projects": 1,
    "components": 2,
    "languages": 5,
    "source_strings": 100,
    "hosted_strings": 500,
    "hosted_words": 1000
  }
}
```

- Use the Hosted billing primary key and its workspace UUID and name. Send
  the deduplicated shared payment UUIDs from `Billing.payment.all`,
  `Billing.payment.recurring`, and `Invoice.payment.pk` in `payment_ids`.
  Use an empty list when there are no known references. The
  workspace name must be nonblank and has a 100-character limit. The reported customer name may be
  empty and has a 200-character limit.
- Send the applied Hosted plan slug (1–100 ASCII letters, digits, hyphens, or underscores), billing state
  (`active`, `trial`, or `terminated`), and payment mode (`local` or `external`).
  Use `Billing.check_payment_status()` for `paid`, including Hosted's normal
  grace period. Send the running Weblate version (up to 32 characters).
- Send the full administrator set from `get_billing_owners()`, using the same
  decimal user IDs as Hosted OIDC and the user sync API. Use an empty list to
  remove all Hosted grants. Pending IDs resolve when a matching active website
  identity becomes available.
- Use the existing Hosted Billing usage counters and count components belonging
  to the workspace's projects. Use JSON integers from 0 to 2,147,483,647. The
  billing ID uses the same range starting at 1.
- Use UTC RFC 3339 (`Z` or `+00:00`) with up to six fractional digits. Assign
  the timestamp when capturing the snapshot. Use a strictly newer timestamp
  for each new snapshot of a billing and retain it when re-signing retries.
  Keep the Hosted clock synchronized. The endpoint rejects timestamps more
  than five minutes ahead of the website clock. Usage reports use this
  measurement timestamp, and CRM shows website acceptance time separately.

A successful request returns HTTP 200.

```json
{"service_id": 1234, "customer_id": 5678, "snapshot_at": "2026-10-01T12:00:00.000001+00:00"}
```

The timestamp is the latest stored snapshot. The customer ID always identifies
the customer currently linked to the website service. A valid request with an equal or
older timestamp receives the same acknowledgement and leaves stored data
unchanged. Invalid signatures or payloads return HTTP 400.

## Deferred trial registration

Use the same signed POST to `/api/hosted/` with `{"lookup_billings":[42,43]}`
to check up to 200 IDs before computing usage. The read-only response maps each
requested ID to its evidence, for example `{"evidence":{"42":"linked","43":"none"}}`.
An existing service takes precedence over processed payment history (`history`),
which takes precedence over an outstanding tagged payment (`outstanding`).
The lookup reports `history` for processed payments even when their payers
disagree. Snapshot delivery and cutover audit resolve the historical association
and report the specific conflict.

For locally managed trials, terminated billings, and active Libre hosting
with no local payment evidence or acknowledged customer, defer background
snapshots when the lookup returns `none` or `outstanding`. An unfinished attempt
does not establish the payer. Audit and verify still check each outstanding
payment separately. Deletions still require acknowledgement. First checkout may send `registration: "create"` (the default).
Send `registration: "existing"` to require an established link or recoverable
payer. HTTP 409 `payer_required` means the website could find neither.
An outstanding tagged payment blocks creating a fresh customer with HTTP 409
`outstanding_payment`. Check its settlement or attribution before retrying.

Send `deleted: true` on a final terminated, unpaid snapshot with no
administrators. Use `registration: "if_present"` when there is no known
association or payment evidence. If the website finds no payer or service,
it records the deletion and returns `{"deleted":true,"snapshot_at":"…"}`.
A later attempt to register that billing receives HTTP 409 `billing_deleted`.
Linked services receive the usual customer acknowledgement after revocation.

## Customer association and rollout

On first registration, the website combines signed payment references with
processed shared payments tagged with the billing ID in `Payment.extra["billing"]`
and their processed recurring-payment relationships. This includes initial
purchases whose payment was created before the billing ID existed when Hosted
supplies the payment UUID or a later tagged renewal still references it.

The website reuses an unambiguous payer customer and, when a current or past
payment identifies one matching shared-hosting subscription, its existing
service. It creates a dedicated customer only when no historical evidence is
available. The dedicated customer uses `HOSTED_ORIGIN`
(`https://hosted.weblate.org/create/billing/`) and `user_id=-1`. Existing
service/customer associations and customer origins are preserved.

### Former Hosted customers

For a terminated billing, a processed payment transferred to a Dedicated or
Support subscription still identifies the payer. When all linked subscriptions
belong to independent Dedicated or Support services for that payer, the
website creates one separate terminated Hosted service on the existing
customer. Reusing an existing shared service requires a single matching service.
For a payer with a different origin and an independent Dedicated or Support
subscription, the website reuses a matching shared service or creates a
separate Hosted service if the historical payments have no subscription link.
Conflicting billing tags, multiple payers or competing service claims still
require review.

The website stores the migration reason and related service IDs and categories
in its own snapshot metadata. Hosted sends the usual snapshot. Subsequent
snapshots preserve the migration marker, including after reactivation and
deletion. State, plan and usage continue to synchronize for every customer
origin. Workspace administrators receive no customer ownership through this
service. Website owners can manage other owners and invitations unless another
ordinary Hosted workspace manages the customer's access. Checkout, settlement
and recurrence retain their existing origin checks.

### Merging a former Hosted customer in CRM

When the same organization has separate customers, synchronize the Hosted
billings first. Confirm the organization, current owners, subscription links
and any open payments. Merge **into the Dedicated or Support customer**.
The CRM requires a synchronized terminated snapshot for each ordinary Hosted
service on the source. Resolve active, trial, unknown and mixed associations
before trying again. An origin alone cannot establish a migration.

Review the affected services and lost access on the confirmation page.
The destination keeps its owners and invitations. The merge revokes pending
source invitations and clears both pending and resolved Hosted grants.
Invite additional owners explicitly. The merge interaction records these
changes. Each transferred Hosted service retains its billing ID and gets
the `customer_merge` migration reason. Its snapshots cannot grant ownership.

Run `weblate sync_hosted_billings BILLING_ID` for every moved service.
Wait for a newer acknowledgement and check the destination customer ID in
a fresh Hosted inventory. Repeat audit and verification. A reactivation
requires operator review even after the website acknowledges the new state.

### Resolving split payers before the first snapshot

If `multiple_payers` prevents initial synchronization and CRM requires a
synchronized service, use the website command below only after confirming
both customers represent the same organization. It requires a terminated,
unregistered local billing with exactly two processed payers. The destination
must have at least one independent Dedicated or Support subscription.
The source must have none.
Resolve competing billing claims and outstanding Hosted payments first.

Pause Hosted checkout and keep the billing unchanged. Export the full
version 3 inventory with `weblate hosted_cutover inventory --format=json`.
Transfer it privately from Hosted. This file is unsigned and supplies the
termination evidence, so use an unedited, trusted export less than 15 minutes
old. An audit report cannot replace the inventory.

```sh
python manage.py hosted_cutover merge --hosted-inventory hosted-inventory.json \
  --billing BILLING_ID --source FORMER_CUSTOMER_ID --target DESTINATION_CUSTOMER_ID
```

Review the dry run, especially the owners losing access and pending invitations
to revoke. Confirm backups before repeating the command with `--apply`.
This permanently merges the source into the destination, keeping only the
destination's owners and invitations. It creates a separate terminated Hosted
service without acknowledging a snapshot. Existing Dedicated and Support
services retain their subscriptions.

Export a fresh inventory and repeat the audit. Once snapshot synchronization
is enabled, run `weblate sync_hosted_billings BILLING_ID`. Check the destination
customer ID and acknowledgement in a new inventory and require a successful
`hosted_cutover verify` before reopening checkout.

### Payment reference validation

First registration uses `payment_ids` to establish the association. For a
newer snapshot on an already linked service, the website checks only the
explicitly referenced processed payments against the linked customer. Missing
and unprocessed references do not block operational updates at this stage.
Routine snapshots may send an empty list after association. Replays and older
snapshots skip payment checks.

Deploy the website classifier before the updated Hosted producer. Both
retain the version 3 inventory and the existing signed snapshot format.
Rejected and cancelled attempts supply no payer evidence, including when
they repeat a processed payment. The inventory retains their UUIDs. The
audit reports them as informational `ignored_attempt` findings unless they
contradict a successful payment event or a nonterminated recurring pointer.
Those contradictions block cutover. Resolve positive invoices without a
recoverable payer before registration. Otherwise eligible unpaid billings
with only failed attempts remain deferred until checkout.

The private reconciliation HTML and audit JSON show the payment state,
reference sources and conflicting processed billing tags with parent and
repeat links. Review the entire chain before correcting any reference.
The snapshot API reports one conflicting payment per response.

The API returns HTTP 409 for association conflicts and leaves the
snapshot unapplied. The response includes `billing`, `error`, and relevant
payment, service, or customer identifiers.

| Error | Operator action |
| --- | --- |
| `payment_customer_conflict` | A linked billing references processed payments belonging to another customer. Check the authoritative `customer_id` against `payment_ids` and `payer_ids` in the response. |
| `payment_unavailable` | Inspect missing UUIDs against Hosted history. Wait for unsettled payments to reach a final state and rerun the audit. |
| `payment_billing_conflict` | Check tagged payment metadata and the original and repeated payment links against Hosted history. |
| `multiple_payers` | Review the payer IDs and establish the correct association explicitly. |
| `service_conflict` | Review the linked website subscriptions and verify the intended service and customer. |

For an established billing, the producer must report `payment_customer_conflict`
and promptly resend the complete operational snapshot with `payment_ids: []`.
Keep the same `snapshot_at` and sign the retry again. This lets administrator
removals and other operational changes take effect while the payment conflict
is reviewed. First registration keeps its existing historical payment checks.

Deploy the schema and API before enabling the Hosted Weblate snapshot producer (step 03b). The endpoint
expects the new payload immediately after deployment. Check deployed jobs for
users of the previous contract. After enabling the producer, verify the
customer associations and monitor its conflict reporting. Where historical
references were lost, recover explicit payment references before the first
snapshot if preserving the existing payer is required.

The producer must deliver administrator removals using complete snapshots and
synchronize linked terminated billings. Hosted retains deletion snapshots until
the website acknowledges revocation or confirms that the billing was unlinked.

Except for the historical migrations described above, newly reported Hosted
administrators become website customer owners. When the
last linked workspace removes an administrator, the website removes their
ownership, including an owner entry previously added on the website.
Unrelated owners and administrator IDs unchanged between snapshots are left
alone. Hosted user sync or login can apply a pending grant as soon as the
identity is known. Each newer accepted snapshot also retries pending grants.
Users manage access in Hosted workspace settings.
Customer owners can download invoices and DPAs on the website. Self-service
plan and renewal controls remain on Hosted until step 06 activation. CRM staff
can issue renewal invoices under the conditions below.

## Hosted checkout integration (step 03b)

- Persist the returned `customer_id` on the corresponding Hosted billing.
  Use it in `BillingForm.create_payment()` to load the existing customer from
  the shared payments database. Establish the billing and its authoritative
  association before creating a new payment. When the ID is uncached, resolve
  it synchronously through the signed snapshot API. Stop checkout if
  resolution fails. Keep ordinary operational snapshots and reconciliation
  asynchronous.
- Authorize payment initiation and return handling against the specific
  Hosted billing and verify that the payment belongs to it and its linked
  customer. Update the current `Customer.user_id`-based checks for this flow
  because synchronized customers may have `user_id=-1`. Keep
  `Payment.extra["billing"]` so the website payment job skips these payments.
- Keep Hosted’s existing origin-based payment processing. Check historical
  customer origins before enabling the checkout path. If an authoritative
  customer’s origin differs from Hosted’s selector, flag the billing for
  explicit rollout handling and stop checkout for it until resolved.
- Review website renewals already initiated for Hosted-linked services before
  cutover. The website skips new recurring charges, expiry notifications, and
  CRM renewal follow-ups for those services while Hosted manages billing.
- Finish or explicitly grandfather already initiated legacy payments before
  switching checkout. Keep the original payer checks confined to those
  payments. Review any legacy payment charged to a different customer before
  including its UUID in later snapshots.

While Hosted manages the billing locally, CRM staff may issue renewal quotes or
final invoices for existing monthly or yearly shared-hosting subscriptions
with an existing EUR payment and a Hosted-origin customer. This manual
exception does not enable website automatic renewals, expiry notifications,
or CRM renewal follow-ups.
Staff must verify the plan, amount, and dates against Hosted before issuance.
If they differ, use Hosted checkout while the billing is local.

The website blocks new legacy renewal quotes, invoices, quote conversion and
payment attempts on existing invoices when the incoming payment mode is
`external`, the exact service and billing pair is enabled for publication, or
a publication record exists for that billing. The same guard applies to
ordinary Hosted checkout links and automatic repeats for the billing. The
website checks on opening the page and again before contacting the payment
provider. For an initial purchase, omit the `billing` key from the payment
metadata. The website rejects an explicit `"billing": null`.

A publication record keeps the block in place during pauses and after
a lost acknowledgement because Hosted may already have accepted the snapshot.
Existing documents remain accessible.

Payments already initiated can still settle, including incoming bank transfers.
The website records acceptance and leaves settlement to Hosted. On return
or during background processing, Hosted locks the billing. For converted
billings it sets `Payment.extra["hosted_reconciliation_required"]` and leaves
the payment in `ACCEPTED` without extending hosting.

Export `weblate hosted_cutover inventory --format=json` on Hosted. In
`outstanding`, `reconciliation_required: true` identifies payments held for
manual review. Earlier version 3 exports omit the flag. The website checks
the shared payment records when it is absent. In the website cutover
`payments` report, filter by **Reconcile Hosted payment manually**. Match
the billing and payment IDs against the provider and website subscription
and retain the financial evidence. These payments block cutover until
resolved. If the flag changed since export, generate a fresh inventory.

Keep the initial payment fixed to the invoice total. Before using this flow,
deploy the Hosted scheduler change that creates future plan-priced recurring
payments with `amount_fixed=False`, so Hosted adds applicable VAT to the net
price. Hosted settles these payments. One-time methods follow Hosted's existing
recurrence behavior, including clearing a previous recurring payment when
applicable. Hosted upgrades stay on Hosted until CRM package mapping is available.

Historical subscription reconstruction and entitlement publishing remain
separate rollout steps.

## Reconstruct commercial subscriptions (step 05b)

Hosted continues to run checkout, settle payments, renew subscriptions and
control access. Keep publication disabled. The reconstruction command does
not call Hosted or payment providers. It cannot change the payment mode.
Do not enable entitlement publication as part of this procedure.

### Prepare and export

1. Deploy the website code and dependencies, apply schema migrations and run
   `./manage.py sync_packages` on the website. This provisions current and
   hidden legacy packages. The migration itself imports no purchases.
2. Complete step 03 synchronization. Confirm the customer association and
   outstanding obligations with the cutover audit. Keep snapshots enabled.
   Wait for acknowledgement of the latest service snapshot.
3. On Hosted, run the step 05a exporter. Protect the file and reports as
   private financial records. They contain customer IDs and payment UUIDs.

```sh
umask 077
weblate hosted_cutover subscriptions > hosted-subscriptions.json
```

Deploy the updated Hosted exporter first. Use a completed, trusted **version 1
subscription export** with `time_zone` set to Hosted's Django `TIME_ZONE`.
Regenerate older files. Missing or invalid zones stop the entire import
before any writes. The version 3
cutover inventory and audit reports have different formats. For a targeted
retry, append billing IDs to the export command. Prefer a full export for
the first review so that duplicate references across billings are visible.
Transfer the file privately to the website environment. The importer takes
a temporary copy and checks the whole document before processing services.
This includes resolving invoice numbers, billing tags and recurring payment
families across all rows, even when a website selector limits application.
A partial export cannot expose conflicting claims from omitted billings.
Allow temporary disk space for the file.

### Review, apply and verify

```sh
./manage.py reconstruct_hosted_subscriptions --hosted-inventory hosted-subscriptions.json
./manage.py reconstruct_hosted_subscriptions --hosted-inventory hosted-subscriptions.json --format=json > review.json
./manage.py reconstruct_hosted_subscriptions --hosted-inventory hosted-subscriptions.json --billing 42 --apply
./manage.py reconstruct_hosted_subscriptions --hosted-inventory hosted-subscriptions.json --billing 42 --verify
```

The default dry run and `--verify` are read-only. Use `--service ID` to
select the linked website service. If both selectors are present they must
agree. When the export documents a merge, selecting its source with
`--verify` also verifies the final destination. Include the destination in
the export. Its findings count toward the exit status. Dry runs and
`--apply` stay scoped to the requested billing.
Omit selectors to cover the export. The default batch size is 100
billings. Change it with `--batch-size N`. JSON contains `mode`, per-billing
`results` and a `summary`. Keep the report even on nonzero exit.

Review the proposed packages, purchases, latest payment, recurring source,
effective entitlement and findings. An uninterrupted purchase sequence uses
one subscription. Earlier packages end at the recorded transition times.
Hosted omitted the plan ID on some automatic renewals. Reconstruction
recognizes known plan names in Hosted payment descriptions such as
`Weblate hosting (40k strings) [1 Jan 2025 - 31 Jan 2025]`. The dates in
the description are estimates. Only Hosted invoice dates establish coverage.
The renewal can purchase a different tier from its recurring authorization.

A single distinct package on the paid financial invoice can also identify
the tier. Its cadence must agree with the purchased period. Conflicting
recorded plans or multiple distinct invoiced packages require review.
A regular package can also represent a non-profit plan, so reconstruction
preserves matching non-profit evidence.

Where direct evidence is missing, reconstruction uses invoice-specific
approvals or carries forward a preceding payment's plan across consecutive
invoices after checking receipt order and intervening changes.

If an initial purchase or renewal still lacks a plan, reconstruction can
use the synchronized current plan. This assumes the plan stayed unchanged
throughout continuous, payment-backed coverage. Successful payment metadata
and recorded plans must agree. Receipts may be missing but must be unique
and ordered when present. Rejected attempts, same-plan changes and final
termination do not establish a different purchased plan. A late receipt
can settle an already expired invoice. Merges, gaps, reactivation and
unknown plan IDs prevent this fallback.

Review `inferred_plans` in the report. It maps Hosted invoice IDs to plan
slugs. Application saves these choices so a later plan change cannot
silently reprice or remap earlier purchases. Conflicting purchase evidence
requires review.

For a prepaid upgrade from a current or legacy tier, Hosted can raise the limits
before the next invoice starts. Within continuous coverage, reconstruction
uses the unique Hosted payment receipt timestamp during the preceding
period when Hosted confirms the higher tier. Review `immediate_upgrades`
for the payment, invoice, old and new plans and effective time. Only the
package transition moves. Invoice dates, subscription start and final
expiration stay unchanged. A checkout initiation cannot establish receipt.

Gaps separate subscriptions. Evidence of termination followed by
reactivation can also split consecutive purchases. A final termination
keeps consecutive purchases together and disables all outstanding
coverage, including prepaid periods that have yet to start. A future
start can still appear as `scheduled` without granting access.

For an active billing, a renewal can settle after termination even when its
invoice starts before termination. Reconstruction requires a unique successful
Hosted receipt for that purchase after termination, within the invoice period
and no later than the export. Review `reactivations` for the termination and
receipt timestamps. The previous subscription is disabled. The new one keeps
the original invoice dates. An initiation alone cannot establish reactivation.

If Hosted has no termination event, reconstruction uses the timestamp of
the first applied export showing the termination. Later exports reuse
that cutoff while the billing remains terminated. A recorded termination
event takes precedence when it becomes available.

The original recurring authorization can differ from the latest purchase.
Payment creation times determine whether the authorization predates a
renewal and which payment is reported as `latest_payment`. A prepaid
authorization can cover a later invoice period than its renewals.
Every processed payment, including the authorization, must still have
a purchased period unless explicitly excluded below. Review `missing_period`
before applying. A cancelled authorization grants no renewal rights and
leaves the purchased end unchanged.

Hosted invoice dates include both endpoints in the exported time zone. The
website stores the start at local midnight and the exclusive end at local
midnight on the following calendar date, converted to UTC. The final day
can last 23 or 25 hours. Hosted's local payment check considers invoice
ends even before a future purchase starts. The website reports that purchase
as scheduled. The stored paid flag can include grace. Neither grace nor
administrative expiry and removal dates extend purchased coverage.

Each service commits independently after the command locks and rechecks
its evidence. A failed service rolls back without undoing successful ones.
`created` and `updated` describe committed changes. Verification requires
`synchronized` for eligible billings and recalculates the effective entitlement
without publishing. Imported subscriptions stay outside operational queries,
including ordinary entitlement reconciliation, customer listings, checkout,
CRM renewal documents, charges and notifications. Independently managed
matches retain their existing behavior. Invoice and CRM income categorization
can read historical links without making them available for renewal.

### Unpaid checkouts and manual invoices

Review `ignored_checkouts` in the private report. A manual checkout logged
only as `payment_initiated` can be unpaid or removed. A missing payment must
be at least as old as the website's abandoned checkout retention period
(currently 90 days). A live attempt must still be new or pending, without
invoice, recurring, notification or settlement evidence. These entries are
informational during verification. They grant no coverage. If a payment
settles, export again. Receipt references, pending recurring charges and
unresolved settlements still need reconciliation.

An otherwise eligible checkout in `PAYMENT_LEGACY_PAYMENT_IDS` appears as
`unpaid_legacy_checkout`. The exception controls checkout access. It does
not establish a purchase. Reconstruction leaves the exception in place and
keeps the normal cleanup protections. For blocked attempts, inspect
`outstanding_attempts` for the payment state, invoice number, legacy access,
initiation evidence, ownership or timing blocker, other protections and
settlement hold. A pending transfer or card checkout can still settle.
Refresh the export before retrying.

For an empty, unpaid, terminated billing with no customer or payment
references, reconstruction checks old pending FIO bank transfers against
the historical pro forma archive. The existing cleanup checks require
a transfer at least two years old, a matching customer or verified CRM
merge, no current invoice, and no transaction or partial payment marker.
A confirmed unpaid attempt appears as `unpaid_historical_transfer` and the
billing can be deferred. The command never cancels the payment. Missing
archives, a conflicting payer or a payment marker keep the attempt blocked.
Review `archive_status` on the outstanding attempt.

A historical bank invoice can establish coverage without a Payment. For
an open financial document, require a unique Hosted invoice reference,
the same customer and a final invoice without a linked checkout. Review
`manual_invoices` for the matched documents. The purchased plan must be
independently identifiable. The importer leaves the financial document
unchanged and creates no payment. Review `documents` on outstanding findings
and `payment_details` on missing periods and competing invoice matches.

### Expired commercial history on non-commercial services

For Libre and internal Unlimited services, the synchronized snapshot records
the current plan. The importer preserves commercial purchases through their
original expiry dates. The report and stored evidence include
`noncommercial` with the current plan and the recorded change time, when
known. A remaining Hosted recurring pointer is historical evidence only.
Verification requires an expired or terminated commercial entitlement.
`commercial_coverage_remaining` means a paid period extends beyond the export.
Check the transition and export again after coverage ends.

### Review invoice corrections

Use a private JSON array for `--invoice-approvals approved-invoices.json`.
Include the same file on the dry run and application. It can accompany
both plan and discount approvals. For example, this correction records
two monthly periods billed together.

```json
[
  {
    "billing": 42, "service": 17, "customer": 9, "invoice": 123,
    "start": "2017-01-01", "end": "2017-02-28",
    "amount": "198.00", "currency": "EUR",
    "payment": "00000000-0000-4000-8000-000000000001",
    "plan": "advanced", "period": "m"
  }
]
```

Copy the exact invoice dates, amount as a decimal string, currency and
payment UUID from the export. Use `null` for an absent payment reference.
Use `m` or `y` for the reviewed package cadence. Dates still determine the
full purchased interval. No currency conversion or price inference occurs.

Three mutually exclusive corrections can address known discrepancies.
`replaces_description` names the original plan slug from the payment
description when there is no recorded plan ID. `replaces_plan_id` identifies
stale payment metadata and requires the paid financial invoice package
to confirm the approved tier and cadence. Use `inherited_plan_id` for a
renewal that may have inherited the original payment's plan ID. When that ID
is present, the payment description must confirm the approved plan. Conflicts
with independent plan events or invoiced packages still block reconstruction.
Ordinary approvals cannot override recorded plans. Review `invoice_approvals`
in the report. Once saved they are reused without the file. Changed evidence
or a conflicting replacement requires another review.

### Review duplicate imports and historical reversals

Use `--payment-approvals approved-payments.json` on the dry run and application.
The private JSON array accepts one reviewed exception per billing. The
`invoice` field here is the financial invoice number. The positive payment
UUID and amount must match the shared database.

```json
[
  {
    "billing": 42, "service": 17, "customer": 9,
    "payment": "00000000-0000-4000-8000-000000000001",
    "invoice": "1025000001", "amount": "70.00", "currency": "EUR",
    "reason": "refund", "reversal_invoice": "1025000002"
  }
]
```

For `refund` or `chargeback`, supply the reviewed follow-up invoice number.
Each number must identify a unique processed payment. The later payment
must reverse the full EUR amount for the same customer. This supports
standalone invoices issued before credit notes. Neither payment can be
linked to a purchased Hosted period or used as a recurring source.

For `duplicate`, omit `reversal_invoice` and supply the numeric `hosted_invoice`
ID, `duplicate_payment` UUID and `duplicate_amount` decimal string. Both
payments must be imports with the same invoice number. The Hosted invoice
must explicitly identify the retained payment. Only the reviewed extra
import is excluded.

Review `payment_exclusions` before applying. Excluded payments remain subject
to ownership and duplicate-claim checks. A null service tag is treated as
absent. The command saves the approval and resolved identifiers for reruns
and verification. Investigate `payment_approval_conflict` against the original
documents. Never edit financial records to make an approval match.

### Preserve reviewed payments without adding coverage

Some old charges have no corresponding Hosted invoice. Do not derive a
purchase interval from the transaction date, amount or recurring cadence.
Use the same private `--payment-approvals` file. For each reviewed billing,
copy `billing`, `service` and `customer` from the report. Copy the complete
`payment_details` objects for the reviewed charges into a `history` array.
Keep the numeric currency code (0 for EUR), exact timestamps and UUIDs.
Choose one `reason` per billing.

- `historical_payment` requires a numeric `hosted_invoice` identifying an
  existing payment-backed period containing the charge. The command adds
  the reviewed charges to that subscription's past payments. They cannot
  establish a plan, extend coverage, become the latest purchase or authorize
  renewal. An invoice number alone cannot identify the payer.
- `historical_only` records a terminated, unpaid billing with no surviving
  Hosted invoice periods.
- `dedicated_migration` records a reviewed transfer to dedicated hosting
  where no shared hosting was used. The existing dedicated service and its
  subscriptions remain untouched.

For a confirmed group of duplicate renewals, use `historical_payment` and
anchor the group to the Hosted invoice that retained the coverage, even
when the original payment arrived before that period. List the original
charge first in `history`, then the unmatched duplicates. Add a
`duplicate_group` object with the original financial invoice number in
`original`, the ordered duplicate numbers in `duplicates` (retained invoice
last), and the retained payment UUID in `payment`. All charges must have
the same amount, currency and recurring parent. Only the retained invoice
contributes a period.

For the two classifications without coverage, omit `hosted_invoice` and
include every processed payment. The billing must be terminated and unpaid
with no Hosted invoices or recurring pointer. Application stores the
classification and evidence in `HostedReconstruction` without creating a
subscription. Verification expects an empty subscription list and a
`missing` shared entitlement. Changed evidence, new unmatched charges or
a conflicting subscription require review. Keep the original export and
approvals for audit and use a fresh export on reruns.

### Approve historical plans for specific invoices

For exceptions, prepare a private JSON file with one entry per reviewed
billing. Use website service and customer IDs from the dry run and the
exact Hosted invoice IDs from the inventory. For example:

```json
[
  {"billing": 42, "service": 17, "customer": 9, "plan": "medium", "invoices": [123, 124]},
  {"billing": 43, "service": 18, "customer": 10, "plan": "enterprise", "invoices": [125], "historical_plan_id": 99}
]
```

Only include `historical_plan_id` when you have identified a retired ID
missing from the inventory's plan mapping. The approval fills gaps only
on the listed purchases. For example, an approval for Medium preserves a
documented earlier Basic purchase on the same billing. Approvals cannot
bypass ownership, package, invoice period or recurring payment checks.

Add `--plan-approvals approved-plans.json` to the dry run and `--apply`.
It can be combined with `--discount-approvals`. Check each `plan_approval`
and its resulting purchases before applying. Keep both files private.
Verification and reruns reuse stored decisions without either file.
If `plan_approval_conflict` occurs, compare the approval with the latest
inventory, service ownership and payment metadata. Correct the input or
investigate the saved history before retrying.

### Record reviewed discounts for transfer

After reviewing the original amounts, all customer services and the intended
future price, record approved 50% discounts in a separate private JSON file.
Use the latest purchased plan slug and current website customer discount
percentage. Include one entry per approved billing. For example, a customer
with a regular package may already have the intended 50% discount.

```json
[
  {"billing": 42, "service": 17, "customer": 9, "plan": "basic-for-non-profit", "current_percent": 0, "percent": 50},
  {"billing": 43, "service": 18, "customer": 10, "plan": "2-5m", "current_percent": 50, "percent": 50}
]
```

Add `--discount-approvals approved-discounts.json` to the dry run and
`--apply`. The usual billing and service selectors still control which rows
are processed. Check that each intended approval appears under `discount`
in the report. Application saves the approval in reconstruction evidence.
Subsequent verification and reruns reuse it without the file.

`retain` preserves an existing 50% discount. `apply_at_transfer` records a
50% discount that an operator must resolve before activation. Neither
action changes live pricing, payments or invoices. Check the recorded
approvals before transferring authority. Mixed history and price differences
remain visible in the report. When retaining an existing 50% discount,
`inactive_services` lists other terminated Hosted services without active
coverage or outstanding obligations. Other additional services, unrelated
subscriptions and changed approval details require review of
`discount_approval_conflict`.

### Findings and recovery

- `deferred` covers billings without commercial history. `historical_migration` preserves
  completed Dedicated and Support migrations. Investigate any reactivation.
- `effective_plan_mismatch` means Hosted already enforces a different plan
  from the reconstructed entitlement. Check prepaid upgrades without a
  reliable receipt, downgrades and conflicting plan changes. The command
  keeps purchased dates and saves verified history. Compare both plans and the transition time. Recheck
  with a fresh export after the transition or after correcting Hosted.
- `commercial_trial` can indicate temporary access after purchased coverage
  expired. With a matching last plan, a documented later trial expiry and
  no Hosted recurring pointer, the command saves the expired purchases.
  Compare `commercial_trial.purchased_until` and `commercial_trial.expires`.
  Only Hosted grants the extension. The finding keeps the exit status
  nonzero even after a successful write. Other commercial trials remain
  blocked before writing. After Hosted records a payment or ends the trial,
  export again, rerun reconstruction and verify before transferring authority.
- `pending_cancellation` identifies an inactivity cancellation that Hosted
  still controls. Check the notice, planned disablement and overdue flag.
  Wait for Hosted to clear or complete it and export again. Both this and
  `effective_plan_mismatch` cause a nonzero exit even for a synchronized
  record. Do not transfer authority while either finding remains.
- `merged` identifies an emptied source billing. Only documented Hosted
  transfers to the destination can explain old billing tags. A CRM merge
  alone cannot establish a billing transfer. Automatic termination ends a
  subscription like explicit termination.
- For `stale_inventory`, missing associations or changed snapshots, synchronize
  the billing on Hosted, wait for acknowledgement and export again. Continue
  doing this after new purchases and cancellations. The website can detect
  changes in shared records and received snapshots. A Hosted-only change
  invisible to both requires a new export.
- For payment or recurring conflicts, reconcile the listed payment UUIDs,
  payer, invoice references, receipt events and repeat chain. Resolve open
  provider attempts on the authoritative system. Never restore a cancelled
  authorization or move invoices to force a match.
- For missing packages, run `sync_packages` and check historical plan IDs.
  Resolve ambiguous, overlapping or missing invoice periods against Hosted
  records. A receipt by itself cannot establish dates. Manual invoices need
  independent plan evidence. For `conflicting_period`, compare `start` and
  `end` with `expected_ends` for monthly (`m`) and yearly (`y`) purchases.
  Each pair lists the current and historical inclusive end dates. Hosted
  originally ended a purchase exactly one calendar month or year after its
  start. In February 2019 it began subtracting one day. Reconstruction
  preserves the recorded final day in both cases. Without an explicit
  invoice approval, adjusted invoices covering
  2–11 whole calendar months must adjoin another purchased invoice and
  have a processed payment. The payment or its receipt must establish a
  single monthly or yearly package period. Only the package uses that
  period. The original invoice dates determine coverage. Fractional months,
  conflicting metadata, negative amounts and overlaps still require review.
- `discount_review` permits saving verified coverage but exits nonzero. Check
  the customer-wide discount, mixed services and rounding against original
  prices before any later billing transfer. This command never changes
  discounts or payment amounts.
- For `existing_subscription_conflict` or `changed_history`, compare the
  service, payment links and stored reconstruction evidence with the prior
  report and manual edits. Preserve the evidence and resolve the discrepancy
  explicitly. There is no force-overwrite option.

#### Reviewing merged customers

For documented Hosted billing merges, reconstruction can recognize an
exported customer ID that CRM has since retired. It requires a unique CRM
merge interaction with that deleted ID on the customer owning the final
website service. Earlier interactions move to the survivor during later
merges. Services, payments and linked invoices must already belong to
that customer. The command records the old customer, survivor, billing
and interaction IDs under `crm_merges` for review. It never merges
customers or moves records.

Repeated transfers between the same two billing IDs count once.
Different targets for the same source still require review. A terminated
source can retain rejection events when every reference comes only from
those events and the shared payments database confirms failed attempts
for the surviving customer. Missing attempts, unresolved settlements or
open invoices block the transfer. Rejected attempts grant no coverage.

Inspect the `reason` on each `merge_conflict` before retrying.

- `missing_merge_identifiers` or `invalid_merge_chain` requires checking
  the Hosted merge event IDs and the ordered billing transfers.
- `source_has_remaining_history` means the source still has payment or
  invoice evidence, its own merge history or a reconstruction record.
- `customer_mismatch` means the association could not be verified. Check
  the current service owners, exported customer IDs and CRM merge details.
- `ambiguous_customer_merge` lists competing CRM interactions for one
  retired ID. Check those records before relying on the transfer.
- `merge_after_export` means CRM has newer merge activity for the survivor.
  Synchronize Hosted and regenerate the full inventory.

After correction, repeat dry run, apply and verification with a fresh export.
Unchanged records require no writes. After an interrupted run, rerun the
same procedure for the remaining services. Do not delete payment history,
remove provenance or roll back the schema to retry a billing.

## Website-managed Hosted entitlements

Publication is independent of incoming snapshots. It starts disabled, including
after migrations and subscription reconstruction. The website sends a complete
entitlement only for a positive Hosted billing ID paired with the currently
authorized website service.

### Production rollout blocker

**Use test billings only.** The first accepted entitlement switches Hosted to
external payment mode. Hosted then blocks checkout and automatic renewals.
Step 06 enables manual checkout only for explicitly activated pairs.
Website automatic renewal still skips these subscriptions. Production
conversion must wait for recurring billing and cancellation migration in step 07.

Keep the defaults in production. Hosted has `PAYMENT_ENTITLEMENT_ENABLED=False`.
The website has `HOSTED_ENTITLEMENTS_ENABLED=False` and an empty
`HOSTED_ENTITLEMENTS_ALLOWLIST`.

### Test activation and pause

This procedure tests entitlement delivery alone. For step 06, **reserve and
activate before enabling publication**. Already transferred test pairs cannot
use the local reconstruction procedure. Use a fresh test workspace.

1. Apply website migrations, deploy the Hosted receiver and configure the same
   `PAYMENT_SECRET` on both systems. Enable `PAYMENT_ENTITLEMENT_ENABLED` on
   the Hosted test instance before the first delivery. Keep website publication
   disabled during review.

2. Run `./manage.py reconcile_hosted_entitlements --dry-run --billing 42`.
   Confirm the service, workspace identity, subscription, plan and paid dates
   against the purchase records. Verify that the workspace still exists.
   Older linked deletion snapshots did not retain a deletion marker. Resolve
   missing records and future changes predating this migration before activation.
   Review outstanding purchases, quotes, invoices and pending payments.

3. For a test billing, configure the website to use the test receiver.
   Each tuple contains the website service ID followed by the Hosted billing ID.

   ```python
   HOSTED_ENTITLEMENTS_API = "https://hosted.example.org/hosted/api/entitlements/"
   HOSTED_ENTITLEMENTS_ENABLED = True
   HOSTED_ENTITLEMENTS_ALLOWLIST = {(123, 42)}
   ```

4. Run `./manage.py reconcile_hosted_entitlements --service 123`. Confirm the
   acknowledged revision and the applied entitlement on Hosted before adding
   more test pairs. Hosted binds each billing to the first accepted service ID.
   Coordinate any reassignment with Hosted before authorizing a new pair.

5. Schedule `./manage.py reconcile_hosted_entitlements --pending-only` every
   minute and `./manage.py reconcile_hosted_entitlements` every five minutes.
   Monitor exit codes and command output. The full scan detects expiry and
   scheduled transitions even when no record has been saved.

To pause publication, remove a pair or set `HOSTED_ENTITLEMENTS_ENABLED = False`.
The allowlist defaults to an empty set. All live commands honor both controls.
Pausing preserves revision history and the last entitlement delivered to Hosted.
It cannot recall an in-flight request. Coordinate any reversal of billing
authority with Hosted. Checkout, recurring charges, payment routing and payer
association continue to follow their existing rules.

### Effective entitlement

The website selects the single enabled, unexpired shared hosting subscription.
With no active subscription it follows the source of the last desired
entitlement, or the latest expiration for an initial publication. If the
source disappears, inactive historical rows cannot revoke access. A new
active subscription can replace the missing source.
Multiple active subscriptions always require review. Tied latest historical
expirations require review when selecting an initial source without an active
subscription. Once a source is established, its own expiration or termination
takes precedence over other inactive rows. Dedicated packages, reported usage, administrator changes, incoming
payment status and cached limits do not determine the entitlement.

For a new purchase or a fresh settlement after termination, the website
records the purchased start time. Before that instant reconciliation reports
`scheduled` and grants no early access. An existing active subscription still
applies. A pending termination for the same subscription keeps its retry
schedule. If delivery failed, both live and dry runs report the failure.
After correcting the cause, use `--retry-failed` to deliver the original
termination at its existing revision. The first full reconciliation at or
after the start activates the purchase. Existing subscriptions with no
recorded start retain their previous behavior.

An enabled subscription becomes `expired` at its purchased expiration. Hosted
applies grace independently. Clearing automatic renewal preserves paid access.
Disabling the service subscription in CRM or admin (`enabled=False`) explicitly
terminates it, even with paid time remaining. Re-enabling it restores the
purchased schedule. A fresh settlement after termination starts a new period.

When settlement changes the package for a future period, the website retains
the previous package and exact paid period end until that boundary. Same-plan
renewals extend the period. Shortening the expiry retains the package covering
the corrected end and removes later periods. Commercial upgrades are blocked
until activation and any deferred package changes have taken effect. Direct
administrative package edits take effect immediately. These records are maintained even while publication is off.

### Outgoing API

POST a form field named `payload` to `HOSTED_ENTITLEMENTS_API`. Sign the
following object afresh immediately before every attempt using Django
`signing.dumps(snapshot, key=PAYMENT_SECRET, salt="weblate.hosted.entitlement")`.

```json
{
  "version": 1,
  "billing": 42,
  "service": 123,
  "subscription": 456,
  "revision": 17,
  "plan": "40k",
  "state": "active",
  "paid_until": "2027-01-15T00:00:00Z"
}
```

The service and subscription IDs are website primary keys. The plan is the
canonical slug from `package_to_hosted_plan()`, independent of discounts and
payment frequency. Send the purchased UTC end timestamp for `active` and
`expired`, and JSON `null` for `terminated`. Revisions start at 1 per billing,
increase only on changes to the complete entitlement and continue across
subscription replacements. Newer snapshots supersede undelivered revisions.

Hosted returns HTTP 200 with matching integer identities and revision.

```json
{"billing": 42, "service": 123, "revision": 17, "status": "applied"}
```

An identical replay may return `unchanged`. A delayed response cannot
acknowledge a newer revision or a different delivery lease. A local change
during delivery queues the new revision behind the in-flight attempt. A
conflict from that attempt blocks the billing, including the queued change.

### Reconciliation and diagnostics

Use `--service ID` or `--billing ID` to narrow the command. The default batch
size is 100 services. Set `--batch-size N` to change it. Dry runs inspect
inactive pairs too, without writing records or contacting Hosted.

Committed changes queue work in `HostedEntitlementPublication`. Inspect the
desired snapshot, revision, acknowledged revision and time, status, attempts,
next attempt, lease expiry and diagnostic by billing ID. The worker releases
database locks before sending. A crashed worker's lease expires after three
minutes.

- `missing` skips services awaiting reconstruction. `ambiguous` and `unmapped`
  require subscription or package review. These conditions suspend pending
  deliveries without revoking access. Accepted workspace deletions leave a
  billing tombstone and suppress delivery.
- `retry` indicates a network error, HTTP 408, 429 or server error. The worker
  retries the same revision after 1, 5, 15, 60 and 240 minutes. After exhaustion,
  other HTTP failures or invalid acknowledgements, correct the cause and run
  `./manage.py reconcile_hosted_entitlements --billing 42 --retry-failed`.
- `free_plan` means Hosted rejected a free plan for a commercial entitlement.
  Check the package mapping and the target Hosted plan before retrying.
- Use `--resend` to replay an acknowledged snapshot at the same revision.
  It does not bypass backoff or resolve conflicts.
- `conflict` blocks publication for a stale revision (`stale_revision`), a
  different payload at the same revision (`revision_conflict`), a changed
  website service ID (`service_conflict`) or a replay that finds the billing
  no longer matches the accepted entitlement (`entitlement_drift`). For drift,
  check the Hosted plan, payment mode, paid end and termination state against
  the accepted snapshot. Live and dry-run reconciliation
  continue to report the conflict even if the source subscription disappears.
  Pause the pair and compare both systems' billing identity, accepted revision
  and payload with the website record. Resolve the discrepancy with Hosted
  before manually clearing the block. Never delete publication history or
  advance a local revision to overwrite unexplained remote state.

The command finishes processing other services and exits nonzero for
ambiguous or unmapped subscriptions, conflicts and delivery failures,
including scheduled retries.

## Website checkout and manual subscriptions (step 06)

**Test workspaces only.** Deploy the migration and website code with
`HOSTED_CHECKOUT_ENABLED = False` and `HOSTED_CHECKOUT_ALLOWLIST = set()`.
These settings are independent of publication. No migration activates a
service. Customer origin alone never authorizes checkout.

### Required Hosted integration

Deploy [WeblateOrg/weblate#23769](https://github.com/WeblateOrg/weblate/pull/23769)
before [WeblateOrg/hosted#2043](https://github.com/WeblateOrg/hosted/pull/2043).
Verify that Weblate core exposes `weblate.billing.models.BILLING_POLICY_VERSION = 1`.
Configure the following setting on every Hosted web, scheduler and worker
process, apply the Hosted integrations migrations and drain older workers.

```python
BILLING_POLICY = "wlhosted.integrations.authority"
```

Reservation fails with `core_policy_required` without this interface and
provider. The policy must guard local commercial writes, reminders and
recurring authorization changes under the billing lock. Verify that invoice
access, trial and Libre cleanup, paid expiry and removal checks still run.

Apply website migrations through `0068_hosted_release_outcome` and update all
website workers before reserving a workspace or starting releases. Existing
release receipts become `released` decisions. Keep signed synchronization
enabled during a checkout pause. Once recovery has recorded invalidations,
rolling back the migration would erase that evidence. Keep Hosted
`PAYMENT_WEBSITE_CHECKOUT_ENABLED = False` in production. On staging configure
`PAYMENT_WEBSITE_URL` and the separate legacy `PAYMENT_REDIRECT_URL` for the
sandbox. Enable `PAYMENT_SNAPSHOT_ENABLED`, `PAYMENT_ENTITLEMENT_ENABLED` and
`PAYMENT_WEBSITE_CHECKOUT_ENABLED` there. The global `PAYMENT_CHECKOUT_PAUSED`
switch remains independent.

- Reserve an individual billing for the website service ID returned by
  `/api/hosted/`. For a deferred workspace, synchronously register the complete
  snapshot first. Lock the billing when reserving and when checking for a
  local purchase, plan change, repeat or payment settlement. Persist the
  reservation across restarts. Stop local checkout and repeats, including
  queued work, and hold late legacy payments for reconciliation. Leave
  `payment_mode`, trial dates, Libre access and paid coverage unchanged.
- Include `"website_checkout_service": 123` in every signed snapshot while
  reserved. Use a positive JSON integer, the website service primary key.
  Omit the field when unreserved. A different ID or missing reservation
  cannot authorize a first purchase. After activation retain the reservation
  until the first entitlement is applied and external mode is durable. Verify
  the reserved service ID against the incoming entitlement under the
  billing lock. Send a newer full snapshot immediately after applying it.
  The existing version 1 entitlement request and response remain unchanged.
- Exclude payments with `extra["hosted_checkout"] is True` from Hosted's
  origin-based accepted and rejected payment jobs, browser returns, direct
  settlement, payment evidence and version 3 outstanding inventory. Do not
  add them to Hosted billing payment lists or recurring pointers. Reject
  conflicting routing markers for manual review.
- Link authorized billing administrators to
  `https://weblate.org/en/subscription/hosted/42/` (replace the locale and
  billing ID). Use the configured website host in tests. Show a paused
  state during transition. Never route external billings to local checkout.
  The website requires sign-in and current customer ownership. GET is
  read-only. Actions use CSRF-protected website forms.

### Activate a test workspace

1. Deploy all website workers and apply migrations. Run `./manage.py sync_packages`.
   Enable the test Hosted receiver and configure the shared secret and
   `HOSTED_ENTITLEMENTS_API`. Leave the target pair out of both website
   allowlists. Confirm the workspace exists and compare its UUID, service,
   billing, customer and owners. Disable pre-cutover compatibility.

2. Reserve the billing on Hosted, synchronize it and wait for acknowledgement.
   Verify the signed reservation on the website. Drain previous obligations,
   review open quotes and reconcile pending payments and unpaid invoices.
   Export a fresh, trusted, complete version 1 subscription inventory while
   local billing is locked. Use the private export procedure in step 05b.

3. For commercial history, run step 05b apply and verify. Require
   `synchronized` with no blocking findings. Check periods, recurring source,
   effective tier, previous transfers and discounts. For an unpaid trial,
   Libre or eligible terminated workspace, require verified empty commercial
   history. Do not create a placeholder subscription or publish a free plan.

4. Preview the transition and repeat with `--apply` after reviewing the result.

   ```sh
   ./manage.py activate_hosted_checkout --service 123 --billing 42 \
     --hosted-inventory hosted-subscriptions.json --reason "Step 06 sandbox"
   ./manage.py activate_hosted_checkout --service 123 --billing 42 \
     --hosted-inventory hosted-subscriptions.json --reason "Step 06 sandbox" --apply
   ```

   Use `--format=json` for private machine-readable output. Expect
   `would_activate`, then `activated`. Repeating a completed activation returns
   `already_activated`. `HostedCheckoutActivation` records the service, billing,
   customer and workspace IDs, activation time and reason. Its evidence includes
   the inventory generation and snapshot timestamps, subscription IDs, plan,
   state, first-purchase flag, entitlement and discount results. Keep the
   original inventory export privately for audit. The website does not store
   the full export.
   Verified subscriptions become operational in place. Reconstruction
   evidence remains frozen, including the original recurring authorization.
   A failed activation rolls back. Other imports remain isolated.

5. Enable publication for the exact pair and run the existing entitlement
   workers. For commercial history, reconcile and confirm the acknowledged
   revision, matching current plan and incoming external snapshot. With no
   subscription, `missing` is expected until the first purchase settles.

   ```python
   HOSTED_ENTITLEMENTS_ENABLED = True
   HOSTED_ENTITLEMENTS_ALLOWLIST = {(123, 42)}
   HOSTED_CHECKOUT_ENABLED = True
   HOSTED_CHECKOUT_ALLOWLIST = {(123, 42)}
   ```

   Enable the checkout settings last. A local unreserved billing keeps
   Hosted checkout. A reserved, verified unpaid workspace can purchase
   without a prior entitlement. Only a paid entitlement changes its mode.
   Incomplete transfers, missing associations, conflicts, deleted workspaces
   and paused external pairs have no checkout fallback.

6. Test monthly and yearly purchases, renewal, an upgrade, a scheduled
   downgrade and invoice payment. Compare invoice items, the subscription
   start and exclusive expiration, future package boundaries, publication
   revision and Hosted limits. Verify customer access and invoice downloads
   after a pause. Confirm no repeat, expiry email or CRM follow-up was created.

### Correct a discount before activation

Activation never writes customer discounts. `apply_at_transfer` blocks the
command. Review every service on the customer and correct the discount
manually only if it applies to the whole customer. For a saved approval,
supply a replacement step 05b approval with only `current_percent` changed
from 0 to 50. Export again, rerun reconstruction with `--discount-approvals`
and `--apply`, then verify without the approval file. Require `retain`.
The original is retained as `previous_discount_approval`. A changed payer,
plan, service or unrelated subscription requires separate review. Never edit
historical payments or prices to make a review pass.

### Unpaid reservations and expiration

Keep sending the signed reservation when a trial or Libre workspace expires.
An active Libre workspace (`libre` or `libre-2-5m`) can enter a cleanup
trial and then become `terminated`. Both this sequence and direct expiry
on the same plan preserve first-purchase eligibility, including drafts
and pending transfers. A workspace
activated while terminated can also purchase while it remains terminated.
The original activation evidence stays unchanged. Repeating activation
does not refresh that evidence.

Verify the workspace, customer, service, billing and reservation still match,
payment mode is local and there is no new commercial history or competing
obligation. A changed plan, missing reservation or deleted workspace blocks
checkout. Investigate the discrepancy before collecting payment.

### Historical billing aliases

A legacy payment tagged `"042"` identifies billing 42 even without a
service or invoice link. Leading zeroes and Unicode decimal digits can
also identify a verified merge source. Such tags block activation,
checkout and release in every payment state. Investigate the original
payment and its repeat history. Preserve the tag and keep the reservation
locked during reconciliation. Recovery can still revoke administrators.

Service listings, checkout pages and payment and invoice previews show
advisory availability. They skip the shared payment alias scan, so an
action can still appear after an alias has been written. The website
checks the destination and verified merge sources on submission, including
changes without a charge, and checks again at payment creation, initiation
and settlement. An alias discovered at settlement leaves the accepted
payment for review without granting coverage. Activation and both release
checks also scan for aliases.

Both systems check the shared payments database for unusual tags using
the same candidate predicate. Either system can write a new tag, so never
cache a negative result across financial operations. The scan can slow
checkout submissions. Before adding an index, measure execution
time and buffers read on a production-sized staging copy with representative
payment metadata. No schema change is required for alias detection.

### Release an abandoned reservation before activation

Remove the pair from both website allowlists on every worker. Check that
there is no activation, attempted publication, payment initiation, unresolved
receipt, pending payment, open quote or unpaid invoice. Compare the workspace
UUID, billing, service, customer and acknowledged reservation timestamp.
An activated workspace cannot use this procedure, even during a pause.

Run on Hosted. The preview checks Hosted evidence only.

```sh
weblate hosted_checkout release --billing 42 --service 123 --reason "Sandbox abandoned"
weblate hosted_checkout release --billing 42 --service 123 --reason "Sandbox abandoned" --apply
weblate hosted_checkout status --billing 42 --format=json
```

Both requests use the signed `POST /api/hosted/` snapshot endpoint and
`weblate.hosted` salt. Hosted sends `check_checkout_release` with `billing`,
`service_id`, `customer_id`, `workspace_id` and `reserved_at`. Only HTTP 200
with `{"can_release": true, "release_recovery": 1}` allows Hosted to persist
a pending release. The version is an integer. If it is absent, upgrade
the website before starting a release.
Hosted then sends `release_checkout` with the same fields, a persistent
UUID `release_id` and a newer complete local `snapshot` omitting
`website_checkout_service`. The website rechecks eligibility under lock
and commits the snapshot and `HostedCheckoutRelease` receipt together.

For a merged billing, select the final destination. Hosted verifies the
merge chain from its structured events. The website accepts source IDs
only from Step 05 `merged_billings` for the same service, destination,
workspace and customer. Run reconstruction and verification again if
subscriptions, payments or customer merge evidence have changed. Check
open obligations on every source, including any remaining linked website
service. Keep the original payment tags intact.

The website retains payment IDs from the signed reservation snapshot for
preflight. For older reservations without this evidence, synchronize a
fresh reserved snapshot and confirm its acknowledgement before release.
The website also checks reconstructed purchases and repeat-payment
families. A website service, subscription or invoice link alone cannot
establish Hosted ownership of an untagged processed payment.

With [Hosted #2043 at 70f1fd24](https://github.com/WeblateOrg/hosted/blob/70f1fd24/README.rst),
preflight cannot see changes that Hosted
has not synchronized. Hosted must recheck the chain and obligations before
marking release pending and before unlocking. The website also checks the
final snapshot's payment references, including on pending release retries.
Test a named workspace with billing 40 merged into 41 and then 42.
Confirm that an outstanding payment on 41 blocks release, reconcile it,
then repeat preflight and release with a fresh UUID. Replay the final
request and verify a single successful receipt and the unchanged tag on 40.

Require HTTP 200 with `released: true`, the matching release UUID, billing,
service and customer IDs and the exact accepted `snapshot_at`. Hosted must
revalidate this acknowledgement before unlocking. Verify `release_pending`
is false, the timestamps agree, both systems show local authority and the
administrator list is current.

### Recover a pending release

After a timeout, lost acknowledgement or HTTP conflict, keep the Hosted
reservation locked. Check `release_pending`, `release_id` and `release_outcome`
against the website decision and the original reservation identity.
Run these commands on Hosted. Preview checks local state only. Applying
recovery can permanently invalidate a release that has not committed.

```sh
weblate hosted_checkout status --billing 42 --format json
weblate hosted_checkout recover --billing 42 --service 123 --reason "Verify abandoned checkout" --format json
weblate hosted_checkout recover --billing 42 --service 123 --reason "Verify abandoned checkout" --format json --apply
```

Hosted sends `resolve_checkout_release` on the same signed endpoint after a
final release conflict or during pending synchronization. Use the original
`reserved_at` and `release_id` and a complete local snapshot newer than the
reservation. Unlike final release, the snapshot retains
`website_checkout_service` equal to the service ID. HTTP 200 returns exactly
`billing`, `service_id`, `customer_id`, `workspace_id`, `reserved_at`,
`release_id`, the accepted `snapshot_at`, `outcome` and boolean `invalidated`.

The website commits the decision and workspace update together. It can
replace administrators during financial holds. Identical retries produce
no duplicate reports. A newer snapshot can update the same decision while
the generation remains current. A conflicting payload at the same timestamp
or a superseded generation fails closed.

| Website outcome | Invalidated | Operator action |
| --- | --- | --- |
| `released` | `false` | Verify the website marker is absent. Hosted rechecks finances before unlocking. If `release_outcome` is `confirmed`, reconcile the hold and repeat recovery with the same UUID. |
| `rejected` | `true` | Verify Hosted cleared only the pending intent and retained the reservation. Fix the blocker before starting a new preflight and release with a fresh UUID. |
| `activated` or `published` | `true` | Keep local checkout disabled and the marker in place. Check website activation and publication records and reconcile entitlement delivery. |

A matching publication takes precedence over activation when both exist.
Only an accepted entitlement transfers Hosted authority. On the website run
`./manage.py reconcile_hosted_entitlements --dry-run --billing 42` and
inspect failures before retrying with `--billing 42 --retry-failed`.

If the outcome remains unknown, keep checkout paused. HTTP 400 indicates
a malformed or invalidly signed request. On HTTP 409 compare identities,
timestamps, generation and authority records. Restore connectivity and
retry recovery. Neither a conflict nor a missing receipt proves rejection.
Never delete decisions, manually clear UUIDs or edit payment tags.

For a revocation test remove a Hosted administrator during recovery and
run `weblate sync_hosted_billings 42`. Verify the acknowledged timestamp,
workspace administrators and removal of access derived from this workspace.
Check independent grants separately. For deletion verify the empty
administrator list and website tombstone. Hosted retains its lock and
must never resume checkout for a deleted workspace.

### Payment ownership, recovery and pause

Website invoices and their payments carry `hosted_checkout: true`,
`hosted_billing`, `service`, the target package, purchased dates and the
subscription state used for pricing. They retain the ordinary website
`subscription` (package name or subscription ID) or `subscription_upgrade`
and `package` keys. They have no `billing` key and no recurring instruction.
The presence of `Payment.extra["billing"]` continues to route legacy payments
to Hosted. Keep using the step 03b reconciliation procedure for those.

Run `./manage.py process_payments` and both entitlement reconciliation jobs.
A pending payment grants nothing. The owner can cancel an unstarted draft
or resume the existing payment. A successful settlement commits once,
then queues publication. A receiver outage cannot undo that settlement.
Inspect the publication and use the retry procedure above. Do not create
another payment because delivery failed.

If coverage expires or a prepaid plan changes while a renewal is in flight,
the current entitlement may still be awaiting publication, acknowledgement
or an updated Hosted snapshot. A matching accepted payment retains
`details["hosted_checkout_retry"] = "entitlement_sync"`. It grants no new
coverage while waiting. The website schedules reconciliation after commit
and `process_payments` retries settlement automatically.

Check the publication revision, acknowledgement and signed workspace
snapshot. Allow normal delivery retries to run. For a failed publication,
correct the cause and use the existing `--retry-failed` procedure. Once the
states agree, verify that the next `process_payments` run clears the retry
marker and processes the original payment once. Settlement queues entitlement
reconciliation after commit. Separately verify that `reconcile_hosted_entitlements`
delivers the purchased dates and that Hosted acknowledges the current revision.
Keep the original invoice and payment intact throughout recovery.

For late or inconsistent receipts, inspect accepted payments with
`details["hosted_checkout_review"]` and compare the payment, original and
final invoices, provider reference, service, authority and purchased periods.
The worker skips held payments. After an operator resolves the discrepancy,
retain the review evidence and clear only that hold under a payment row lock
before rerunning the worker. If the purchase is superseded, reconcile or
refund it manually. Never force coverage by marking a payment processed.

To stop new purchases, remove the checkout pair or disable checkout on all
website workers. Keep publication enabled for valid in-flight settlements.
Pauses do not undo a provider request or an accepted entitlement. If authority
is inconsistent, also pause publication and compare both systems before
resuming. Preserve the Hosted lock, activation and revision history. Never
restore local checkout by deleting records. Production rollout still requires
step 07, reviewed financial obligations, coordinated integration tests and
explicit operator approval.

## Hosted plan and package mapping

Run `./manage.py sync_packages` before historical subscription reconstruction.
It provisions hidden shared packages for Basic, Medium, Advanced, Advanced 20k
and Enterprise at their Hosted prices. Advanced 20k has 20,000 source strings
and 30 languages.

Use `hosted_plan_to_package(slug, period)` with the plan slug from the
historical purchase or invoice and its period (`m` or `y`). Supported string
tiers are `10k`, `40k`, `160k`, `640k`, `2-5m` and `10m`; legacy slugs `basic`, `medium`, `advanced`, `advanced-20000` and `enterprise` also map to the corresponding `hosted:*` packages. The `2-5m`
slug maps to `hosted:2.5m`. Monthly names end in `-m`. The snapshot example
uses `10k` as the Hosted slug.

Non-profit slugs resolve to their regular packages. Use
`hosted_plan_requires_nonprofit_discount` to identify those purchases.
Reconstruction must check for existing discounts and mixed discounted and
undiscounted services before applying a customer-wide discount. Some Hosted
prices round down from exactly half the regular price. Flag differences for
review and preserve recorded payment amounts.

For entitlement synchronization, `package_to_hosted_plan(name)`
returns the canonical regular Hosted slug. Use the subscription period and
customer discount separately.

Libre (`libre`, `libre-2-5m`) and internal unlimited
(`weblate-unlimited`) have no paid package. The retired
`enterprise-collabora` and `enterprise-for-non-profit-200-languages` plans,
other custom or unknown slugs, and website packages without a confirmed
Hosted equivalent require explicit handling if encountered during migration.

Hidden packages are unavailable for new website purchases and as upgrade
targets. They remain usable for historical reconstruction, existing
subscriptions, and staff quotes and invoices in CRM and Django admin. Generic
staff documents do not set up Hosted renewal payment routing. Settle renewals
for unmigrated subscriptions on Hosted.

Website upgrade suggestions for legacy Hosted packages use
the next tier by price and preserve the billing period. Basic moves to
10k, Medium to 40k, Advanced and Advanced 20k to 640k, and Enterprise to 10M.
Usage-aware suggestions are a follow-up.

To deploy both releases before cutover, set
`PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY=True` before starting the new website
release. This opt-in defaults to false. Leave Hosted snapshots and the checkout
pause disabled while running preliminary audits. Ordinary Hosted purchases for
individual purchasers retain bearer access during this window. Shared-customer
payments, purchases marked `hosted_purchaser`, and CRM renewals still require
ownership. Automated repeats use the shared secret and recorded backend.

Pause legacy checkout, inventory unfinished payments and configure the same
PAYMENT_LEGACY_PAYMENT_IDS collection of UUID strings on both deployments.
Disable compatibility on every website instance before enabling Hosted snapshots and verify
customer ownership before reopening checkout. Remove settled UUIDs from the
exception list. After compatibility is disabled, interactive Hosted payments, including CRM renewals, require
website sign-in and current customer ownership unless their UUID is listed in
`PAYMENT_LEGACY_PAYMENT_IDS`. Those listed payments retain bearer access
during cutover. New administrators can retry
after their grant synchronizes. Revocation takes effect when the website accepts
the administrator change. Automated Hosted renewals use the existing shared
secret with the repeated payment's recorded backend.

### Reconcile unfinished payments

Drain ThePay notifications with `python manage.py process_payments`. On the
next run, the worker verifies queued notifications for pending, rejected or
cancelled ThePay payments through an authenticated status lookup. This includes
expiry notifications regardless of payment age. The weekly
`python manage.py cleanup_services --delete` job also checks for missed
notifications across all payment origins. Preview
the [payment cleanup](README.rst#payment-cleanup) before the next scheduled run.

After cleanup, export a fresh version 3 inventory. Generate a private report
before merging customers or selecting legacy exceptions.

```sh
(
  set -e
  report=$(mktemp ./payments.html.XXXXXXXX)
  trap 'rm -f -- "$report"' EXIT
  python manage.py hosted_cutover payments --hosted-inventory hosted-inventory.json --format=html > "$report"
  mv -f -- "$report" payments.html
)
```

Both private HTML reports link payment UUIDs to the website admin and
billing IDs to Hosted. The payment report also supports `--format=text`
and `--format=json`. It reads local records without contacting the provider.
Keep all formats private because they contain payment UUIDs.
For each attempt, the report shows the latest
`PROCESSED` Hosted payment created later for the same billing, if any.
Cleanup cancels superseded unstarted checkouts without waiting 90 days.
A later purchase alone never closes a pending, recurring or invoice-linked
payment. An initial purchase can lack a billing ID.

Use the invoice type and status, recurring check eligibility and exclusion
reason to investigate remaining attempts. Preview provider checks with
`python manage.py cleanup_services --payments-only --verbosity 2`. Hosted
recurring card attempts qualify after 90 days in `NEW` or 14 days in
`PENDING`, measured from creation, regardless of later purchases.
Cleanup rechecks eligible attempts previously flagged `not_found`.
A fresh HTTP 404, confirmed failure or closed authorization permits
cancellation of these stale `NEW` attempts. Ordinary `PENDING`
payments returning 404 still require review. Both preview and apply
runs pace provider lookups at 1.1-second intervals and retry HTTP 429
once for delays up to 120 seconds. Check the summary for deferred
lookups and rerun after the limit resets. After applying cleanup,
export a fresh inventory and rerun the cutover audit.

For historical FIO references, set `PAYMENT_FAKTURACE` to the root of the
complete Fakturace archive. Cleanup reads the `.ini` files and any `.paid`
markers from `PAYMENT_FAKTURACE/proforma`. A missing archive or a payment
marker requires review. The archived customer must match the payment customer
directly or through a CRM merge record on that customer identifying the
deleted former customer. Investigate remaining conflicts manually.

Eligible unpaid Hosted FIO pro formas expire 90 days past due with a later
processed purchase on the same billing, or 365 days past due without one.
The latter includes initial purchases without a billing ID. Check the private
payment report for the due date, days overdue, cleanup action, settlement
reason and CRM follow-up. Use the renewal evidence to inspect the metadata
source and the linked service or subscription before resolving protected
renewals manually. Verbose cleanup groups this evidence without identifiers.

Late transfers against expired Hosted pro formas go to CRM for manual
review. Expired drafts and pro formas leave the unpaid inventory only
when no open attempts remain.

For a missing backend, investigate bank and provider history first. Preview
cancellation only for rows marked as manual candidates.

```sh
python manage.py cancel_hosted_payment PAYMENT_UUID --reason "REVIEW REASON"
```

Add `--apply` to record the cancellation. A settlement hold requires
individual reconciliation and cannot be cleared with this command.

Review unexpected paid transactions, mismatched payers, invoices, transfers and
unresolved provider attempts before allowing legacy access. Export a fresh
inventory if payments change. Generating this report does not verify readiness.

### Cutover inventory and readiness

Run the website management command against the version 3 JSON inventory exported
by `weblate hosted_cutover inventory --format=json`. The same command works from
an operator process before switching the serving release.

```sh
python manage.py hosted_cutover audit --hosted-inventory hosted-inventory.json --format=json
python manage.py hosted_cutover verify --hosted-inventory hosted-inventory.json
```

Audit uses the registration logic and reports proposed associations, missing
payment references, outstanding invoices and provider attempts. Its
`review_references` and `legacy_candidates` arrays are for operator review.
Both modes are read-only and exit nonzero for blockers. Preliminary audit can
run with website compatibility enabled. For final verification, pause Hosted
checkout, disable website compatibility, enable snapshots, wait for the full
sync, and transfer a fresh inventory. Verification blocks while compatibility
is enabled.

Review each `historical_migration` association before synchronization. Check
the payer, origin, migration reason and related services. The Hosted service
ID appears after registration. Verify that the acknowledged service remains
terminated and has no Hosted administrator grants. The existing Dedicated or
Support service, its subscription and customer owners should remain unchanged.

A blocking `customer_origin` finding means the proposed or linked customer
cannot process Hosted payments. Compare the billing ID and historical payer
with the customer's subscriptions and invoices. For a completed migration,
confirm that the Hosted billing is terminated and that the Dedicated or
Support service belongs to the same customer. Correct missing or incorrect
links before registration. For continuing Hosted service, confirm the payer
with the account owner and correct the association to the existing customer
with Hosted origin. If already registered, review the website service link
as well. Editing payment references alone cannot replace a linked customer.
Do not change a shared customer's origin or move unrelated invoices to clear
the finding. If no compatible payer is confirmed, keep checkout paused.
After correction, resynchronize, export a fresh inventory and require
`hosted_cutover verify` to succeed before reopening checkout.

Both audit and verification block on `migration_reactivated` for active or
trial migrated billings. Check the billing with the customer and review the
current website owners, invitations and access to all related services.
Correct an unintended reactivation in Hosted. For an intended return, resolve
any separate `customer_origin` finding and agree on the customer association
and ownership with the account owner before changing it. Keep the migration
marker until that review is complete. Resynchronize, export a fresh inventory
and rerun verification. An acknowledged snapshot alone does not clear this
finding.

The audit and private reconciliation report list `migration_obligations` for
these customers, including open invoices and attempts outside the Hosted
origin inventory. Explicit billing IDs, service and subscription references,
and linked invoices identify the responsible service. A new Dedicated or
Support purchase can have an unpaid draft before a service exists. If its
subscription package name matches a package in the invoice category and no
links conflict, the report lists the draft under that category without a
service ID. It does not infer a link to a later purchase or change payment
or invoice metadata. Dedicated, Support and verified
donation obligations need no Hosted legacy exception. A donation subscription
alone cannot establish a Hosted migration. Hosted obligations still require review.
A customer match alone or conflicting links produce a blocking
`ambiguous_obligation` even if the payment was listed for legacy access.

For established services, missing or unprocessed historical references are
warnings. An unavailable recurring payment on a non-terminated billing blocks
both audit and verify. Both commands also block if any referenced processed
payment belongs to a different customer, including a recurring payment.

The inventory marks active Libre hosting with `active_libre`, using Hosted’s
Libre plan classification. The summary counts `deferred_unpaid_libre`,
`deferred_unpaid_trial`, and `deferred_unpaid_terminated` separately.
These rows need no snapshot acknowledgement. For linked services, verify requires the inventory capture, its acknowledgement and the website
snapshot to have the same timestamp. If a payment, grant or snapshot changes
during transfer, export a fresh inventory and retry. If timestamps still
differ, synchronize the billing before exporting again. Reopen checkout only
after verification succeeds. Keep reports private because grandfathered
payment UUIDs permit bearer access. The Hosted README contains the recovery
commands and reopening procedure.

### Review multiple payers

Use the website database and a fresh version 3 Hosted inventory to generate a
private report. The HTML file contains customer contact details, owner IDs and
payment UUIDs. Store it with the restricted inventory. Filtering and sorting
work offline. CRM links use the website deployment's `SITE_URL`.

```sh
(
  set -e
  report=$(mktemp ./reconciliation.html.XXXXXXXX)
  trap 'rm -f -- "$report"' EXIT
  python manage.py hosted_cutover reconcile --hosted-inventory hosted-inventory.json --format=html > "$report"
  mv -f -- "$report" reconciliation.html
)
```

The same mode accepts `--format=json` and `--format=text`. It exits successfully
when it produces a report, including when there are conflicts. Only
`hosted_cutover verify` determines readiness to reopen checkout.

Each billing with a `multiple_payers` finding includes all pairwise comparisons
and the historical payments used by the audit, including repeats. Start with
**Strong duplicate** and **Ready for manual review**. If both records specify
a VAT number, company registration number, country or end client and disagree
on that field, the report marks the pair **Conflicting identity**. This takes
precedence over any matches.

**Strong duplicate** requires a matching country and either a matching VAT
number or a matching company registration number. End clients must match or
both be blank. Two blank end clients provide no evidence of a match. One
missing end client requires further review.

Check the legal entity and end client against invoices. Shared contact details alone
are weaker evidence. A match between two customers says nothing about a third.

Inspect both CRM records before merging. A merge moves all payments, invoices
and services and combines owners. Resolve open payments, invitation and access
differences, recurring payment ownership and other billing claims first.
The suggested survivor prefers the existing association, then a recurring
payer or holder of a service associated with these payments. Only when neither
account has any services and there are no competing claims does the report
fall back to the most recent payment, breaking ties by lowest customer ID.
Review services owned by other customers and unresolved ThePay attempts,
including cancelled renewals that could still settle, before merging.
Treat this as a review aid. An incompatible origin or competing associations
require investigation.

During the checkout pause, merge confirmed duplicates manually in CRM, keeping
the Hosted origin. Recheck live activity because settlement and recurrence
continue. Export a fresh inventory and rerun reconciliation and audit after
each batch. For distinct payers, expand the payment history and compare
invoices, billing references and parent payments before correcting attribution.
Resolve the remaining audit findings and complete the normal verification
procedure before reopening checkout.

## Website recurring billing (step 07)

**Sandbox only.** Use two application databases, the same website payments
database on the Hosted `payments_db` alias, test OIDC, synchronized clocks,
a shared test signing secret and a ThePay sandbox account or intercepted
provider HTTP calls. Never point a sandbox worker at production credentials.
The recurring command processes other website subscriptions too.

### Authority and consent

Hosted owns local subscriptions. Its step 06 reservation stops local repeats,
reminders and commercial writes under the billing lock before website
activation. Drain earlier workers, queued repeats and outstanding provider
attempts before transferring a pair. An accepted external entitlement alone
does not enable website recurrence.

`HostedRecurringAuthority` transfers renewal communications, CRM follow-ups
and cancellation once. Its initial source is the processed shared payment
verified against the frozen reconstruction, latest purchased history,
provider, current pointer and cancellation evidence. A valid older ThePay
card authorization can fund the current package. The website sends the
original UUID to the provider's saved authorization endpoint. It does not
copy payment data, retag historical receipts or use the latest renewal as a
new authorization.

A verified subscription without consent transfers with automatic renewal
off. An owner may opt in on an allowlisted purchase, including a first
purchase. Automatic charges still require explicit transfer after external
acknowledgement. A settled one-time purchase turns off the old mandate.
A failed purchase leaves it intact. Replacements and cancellation advance
the generation. A different generation cannot settle an earlier automatic
attempt. Cancellation leaves paid dates and workspace lifecycle untouched.
Owners can disable renewal at `/en/subscription/hosted/42/` during a pause.
Before transfer, the same page shows pending consent. Revoking it records
the actor, payment, generation and time in `HostedConsentRevocation`.
Verify this in the sandbox before settlement, then settle and transfer.
The purchase must still grant coverage and transfer with a null source.
Only a fresh opt-in can replace revoked consent. A cancellation form opened
before transfer remains valid for the exact authorization adopted.

After transfer, owners can withdraw pending consent even when automatic
renewal is off. Check the payment-specific `withdrawn:<payment UUID>`
event. Settlement still grants the purchased period. Withdrawing a pending
replacement leaves the existing authorization active. Use the separate
disable-all action to cancel both. The signed form token identifies the original
generation and replacement payment. If the replacement is rejected,
cancelled or withdrawn before submission, disable-all still cancels the
original authorization. If settlement wins, it disables the exact adopted
replacement. Neither action restores an older mandate. A different pending
purchase or newer authorization triggers a warning. Review the current
state and submit a fresh form if needed. Verify these cases in the sandbox
with checkout and automatic charges paused.

### Coordinated deployment and sandbox activation

1. Deploy core #23769 and Hosted #2043 with the step 06 billing policy.
   On the website run `./manage.py migrate` through `0071_hosted_notice_archive`
   and `./manage.py sync_packages`. Upgrade all website processes with
   `HOSTED_RECURRING_ENABLED = False` and `HOSTED_RECURRING_ALLOWLIST = set()`.
   Deploy the Hosted changes, run `weblate migrate` on its default database,
   and restart its web, worker and beat processes. Drain old versions before
   accepting new authorizations. Leave `PAYMENT_RECURRING_ACTIVITY_ENABLED`
   false until the website understands the optional activity snapshot.

2. Resolve pending inactivity cancellations on Hosted **before reservation**.
   Follow step 06 registration, reservation, reconstruction and checkout
   activation for the test pair. Preserve the trusted exports. Configure
   `HOSTED_RECURRING_ALLOWLIST = {(123, 42)}` on the website. Leave automatic
   execution off. For an unpaid workspace, complete a sandbox card purchase
   and verify settlement first. Run the website commands below.

   ```sh
   ./manage.py process_payments
   ./manage.py reconcile_hosted_entitlements --service 123
   ```

3. Enable `PAYMENT_RECURRING_ACTIVITY_ENABLED = True` on Hosted and restart
   beat and workers. With signed snapshot delivery enabled, run the following
   on Hosted. Wait for the new acknowledged snapshot before exporting.

   ```sh
   weblate sync_hosted_billings 42
   weblate hosted_checkout status --billing 42 --format=json
   umask 077
   weblate hosted_cutover subscriptions > hosted-subscriptions.json
   ```

4. Securely transfer the full export. On the website use the same file for
   preview and apply. Regenerate it if the snapshot has changed.

   ```sh
   ./manage.py activate_hosted_recurring --billing 42 --service 123 --hosted-inventory hosted-subscriptions.json --reason "Step 07 sandbox" --format=json
   ./manage.py activate_hosted_recurring --billing 42 --service 123 --hosted-inventory hosted-subscriptions.json --reason "Step 07 sandbox" --format=json --apply
   ```

   Require `would_activate` and review the service, subscription, payer,
   original source and latest payment. A null source means no automatic
   renewal. A blocking finding exits nonzero. Reconcile conflicting
   obligations, missing payments, provider holds and mismatched identities
   before repeating. Expect `activated` then `already_activated` on replay.
   Replay reports the current generation, source, deadline, unprocessed
   attempts and undelivered notice IDs without resetting consent.

5. Confirm the owner can inspect renewal, then set
   `HOSTED_RECURRING_ENABLED = True` only in the isolated website sandbox.
   Restart workers. Run the existing scheduler on its regular daily cadence.
   Continue step 06 settlement and entitlement reconciliation independently.

   ```sh
   ./manage.py recurring_payments
   ./manage.py process_payments
   ./manage.py reconcile_hosted_entitlements --billing 42
   ```

### Verification and failure recovery

- Exercise monthly and yearly cards, a prepaid plan change and a checkout
  replacing the authorization. Compare invoice currency (Hosted EUR),
  current discount, VAT and package with the displayed amount. The scheduler
  starts at most three days before the exclusive paid end and stops ten days
  after it. Coverage chains from that exact end. Check a second run and
  concurrent manual checkout create no duplicate obligation.
- Inspect `HostedRenewalAttempt` and its payment UUID. A draft and pending
  child commit first. A second locked check commits `submitted` before POST.
  Both checks cover open quotes, invoices, ambiguous payer obligations
  and competing attempts. Only the reserved child and its own draft are
  exempt at submission. Add a quote between checks and restart the worker
  to verify withdrawal without provider contact or a failed attempt.
  Cancellation withdraws unclaimed work. A worker can resume a reservation
  without a submission claim. A claimed request may already have reached the
  provider. Stop a worker after submission and verify subsequent runs look up
  the same UUID without resubmitting. Only definite rejections permit another
  attempt, at least 24 hours after rejection. Three failures for one
  generation and paid end disable renewal. Migration starts a conservative
  24-hour wait for older rejections without timestamps. Unavailable
  mandates stop immediately. A 404 or timeout requires investigation.
  Compare provider records, invoice, authorization and attempts before any
  manual resolution. Never delete an attempt or reset its submission claim.
  Unsupported methods or unavailable saved authorizations require a new
  customer-authorized purchase.
- Verify Hosted payment workers and browser returns skip the website child
  even for a legacy parent. Test lost acknowledgements and delayed settlement
  across both databases. Reuse the step 06 accepted-payment review procedure
  for late, replaced or inconsistent receipts. Refund an incompatible charge
  manually. Never grant coverage by editing payment state.
- Stop entitlement delivery after settlement. Check one extension, one
  processed receipt and a pending publication. Restore the receiver and run
  `./manage.py reconcile_hosted_entitlements --billing 42 --retry-failed`
  for a failed delivery. For a lost acknowledgement use
  `./manage.py reconcile_hosted_entitlements --billing 42`. Use
  `./manage.py reconcile_hosted_entitlements --billing 42 --resend` only
  for an already acknowledged publication.
  Run `weblate sync_hosted_billings 42` on Hosted and verify revision agreement.
- Remove project administrators and verify charges stop. Exercise inactivity,
  recovery, deadline cancellation and owner cancellation with both switches
  paused. Activity is captured every five minutes. Missing or older than
  fifteen minutes blocks charging. Verify that entitlement drift or a
  payer conflict yields a snapshot without activity, replacing any previous
  evidence. Check Hosted association, reservation and applied entitlement
  before resynchronizing. Hosted continues grace and removal.
- Monitor scheduler errors, inactive deadlines, failed payments, pending
  submissions, review holds, publication conflicts and notification claims.
  Check one reminder per scheduled slot and one failure notice per attempt.
  Expiry reminders continue during the 24-hour wait after a rejection,
  including for customers with an active mandate. Unresolved payments
  suppress reminders.
  The daily scheduler retries missed callbacks and retries delivery failures
  after 1, 2, 4 and 7 days. Rerun the activation command with the same pair
  to inspect `notification_failures`, error classes and retry times. A null
  retry time on a failed event requires manual review. Check recipients,
  mail logs, current activity and `customer_sent` before manual delivery.
  Administrator retries skip a successful customer dispatch. Inactivity
  blocks charging immediately. Only successful customer dispatch starts
  the notice period. Recovery or replacement supersedes the old warning.
  A crash after sending can leave an undelivered claim. For a confirmed
  unsent and still applicable claim, substitute its
  ID in `./manage.py shell -c 'from weblate_web.hosted_recurring import deliver_notice; deliver_notice(17)'`.
  SMTP delivery cannot be atomic with database commits. A worker crash
  after SMTP acceptance and before commit can lead to a duplicate on
  retry. Check provider logs for this interval before replaying manually.
- Initial customer dispatch locks the original customer before the service
  and event, so a merge cannot change recipients or block the archive
  customer foreign key check at commit after mail has been sent. A merge
  that wins the race invalidates dispatch if the activation no longer
  matches. Payment failure notices lock invoices before the payment and
  service. On PostgreSQL, a busy invoice or payment leaves the notice due
  for the next scan without consuming a delivery attempt.
- Inspect `pending_archives` in the same activation replay report. CRM
  logging starts after dispatch commits. The scheduler retries interaction
  creation and attachment storage independently of delivery using the same
  backoff. An attachment failure retains the interaction ID. Fix database
  or storage errors, then retry only the archive by event ID, for example
  `./manage.py shell -c 'from weblate_web.hosted_recurring import archive_notice; archive_notice(17)'`.
  This command sends no mail. The temporary CRM copy includes private
  message content until archival succeeds. Check `completed` and the CRM
  attachment. A failed archive never postpones the inactivity deadline.
- An approved customer merge moves pending and completed archives to the
  surviving customer. Activation replay can then report `activation_conflict`.
  Inspect incomplete archives independently by website service ID (here 123)
  using the read-only query
  `./manage.py shell -c 'from weblate_web.hosted_recurring import archive_status; print(archive_status(123))'`.
  This shows the event, current customer and service IDs, outstanding
  stage (interaction or attachment), failure count, last error class with
  stage, retry time and completion status. An exhausted archive needs
  manual recovery. A pending archive with zero failures and no retry time
  is due on the next scan. Retry only with `archive_notice(17)` as above.
  Verify completion by including the event ID
  `./manage.py shell -c 'from weblate_web.hosted_recurring import archive_status; print(archive_status(123, event_id=17))'`.
  Archive persistence locks the current customer before the archive and
  rechecks ownership after waiting. Check that the existing
  interaction and attachment belong to the survivor. An interrupted merge
  race can defer archival to the next scheduler pass without consuming a
  retry. Never resend the notification to repair CRM history.
  The original checkout identity and mandate evidence remain unchanged.
  Investigate any authority mismatch before resuming billing. A CRM merge
  alone does not authorize charges against the surviving customer.

### Pause and rollback

Disable `HOSTED_RECURRING_ENABLED` on all website workers or remove the
pair. Drain in-flight requests. A pause cannot recall a submitted payment.
Keep reconciliation, cancellation, communications and publication running.
Never clear the reservation, authority, event, payment or revision records.
Only roll back to versions that understand the new ownership and payment
markers. Older snapshots stop new charges without returning control to
Hosted. Production needs reviewed provider mandates, sandbox evidence,
operator monitoring, reconciliation ownership and explicit rollout approval.

## Coordinated verification (step 08)

The Hosted billing workflow runs the contract and lifecycle smoke tests
on relevant pull requests. Keep the reusable workflow reference and its
Hosted checkout input pinned to the same reviewed commit. It receives
read-only access and no secrets.

Before sandbox activation, follow the
[Hosted integration guide](https://github.com/WeblateOrg/hosted/blob/c922cae31a6e47f917d7a4a4eda548f22f76d6ae/BILLING-TESTS.rst).
Use Hosted manual dispatch to run the full and compatibility suites with
the exact website, Hosted and core SHAs. Check the resolved revisions and
preserve the Step 07 rollback boundary. The simulated provider does not
verify real mandates, callbacks or deployment credentials.
