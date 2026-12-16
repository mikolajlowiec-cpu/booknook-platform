# BookNook

BookNook is a cozy book marketplace prototype: readers can browse books, list a used copy, and place a demo order. It is designed to be easy to run and to provide a concrete AWS system for threat-modeling exercises.

## What is included

- Responsive browser storefront with search, category filters, sample listings, account screens, and sell/buy flows.
- Local demo mode that works without AWS; it keeps demo listings and orders in browser local storage.
- AWS serverless API built with AWS SAM: API Gateway HTTP API, Cognito User Pool, Lambda, two DynamoDB tables, a private S3 bucket provisioned for invoices, and an SQS dead-letter queue for failed receipt processing.
- Member-scoped seller listings and orders, validated listing input, and atomic checkout to stop duplicate sales.
- Newsletter sign-up with double opt-in: a separate public REST API, a dedicated Lambda, a DynamoDB subscribers table, and confirmation emails sent through Amazon SES. The marketplace API stays fully behind Cognito.
- [Architecture and threat-modeling notes](docs/architecture.md).

The checkout is a prototype: it records a demo order but does not process real payments, arrange delivery, or issue tax/payment invoices. In AWS mode, a DynamoDB Stream invokes a separate Lambda to write a minimal JSON order receipt to the private S3 bucket. The receipt is not a tax invoice, and no receipt retrieval route is provided. Do not enter real payment or sensitive personal information.

## Run the website locally

From the repository root:

```sh
python3 -m http.server 5500 --directory web
```

Open [http://localhost:5500](http://localhost:5500). Leave `web/config.js` as-is to use demo mode. Demo sign-in accepts any email and password; it is deliberately not real authentication. Demo state is stored in this browser's local storage.

## Deploy the AWS API

Cost: running the site locally in demo mode costs nothing, and so does keeping this code in the repository. Only `sam deploy` creates AWS resources. The stack avoids resources with a fixed monthly fee (no WAF, NAT gateway or customer-managed KMS key), and its services charge per request or per GB stored, which for a test site should stay at or near zero. DynamoDB point-in-time recovery and S3 versioning bill by stored GB. Run `sam delete` when you're done testing.

Prerequisites: AWS SAM CLI, AWS CLI credentials for a development account, and a configured AWS region.

```sh
sam build
sam deploy --guided
```

`sam deploy --guided` asks for two newsletter parameters: `NewsletterSenderEmail`, the address confirmation emails come from, and `NewsletterSiteUrl`, the storefront origin used in confirmation and unsubscribe links and as the newsletter API's only CORS origin (default `http://localhost:5500`, no path or trailing slash). The stack creates an SES identity for the sender; click the verification link AWS sends to it. While the SES account is in the sandbox, recipients must be verified too.

The deployment outputs `ApiUrl`, `UserPoolId`, `UserPoolClientId`, `InvoicesBucketName`, `ReceiptFailuresQueueUrl`, `NewsletterApiUrl`, and `NewsletterSubscribersTableName`. Set the API, newsletter API and Cognito values in `web/config.js`:

```js
window.BOOKNOOK_CONFIG = {
  apiUrl: "https://YOUR_API_ID.execute-api.YOUR_REGION.amazonaws.com",
  userPoolId: "YOUR_REGION_YOUR_POOL_ID",
  userPoolClientId: "YOUR_PUBLIC_APP_CLIENT_ID",
  newsletterApiUrl: "https://YOUR_NEWSLETTER_API_ID.execute-api.YOUR_REGION.amazonaws.com/v1",
};
```

Start the local web server on port `5500` after deployment. The API uses Cognito email sign-up with verification; create an account in the storefront, verify the email code, and sign in. The Cognito app client is public and has no client secret. All marketplace routes require a valid Cognito JWT. The three newsletter routes are on a separate public API.

## API routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/books` | Browse active book listings |
| `POST` | `/books` | Create a listing for the signed-in member |
| `GET` | `/me/listings` | View the signed-in member's listings |
| `POST` | `/books/{bookId}/checkout` | Place a demo order for one available book |
| `GET` | `/me/orders` | View the signed-in member's orders |
| `POST` | `/newsletter/subscriptions` | Newsletter API, public: request a newsletter subscription; emails a confirmation link |
| `POST` | `/newsletter/confirm` | Newsletter API, public: confirm a subscription with the emailed token |
| `POST` | `/newsletter/unsubscribe` | Newsletter API, public: unsubscribe with the emailed token |

The API identifies the seller and buyer from the validated JWT subject, never from a caller-supplied member ID. Checkout updates the listing and inserts the order in one DynamoDB transaction.

The newsletter routes need no sign-in, so they are on their own API Gateway REST API (`NewsletterApi`), not on the Cognito-protected marketplace HTTP API. No AWS WAF is attached, because this is a test project and a web ACL has a fixed monthly cost. API Gateway throttles the stage to a burst of 10 and 5 requests per second. The handler also gives the same answer to a subscribe request whether or not the address is already on the list, store only a SHA-256 hash of the opt-in token, expire unconfirmed sign-ups after 48 hours with a DynamoDB TTL, wait 10 minutes before re-sending a confirmation to the same address, and reject request bodies over 1 KB before parsing them. `tests/test_route_policy.py` checks that the marketplace API has no public routes, that the newsletter routes exist only on the newsletter API, that throttling stays in place, and that path variants (trailing slash, case, encoding) are not routed or let through without authentication. In demo mode, the sign-up is kept in browser local storage and no email is sent.

## Run tests

The unit tests use Python's standard library and do not require AWS credentials:

```sh
python3 -m unittest discover -s tests -v
```

## Threat-modeling entry point

Start with the [threat-modeling context](docs/threat-modeling/README.md) and its [system description](docs/threat-modeling/system-description.md) when using an AI threat-modeling tool. The [architecture notes](docs/architecture.md) include a component diagram, trust boundaries, data flows, assets, abuse cases, and explicit prototype limitations. They also model a proposed Stripe test-mode trust boundary for threat-modeling exercises; this is documentation only, and the app does not integrate Stripe or process payments.

This is a teaching prototype, not a production marketplace. Review the infrastructure, authentication, deployment, privacy, and operational controls before using it with real users.
