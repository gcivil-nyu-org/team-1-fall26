"""The about and privacy pages Google's OAuth consent screen links to."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from calendars import google, sync


class PublicPagesTests(TestCase):
    def test_both_pages_open_without_signing_in(self):
        for path in ("/about/", "/privacy/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
                self.assertEqual(self.client.post(path).status_code, 405)

    def test_both_pages_open_when_signed_in(self):
        self.client.force_login(get_user_model().objects.create_user("maya"))
        for name in ("about", "privacy"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)

    def test_about_and_the_sign_in_pages_link_to_the_privacy_policy(self):
        link = f'href="{reverse("privacy")}"'
        for name in ("about", "accounts:login", "accounts:signup"):
            with self.subTest(name=name):
                self.assertContains(self.client.get(reverse(name)), link)

    def test_privacy_page_matches_what_the_app_asks_google_for(self):
        """A new scope or import window needs a new policy, so fail here first."""
        email = "https://www.googleapis.com/auth/userinfo.email"
        events = "https://www.googleapis.com/auth/calendar.events.readonly"
        self.assertEqual(set(google.LOGIN_SCOPES), {"openid", email})
        self.assertEqual(set(google.SCOPES), {"openid", email, events})
        page = self.client.get(reverse("privacy"))
        self.assertContains(
            page,
            f"from {sync.PAST_DAYS} days ago to {sync.FUTURE_DAYS} days ahead",
        )
        self.assertContains(page, "Limited Use")

    def test_contact_address_shows_only_when_set(self):
        for name in ("about", "privacy"):
            with self.subTest(name=name):
                with override_settings(SUPPORT_EMAIL="help@example.test"):
                    self.assertContains(
                        self.client.get(reverse(name)), "mailto:help@example.test"
                    )
                with override_settings(SUPPORT_EMAIL=""):
                    self.assertNotContains(self.client.get(reverse(name)), "mailto:")
