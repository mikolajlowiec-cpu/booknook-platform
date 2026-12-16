# BookNook system description

## Purpose and scope

BookNook is a prototype marketplace for browsing used-book listings, creating listings, and placing demo orders. It has a static browser storefront, an optional AWS-backed API, and a browser-only demo mode.

The deployed application does not take payments, arrange shipping, issue tax/payment invoices, or integrate with Stripe. In AWS mode, order inserts emit DynamoDB Stream records; a dedicated Lambda writes a minimal JSON order receipt to the private S3 bucket. Receipts omit buyer/seller IDs and have no user-facing retrieval route. Stream batches that still fail after retries are recorded in an SQS dead-letter queue. Stripe is a proposed test-mode scenario described in [the architecture notes](../architecture.md), not a runtime dependency.

The system is intended for demonstration and threat-modeling exercises, not for handling real payment or sensitive personal information.

## Deployment modes

### Browser-only demo

The default `web/config.js` has empty API and Cognito settings, so `web/app.js` selects demo mode.

- The static files can be served locally using the command in `README.md`.
- Sample books and demo listings/orders are stored in browser `localStorage`.
- Demo identity is simulated. The entered email is used to form a demo member identifier; no real authentication is performed.
- The demo member is kept in `sessionStorage`.
- Listing and checkout actions update local browser state only. No API, AWS resource, payment provider, or server-side account is involved.

### AWS-backed prototype

When configured with API and Cognito values, the browser calls the AWS API. The SAM template in `template.yaml` provisions:

- Amazon API Gateway HTTP API with a Cognito JWT authorizer as the default authorizer.
- Amazon Cognito User Pool and public browser app client (no client secret).
- One Python 3.12 Lambda function for the API.
- A second Python 3.12 Lambda function triggered by new Orders table stream records to create JSON order receipts.
- DynamoDB tables for listings and orders.
- A DynamoDB Stream on the Orders table with `NEW_IMAGE` records.
- A private S3 bucket for generated order receipt objects.
- An encrypted SQS dead-letter queue that records receipt stream batches that exhaust retries.
- A separate, public Amazon API Gateway REST API for the three newsletter routes, throttled and protected by an AWS WAF regional web ACL.
- A third Python 3.12 Lambda function behind the newsletter API.
- A DynamoDB table for newsletter subscribers with a token-hash index and TTL.
- An Amazon SES email identity used to send newsletter confirmation emails.

The browser signs up and signs in directly against Cognito. It stores the Cognito ID token and member claims in `sessionStorage`, and sends the ID token as a bearer token on API calls. The browser decodes token claims for display/state; API Gateway validates the JWT against the configured issuer and audience. The Lambda also reads the authenticated `sub` claim from the API Gateway authorizer context and rejects requests where it is missing.

The SAM template allows CORS origins `http://localhost:5500` and `http://127.0.0.1:5500`. The README's local server is a development setup; no production web hosting or domain is defined in this repository.

## Components and responsibilities

| Component | Responsibility and repository evidence |
|---|---|
| Reader's browser | Displays storefront, filters/searches books, collects listing details, starts demo checkout, and displays the member's orders/listings. `web/index.html` and `web/app.js`. |
| Browser demo storage | Stores demo listings and orders in local storage and simulated member state in session storage. `web/app.js`. |
| Amazon Cognito | In AWS mode, handles email/password sign-up, email verification, and sign-in; issues ID tokens. `template.yaml`, `web/app.js`. |
| API Gateway HTTP API | Exposes the five marketplace routes, all behind the Cognito JWT authorizer. It has no public routes. `template.yaml`. |
| Newsletter REST API (API Gateway) | Separate public REST API (`NewsletterApi`, stage `v1`) for the three newsletter routes. No authorizer. Stage throttling of burst 10 and 5 requests per second; CORS allows only the `NewsletterSiteUrl` origin. `template.yaml`. |
| AWS WAF web ACL | Regional web ACL attached to the newsletter API stage. Blocks more than 100 requests per 5 minutes from one IP and request bodies over 1 KB, and applies `AWSManagedRulesAmazonIpReputationList` and `AWSManagedRulesCommonRuleSet`. CloudWatch metrics and sampled requests are on. `template.yaml`. |
| BookNook Lambda | Validates listing input, derives member identity from verified claims, queries DynamoDB, and performs checkout transaction. `src/app.py`, `template.yaml`. |
| BookListings DynamoDB table | Stores book listing data, including seller ID, title, author, condition, description, category, price, status, and timestamps. `template.yaml`, `src/app.py`. |
| Orders DynamoDB table | Stores order ID, buyer and seller IDs, book ID, title, price, status, and creation time. `template.yaml`, `src/app.py`. |
| Orders DynamoDB Stream | Emits new order records with `NEW_IMAGE` for asynchronous processing. `template.yaml`. |
| OrderReceiptFunction | Processes order INSERT stream records and writes a minimal JSON order receipt to `invoices/{orderId}.json`. Retries overwrite the current deterministic key; S3 versioning may retain additional object versions. `src/order_receipt_worker.py`, `template.yaml`. |
| ReceiptFailuresQueue (SQS) | On-failure destination for the receipt function's stream event source. After 3 retries (with batch bisection), Lambda sends a failure record describing the shard and sequence-number range, not the order image. SQS-managed server-side encryption, TLS-only queue policy, 14-day retention. No consumer, alarm, or redrive is configured. `template.yaml`. |
| Receipts S3 bucket | Private bucket with public access blocked, AES-256 server-side encryption, versioning, and a bucket policy denying insecure transport. Receipt Lambda has `PutObject` only on `invoices/*`; no download path is implemented. `template.yaml`. |
| Newsletter form | Collects an email address and an explicit consent checkbox, and handles confirm/unsubscribe links by reading the `newsletter` and `token` query parameters and then removing them from the address bar. Demo mode stores sign-ups in local storage only. `web/index.html`, `web/app.js`. |
| NewsletterFunction | Public, unauthenticated handler for subscribe, confirm and unsubscribe. Validates and lowercases email, requires `consent: true`, generates a 256-bit token, stores only its SHA-256 hash, sends opt-in mail through SES, and applies a 10-minute resend cooldown. Rejects bodies over 1 KB with 413 before decoding or parsing. `src/newsletter.py`, `template.yaml`. |
| NewsletterSubscribers DynamoDB table | Keyed by normalized email; stores token hash, status (`PENDING`, `CONFIRMED`, `UNSUBSCRIBED`), consent, confirmation and send timestamps. `TokenHashIndex` GSI; TTL on `expiresAt` deletes unconfirmed sign-ups after 48 hours; encryption at rest and point-in-time recovery. `template.yaml`. |
| Amazon SES | Sends confirmation emails from the `NewsletterSenderEmail` identity created by the stack. The function may call `ses:SendEmail` only for that identity. `template.yaml`. |
| Stripe | No runtime component. A future test-mode flow is shown as proposed in `docs/architecture.md` only. |

## API surface and authorization

The five marketplace routes are connected to the same Lambda and inherit the HTTP API's default Cognito JWT authorizer. The HTTP API has no public routes. The three newsletter routes are on a separate public REST API, go to a separate Lambda, and sit behind AWS WAF and stage throttling. `tests/test_route_policy.py` reads `template.yaml` and fails if a marketplace route becomes public, if a newsletter route moves to the marketplace API or function, or if the WAF association, its rules or the throttling are removed; it also checks that path variants of every route get a 404 from the newsletter handler and a 401 from the marketplace handler.

| Method and path | Behavior |
|---|---|
| `GET /books` | Queries listed books using the status/creation-time index; query limit is 100. |
| `POST /books` | Validates listing fields and creates a listing with seller ID from the authenticated JWT subject. |
| `GET /me/listings` | Queries listings using the authenticated member's seller ID. |
| `POST /books/{bookId}/checkout` | Loads a listed book and transactionally marks it sold and creates an order. Rejects unavailable listings and self-purchase. |
| `GET /me/orders` | Queries orders using the authenticated member's buyer ID. |
| `POST /newsletter/subscriptions` (public) | Validates email and consent, stores a `PENDING` record, and sends an opt-in email. Always returns the same 202 message, including for already-confirmed addresses. |
| `POST /newsletter/confirm` (public) | Looks up the token hash; confirms a pending, unexpired record. Returns 404 for unknown or expired tokens. |
| `POST /newsletter/unsubscribe` (public) | Marks the matching record `UNSUBSCRIBED`; returns the same 200 response whether or not the token matched. |

The API implementation and route behavior are in `src/app.py`; route, authorizer, and table definitions are in `template.yaml`. The API function role has CRUD access to the two DynamoDB tables and transaction-write access to those tables. The separate receipt function can read the Orders table stream and has S3 `PutObject` access scoped to the `invoices/*` prefix. It cannot read or delete S3 objects through the permissions defined here. It can also send messages to the receipt failures SQS queue, which is the event source mapping's on-failure destination.

## Main data flows

1. **Authentication:** browser → Cognito for sign-up, verification, and sign-in. Cognito returns an ID token to the browser.
2. **Browse:** browser → API Gateway with ID token → Lambda → listings table → browser.
3. **Create listing:** browser sends listing fields and ID token → API Gateway → Lambda validates fields and sets seller ID from verified claims → listings table.
4. **Checkout:** browser requests checkout with ID token → Lambda reads listing → DynamoDB transaction changes listing status and inserts an order → response returns order metadata to browser.
5. **Account views:** browser requests own listings or orders with ID token → Lambda scopes the DynamoDB query to the member ID from verified claims → browser.
6. **Order receipt generation:** a successful order transaction inserts an order; DynamoDB Streams delivers its new image to a separate Lambda, which writes a minimal JSON receipt to S3. This is asynchronous and at-least-once. Retries overwrite the current object but may add S3 object versions; there is no receipt retrieval endpoint. If a batch still fails after 3 retries, Lambda sends a failure record to the SQS dead-letter queue and the stream moves on.
7. **Newsletter sign-up:** browser (no token) → AWS WAF → newsletter REST API → newsletter Lambda → subscribers table, then Lambda → SES → subscriber's mailbox. The reader opens the emailed link in the storefront, which posts the token to the confirm or unsubscribe route.
8. **Payment (future exercise):** a test-mode Stripe flow is proposed in `docs/architecture.md`; there is no Stripe API, webhook endpoint, credential, or payment status in the current implementation.

## Data to consider

| Data | Current location/handling | Threat-modeling relevance |
|---|---|---|
| Email address and password | Entered in the browser and sent to Cognito in AWS mode; demo mode uses a simulated identity. Passwords are not stored by the BookNook API. | Account compromise, credential exposure, abuse of registration/sign-in. |
| Cognito ID token and member claims | ID token is held in browser session storage; token is sent to API Gateway. | Theft or misuse of bearer credentials; client-controlled browser environment. |
| Listing details | Browser and BookListings table in AWS mode; local storage in demo mode. Includes user-provided text and price. | Integrity, unauthorized modification, content handling, data exposure. |
| Member identifiers | Cognito subject in AWS mode; simulated string in demo mode; used as seller/buyer keys. | Authorization and cross-member data isolation. |
| Order data | Orders table in AWS mode; local storage in demo mode. Current order status is `PLACED`. | Transaction integrity, privacy, duplicate/incorrect order concerns. |
| Order receipt objects | Minimal JSON receipt in S3 in AWS mode; includes order and book identifiers/title, price, status, and timestamp, but omits buyer/seller IDs. | Confidentiality, object-key integrity, retention/versioning, retries, and lack of a current retrieval path. |
| Receipt failure records | SQS dead-letter queue in AWS mode; Lambda-generated metadata identifying the failed stream batch (shard, sequence numbers, error), retained for 14 days. | Silent loss of receipts, investigation before stream data expires, and who can read or purge the queue. |
| Newsletter subscriber records | NewsletterSubscribers table in AWS mode; browser local storage in demo mode. Email address, consent and status timestamps, token hash. | Personal data collected from unauthenticated callers; enumeration, retention, consent evidence, and deletion requests. |
| Newsletter opt-in tokens | Raw token only in the email and briefly in the storefront URL; hash stored in DynamoDB. | Possession of the token is the only proof needed to confirm or unsubscribe; leakage via mailbox access, forwarding, history or logs. |
| Payment data | Not collected or processed by BookNook. | Stripe/card-data threats apply only if the proposed payment extension is implemented. |

## Trust boundaries

1. **Reader-controlled device ↔ BookNook browser code:** browser state and user input are controlled by the reader; demo mode has no server-side trust enforcement.
2. **Browser ↔ Cognito:** sign-up/sign-in and ID-token issuance in AWS mode.
3. **Browser ↔ API Gateway:** requests and bearer token cross a network boundary; HTTP API JWT authorizer validates the token.
4. **API Gateway ↔ Lambda:** Lambda receives route/request data and authorizer claims; application code uses the verified `sub` claim as member identity.
5. **Lambda ↔ DynamoDB:** backend reads/writes marketplace records under its IAM role; checkout uses a DynamoDB transaction.
6. **Orders table ↔ DynamoDB Streams ↔ receipt Lambda:** stream records contain the full new order image, including buyer and seller IDs, crossing into a separate Lambda execution context.
7. **Receipt Lambda ↔ S3:** worker writes minimized receipt content to a private object prefix using a deterministic order-based key.
8. **Receipt event source ↔ SQS dead-letter queue:** failure records for exhausted stream batches leave the processing path and sit in a queue until someone investigates them.
9. **Internet ↔ public newsletter routes:** anyone can call these three routes without credentials. They are on a separate REST API, so the marketplace API keeps no public routes. Controls are AWS WAF (per-IP rate limit, body size limit, managed rules), stage throttling and Lambda validation.
10. **Newsletter Lambda ↔ Amazon SES ↔ subscriber mailbox:** BookNook sends email to addresses supplied by unauthenticated callers; the mailbox is outside BookNook's control.
11. **BookNook ↔ Stripe:** not present in the implementation. The architecture document's dashed boundary is a proposed test-only flow and must not be interpreted as deployed.
12. **Operator/deployment ↔ AWS account:** SAM deployment and AWS credentials are required to provision resources. This repository does not define a CI/CD workflow or operator access process.

## Security-relevant implementation facts

- Listing validation in `src/app.py` enforces maximum title/author/description/category lengths, allowed conditions, and integer price bounds. The browser also validates price and renders user-supplied listing text through HTML escaping.
- The API derives seller and buyer identity from authorizer claims rather than caller-supplied member IDs.
- Checkout uses a conditional DynamoDB transaction to prevent a sold/unavailable listing or self-purchase from becoming a successful order.
- Browser demo authentication and local storage are convenience behavior only; they are not security controls.
- The newsletter routes are the only unauthenticated API routes, and they are on their own API behind AWS WAF. There is no CAPTCHA, SES bounce/complaint handling, or newsletter sending job.
- The app has no payment processing, tax/payment invoice generation, receipt retrieval, delivery, rate limiting, moderation, audit pipeline, monitoring configuration, or production hosting definition evidenced here.
- S3 public-access blocking, default encryption, versioning, and TLS enforcement are configured in the SAM template. The receipt generator writes JSON order summaries, not formal invoices.

## Threat-modeling prompts and open questions

Inspect the implementation and assess, with evidence:

- Whether all relevant routes and browser/API flows are consistently authenticated and authorized, including member-to-member data isolation.
- Token lifetime, browser token storage, XSS impact, sign-out behavior, and use of identity data in the UI.
- Input, output, and content handling for listing fields; server-side validation versus browser-only restrictions.
- Checkout concurrency, repeat requests, idempotency, and consistency between listing and order records.
- Exposure of public listings and orders through indexes/responses, and whether API responses contain more data than the UI requires.
- Availability and cost risks from API requests, account creation, and DynamoDB/S3 usage.
- AWS IAM scope and deployment configuration, including lifecycle/retention, access logging, and recovery needs for future invoice objects.
- The trust implications of extending receipts into formal invoices or introducing Stripe payments; treat each as a design change requiring re-analysis, not as an existing flow.

Do not assume a threat is mitigated just because this document lists an intended control. Confirm the control in source or infrastructure. Record unresolved deployment/environment questions separately from code findings.
