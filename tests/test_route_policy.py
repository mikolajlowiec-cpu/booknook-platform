"""Checks which API routes are public and which require the Cognito authorizer.

The marketplace HTTP API uses Cognito as its default authorizer and must have
no public routes. The public newsletter routes live on a separate REST API
(NewsletterApi) that is throttled and sits behind AWS WAF. These tests read
template.yaml and fail if a route ends up on the wrong API, if the marketplace
API gets a public route, or if the newsletter API loses its WAF or throttling.
"""

import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from src import app, newsletter


TEMPLATE = Path(__file__).resolve().parent.parent / "template.yaml"
NEWSLETTER_ROUTES = {
    ("POST", "/newsletter/subscriptions"),
    ("POST", "/newsletter/confirm"),
    ("POST", "/newsletter/unsubscribe"),
}
MARKETPLACE_ROUTES = {
    ("GET", "/books"),
    ("POST", "/books"),
    ("GET", "/me/listings"),
    ("POST", "/books/{bookId}/checkout"),
    ("GET", "/me/orders"),
}


def resource_block(template, name):
    match = re.search(rf"^  {name}:\n((?:    .*\n|\n)+)", template, re.MULTILINE)
    return match.group(1) if match else ""


def read_routes(template):
    """Return {(method, path): route} for every API event in the template."""
    routes = {}
    resource = None
    current = None
    for line in template.splitlines():
        top = re.match(r"^  (\w+):\s*$", line)
        if top:
            resource = top.group(1)
            current = None
            continue
        event_type = re.match(r"^\s+Type: (HttpApi|Api)\s*$", line)
        if event_type:
            current = {"function": resource, "type": event_type.group(1), "api": None,
                       "path": None, "method": None, "authorizer": None}
            continue
        if current is None:
            continue
        for key, pattern in (
            ("path", r"Path: (\S+)"),
            ("method", r"Method: (\S+)"),
            ("api", r"(?:ApiId|RestApiId): !Ref (\w+)"),
            ("authorizer", r"Authorizer: (\S+)"),
        ):
            match = re.match(rf"^\s+{pattern}\s*$", line)
            if match:
                current[key] = match.group(1)
        if current["path"] and current["method"]:
            routes[(current["method"], current["path"])] = current
    return routes


class RoutePolicyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text()
        self.routes = read_routes(self.template)

    def test_every_route_is_known(self):
        self.assertEqual(set(self.routes), NEWSLETTER_ROUTES | MARKETPLACE_ROUTES)

    def test_marketplace_api_has_cognito_default_and_no_public_routes(self):
        api = resource_block(self.template, "BookNookApi")
        self.assertIn("DefaultAuthorizer: CognitoAuthorizer", api)
        self.assertNotIn("RouteSettings", api)
        for key in MARKETPLACE_ROUTES:
            route = self.routes[key]
            self.assertEqual((route["type"], route["api"], route["function"]),
                             ("HttpApi", "BookNookApi", "BookNookFunction"), key)
            self.assertIsNone(route["authorizer"], key)
        self.assertNotIn("Authorizer: NONE", self.template)

    def test_newsletter_routes_only_on_newsletter_api(self):
        for key in NEWSLETTER_ROUTES:
            route = self.routes[key]
            self.assertEqual((route["type"], route["api"], route["function"]),
                             ("Api", "NewsletterApi", "NewsletterFunction"), key)
        on_newsletter_api = {key for key, route in self.routes.items() if route["api"] == "NewsletterApi"}
        self.assertEqual(on_newsletter_api, NEWSLETTER_ROUTES)

    def test_newsletter_api_is_throttled(self):
        api = resource_block(self.template, "NewsletterApi")
        burst = re.search(r"ThrottlingBurstLimit: (\d+)", api)
        rate = re.search(r"ThrottlingRateLimit: (\d+)", api)
        self.assertIn('ResourcePath: "/*"', api)
        self.assertLessEqual(int(burst.group(1)), 10)
        self.assertLessEqual(int(rate.group(1)), 5)

    def test_newsletter_api_is_behind_waf(self):
        association = resource_block(self.template, "NewsletterWebAclAssociation")
        self.assertIn("/restapis/${NewsletterApi}/stages/${NewsletterApi.Stage}", association)
        self.assertIn("!GetAtt NewsletterWebAcl.Arn", association)

        acl = resource_block(self.template, "NewsletterWebAcl")
        self.assertIn("Scope: REGIONAL", acl)
        rate = re.search(r"RateBasedStatement:\n\s+AggregateKeyType: IP\n\s+EvaluationWindowSec: \d+\n\s+Limit: (\d+)", acl)
        self.assertIsNotNone(rate)
        self.assertLessEqual(int(rate.group(1)), 100)
        size = re.search(r"SizeConstraintStatement:\n(?:\s+(?!Size:).*\n)*?\s+ComparisonOperator: GT\n\s+Size: (\d+)", acl)
        self.assertIsNotNone(size)
        self.assertLessEqual(int(size.group(1)), newsletter.MAX_BODY_BYTES)
        self.assertIn("AWSManagedRulesAmazonIpReputationList", acl)
        self.assertIn("AWSManagedRulesCommonRuleSet", acl)


PATH_VARIANTS = [
    "{path}/",
    "/{path}",
    "{path}%2F",
    "{upper}",
    "{encoded}",
    "{path}/../me/orders",
    "{path};x",
]


def variants(path):
    return [
        template.format(path=path, upper=path.upper(), encoded=path.replace("s", "%73", 1))
        for template in PATH_VARIANTS
    ]


class PathVariantTests(unittest.TestCase):
    """Path variants must not reach a handler action or skip authentication."""

    def test_newsletter_handler_only_answers_exact_paths(self):
        body = json.dumps({"email": "reader@example.com", "consent": True, "token": "t" * 43})
        with patch("src.newsletter._subscribers_table") as table, patch("src.newsletter._ses_client") as ses:
            for method, path in NEWSLETTER_ROUTES:
                for variant in variants(path):
                    for resource in (path, variant):
                        event = {"httpMethod": method, "resource": resource, "path": variant, "body": body}
                        self.assertEqual(newsletter.handler(event, None)["statusCode"], 404, variant)
                # A path that matches but a resource that does not is rejected too.
                event = {"httpMethod": method, "resource": "/{proxy+}", "path": path, "body": body}
                self.assertEqual(newsletter.handler(event, None)["statusCode"], 404, path)
                event = {"httpMethod": "GET", "resource": path, "path": path, "body": None}
                self.assertEqual(newsletter.handler(event, None)["statusCode"], 404, path)
        table.assert_not_called()
        ses.assert_not_called()

    def test_marketplace_handler_requires_identity_for_every_path(self):
        paths = [path for _, path in MARKETPLACE_ROUTES] + [path for _, path in NEWSLETTER_ROUTES]
        for method in ("GET", "POST"):
            for path in paths:
                for variant in [path] + variants(path):
                    event = {"rawPath": variant, "requestContext": {"http": {"method": method}}}
                    self.assertEqual(app.handler(event, None)["statusCode"], 401, variant)


if __name__ == "__main__":
    unittest.main()
