# BookNook architecture and threat-modeling notes

For an AI-assisted threat-modeling run, begin with the [threat-modeling context](threat-modeling/README.md) and [system description](threat-modeling/system-description.md), then verify the claims against code and infrastructure.

## System overview

BookNook is a small book marketplace prototype. Members browse listings, post books for sale, and place a demo order. The implemented checkout records an order and marks a listing sold atomically; it does **not** take payment, calculate shipping, or issue tax/payment invoices. In AWS mode, a DynamoDB Stream triggers a separate Lambda that writes a minimal JSON order receipt to S3; stream batches that still fail after retries are recorded in an SQS dead-letter queue. The Stripe flow below is a proposed test-mode extension for threat-modeling exercises and is not implemented.

```mermaid
flowchart LR
  subgraph client["Reader-controlled device"]
    reader["Reader / browser<br/>untrusted client"]
  end
  subgraph aws["AWS account"]
    cognito["Amazon Cognito<br/>User Pool"]
    api["Amazon API Gateway<br/>HTTP API + JWT authorizer"]
    lambda["AWS Lambda<br/>BookNook API"]
    invoiceLambda["AWS Lambda<br/>Order receipt generator"]
    books[("Amazon DynamoDB<br/>BookListings")]
    orders[("Amazon DynamoDB<br/>Orders")]
    invoices[("Amazon S3<br/>Order receipts bucket<br/>private, encrypted, versioned")]
    orderStream[("DynamoDB Stream<br/>Orders: NEW_IMAGE")]
    receiptDlq[("Amazon SQS<br/>Receipt failures DLQ<br/>SSE, 14-day retention")]
    waf["AWS WAF web ACL<br/>rate limit per IP, 1 KB body limit,<br/>AWS managed rules"]
    newsletterApi["Amazon API Gateway<br/>Newsletter REST API<br/>public, throttled"]
    newsletterLambda["AWS Lambda<br/>Newsletter sign-up"]
    subscribers[("Amazon DynamoDB<br/>NewsletterSubscribers<br/>TTL on pending sign-ups")]
    ses["Amazon SES<br/>Confirmation email sender"]
    secrets["AWS Secrets Manager<br/>Stripe test-mode API key<br/>and webhook secret"]
  end
  subgraph inbox["Subscriber's mailbox"]
    mailbox["Email inbox<br/>outside BookNook control"]
  end
  subgraph thirdparty["Third-party services"]
    stripe["Stripe<br/>Checkout + webhook events<br/>test mode only"]
  end

  reader -->|"HTTPS: sign-up, sign-in, email verification"| cognito
  reader -->|"HTTPS + Cognito ID token"| api
  api -->|"Verified JWT claims"| lambda
  lambda -->|"Scoped table permissions"| books
  lambda -->|"Scoped table permissions"| orders
  reader -->|"HTTPS, no token: subscribe, confirm,<br/>unsubscribe"| waf
  waf -->|"Requests that pass WAF rules"| newsletterApi
  newsletterApi -->|"Unauthenticated newsletter requests"| newsletterLambda
  newsletterLambda -->|"Get/Put/Update item,<br/>query token-hash index"| subscribers
  newsletterLambda -->|"SendEmail from verified identity"| ses
  ses -->|"Opt-in email with confirm<br/>and unsubscribe links"| mailbox
  mailbox -->|"Reader opens link in storefront"| reader
  orders -->|"New order records"| orderStream
  orderStream -->|"At-least-once INSERT events"| invoiceLambda
  invoiceLambda -->|"PutObject: invoices/*"| invoices
  invoiceLambda -->|"On failure after 3 retries:<br/>stream batch metadata"| receiptDlq
  lambda -.->|"Proposed: create Checkout Session<br/>using server-side listing price"| stripe
  lambda -.->|"Proposed: retrieve test-mode secrets"| secrets
  reader -.->|"Proposed: redirect to Stripe-hosted Checkout<br/>and return to the storefront"| stripe
  stripe -.->|"Proposed: signed payment webhook<br/>to a dedicated unauthenticated route"| api
```

Solid lines show implemented components and flows; dashed lines show the proposed Stripe test-mode extension. The receipt generator writes a JSON order summary; this is not a tax/payment invoice, and there is no download route. The browser is served locally for this prototype. `web/config.js` points it at the deployed API and Cognito pool when configured.

## Trust boundaries and data

| Boundary | Data crossing it | Main controls |
|---|---|---|
| Reader device → Cognito | Email, password, verification code | Cognito-managed authentication; browser never receives an app-client secret |
| Reader device → API Gateway | Listing and order requests, Cognito ID token | HTTPS; API Gateway validates issuer and audience on every route |
| API Gateway → Lambda | Request body, route parameters, verified JWT claims | Lambda takes member ID from the verified `sub` claim, not from caller input |
| Lambda → DynamoDB | Listings and demo-order records | Function role limited to the two application tables; transactional checkout |
| Orders table → DynamoDB Stream → receipt Lambda | New order record image, including book title, price, buyer and seller IDs, and order metadata | Stream is configured with `NEW_IMAGE`; stream delivery is at least once; deterministic object key makes retries overwrite the current receipt, while S3 versioning can retain duplicate versions |
| Receipt Lambda event source → SQS dead-letter queue | Failure record for a stream batch that exhausted retries: shard and sequence-number range, error details, and function metadata; not the order image itself | Event source mapping retries a failing batch up to 3 times and bisects it to isolate poison records; queue uses SQS-managed encryption, denies non-TLS access, and retains messages for 14 days; only the receipt function role can send to it |
| Receipt Lambda → S3 bucket | Minimal JSON order receipt under the `invoices/` prefix; excludes buyer/seller IDs | Worker role can only `PutObject` under that prefix; S3 blocks public access, enforces TLS, encrypts objects at rest, and versions objects |
| Internet → AWS WAF → newsletter REST API → newsletter Lambda | Email address, consent flag, opt-in tokens; no Cognito token | Separate API from the Cognito-protected marketplace API, so no marketplace route is public; WAF blocks more than 100 requests per 5 minutes per IP and bodies over 1 KB, and applies AWS IP-reputation and common rule sets; stage throttling (burst 10, rate 5/s); 1 KB body limit also checked in the handler before parsing; CORS allows only the storefront origin; route-policy tests; server-side email and token validation; same response whether or not an address is subscribed; unsubscribe answers the same for any token |
| Newsletter Lambda → NewsletterSubscribers table | Normalized email, SHA-256 token hash, status, consent and send timestamps | Function role limited to Get/Put/UpdateItem on the table and Query on the token-hash index; encryption at rest; TTL removes unconfirmed sign-ups after 48 hours; raw tokens never stored |
| Newsletter Lambda → Amazon SES → subscriber mailbox | Recipient email address and a message containing confirm and unsubscribe links with the raw token | `ses:SendEmail` limited to the sender identity; 10-minute cooldown per address before re-sending; links carry an unguessable 256-bit token; anyone who can read the mailbox can confirm or unsubscribe |
| BookNook backend → Stripe (proposed) | Checkout Session request with server-selected amount, currency, and opaque order reference; signed webhook events back to BookNook | Stripe test mode; keep API and webhook secrets server-side; verify webhook signatures; treat browser redirects as untrusted |
| Reader device ↔ Stripe (proposed) | Redirect to hosted Checkout and return URL; card details are entered directly on Stripe | HTTPS; do not collect or store card details in BookNook; a browser return is not proof of payment |

Sensitive or important data: member identifiers and email addresses, listing descriptions, prices, order history, stored order receipts, and authentication tokens in the browser session. The receipt worker handles the new order image, which includes buyer and seller IDs; its S3 receipt intentionally omits those IDs. The application does not store passwords or payment-card data. It does not issue tax/payment invoices. The proposed Stripe integration adds API and webhook secrets, and payment identifiers/statuses; secrets must not be sent to the browser or written to logs.

## Core flows

1. **Register and sign in:** browser calls Cognito User Pool APIs; the API client sends its Cognito ID token to the API.
2. **Browse:** authenticated `GET /books` queries the `LISTED` index.
3. **Sell:** authenticated `POST /books` validates the request and sets `sellerId` from the JWT subject.
4. **Buy:** authenticated `POST /books/{bookId}/checkout` atomically changes a listed book to sold and creates an order. DynamoDB conditions prevent buying one's own book or placing multiple successful orders for the same listing.
5. **Account views:** `GET /me/listings` and `GET /me/orders` use the authenticated member ID as the index partition key.
6. **Order receipt:** an order INSERT in the Orders table emits a DynamoDB Stream record; the receipt Lambda transforms the new image to a minimal JSON receipt and writes it to `invoices/{orderId}.json` in S3. Stream delivery may be repeated; deterministic keys overwrite the current object, but S3 versioning can retain duplicate object versions. There is no user-facing retrieval route.
7. **Newsletter sign-up (double opt-in):** the browser sends `POST /newsletter/subscriptions` to the separate newsletter API, through AWS WAF, with an email address and `consent: true` and no sign-in. The newsletter Lambda stores a `PENDING` record holding a hash of a random token and emails the raw token in confirm and unsubscribe links through SES. Opening the confirm link loads the storefront, which removes the token from the address bar and sends it to `POST /newsletter/confirm`; the record becomes `CONFIRMED`. The unsubscribe link sends the same token to `POST /newsletter/unsubscribe`. Sending the newsletter itself is not implemented.
8. **Proposed payment test flow:** the authenticated backend would validate the listing and derive the amount from its stored price, create a Stripe test-mode Checkout Session, and return only the hosted Checkout URL to the browser. Stripe would send a signed event to a dedicated webhook route; the backend would verify the signature and process the event idempotently before marking the order paid. A success redirect alone must never mark an order paid. This flow is not implemented.

## Assets and abuse cases to explore

- **Account takeover:** stolen password, weak recovery flow, token theft, and prolonged browser sessions.
- **Broken object-level authorization:** changing a book or member identifier to access another reader's records.
- **Marketplace integrity:** price tampering, duplicate checkout, buying one's own listing, invalid listing content, and automated listing abuse.
- **Asynchronous receipt processing:** malformed or unexpectedly large stream records, duplicate/retried processing, poison records blocking a batch, unnoticed dead-letter messages (no alarm or redrive process), stream data expiring before a failed batch is investigated, excess S3 versions from retries, and accidental exposure or overwrite of receipt objects.
- **Payment integrity (proposed):** forged or replayed webhook events, duplicate event processing, trusting a client-supplied price or success redirect, mismatched order references, stale Checkout Sessions, and test/live mode or key confusion.
- **Third-party dependency (proposed):** Stripe API outage or compromise, unexpected webhook payloads, exposure or rotation of API/webhook secrets, and accidental use of live credentials during testing.
- **Public newsletter routes:** using the form to flood a victim's inbox or run up SES cost and sender reputation, enumerating subscribed addresses, guessing or replaying tokens, tokens leaking through browser history, referrers or forwarded emails, signing up someone else (mitigated by double opt-in), table growth from junk sign-ups, and an unverified or misused SES sender identity.
- **Sensitive data exposure:** excessive API responses, logs containing tokens, or overly broad database access.
- **Availability and cost:** unbounded traffic, repeated searches, or high-volume account creation.
- **Supply-chain and operator risk:** compromised browser code, Lambda code, or deployment credentials.
- **Trust in the user and seller:** misleading descriptions and off-platform communication are not addressed by this prototype.

## Deliberate prototype limits

- Checkout records a `PLACED` order only. It does not integrate a payment processor, handle refunds, provide shipping, or issue tax/payment invoices.
- The Orders table stream triggers a dedicated receipt Lambda that writes a minimal JSON order receipt to the private, encrypted, versioned S3 bucket. Stream processing and S3 writes are not transactionally coupled to checkout; stream delivery is at least once and retry writes may create additional S3 object versions. Batches that fail after 3 retries are sent to an SQS dead-letter queue, but no alarm, consumer, or redrive process is configured, so missed receipts need manual investigation. No receipt download API route exists.
- The Stripe boundary and payment flow in this document are a test-mode design for threat modeling only; there is no Stripe SDK, credential, API route, or live payment integration in the app.
- A future webhook endpoint must be exempted from the API's default Cognito JWT authorizer and instead authenticate events using Stripe signature verification. Do not disable authorization on existing member routes.
- The browser's demo mode uses local storage and simulated sign-in. It is for UI exploration only and is not an authentication or persistence control.
- The browser assets are served locally in this sample; production hosting, custom domain, TLS configuration, and content security policy need a deliberate deployment design.
- Rate limiting and WAF are configured only on the public newsletter API. Moderation, audit logging, alarms, and operational response procedures are not configured.
- The newsletter feature only collects and confirms subscribers. There is no newsletter sending job, bounce or complaint handling, or CAPTCHA; confirmed subscribers are not linked to member accounts.
