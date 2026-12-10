from datetime import timedelta
from unittest.mock import patch

from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Membership, Workspace
from accounts.services import (
    ACTIVE_WORKSPACE_SESSION_KEY,
    get_family_context,
    remove_member,
)
from chat.models import ChatMessage
from checklists.models import Checklist
from events.models import Event
from events.routing import RouteEstimate
from events.trip import previous_event
from syncmily.asgi import application

User = get_user_model()
PASSWORD = "MultiWorkspace2026!"


class MultiWorkspaceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_a = User.objects.create_user(username="mw_admin_a", password=PASSWORD)
        cls.parent_a = User.objects.create_user(
            username="mw_parent_a", password=PASSWORD
        )
        cls.kid_a = User.objects.create_user(username="mw_kid_a", password=PASSWORD)
        cls.outsider = User.objects.create_user(
            username="mw_outsider", password=PASSWORD
        )

        cls.ws_a = Workspace.objects.create(
            name="Alpha Family", primary_admin=cls.admin_a
        )
        now = timezone.now()
        Membership.objects.create(
            workspace=cls.ws_a,
            user=cls.parent_a,
            role=Membership.Role.PARENT,
            invited_by=cls.admin_a,
            accepted_at=now,
        )
        Membership.objects.create(
            workspace=cls.ws_a,
            user=cls.kid_a,
            role=Membership.Role.KID,
            invited_by=cls.admin_a,
            accepted_at=now,
        )

        cls.ws_c = Workspace.objects.create(
            name="Gamma Family", primary_admin=cls.outsider
        )

    def test_primary_admin_can_create_second_workspace_and_switch(self):
        self.client.force_login(self.admin_a)
        res = self.client.post(
            reverse("accounts:create_workspace"),
            {"name": "Beta Family"},
        )
        ws_b = Workspace.objects.get(name="Beta Family")
        self.assertRedirects(
            res,
            reverse("accounts:workspace_detail", args=[ws_b.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(ws_b.primary_admin_id, self.admin_a.pk)
        self.assertEqual(self.ws_a.primary_admin_id, self.admin_a.pk)
        self.assertEqual(
            self.client.session.get(ACTIVE_WORKSPACE_SESSION_KEY), str(ws_b.pk)
        )

        # Create isolated events, chats, and checklists in A and B.
        start = timezone.now() + timedelta(days=1)
        Event.objects.create(
            workspace=self.ws_a,
            created_by=self.admin_a,
            title="Alpha Picnic",
            starts_at=start,
            ends_at=start + timedelta(hours=1),
        )
        Event.objects.create(
            workspace=ws_b,
            created_by=self.admin_a,
            title="Beta Meeting",
            starts_at=start,
            ends_at=start + timedelta(hours=1),
        )
        Checklist.objects.create(
            workspace=self.ws_a, created_by=self.admin_a, title="Alpha List"
        )
        Checklist.objects.create(
            workspace=ws_b, created_by=self.admin_a, title="Beta List"
        )
        ChatMessage.objects.create(
            workspace=self.ws_a, sender=self.admin_a, content="Hello Alpha"
        )
        ChatMessage.objects.create(
            workspace=ws_b, sender=self.admin_a, content="Hello Beta"
        )

        # Dashboard currently shows Beta Family.
        dash_b = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dash_b, "Beta Family")
        self.assertContains(dash_b, "Beta Meeting")
        self.assertNotContains(dash_b, "Alpha Picnic")
        self.assertContains(dash_b, "Primary admin")

        # Switch back to Alpha Family via workspace switcher.
        switch_res = self.client.post(
            reverse("accounts:switch_workspace"),
            {
                "workspace_id": str(self.ws_a.pk),
                "next": reverse("accounts:dashboard"),
            },
        )
        self.assertRedirects(switch_res, reverse("accounts:dashboard"))
        dash_a = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dash_a, "Alpha Family")
        self.assertContains(dash_a, "Alpha Picnic")
        self.assertNotContains(dash_a, "Beta Meeting")

        # Chat and Checklists stay isolated per workspace.
        chat_a = self.client.get(reverse("chat:workspace_chat", args=[self.ws_a.pk]))
        self.assertContains(chat_a, "Hello Alpha")
        self.assertNotContains(chat_a, "Hello Beta")
        cl_b = self.client.get(reverse("checklists:list", args=[ws_b.pk]))
        self.assertContains(cl_b, "Beta List")
        self.assertNotContains(cl_b, "Alpha List")

    def test_secondary_admin_creates_workspace_becomes_primary_admin_retains_role(self):
        self.client.force_login(self.parent_a)
        res = self.client.post(
            reverse("accounts:create_workspace"),
            {"name": "Parent Own Family"},
        )
        ws_own = Workspace.objects.get(name="Parent Own Family")
        self.assertEqual(res.status_code, 302)
        self.assertEqual(ws_own.primary_admin_id, self.parent_a.pk)

        # In new workspace, user is Primary Admin and can manage members.
        detail_own = self.client.get(
            reverse("accounts:workspace_detail", args=[ws_own.pk])
        )
        self.assertEqual(detail_own.status_code, 200)

        # In original workspace, user retains Secondary Admin role (403 on
        # workspace_detail, 200 on create_event).
        detail_a = self.client.get(
            reverse("accounts:workspace_detail", args=[self.ws_a.pk])
        )
        self.assertEqual(detail_a.status_code, 403)
        create_a = self.client.get(
            reverse("events:workspace_create", args=[self.ws_a.pk])
        )
        self.assertEqual(create_a.status_code, 200)

        # Switch to Alpha and check dashboard shows Secondary admin role.
        self.client.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": str(self.ws_a.pk)},
        )
        dash_a = self.client.get(reverse("accounts:dashboard"))
        self.assertContains(dash_a, "Alpha Family")
        self.assertNotContains(dash_a, "Add a family member")

    def test_user_can_hold_different_roles_across_workspaces(self):
        # User is Secondary Admin in ws_a, and Kid in ws_c.
        Membership.objects.create(
            workspace=self.ws_c,
            user=self.parent_a,
            role=Membership.Role.KID,
            invited_by=self.outsider,
            accepted_at=timezone.now(),
        )
        self.client.force_login(self.parent_a)

        # In Alpha (Parent), parent_a gets parent dashboard.
        self.client.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": str(self.ws_a.pk)},
        )
        dash_a = self.client.get(reverse("accounts:dashboard"))
        self.assertTemplateUsed(dash_a, "accounts/parent_dashboard.html")

        # In Gamma (Kid), parent_a gets kid dashboard and cannot create events there.
        self.client.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": str(self.ws_c.pk)},
        )
        dash_c = self.client.get(reverse("accounts:dashboard"))
        self.assertTemplateUsed(dash_c, "accounts/kid_dashboard.html")
        self.assertEqual(
            self.client.get(
                reverse("events:workspace_create", args=[self.ws_c.pk])
            ).status_code,
            403,
        )

    def test_kid_cannot_create_workspace(self):
        self.client.force_login(self.kid_a)
        res_post = self.client.post(
            reverse("accounts:create_workspace"),
            {"name": "Kids Only"},
        )
        self.assertEqual(res_post.status_code, 403)
        self.assertFalse(Workspace.objects.filter(name="Kids Only").exists())

        res_get = self.client.get(reverse("accounts:create_workspace"))
        self.assertRedirects(res_get, reverse("accounts:dashboard"))
        self.assertNotContains(
            self.client.get(reverse("accounts:dashboard")), "Create new family"
        )

    def test_unauthorized_workspace_switch_is_rejected_and_session_tamper_ignored(self):
        self.client.force_login(self.admin_a)
        res = self.client.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": str(self.ws_c.pk)},
        )
        self.assertEqual(res.status_code, 404)

        bad_uuid = self.client.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": "not-a-uuid"},
        )
        self.assertEqual(bad_uuid.status_code, 404)

        # Tampered session value falls back to authorized workspace, never Gamma.
        session = self.client.session
        session[ACTIVE_WORKSPACE_SESSION_KEY] = str(self.ws_c.pk)
        session.save()
        dash = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "Alpha Family")
        self.assertNotContains(dash, "Gamma Family")
        self.assertEqual(
            get_family_context(self.admin_a, workspace_id=self.ws_c.pk)["workspace"],
            self.ws_a,
        )

    def test_switch_workspace_translates_workspace_scoped_next_url(self):
        self.client.force_login(self.admin_a)
        self.client.post(reverse("accounts:create_workspace"), {"name": "Beta Family"})
        ws_b = Workspace.objects.get(name="Beta Family")

        next_events = (
            reverse("events:workspace_list", args=[ws_b.pk])
            + "?view=day&date=2026-12-10&timezone=America%2FNew_York"
        )
        res = self.client.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": str(self.ws_a.pk), "next": next_events},
        )
        expected = (
            reverse("events:workspace_list", args=[self.ws_a.pk])
            + "?view=day&date=2026-12-10&timezone=America%2FNew_York"
        )
        self.assertRedirects(res, expected, fetch_redirect_response=False)

    def test_unique_membership_constraint_prevents_duplicates(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Membership.objects.create(
                workspace=self.ws_a,
                user=self.parent_a,
                role=Membership.Role.PARENT,
                invited_by=self.admin_a,
            )

    def test_previous_event_in_trip_is_isolated_by_workspace(self):
        ws_b = Workspace.objects.create(name="Beta", primary_admin=self.admin_a)
        start = timezone.now() + timedelta(days=2)
        ev_b_earlier = Event.objects.create(
            workspace=ws_b,
            created_by=self.admin_a,
            title="Beta Morning",
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            location="JFK Airport",
            latitude=40.6413,
            longitude=-73.7781,
        )
        ev_a_later = Event.objects.create(
            workspace=self.ws_a,
            created_by=self.admin_a,
            title="Alpha Afternoon",
            starts_at=start + timedelta(hours=2),
            ends_at=start + timedelta(hours=3),
            location="Times Square",
            latitude=40.7580,
            longitude=-73.9855,
        )
        self.assertIsNone(previous_event(ev_a_later, self.admin_a))
        self.assertNotEqual(previous_event(ev_a_later, self.admin_a), ev_b_earlier)

    def test_removing_multi_workspace_member_keeps_other_workspace_intact(self):
        ws_b = Workspace.objects.create(name="Parent B", primary_admin=self.parent_a)
        membership_a = Membership.objects.get(workspace=self.ws_a, user=self.parent_a)
        removed_name = remove_member(
            workspace=self.ws_a,
            removed_by=self.admin_a,
            membership_id=membership_a.pk,
        )
        self.assertEqual(removed_name, "mw_parent_a")
        self.assertFalse(
            Membership.objects.filter(workspace=self.ws_a, user=self.parent_a).exists()
        )
        self.assertTrue(User.objects.filter(pk=self.parent_a.pk).exists())
        self.assertTrue(
            Workspace.objects.filter(pk=ws_b.pk, primary_admin=self.parent_a).exists()
        )

    def test_missing_location_shows_helpful_message_and_edit_link(self):
        start = timezone.now() + timedelta(days=1)
        event = Event.objects.create(
            workspace=self.ws_a,
            created_by=self.admin_a,
            title="No Place Yet",
            starts_at=start,
            ends_at=start + timedelta(hours=1),
        )
        self.client.force_login(self.admin_a)
        res = self.client.get(reverse("events:detail", args=[event.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(
            res, "No location set. Add a location to enable map directions."
        )
        self.assertContains(res, reverse("events:edit", args=[event.pk]))
        self.assertNotContains(res, "Google Maps Directions")
        self.assertNotContains(res, "Apple Maps Directions")

    def test_change_time_warns_on_insufficient_travel_time(self):
        start = timezone.now() + timedelta(days=3)
        ev1 = Event.objects.create(
            workspace=self.ws_a,
            created_by=self.admin_a,
            title="Brooklyn Class",
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            location="Brooklyn",
            latitude=40.6782,
            longitude=-73.9442,
        )
        ev1.participants.set([self.kid_a])
        ev2 = Event.objects.create(
            workspace=self.ws_a,
            created_by=self.admin_a,
            title="Queens Practice",
            starts_at=start + timedelta(hours=3),
            ends_at=start + timedelta(hours=4),
            location="Queens",
            latitude=40.7282,
            longitude=-73.7949,
            transport_mode=Event.TransportMode.DRIVING,
        )
        ev2.participants.set([self.kid_a])

        self.client.force_login(self.admin_a)
        new_start = timezone.localtime(ev1.ends_at) + timedelta(minutes=10)
        new_end = new_start + timedelta(hours=1)
        with patch(
            "events.travel_conflicts.estimate_travel_time",
            return_value=RouteEstimate(35, "estimated"),
        ):
            res = self.client.post(
                reverse("events:change_time", args=[ev2.pk]),
                {
                    "starts_date": new_start.strftime("%Y-%m-%d"),
                    "starts_time": new_start.strftime("%H:%M"),
                    "ends_date": new_end.strftime("%Y-%m-%d"),
                    "ends_time": new_end.strftime("%H:%M"),
                },
                follow=True,
            )
        self.assertContains(res, "Time changed.")
        self.assertContains(res, "Travel time warning:")


class MultiWorkspaceChatIsolationTests(TransactionTestCase):
    async def test_user_can_switch_between_authorized_workspace_sockets(self):
        user_a = await User.objects.acreate_user(
            username="ws_chat_a", password=PASSWORD
        )
        user_b = await User.objects.acreate_user(
            username="ws_chat_b", password=PASSWORD
        )
        ws_a = await Workspace.objects.acreate(name="Chat A", primary_admin=user_a)
        ws_b = await Workspace.objects.acreate(name="Chat B", primary_admin=user_a)
        ws_c = await Workspace.objects.acreate(name="Chat C", primary_admin=user_b)

        headers = [(b"host", b"localhost"), (b"origin", b"http://localhost:8000")]
        comm_a = WebsocketCommunicator(
            application, f"/ws/chat/{ws_a.pk}/", headers=headers
        )
        comm_a.scope["user"] = user_a
        comm_b = WebsocketCommunicator(
            application, f"/ws/chat/{ws_b.pk}/", headers=headers
        )
        comm_b.scope["user"] = user_a
        comm_c = WebsocketCommunicator(
            application, f"/ws/chat/{ws_c.pk}/", headers=headers
        )
        comm_c.scope["user"] = user_a

        try:
            connected_a, _ = await comm_a.connect()
            connected_b, _ = await comm_b.connect()
            connected_c, _ = await comm_c.connect()
            self.assertTrue(connected_a)
            self.assertTrue(connected_b)
            # Unauthorized workspace C is rejected with 4403.
            self.assertTrue(connected_c)
            msg = await comm_c.receive_output(timeout=2)
            self.assertEqual(msg["type"], "websocket.close")
            self.assertEqual(msg["code"], 4403)

            await comm_a.send_json_to({"type": "chat_message", "content": "Msg in A"})
            recv_a = await comm_a.receive_json_from()
            self.assertEqual(recv_a["content"], "Msg in A")
            self.assertTrue(await comm_b.receive_nothing())
        finally:
            await comm_a.disconnect()
            await comm_b.disconnect()
            await comm_c.disconnect()
