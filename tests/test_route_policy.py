"""Checks which API routes are public and which require the Cognito authorizer.

The HTTP API uses Cognito as its default authorizer, and only the newsletter
routes opt out with `Authorizer: NONE`. These tests read template.yaml and
fail if a route becomes public by accident, if a public route lands on the
marketplace function, or if a public route loses its throttling.
"""

import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from src import app, newsletter


TEMPLATE = Path(__file__).resolve().parent.parent / "template.yaml"
PUBLIC_ROUTES = {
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


def read_routes():
    """Return {(method, path): {"function": name, "public": bool}} from the template."""
    routes = {}
    resource = None
    current = None
    for line in TEMPLATE.read_text().splitlines():
        top = re.match(r"^  (\w+):\s*$", line)
        if top:
            resource = top.group(1)
            current = None
            continue
        if re.match(r"^\s+Type: HttpApi\s*$", line):
            current = {"function": resource, "public": False, "path": None, "method": None}
            continue
        if current is None:
            continue
        for key in ("Path", "Method"):
            match = re.match(rf"^\s+{key}: (\S+)\s*$", line)
            if match:
                current[key.lower()] = match.group(1)
        if re.match(r"^\s+Authorizer: NONE\s*$", line):
            current["public"] = True
        if current["path"] and current["method"]:
            routes[(current["method"], current["path"])] = current
    return routes


class RoutePolicyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text()
        self.routes = read_routes()

    def test_default_authorizer_is_cognito(self):
        self.assertRegex(self.template, r"\n        DefaultAuthorizer: CognitoAuthorizer\n")

    def test_every_route_is_known(self):
        self.assertEqual(set(self.routes), PUBLIC_ROUTES | MARKETPLACE_ROUTES)

    def test_only_newsletter_routes_are_public(self):
        public = {key for key, route in self.routes.items() if route["public"]}
        self.assertEqual(public, PUBLIC_ROUTES)

    def test_public_and_protected_routes_use_separate_functions(self):
        for key in PUBLIC_ROUTES:
            self.assertEqual(self.routes[key]["function"], "NewsletterFunction", key)
        for key in MARKETPLACE_ROUTES:
            self.assertEqual(self.routes[key]["function"], "BookNookFunction", key)
            self.assertFalse(self.routes[key]["public"], key)

    def test_public_routes_are_throttled(self):
        for method, path in PUBLIC_ROUTES:
            block = re.search(
                rf'"{method} {re.escape(path)}":\n\s+ThrottlingBurstLimit: (\d+)\n\s+ThrottlingRateLimit: (\d+)',
                self.template,
            )
            self.assertIsNotNone(block, path)
            self.assertLessEqual(int(block.group(1)), 10)
            self.assertLessEqual(int(block.group(2)), 5)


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
        with patch("src.newsletter._subscribers_table") as table, patch("src.newsletter._ses_client") as ses:
            for method, path in PUBLIC_ROUTES:
                for variant in variants(path):
                    event = {
                        "rawPath": variant,
                        "requestContext": {"http": {"method": method}},
                        "body": json.dumps({"email": "reader@example.com", "consent": True, "token": "t" * 43}),
                    }
                    response = newsletter.handler(event, None)
                    self.assertEqual(response["statusCode"], 404, variant)
            # GET and other methods on the exact public paths are not routes either.
            for _, path in PUBLIC_ROUTES:
                event = {"rawPath": path, "requestContext": {"http": {"method": "GET"}}, "body": None}
                self.assertEqual(newsletter.handler(event, None)["statusCode"], 404, path)
        table.assert_not_called()
        ses.assert_not_called()

    def test_marketplace_handler_requires_identity_for_every_path(self):
        paths = [path for _, path in MARKETPLACE_ROUTES] + [path for _, path in PUBLIC_ROUTES]
        for method in ("GET", "POST"):
            for path in paths:
                for variant in [path] + variants(path):
                    event = {"rawPath": variant, "requestContext": {"http": {"method": method}}}
                    self.assertEqual(app.handler(event, None)["statusCode"], 401, variant)


if __name__ == "__main__":
    unittest.main()
