"""One account in several families: inviting, accepting, switching and leaving."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts import services
from accounts.models import EmailAddress, GoogleIdentity, Membership, Workspace
from chat.models import ChatMessage
from checklists.models import Checklist
from events.models import Event

User = get_user_model()
PASSWORD = "ManyFamilies2026!"
PARENT, KID = Membership.Role.PARENT, Membership.Role.KID


def invite_path(message):
    """The invite link in an email, without the host."""
    line = next(li for li in message.body.splitlines() if "/accounts/invite/" in li)
    return "/accounts/invite/" + line.split("/accounts/invite/")[1]


class FamilyCase(TestCase):
    def setUp(self):
        self.maya = self.account("maya")
        self.sam = self.account("sam")
        self.home = Workspace.objects.create(name="Reyes", primary_admin=self.maya)
        self.school = Workspace.objects.create(name="School", primary_admin=self.sam)

    def account(self, name, **extra):
        return User.objects.create_user(name, f"{name}@example.test", PASSWORD, **extra)

    def client_for(self, user):
        client = Client()
        client.force_login(user, "django.contrib.auth.backends.ModelBackend")
        return client

    def join(self, workspace, user, role=PARENT):
        return Membership.objects.create(
            workspace=workspace,
            user=user,
            role=role,
            invited_by=workspace.primary_admin,
            accepted_at=timezone.now(),
        )

    def send_invite(self, workspace, email, role=PARENT):
        return self.client_for(workspace.primary_admin).post(
            reverse("accounts:manage_members", args=[workspace.pk]),
            {"email": email, "role": role},
            follow=True,
        )

    def link(self, membership, **kwargs):
        token = services.make_invite_token(membership, **kwargs)
        return reverse("accounts:accept_invite", args=[token])

    def plan(self, workspace, title, **extra):
        start = timezone.now() + timedelta(hours=1)
        return Event.objects.create(
            workspace=workspace,
            created_by=workspace.primary_admin,
            title=title,
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            **extra,
        )


class InviteExistingAccountTests(FamilyCase):
    def test_an_existing_user_is_invited_signs_in_and_joins(self):
        accounts = User.objects.count()
        page = self.send_invite(self.school, "MAYA@example.test")

        self.assertContains(page, "Invite emailed to maya@example.test")
        self.assertEqual(User.objects.count(), accounts)
        self.assertEqual(mail.outbox[0].to, ["maya@example.test"])
        self.assertIn("already has a Syncmily account", mail.outbox[0].body)
        path = invite_path(mail.outbox[0])

        visitor = Client()
        landing = visitor.get(path)
        self.assertContains(landing, "Sign in to continue")
        self.assertNotContains(landing, "new_password1")
        # The password sign-in leads straight back to the invite.
        signed_in = visitor.post(
            reverse("accounts:login"), {"username": "maya", "password": PASSWORD}
        )
        self.assertRedirects(signed_in, path, fetch_redirect_response=False)
        self.assertContains(visitor.get(path), "Join the workspace")
        self.assertTrue(Membership.objects.get(workspace=self.school).is_pending)

        joined = visitor.post(path, {"action": "accept"}, follow=True)
        self.assertContains(joined, "School")
        self.assertFalse(Membership.objects.get(workspace=self.school).is_pending)
        self.assertEqual(
            [entry["workspace"] for entry in services.user_workspaces(self.maya)],
            [self.home, self.school],
        )
        self.assertTrue(self.maya.check_password(PASSWORD))

    def test_a_pending_invite_gives_no_access(self):
        event = self.plan(self.school, "School trip")
        self.send_invite(self.school, "maya@example.test")
        maya = self.client_for(self.maya)
        for path in (
            reverse("events:detail", args=[event.pk]),
            reverse("events:workspace_list", args=[self.school.pk]),
            reverse("chat:workspace_chat", args=[self.school.pk]),
            reverse("checklists:list", args=[self.school.pk]),
        ):
            self.assertEqual(maya.get(path).status_code, 404, path)

    def test_the_admin_never_learns_the_username_before_they_join(self):
        page = self.send_invite(self.school, "maya@example.test")
        self.assertContains(page, "maya@example.test")
        self.assertNotIn("maya", page.content.decode().replace("maya@example.test", ""))

    def test_waiting_invites_show_on_the_dashboard_and_can_be_declined(self):
        self.send_invite(self.school, "maya@example.test", KID)
        maya = self.client_for(self.maya)
        page = maya.get(reverse("accounts:dashboard"))
        self.assertContains(page, "Answer the invite")
        # A waiting kid invite takes nothing away from an adult.
        self.assertTrue(services.can_create_workspace(self.maya))

        membership = Membership.objects.get(workspace=self.school)
        maya.post(self.link(membership), {"action": "decline"})
        self.assertFalse(Membership.objects.filter(pk=membership.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.maya.pk).exists())

    def test_duplicates_are_refused_with_the_reason(self):
        self.send_invite(self.school, "maya@example.test")
        again = self.send_invite(self.school, "Maya@Example.test")
        self.assertContains(again, "already has an invite waiting")

        Membership.objects.update(accepted_at=timezone.now())
        member = self.send_invite(self.school, "maya@example.test")
        self.assertContains(member, "already in your workspace")
        own = self.send_invite(self.school, "sam@example.test")
        self.assertContains(own, "already in your workspace")
        self.assertEqual(Membership.objects.count(), 1)

        # The service refuses too, for two posts that both passed the form.
        with self.assertRaises(services.InviteRefused):
            services.invite_member(
                workspace=self.school,
                invited_by=self.sam,
                email="maya@example.test",
                role=KID,
            )

    def test_an_invite_never_revives_a_switched_off_account(self):
        User.objects.filter(pk=self.maya.pk).update(is_active=False)
        page = self.send_invite(self.school, "maya@example.test")
        self.assertContains(page, "can&#x27;t be invited")
        self.assertFalse(Membership.objects.exists())

    def test_cancelling_an_invite_keeps_the_invited_account(self):
        solo = self.account("solo")
        self.send_invite(self.school, "solo@example.test")
        membership = Membership.objects.get(user=solo)
        self.client_for(self.sam).post(
            reverse("accounts:remove_member", args=[self.school.pk, membership.pk])
        )
        self.assertFalse(Membership.objects.filter(pk=membership.pk).exists())
        self.assertTrue(User.objects.filter(pk=solo.pk, is_active=True).exists())

    def test_old_invites_are_purged_without_the_account(self):
        self.send_invite(self.school, "maya@example.test")
        later = timezone.now() + timedelta(days=15)
        self.assertEqual(services.purge_stale_invites(now=later), (1, 0))
        self.assertTrue(User.objects.filter(pk=self.maya.pk).exists())


class InviteLinkTests(FamilyCase):
    def setUp(self):
        super().setUp()
        self.invite = services.invite_member(
            workspace=self.school,
            invited_by=self.sam,
            email="maya@example.test",
            role=PARENT,
        )

    def test_another_account_cannot_use_the_link(self):
        outsider = self.client_for(self.account("outsider"))
        for method in (outsider.get, outsider.post):
            page = method(self.link(self.invite, emailed=True))
            self.assertEqual(page.status_code, 409)
            self.assertNotContains(page, "School", status_code=409)
        self.invite.refresh_from_db()
        self.assertTrue(self.invite.is_pending)

    def test_signed_out_posts_change_nothing(self):
        Client().post(
            self.link(self.invite, emailed=True),
            {"new_password1": "Taken-Over-99!", "new_password2": "Taken-Over-99!"},
        )
        self.maya.refresh_from_db()
        self.invite.refresh_from_db()
        self.assertTrue(self.maya.check_password(PASSWORD))
        self.assertTrue(self.invite.is_pending)

    def test_expired_link_says_so_even_when_freshly_signed(self):
        Membership.objects.filter(pk=self.invite.pk).update(
            invited_at=timezone.now() - timedelta(days=8)
        )
        self.invite.refresh_from_db()
        page = self.client_for(self.maya).post(self.link(self.invite))
        self.assertContains(page, "This invite has expired", status_code=400)
        self.invite.refresh_from_db()
        self.assertTrue(self.invite.is_pending)
        members = self.client_for(self.sam).get(
            reverse("accounts:workspace_detail", args=[self.school.pk])
        )
        self.assertContains(members, "This link no longer works")
        self.assertEqual(services.pending_invitations(self.maya), [])

    def test_invalid_replaced_and_reused_links(self):
        maya = self.client_for(self.maya)
        bad = maya.get(reverse("accounts:accept_invite", args=["nope"]))
        self.assertContains(bad, "doesn’t work", status_code=400)

        old = self.link(self.invite)
        services.reissue_invite(self.invite)
        self.assertEqual(maya.post(old).status_code, 400)

        current = self.link(self.invite)
        maya.post(current)
        again = maya.post(current, follow=True)
        self.assertContains(again, "already in School")
        self.assertEqual(Membership.objects.filter(user=self.maya).count(), 1)

    def test_a_link_replaced_while_the_page_is_open_cannot_win(self):
        stale = services.read_invite(services.make_invite_token(self.invite))[0]
        services.reissue_invite(self.invite)
        for answer in (services.accept_invitation, services.decline_invitation):
            with self.assertRaises(services.InviteAlreadyUsed):
                answer(stale, user=self.maya)

    def test_an_unconfirmed_address_must_be_proven_first(self):
        services.start_email_verification(self.maya)
        maya = self.client_for(self.maya)
        copied = self.link(self.invite)
        self.assertContains(maya.get(copied), "Confirm your email address first")
        self.assertEqual(maya.post(copied).status_code, 403)
        self.assertNotContains(
            maya.get(reverse("accounts:dashboard")), "Answer the invite"
        )
        self.invite.refresh_from_db()
        self.assertTrue(self.invite.is_pending)

        # The link from the email shows they read that mailbox, so it is enough.
        maya.post(self.link(self.invite, emailed=True))
        self.invite.refresh_from_db()
        self.assertFalse(self.invite.is_pending)
        self.assertTrue(services.email_verified(self.maya))


class InviteNewPersonTests(FamilyCase):
    def test_a_new_person_registers_through_the_invite(self):
        self.send_invite(self.home, "new@example.test", KID)
        path = invite_path(mail.outbox[0])
        visitor = Client()
        self.assertContains(visitor.get(path), "new_password1")
        visitor.post(path, {"new_password1": PASSWORD, "new_password2": PASSWORD})
        person = User.objects.get(email="new@example.test")
        self.assertEqual(int(visitor.session["_auth_user_id"]), person.pk)
        self.assertTrue(person.is_active)
        self.assertTrue(services.email_verified(person))

    def test_two_families_invite_one_new_address(self):
        self.send_invite(self.home, "new@example.test")
        first = invite_path(mail.outbox[0])
        page = self.send_invite(self.school, "new@example.test", KID)
        # One email a day to one address: the second admin shares the link.
        self.assertContains(page, "a lot of invites to one address")
        self.assertEqual(User.objects.filter(email="new@example.test").count(), 1)

        visitor = Client()
        visitor.post(first, {"new_password1": PASSWORD, "new_password2": PASSWORD})
        second = Membership.objects.get(workspace=self.school)
        self.assertTrue(second.is_pending)
        visitor.post(self.link(second))
        person = User.objects.get(email="new@example.test")
        self.assertEqual(
            [entry["role"] for entry in services.user_workspaces(person)],
            [PARENT, KID],
        )

    def test_an_admin_cannot_use_their_copy_of_a_link_to_enter_another_family(self):
        """Both families invited one new address. The first admin finishes the sign-up
        with the link from their own page; the other family stays closed."""
        for workspace in (self.home, self.school):
            self.send_invite(workspace, "new@example.test")
        ours = Membership.objects.get(workspace=self.home)
        theirs = Membership.objects.get(workspace=self.school)
        impostor = Client()
        impostor.post(
            self.link(ours), {"new_password1": PASSWORD, "new_password2": PASSWORD}
        )
        account = User.objects.get(email="new@example.test")
        self.assertFalse(services.email_verified(account))
        self.assertNotContains(
            impostor.get(reverse("accounts:dashboard")), "Answer the invite"
        )
        self.assertEqual(impostor.post(self.link(theirs)).status_code, 403)
        theirs.refresh_from_db()
        self.assertTrue(theirs.is_pending)

    def test_cancelling_one_invite_keeps_the_other_familys(self):
        for workspace in (self.home, self.school):
            self.send_invite(workspace, "new@example.test")
        ours = Membership.objects.get(workspace=self.home)
        services.remove_member(
            workspace=self.home, removed_by=self.maya, membership_id=ours.pk
        )
        theirs = Membership.objects.get(workspace=self.school)
        services.remove_member(
            workspace=self.school, removed_by=self.sam, membership_id=theirs.pk
        )
        # Nobody ever used the placeholder, so it goes with the last invite.
        self.assertFalse(User.objects.filter(email="new@example.test").exists())

    @override_settings(GOOGLE_CLIENT_ID="id", GOOGLE_CLIENT_SECRET="secret")
    def test_a_new_person_can_answer_with_google(self):
        self.send_invite(self.home, "new@example.test")
        path = invite_path(mail.outbox[0])
        visitor = Client()
        self.assertContains(visitor.get(path), "Continue with Google")
        with patch(
            "accounts.views.google.login_authorization_url",
            return_value=("https://accounts.google.com/", "state-1", "verifier"),
        ):
            visitor.post(reverse("accounts:google_login"))
        claims = {"sub": "g-1", "email": "new@example.test", "email_verified": True}
        with patch("accounts.views.google.verify_login", return_value=claims):
            back = visitor.get(
                reverse("accounts:google_login_callback"),
                {"state": "state-1", "code": "code"},
            )
        self.assertRedirects(back, path, fetch_redirect_response=False)
        visitor.post(path)
        person = GoogleIdentity.objects.get(subject="g-1").user
        self.assertEqual(User.objects.filter(email="new@example.test").count(), 1)
        self.assertEqual(services.get_family_context(person)["workspace"], self.home)


class ManyFamiliesTests(FamilyCase):
    def setUp(self):
        super().setUp()
        self.friends = Workspace.objects.create(
            name="Friends", primary_admin=self.account("lee")
        )
        self.join(self.school, self.maya, KID)
        self.join(self.friends, self.maya, PARENT)
        self.browser = self.client_for(self.maya)
        self.places = (self.home, self.school, self.friends)

    def switch(self, workspace, next_url=""):
        return self.browser.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": workspace.pk, "next": next_url},
        )

    def test_three_families_three_roles(self):
        self.assertEqual(
            [entry["role_label"] for entry in services.user_workspaces(self.maya)],
            ["Primary admin", "Kid", "Secondary admin"],
        )
        expected = {self.home: 200, self.school: 403, self.friends: 200}
        for workspace, status in expected.items():
            page = self.browser.get(
                reverse("events:workspace_create", args=[workspace.pk])
            )
            self.assertEqual(page.status_code, status, workspace.name)
            # Only the family they run lets them manage members.
            members = self.browser.get(
                reverse("accounts:manage_members", args=[workspace.pk])
            )
            self.assertEqual(
                members.status_code, 200 if workspace == self.home else 403
            )

    @override_settings(TIME_ZONE="America/New_York")
    def test_switching_shows_only_the_active_family(self):
        for now in (
            datetime(2026, 12, 15, 17, tzinfo=UTC),
            datetime(2026, 12, 16, 4, 30, tzinfo=UTC),
            datetime(2027, 1, 1, 4, 30, tzinfo=UTC),
        ):
            with self.subTest(now=now), patch(
                "django.utils.timezone.now", return_value=now
            ):
                self.browser = self.client_for(self.maya)
                plans = {
                    workspace: self.plan(workspace, f"{workspace.name} plan")
                    for workspace in self.places
                }
                for workspace in self.places:
                    self.switch(workspace)
                    event_date = timezone.localdate(
                        plans[workspace].starts_at
                    ).isoformat()
                    for path, params in (
                        (reverse("accounts:dashboard"), {}),
                        (reverse("events:list"), {"view": "upcoming"}),
                        (reverse("events:list"), {"view": "month", "date": event_date}),
                        (reverse("events:list"), {"view": "day", "date": event_date}),
                    ):
                        with self.subTest(
                            workspace=workspace.name, path=path, params=params
                        ):
                            page = self.browser.get(path, params)
                            for other in self.places:
                                check = (
                                    self.assertContains
                                    if other == workspace
                                    else self.assertNotContains
                                )
                                check(page, f"{other.name} plan")
                            self.assertEqual(
                                page.context["shell"]["workspace"], workspace
                            )

    def test_switching_from_one_plan_does_not_bounce_back(self):
        event = self.plan(self.home, "Dentist")
        checklist = Checklist.objects.create(
            workspace=self.home, created_by=self.maya, title="Bag"
        )
        for path in (
            reverse("events:detail", args=[event.pk]),
            reverse("events:edit", args=[event.pk]),
            reverse("checklists:detail", args=[checklist.pk]),
            reverse("checklists:create", args=[self.home.pk]),
            reverse("accounts:family_home", args=[self.home.pk]),
        ):
            self.assertRedirects(
                self.switch(self.friends, path), reverse("accounts:dashboard")
            )

    def test_opening_a_plan_makes_its_family_active(self):
        event = self.plan(self.friends, "Picnic")
        self.switch(self.home)
        page = self.browser.get(reverse("events:detail", args=[event.pk]))
        self.assertEqual(page.context["shell"]["workspace"], self.friends)

    def test_creating_another_family_keeps_the_rest(self):
        self.browser.post(reverse("accounts:create_workspace"), {"name": "Book club"})
        self.assertEqual(len(services.user_workspaces(self.maya)), 4)

    def test_joining_a_family_does_not_change_the_default_one(self):
        self.assertEqual(services.get_family_context(self.maya)["workspace"], self.home)

    def test_an_admin_cannot_touch_a_members_other_families(self):
        sam = self.client_for(self.sam)
        elsewhere = Membership.objects.get(workspace=self.friends, user=self.maya)
        for workspace in (self.school, self.friends):
            sam.post(
                reverse("accounts:remove_member", args=[workspace.pk, elsewhere.pk])
            )
        self.assertTrue(Membership.objects.filter(pk=elsewhere.pk).exists())
        for name in ("manage_members", "workspace_detail", "leave_workspace"):
            path = reverse(f"accounts:{name}", args=[self.friends.pk])
            method = sam.post if name == "leave_workspace" else sam.get
            self.assertEqual(method(path).status_code, 404, name)
        page = sam.get(reverse("accounts:workspace_detail", args=[self.school.pk]))
        self.assertNotContains(page, "Friends")
        self.assertNotContains(page, "Reyes")

    def test_a_kid_everywhere_cannot_create_or_leave(self):
        kid = self.account("kid")
        self.join(self.home, kid, KID)
        self.assertFalse(services.can_create_workspace(kid))
        path = reverse("accounts:leave_workspace", args=[self.home.pk])
        self.assertEqual(self.client_for(kid).post(path).status_code, 403)
        self.assertTrue(Membership.objects.filter(user=kid).exists())


class LeaveTests(FamilyCase):
    def setUp(self):
        super().setUp()
        self.membership = self.join(self.school, self.maya)
        self.browser = self.client_for(self.maya)
        self.leave_url = reverse("accounts:leave_workspace", args=[self.school.pk])

    def test_leaving_keeps_the_account_and_other_families(self):
        ours = self.plan(self.home, "Home plan")
        ours.participants.set([self.maya])
        drive = self.plan(
            self.school, "Pickup", requires_transport=True, dropoff_driver=self.maya
        )
        made = self.plan(self.school, "Fair")
        Event.objects.filter(pk=made.pk).update(created_by=self.maya)
        for workspace in (self.home, self.school):
            ChatMessage.objects.create(
                workspace=workspace, sender=self.maya, content="Hi"
            )
        self.browser.get(reverse("events:workspace_list", args=[self.school.pk]))

        page = self.browser.post(self.leave_url, follow=True)

        self.assertContains(page, "You left School")
        self.assertEqual(page.context["shell"]["workspace"], self.home)
        self.maya.refresh_from_db()
        self.assertTrue(self.maya.is_active)
        self.assertFalse(Membership.objects.filter(pk=self.membership.pk).exists())
        self.assertEqual(ours.participants.get(), self.maya)
        self.assertEqual(ChatMessage.objects.get().workspace, self.home)
        drive.refresh_from_db()
        made.refresh_from_db()
        self.assertIsNone(drive.dropoff_driver)
        self.assertEqual(made.created_by, self.sam)
        self.assertEqual(
            self.browser.get(reverse("events:detail", args=[made.pk])).status_code, 404
        )

    def test_leaving_the_only_family_keeps_the_account(self):
        solo = self.account("solo")
        self.join(self.school, solo)
        self.client_for(solo).post(self.leave_url)
        self.assertTrue(self.client.login(username="solo", password=PASSWORD))
        # They can be invited back with the same account.
        self.send_invite(self.school, "solo@example.test")
        self.assertTrue(Membership.objects.get(user=solo).is_pending)

    def test_the_primary_admin_cannot_leave(self):
        path = reverse("accounts:leave_workspace", args=[self.home.pk])
        self.assertEqual(self.browser.post(path).status_code, 403)
        self.home.refresh_from_db()
        self.assertEqual(self.home.primary_admin, self.maya)

    def test_leaving_needs_a_post_and_a_membership(self):
        self.assertEqual(self.browser.get(self.leave_url).status_code, 405)
        stranger = self.client_for(self.account("stranger"))
        self.assertEqual(stranger.post(self.leave_url).status_code, 404)
        self.assertTrue(Membership.objects.filter(pk=self.membership.pk).exists())


class GoogleOwnerTests(FamilyCase):
    def test_invites_follow_the_address_to_its_proven_owner(self):
        """Someone signed up with an address they never confirmed. Its real owner signs
        in with Google and gets the address and its invites."""
        services.start_email_verification(self.maya)
        invite = services.invite_member(
            workspace=self.school,
            invited_by=self.sam,
            email="maya@example.test",
            role=PARENT,
        )
        owner = services.user_for_google_account("g-9", "maya@example.test")
        invite.refresh_from_db()
        self.assertEqual(invite.user, owner)
        self.assertTrue(invite.is_pending)
        self.assertTrue(User.objects.filter(pk=self.maya.pk).exists())
        self.assertFalse(EmailAddress.objects.filter(user=owner).exists())
