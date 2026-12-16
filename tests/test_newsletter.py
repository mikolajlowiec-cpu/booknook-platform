import base64
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from src import newsletter


class FakeSubscribersTable:
    def __init__(self):
        self.items = {}
        self.updates = []

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(Key["email"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item):
        self.items[Item["email"]] = dict(Item)

    def query(self, **kwargs):
        self.query_args = kwargs
        token_hash = kwargs["ExpressionAttributeValues"][":tokenHash"]
        return {"Items": [dict(item) for item in self.items.values() if item["tokenHash"] == token_hash]}

    def update_item(self, Key, ExpressionAttributeValues, **kwargs):
        self.updates.append(kwargs)
        item = self.items[Key["email"]]
        for status in ("CONFIRMED", "UNSUBSCRIBED"):
            if status in ExpressionAttributeValues.values():
                item["status"] = status
        item.pop("expiresAt", None)


class FakeSes:
    def __init__(self):
        self.sent = []

    def send_email(self, **kwargs):
        self.sent.append(kwargs)


def public_event(path, body):
    # REST API proxy event (payload format 1.0); public routes carry no authorizer context.
    return {"httpMethod": "POST", "resource": path, "path": path, "body": json.dumps(body)}


class NewsletterTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeSubscribersTable()
        self.ses = FakeSes()
        for target, value in (("_subscribers_table", self.table), ("_ses_client", self.ses)):
            patcher = patch(f"src.newsletter.{target}", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        environment = patch.dict(
            os.environ,
            {
                "NEWSLETTER_TABLE": "Subscribers",
                "NEWSLETTER_SENDER": "newsletter@example.com",
                "NEWSLETTER_SITE_URL": "https://booknook.example",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def subscribe(self, email="Reader@Example.com", consent=True):
        return newsletter.handler(
            public_event("/newsletter/subscriptions", {"email": email, "consent": consent}), None
        )

    def sent_token(self, index=-1):
        text = self.ses.sent[index]["Content"]["Simple"]["Body"]["Text"]["Data"]
        return text.split("newsletter=confirm&token=")[1].split()[0]

    def test_subscribe_stores_pending_hash_and_sends_opt_in_email(self):
        response = self.subscribe()
        self.assertEqual(response["statusCode"], 202)
        item = self.table.items["reader@example.com"]
        self.assertEqual(item["status"], "PENDING")
        self.assertIn("expiresAt", item)
        token = self.sent_token()
        self.assertEqual(item["tokenHash"], newsletter.hash_token(token))
        self.assertNotIn(token, json.dumps(item))
        self.assertEqual(self.ses.sent[0]["Destination"]["ToAddresses"], ["reader@example.com"])

    def test_rejects_invalid_email_and_missing_consent(self):
        self.assertEqual(self.subscribe(email="not-an-email")["statusCode"], 400)
        self.assertEqual(self.subscribe(email=["a@b.c"])["statusCode"], 400)
        self.assertEqual(self.subscribe(email="a" * 250 + "@x.io")["statusCode"], 400)
        self.assertEqual(self.subscribe(consent="yes")["statusCode"], 400)
        self.assertEqual(self.ses.sent, [])

    def test_response_does_not_reveal_existing_subscribers_and_respects_cooldown(self):
        first = self.subscribe()
        second = self.subscribe()
        self.assertEqual(first["body"], second["body"])
        self.assertEqual(len(self.ses.sent), 1)

        self.table.items["reader@example.com"]["lastSentAt"] = (
            newsletter._now() - timedelta(minutes=11)
        ).isoformat()
        self.subscribe()
        self.assertEqual(len(self.ses.sent), 2)

        self.table.items["reader@example.com"]["status"] = "CONFIRMED"
        confirmed = self.subscribe()
        self.assertEqual(confirmed["body"], first["body"])
        self.assertEqual(len(self.ses.sent), 2)

    def test_confirm_and_unsubscribe_with_token(self):
        self.subscribe()
        token = self.sent_token()
        confirm = newsletter.handler(public_event("/newsletter/confirm", {"token": token}), None)
        self.assertEqual(confirm["statusCode"], 200)
        self.assertEqual(self.table.items["reader@example.com"]["status"], "CONFIRMED")
        self.assertNotIn("expiresAt", self.table.items["reader@example.com"])

        unsubscribe = newsletter.handler(public_event("/newsletter/unsubscribe", {"token": token}), None)
        self.assertEqual(unsubscribe["statusCode"], 200)
        self.assertEqual(self.table.items["reader@example.com"]["status"], "UNSUBSCRIBED")

    def test_rejects_unknown_malformed_and_expired_tokens(self):
        unknown = newsletter.handler(public_event("/newsletter/confirm", {"token": "x" * 43}), None)
        malformed = newsletter.handler(public_event("/newsletter/confirm", {"token": "<script>"}), None)
        self.assertEqual(unknown["statusCode"], 404)
        self.assertEqual(malformed["statusCode"], 400)

        self.subscribe()
        token = self.sent_token()
        self.table.items["reader@example.com"]["expiresAt"] = int(newsletter._now().timestamp()) - 1
        expired = newsletter.handler(public_event("/newsletter/confirm", {"token": token}), None)
        self.assertEqual(expired["statusCode"], 404)

    def test_rejects_oversized_bodies_before_parsing(self):
        event = public_event("/newsletter/subscriptions", {"email": "reader@example.com", "consent": True})
        event["body"] = event["body"][:-1] + ', "padding": "' + "x" * newsletter.MAX_BODY_BYTES + '"}'
        with patch("src.newsletter.json.loads") as loads:
            response = newsletter.handler(event, None)
        self.assertEqual(response["statusCode"], 413)
        loads.assert_not_called()
        self.assertEqual(self.ses.sent, [])

        encoded = dict(event, isBase64Encoded=True, body=base64.b64encode(event["body"].encode()).decode())
        self.assertEqual(newsletter.handler(encoded, None)["statusCode"], 413)

    def test_accepts_base64_encoded_body(self):
        body = json.dumps({"email": "reader@example.com", "consent": True}).encode()
        event = public_event("/newsletter/subscriptions", {})
        event.update(isBase64Encoded=True, body=base64.b64encode(body).decode())
        self.assertEqual(newsletter.handler(event, None)["statusCode"], 202)
        bad = dict(event, body="not base64!")
        self.assertEqual(newsletter.handler(bad, None)["statusCode"], 400)

    def test_responses_allow_only_the_storefront_origin(self):
        response = self.subscribe()
        self.assertEqual(response["headers"]["access-control-allow-origin"], "https://booknook.example")

    def test_unsubscribe_answer_does_not_reveal_token_validity(self):
        response = newsletter.handler(public_event("/newsletter/unsubscribe", {"token": "y" * 43}), None)
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(self.table.updates, [])


if __name__ == "__main__":
    unittest.main()
