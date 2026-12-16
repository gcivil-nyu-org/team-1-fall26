from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Membership, Workspace


class FamilyTabTests(TestCase):
    """#224: the Family tab shows only for someone who can open the Family page. For
    a kid or a co-parent it used to link to the dashboard, a second Calendar tab."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_user(username="ana")
        cls.parent = User.objects.create_user(username="mateo")
        cls.kid = User.objects.create_user(username="lucia")
        cls.loner = User.objects.create_user(username="sam")
        cls.workspace = Workspace.objects.create(name="Reyes", primary_admin=cls.admin)
        for user, role in (
            (cls.parent, Membership.Role.PARENT),
            (cls.kid, Membership.Role.KID),
        ):
            Membership.objects.create(
                workspace=cls.workspace,
                user=user,
                role=role,
                invited_by=cls.admin,
                accepted_at=timezone.now(),
            )
        cls.family_url = reverse("accounts:workspace_detail", args=[cls.workspace.pk])

    def nav(self, user):
        self.client.force_login(user)
        page = self.client.get(reverse("accounts:dashboard")).content.decode()
        start = page.find('<nav class="nav" aria-label="Main">')
        # Someone with no family yet gets no main nav at all.
        return page if start == -1 else page[start : page.index("</nav>", start)]

    def test_primary_admin_gets_the_family_page(self):
        nav = self.nav(self.admin)
        self.assertIn(f'href="{self.family_url}"', nav)
        self.assertIn(">Family</a>", nav)
        self.assertNotIn("Members", nav)

    def test_family_page_still_manages_people(self):
        self.client.force_login(self.admin)
        page = self.client.get(self.family_url)
        self.assertContains(page, "<title>Family | Syncmily</title>", html=True)
        self.assertContains(page, '<h2 id="members-heading">Family</h2>', html=True)
        self.assertNotContains(page, ">Members<")
        add_url = reverse("accounts:manage_members", args=[self.workspace.pk])
        self.assertContains(page, f'href="{add_url}"')
        self.assertContains(page, "Remove")
        for url in (
            add_url,
            reverse("accounts:family_home", args=[self.workspace.pk]),
        ):
            with self.subTest(url=url):
                self.assertContains(
                    self.client.get(url),
                    f'<a href="{self.family_url}">Family</a>',
                )

    def test_others_get_no_family_tab(self):
        for user in (self.parent, self.kid, self.loner):
            with self.subTest(user=user.username):
                nav = self.nav(user)
                self.assertNotIn(">Members</a>", nav)
                self.assertNotIn(">Family</a>", nav)
