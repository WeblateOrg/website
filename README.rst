Weblate website
===============

.. image:: https://img.shields.io/badge/website-weblate.org-blue.svg
    :alt: Website
    :target: https://weblate.org/

.. image:: https://codecov.io/github/WeblateOrg/website/coverage.svg?branch=main
    :alt: Coverage Status
    :target: https://codecov.io/github/WeblateOrg/website?branch=main

.. image:: https://hosted.weblate.org/widget/weblate/website/status-badge.png
    :alt: Translation status
    :target: https://hosted.weblate.org/engage/weblate/

.. image:: https://img.shields.io/github/license/WeblateOrg/website.svg
    :alt: License
    :target: https://github.com/WeblateOrg/website/blob/main/LICENSE

.. image:: https://argos-ci.com/badge.svg
    :alt: Covered by Argos Visual Testing
    :target: https://app.argos-ci.com/weblate/website/reference?utm_source=weblate&utm_campaign=oss

Website and supporting services for `Weblate <https://weblate.org/>`_, built with Django.

.. image:: https://s.weblate.org/cdn/Logo-Darktext-borders.png
   :target: https://weblate.org/
   :alt: Weblate
   :height: 55px

Part of `Weblate <https://weblate.org/>`_ — a privacy-respecting localization platform built on open-source foundations.

Weblate
-------

Find Weblate at https://github.com/WeblateOrg/weblate.

Running locally
---------------

Create a virtual environment and install dependencies:

.. code-block:: sh

   uv sync --dev
   source .venv/bin/activate

Create ``weblate_web/settings_local.py`` to adjust your settings:

.. code-block:: py

   # Use local password login instead of Hosted Weblate OIDC
   LOGIN_URL = "/admin/login/"

   # Required signing key shared with the hosted infrastructure
   PAYMENT_SECRET = os.environ["PAYMENT_SECRET"]

   # You can also configure API keys and other things, see weblate_web/settings.py

   # Do not send real e-mails, log them to the console
   EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

To enable the Python Sentry integration, set ``SENTRY_DSN`` in
``weblate_web/settings_local.py`` to the deployment DSN, for example
``SENTRY_DSN = os.environ["SENTRY_DSN"]``. When upgrading an existing deployment
to SDK 3.x, replace its local ``sentry_sdk.init()`` call with this setting as part
of the same deploy. Website trace sampling is enabled when ``DEBUG`` is false
and ``SENTRY_ENVIRONMENT`` is ``production`` (the default). Management commands
report errors without tracing, except for ``runserver``, which uses the website
tracing settings. Sampled traces start profiling, which captures Python stacks
across the process. Set the ``SENTRY_ENVIRONMENT`` process environment variable
for non-production deployments that report errors.

Create admin:

.. code-block:: sh

   ./manage.py createsuperuser --username admin --email noreply@weblate.org

Migrate the database:

.. code-block:: sh

   ./manage.py migrate

Import subscription packages to the database:

.. code-block:: sh

   ./manage.py sync_packages

Compile MO files so that translations can be used:

.. code-block:: sh

   ./manage.py compilemessages

Run the development server:

.. code-block:: sh

   ./manage.py runserver

Hosted Weblate OIDC login
------------------------

The website and admin use Hosted Weblate OIDC for authentication. The ``/oidc/``
page automatically starts authentication using a CSRF-protected POST. It displays
a sign-in button as a fallback when JavaScript is unavailable or forwarding
does not complete. The development override ``LOGIN_URL = "/admin/login/"``
keeps Django's local password login available.

Install the released python-social-auth dependencies from the committed lockfile
and run the OIDC integration tests:

.. code-block:: sh

   uv sync --dev
   uv run pytest weblate_web/test_oidc.py

Both staging and production websites authenticate against Hosted Weblate.
Keep the committed ``SOCIAL_AUTH_WEBLATE_OIDC_ENDPOINT`` and
``HOSTED_IDENTITY_PROVIDER`` defaults. OIDC ``sub`` and account-sync
``external_id`` contain the same Hosted Weblate user primary key. The identity
provider value ``https://hosted.weblate.org/idp/metadata`` is the stable namespace
stored in existing identity records and sync payloads; it does not enable SAML
or fetch its metadata.

On Hosted Weblate, enable the provider as described in Weblate's OIDC provider
documentation and register separate confidential clients for the staging and
production websites. Use authorization code flow and RSA with SHA-256. Register
each website's exact HTTPS callback URL ending in ``/oidc/complete/weblate/``;
the production callback is ``https://weblate.org/oidc/complete/weblate/``.
The Weblate social-auth backend enables S256 PKCE and requests the scopes
``openid profile email``.

Configure credentials in ``settings_local.py`` without committing secrets:

.. code-block:: py

   SOCIAL_AUTH_WEBLATE_KEY = os.environ["WEBLATE_OIDC_CLIENT_ID"]
   SOCIAL_AUTH_WEBLATE_SECRET = os.environ["WEBLATE_OIDC_CLIENT_SECRET"]

Stop the old application processes, run ``uv run ./manage.py migrate``, and then
start the updated application. The migration renames ``SamlIdentity`` to
``HostedIdentity`` while preserving identity records, user associations, and
permissions. Each first successful OIDC login adds a social-auth association to
the same local user. New OIDC users receive both identity records atomically.
Email addresses and usernames never establish account associations. A conflict
rejects login without reassigning either identity.

The hosted account-sync payload already uses this stable identity, so push
updates, ``sync_hosted_users``, and CRM account linking retain their existing
format. OIDC users remain available to all three paths. No identity backfill or
cleanup of legacy unlinked accounts is needed for the switch.

Existing OIDC and local login sessions continue working. Existing SAML sessions
require one OIDC sign-in after the switch. The local user ID, customer ownership,
and permissions remain unchanged. Verify these after deployment and after hosted
username/email changes and account synchronization. Also check new-user login,
inactive users, logout, automatic forwarding, and the manual fallback. Investigate
association conflicts rather than deleting or reassigning identities.

Admin permissions
-----------------

Grant staff the Django model permissions needed for their work. The website
uses Django's standard admin permissions for projects, services, subscriptions,
past subscription payments, images, hosted identities, posts, packages,
customers, customer follow-ups, payments, interactions, agreements and discounts.
Inline edits to past subscription payments and invoice items also require the
corresponding permissions on the inline model. The custom user autocomplete
changes how results are displayed and keeps Django's permission checks.

Invoice creation and viewing use Django's standard permissions. Changing an
invoice requires both ``invoices.change_invoice`` and an editable document.
Even superusers cannot edit corrections, credited invoices or converted
quotes through the admin. Saving a non-draft document with a negative total
also requires ``invoices.manage_invoice_corrections``. Invoice deletion is
disabled in the admin.

Invoice archive
---------------

Apply the website migrations and configure ``INVOICES_WEBDAV_URL``,
``INVOICES_WEBDAV_USERNAME``, and ``INVOICES_WEBDAV_PASSWORD`` in
``weblate_web/settings_local.py``. Use the HTTPS URL of the archive's WebDAV
root collection and a Nextcloud app password.

Schedule ``uv run ./manage.py upload_invoices`` every five minutes on one host.
The worker uploads newly generated final invoice PDFs and Money S3 XML files
to the archive's year and month folders. Failed uploads remain queued for the
next run. Monitor the command's exit status and stderr in cron. Use
``--verbosity 2`` to print the upload summary.

The existing monthly ``uv run ./manage.py invoices_xml`` job uploads
``faktury.xml`` directly. Rerun the job if it reports an upload failure.
``--refresh`` also queues the refreshed individual invoice files for the worker.
Verify both the invoice pair and the monthly export in Nextcloud before
retiring the old mount.

Discover verification worker
----------------------------

Deploy the Weblate release with the discovery proof endpoint before enabling
the website publication gate. Run the website migration with the old
application processes stopped so that it records the URLs of the existing
public listings before the updated application accepts reports.

Schedule ``uv run ./manage.py verify_discovery`` every minute. Run it in a
separate worker configured to query trusted DNS servers directly and with
HTTPS limited to public addresses. Deny routes to private, link-local,
metadata, and other internal networks at the network boundary. The worker uses
the system TLS trust store and processes up to 25 due reports per run. DNS and
HTTPS share a five-second deadline per report. Skip a scheduled run if the
previous batch is still processing. Reports beyond the batch limit wait for the
next run.
Failed checks retry every five minutes until the report is one hour old. The
worker prints a summary after each batch.

Payment cleanup
---------------

The existing weekly ``python manage.py cleanup_services --delete`` job starts
using these rules on its first run after deployment. Rules marked Hosted
apply only to that origin. To preview payment cleanup alone, run the
following command with the normal ThePay
configuration. The preview makes authenticated status requests without writing
to the database. Add ``--delete`` to apply the results.

.. code-block:: sh

   python manage.py cleanup_services --payments-only

At the next cleanup, an unstarted Hosted checkout becomes ``CANCELLED`` if a
later Hosted payment for the same billing has reached ``PROCESSED``. This
preserves the record and invalidates the old payment link, even when the plan
or payer changed. The rule compares creation times and requires both payments
to identify the billing explicitly.

Other unused ``NEW`` checkouts, including initial purchases without billing IDs,
remain eligible for deletion after 90 days. Both rules exclude gateway activity,
invoice and subscription references, automatic renewal attempts, queued
notifications, settlement reviews and explicit Hosted legacy exceptions.

Run ``process_payments`` regularly. It verifies queued ThePay notifications,
including expiry, without an age limit. For missed notifications, weekly
cleanup checks ThePay attempts still pending 14 days after local creation.
For current ThePay backends, only confirmed failures, cancellations and
expirations lead to rejection. The retired ``thepay-card`` and ``thepay-bitcoin``
backends have no working API. Cleanup marks eligible pending attempts on these
two backends as rejected with reason ``expired``, preserving payment history.
Evidence of payment, underpayment or a confirmed deposit requires review.
Cleanup sends no failure emails and never issues invoices or applies payments.

Check the cleanup summary for deferred requests during provider outages.
Investigate pending rows with ``details__cleanup_review`` set. These include
unexpected paid or refunded transactions, missing provider records and
unknown states. Compare them with settlement and invoice records before
resolving them manually. Cleanup skips flagged attempts on later runs.

For a detailed dry run, use the following command. Add ``--delete`` to apply
the same rules with the same diagnostics.

.. code-block:: sh

   python manage.py cleanup_services --payments-only --verbosity 2

The summary counts each inspected payment once. Verbose output groups the
same candidates by origin and age, highlights unused checkouts at least a
year old, and breaks down invoice status and recurring attempts. The exception
counts can overlap. A missing backend on a pending payment needs investigation.
The Hosted renewal breakdown shows where the renewal metadata came from,
the linked service or subscription status, invoice type, time past due and
whether a later purchase exists. The other age groups use payment creation
dates. Cleanup leaves protected renewals for manual review.

The invoice breakdown separates attempts with a later processed Hosted
purchase from those without one and groups them by origin, backend, invoice
status and age. A later purchase alone never closes a bank transfer.

For Hosted ``NEW`` recurring card attempts at least 90 days old, cleanup
checks ThePay even without a later purchase for the same billing. The
website can send a charge before saving ``PENDING``, so both dry runs and
weekly cleanup look up the attempt by its own payment UUID.
For these attempts, a fresh HTTP 404 (``not_found``), explicit failure,
cancellation, expiry or closed preauthorization results in ``CANCELLED``.
This preserves the record without counting another failed renewal.
No charge is submitted.

Cleanup rechecks previously flagged attempts when ``cleanup_review``
set to ``not_found`` is their only recorded detail. A stored 404 alone
never triggers cancellation. A fresh pending result is retained as
evidence of gateway activity for review. Ordinary ``PENDING`` payments
that return HTTP 404 still require manual review.

Cleanup spaces ThePay requests at least 1.1 seconds apart within each
run. Allow about 100 seconds for 93 lookups, plus any additional provider
latency or retries. On HTTP 429 cleanup retries once after ``Retry-After``
(default 60 seconds). A delay above 120 seconds or another HTTP 429 on
retry defers the remaining checks until a later run.

Cleanup skips ``NEW`` recurring attempts with prior initiation evidence.
All recurring attempts with invoice or subscription links, queued
notifications, settlement holds or legacy exceptions remain protected. It also skips website-managed renewals. The verbose
``Recurring exclusions`` section groups skipped attempts by origin and
reason. Hosted pending recurring card attempts follow the 14-day rule
even without a subsequent purchase. A confirmed failure leads to rejection.
Paid, refunded and missing results require review. Cleanup never extends
a subscription or submits a new charge.

Historical Hosted bank transfers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For pending Hosted FIO transfers at least 730 days old, cleanup checks the
original Fakturace archive under ``PAYMENT_FAKTURACE/proforma``. Mount the
complete archive, including payment markers. Cleanup requires a matching
historical pro forma and customer and no current invoice, transaction or
payment marker. A former customer ID qualifies only when a CRM merge record
on the surviving payment customer identifies that exact ID and the former
customer no longer exists. This also covers successive merges. The summary
counts verified merges separately from direct matches. The old importer
wrote a ``.paid`` marker even for partial transfers. Missing documents,
unreadable archives and inconsistent references require review.
Cancellation preserves the payment and reference.

Overdue Hosted invoices
~~~~~~~~~~~~~~~~~~~~~~~

After 90 days overdue, an unpaid Hosted pro forma bank transfer can expire
when a later processed purchase identifies the same billing. Without that
evidence the threshold is 365 days past the invoice due date, including for
initial checkouts without a billing ID. The summary and the cancelled
payment's ``cleanup_reason`` distinguish these rules. Both require an eligible
pending FIO transfer without settlement evidence, competing attempts or a
successor invoice. A draft can expire after 90 days overdue without a later
purchase. Cleanup preserves the invoice and marks the checkout cancelled.
Bank statement processing records a late transfer against an expired
pro forma for CRM follow-up without creating a payment.
Review the receipt manually, including the amount, currency and service period.

Cleanup also closes unstarted redundant attempts on settled invoices. For
pending ThePay attempts on overdue drafts or settled invoices it requires
an explicit failed or closed provider result. A paid duplicate requires CRM
review. Cleanup never writes off a final invoice or closes a CRM renewal.

Manual Hosted exceptions
~~~~~~~~~~~~~~~~~~~~~~~~

Use the private Hosted payment report to investigate missing backends and
settlement holds. Check provider and bank records and any CRM follow-up
before resolving a payment. For a reviewed Hosted payment at least 730 days
old that is still pending with no backend or transaction evidence, preview
the cancellation with this command.

.. code-block:: sh

   python manage.py cancel_hosted_payment PAYMENT_UUID --reason "Reviewed bank and provider records"

Add ``--apply`` to cancel that single payment and store the reason and time.
The command refuses invoice links, recurring attempts, protected references,
queued notifications, CRM payment follow-ups and evidence of settlement.
It never changes an accepted or processed payment. Keep personal information
out of the reason.
