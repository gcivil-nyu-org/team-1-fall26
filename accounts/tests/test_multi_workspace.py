from datetime import timedelta
from unittest.mock import MagicMock, patch

from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core import signing
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, IntegrityError, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.forms import WORKSPACE_SUBMISSION_SALT
from accounts.models import Membership, Workspace
from accounts.services import (
    ACTIVE_WORKSPACE_SESSION_KEY,
    _context_for_workspace,
    can_create_workspace,
    email_verification_token,
    get_active_family_context,
    get_family_context,
    is_kid_account,
    remove_member,
    set_active_workspace,
    start_email_verification,
    sync_active_workspace,
    user_workspaces,
)
from calendars.models import CalendarConnection
from chat import registry as chat_registry
from chat.models import ChatMessage
from checklists.models import Checklist
from events.models import Event
from events.routing import RouteEstimate
from events.trip import previous_event
from syncmily.asgi import application
from syncmily.safety import QuotaExceeded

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
        self.assertNotContains(
            dash_a, reverse("accounts:manage_members", args=[self.ws_a.pk])
        )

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

        # In Gamma (Kid), parent_a gets the kid dashboard: plans can be added there,
        # lists can't be started.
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
            200,
        )
        self.assertEqual(
            self.client.get(
                reverse("checklists:create", args=[self.ws_c.pk])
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
            self.client.get(reverse("accounts:dashboard")), "Create new workspace"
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

    def test_missing_location_is_left_out_and_edit_can_add_it(self):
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
        self.assertNotContains(res, "Where: ")
        self.assertContains(res, reverse("events:edit", args=[event.pk]))
        self.assertNotContains(res, "Directions")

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


class MultiWorkspaceEdgeAndCoverageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username="mw_edge_admin",
            email="mw_edge_admin@example.test",
            password=PASSWORD,
        )
        cls.parent2 = User.objects.create_user(
            username="mw_edge_parent2",
            email="mw_edge_parent2@example.test",
            password=PASSWORD,
        )
        cls.kid = User.objects.create_user(username="mw_edge_kid", password=PASSWORD)
        cls.ws_a = Workspace.objects.create(name="Edge Alpha", primary_admin=cls.admin)
        cls.ws_b = Workspace.objects.create(name="Edge Beta", primary_admin=cls.admin)
        now = timezone.now()
        Membership.objects.create(
            workspace=cls.ws_a,
            user=cls.parent2,
            role=Membership.Role.PARENT,
            invited_by=cls.admin,
            accepted_at=now,
        )
        Membership.objects.create(
            workspace=cls.ws_b,
            user=cls.parent2,
            role=Membership.Role.PARENT,
            invited_by=cls.admin,
            accepted_at=now,
        )
        Membership.objects.create(
            workspace=cls.ws_a,
            user=cls.kid,
            role=Membership.Role.KID,
            invited_by=cls.admin,
            accepted_at=now,
        )

    def test_service_helpers_handle_anonymous_inactive_and_invalid_ids(self):
        anon = AnonymousUser()
        self.assertFalse(is_kid_account(anon))
        self.assertFalse(can_create_workspace(anon))
        self.assertEqual(user_workspaces(anon), [])
        self.assertIsNone(get_family_context(anon))
        self.assertIsNone(_context_for_workspace(self.kid, self.ws_b))
        self.assertEqual(
            get_family_context(self.admin, workspace_id="not-a-uuid")["workspace"],
            self.ws_a,
        )

        rf = RequestFactory()
        req = rf.get("/")
        req.user = self.admin
        req.session = {ACTIVE_WORKSPACE_SESSION_KEY: str(self.ws_a.pk)}
        sync_active_workspace(req, None)
        set_active_workspace(req, None)
        self.assertNotIn(ACTIVE_WORKSPACE_SESSION_KEY, req.session)

        outsider_ws = Workspace.objects.create(
            name="Foreign WS", primary_admin=self.parent2
        )
        no_ws_user = User.objects.create_user(username="mw_no_ws", password=PASSWORD)
        req.user = no_ws_user
        req.session = {ACTIVE_WORKSPACE_SESSION_KEY: str(outsider_ws.pk)}
        self.assertIsNone(get_active_family_context(req))
        self.assertNotIn(ACTIVE_WORKSPACE_SESSION_KEY, req.session)

    def test_create_workspace_submission_token_dedup_and_pruning(self):
        self.client.force_login(self.admin)
        # Bad/foreign/empty submission tokens fall back safely without crashing.
        bad_token_res = self.client.post(
            reverse("accounts:create_workspace"),
            {"name": "Fallback Token WS", "submission_token": "not-valid-sig"},
        )
        self.assertEqual(bad_token_res.status_code, 302)
        foreign_token = signing.dumps(
            {"user": self.parent2.pk, "nonce": "abc"},
            salt=WORKSPACE_SUBMISSION_SALT,
        )
        foreign_res = self.client.post(
            reverse("accounts:create_workspace"),
            {"name": "Foreign Token WS", "submission_token": foreign_token},
        )
        self.assertEqual(foreign_res.status_code, 302)

        # Valid signed token prevents duplicate creation on double POST.
        get_page = self.client.get(reverse("accounts:create_workspace"))
        token = get_page.context["form"]["submission_token"].value()
        first = self.client.post(
            reverse("accounts:create_workspace"),
            {"name": "Dedup WS", "submission_token": token},
        )
        second = self.client.post(
            reverse("accounts:create_workspace"),
            {"name": "Dedup WS Differing", "submission_token": token},
        )
        self.assertEqual(first["Location"], second["Location"])
        self.assertEqual(Workspace.objects.filter(name="Dedup WS").count(), 1)

        # Submitting >10 distinct tokens prunes oldest entries cleanly.
        for idx in range(11):
            tok = signing.dumps(
                {"user": self.admin.pk, "nonce": f"nonce-{idx}"},
                salt=WORKSPACE_SUBMISSION_SALT,
            )
            self.client.post(
                reverse("accounts:create_workspace"),
                {"name": f"Prune WS {idx}", "submission_token": tok},
            )
        self.assertLessEqual(
            len(self.client.session.get("workspace_submission_map", {})), 10
        )

    def test_switch_workspace_respects_roles_and_scoped_urls(self):
        self.client.force_login(self.parent2)
        # Secondary admin switching from workspace_detail falls back to dashboard.
        res_admin_page = self.client.post(
            reverse("accounts:switch_workspace"),
            {
                "workspace_id": str(self.ws_b.pk),
                "next": reverse("accounts:workspace_detail", args=[self.ws_a.pk]),
            },
        )
        self.assertRedirects(
            res_admin_page,
            reverse("accounts:dashboard"),
            fetch_redirect_response=False,
        )

        # Caregiver switching from /events/workspaces/<id>/new/ keeps new-event path.
        res_new_event = self.client.post(
            reverse("accounts:switch_workspace"),
            {
                "workspace_id": str(self.ws_a.pk),
                "next": reverse("events:workspace_create", args=[self.ws_b.pk]),
            },
        )
        self.assertRedirects(
            res_new_event,
            reverse("events:workspace_create", args=[self.ws_a.pk]),
            fetch_redirect_response=False,
        )

        # Caregiver switching from /checklists/workspaces/<id>/ keeps checklist path.
        res_checklists = self.client.post(
            reverse("accounts:switch_workspace"),
            {
                "workspace_id": str(self.ws_b.pk),
                "next": reverse("checklists:list", args=[self.ws_a.pk]),
            },
        )
        self.assertRedirects(
            res_checklists,
            reverse("checklists:list", args=[self.ws_b.pk]),
            fetch_redirect_response=False,
        )

        # Non-scoped next URL passes through; empty next falls back to dashboard.
        res_profile = self.client.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": str(self.ws_a.pk), "next": reverse("accounts:profile")},
        )
        self.assertRedirects(
            res_profile, reverse("accounts:profile"), fetch_redirect_response=False
        )
        res_empty = self.client.post(
            reverse("accounts:switch_workspace"),
            {"workspace_id": str(self.ws_b.pk)},
        )
        self.assertRedirects(
            res_empty, reverse("accounts:dashboard"), fetch_redirect_response=False
        )

        # Kid switching onto caregiver-only event create falls back to dashboard.
        self.client.force_login(self.kid)
        res_kid_new = self.client.post(
            reverse("accounts:switch_workspace"),
            {
                "workspace_id": str(self.ws_a.pk),
                "next": reverse("events:workspace_create", args=[self.ws_a.pk]),
            },
        )
        self.assertRedirects(
            res_kid_new, reverse("accounts:dashboard"), fetch_redirect_response=False
        )

    def test_checklist_isolation_across_workspaces(self):
        cl_a = Checklist.objects.create(
            workspace=self.ws_a, title="Alpha Pack", created_by=self.admin
        )
        cl_b = Checklist.objects.create(
            workspace=self.ws_b, title="Beta Pack", created_by=self.admin
        )
        self.client.force_login(self.admin)
        res_a = self.client.get(reverse("checklists:list", args=[self.ws_a.pk]))
        self.assertContains(res_a, "Alpha Pack")
        self.assertNotContains(res_a, "Beta Pack")

        # Non-member (kid in ws_a only) cannot view ws_b's checklists.
        self.client.force_login(self.kid)
        self.assertEqual(
            self.client.get(
                reverse("checklists:list", args=[self.ws_b.pk])
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("checklists:detail", args=[cl_b.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("checklists:detail", args=[cl_a.pk])).status_code,
            200,
        )

    def test_remove_member_revokes_only_target_workspace_connections_and_sockets(self):
        Membership.objects.get(workspace=self.ws_a, user=self.parent2)
        conn = CalendarConnection.objects.create(
            user=self.parent2,
            workspace=self.ws_a,
            provider=CalendarConnection.Provider.GOOGLE,
            account_email="p2@example.test",
            access_token="access-tok",
            refresh_token="refresh-tok",
        )
        ChatMessage.objects.create(
            workspace=self.ws_a, sender=self.parent2, content="Remove me"
        )
        ChatMessage.objects.create(
            workspace=self.ws_b, sender=self.parent2, content="Keep me"
        )
        # Register fake sockets across ws_a and ws_b to verify workspace scoping.
        loop = MagicMock()
        revoke_a = MagicMock()
        revoke_b = MagicMock()
        chat_registry.claim(
            "ch-a",
            user_id=self.parent2.pk,
            session_key="sess-1",
            workspace_id=str(self.ws_a.pk),
            loop=loop,
            revoke=revoke_a,
        )
        chat_registry.claim(
            "ch-b",
            user_id=self.parent2.pk,
            session_key="sess-1",
            workspace_id=str(self.ws_b.pk),
            loop=loop,
            revoke=revoke_b,
        )
        try:
            membership_a = Membership.objects.get(
                workspace=self.ws_a, user=self.parent2
            )
            with patch("accounts.services.google.revoke") as mock_revoke:
                with self.captureOnCommitCallbacks(execute=True):
                    remove_member(
                        workspace=self.ws_a,
                        removed_by=self.admin,
                        membership_id=membership_a.pk,
                    )
            mock_revoke.assert_called_once_with("refresh-tok")
            self.assertEqual(loop.call_soon_threadsafe.call_count, 1)
            self.assertFalse(CalendarConnection.objects.filter(pk=conn.pk).exists())
            self.assertFalse(
                ChatMessage.objects.filter(
                    workspace=self.ws_a, sender=self.parent2
                ).exists()
            )
            self.assertTrue(
                ChatMessage.objects.filter(
                    workspace=self.ws_b, sender=self.parent2
                ).exists()
            )
        finally:
            chat_registry.release("ch-a")
            chat_registry.release("ch-b")

    def test_remove_member_handles_unreadable_token_without_failing(self):
        CalendarConnection.objects.create(
            user=self.parent2,
            workspace=self.ws_b,
            provider=CalendarConnection.Provider.GOOGLE,
            account_email="p2b@example.test",
            access_token="access-b",
            refresh_token="refresh-b",
        )
        membership_b = Membership.objects.get(workspace=self.ws_b, user=self.parent2)
        with patch(
            "calendars.fields.get_fernet",
            side_effect=ImproperlyConfigured("bad key"),
        ):
            remove_member(
                workspace=self.ws_b,
                removed_by=self.admin,
                membership_id=membership_b.pk,
            )
        self.assertFalse(
            Membership.objects.filter(workspace=self.ws_b, user=self.parent2).exists()
        )

    def test_email_verification_and_manage_members_error_branches(self):
        row = start_email_verification(self.admin)
        token_url = reverse(
            "accounts:verify_email", args=[email_verification_token(row)]
        )
        self.client.force_login(self.admin)
        # Confirming an email once succeeds, then a second POST sees invalid/used token.
        self.client.post(token_url)
        second = self.client.post(token_url)
        self.assertEqual(second.status_code, 400)

        # Already confirmed user gets friendly notice on resend.
        resend = self.client.post(reverse("accounts:resend_verification"), follow=True)
        self.assertContains(resend, "already confirmed")

        # manage_members handles QuotaExceeded and DatabaseError cleanly.
        manage_url = reverse("accounts:manage_members", args=[self.ws_a.pk])
        with patch(
            "accounts.views.create_invite",
            side_effect=QuotaExceeded("Too many invites."),
        ):
            q_res = self.client.post(
                manage_url,
                {"email": "new@example.test", "role": Membership.Role.PARENT},
            )
        self.assertEqual(q_res.status_code, 200)
        self.assertContains(q_res, "Too many invites.")

        with patch("accounts.views.create_invite", side_effect=DatabaseError("db")):
            d_res = self.client.post(
                manage_url,
                {"email": "new2@example.test", "role": Membership.Role.PARENT},
            )
        self.assertEqual(d_res.status_code, 200)
        self.assertContains(d_res, "invitation could not be created")

    def test_google_login_callback_error_and_inactive_user_branches(self):
        # Missing code -> cancelled message
        sess = self.client.session
        sess["google_login_oauth"] = {"state": "st1", "code_verifier": "cv1"}
        sess.save()
        res_cancel = self.client.get(
            reverse("accounts:google_login_callback"), {"state": "st1"}, follow=True
        )
        self.assertContains(res_cancel, "cancelled")

        # verify_login raises -> friendly retry message
        sess = self.client.session
        sess["google_login_oauth"] = {"state": "st2", "code_verifier": "cv2"}
        sess.save()
        with patch(
            "accounts.views.google.verify_login", side_effect=RuntimeError("boom")
        ):
            res_err = self.client.get(
                reverse("accounts:google_login_callback"),
                {"state": "st2", "code": "code2"},
                follow=True,
            )
        self.assertContains(res_err, "try again")

        # Inactive user returning from Google login is blocked safely
        inactive = User.objects.create_user(
            username="mw_inactive",
            email="inactive@example.test",
            password=PASSWORD,
            is_active=False,
        )
        sess = self.client.session
        sess["google_login_oauth"] = {"state": "st3", "code_verifier": "cv3"}
        sess.save()
        with patch(
            "accounts.views.google.verify_login",
            return_value={
                "sub": "sub-inactive",
                "email": "inactive@example.test",
                "email_verified": True,
            },
        ), patch("accounts.views.user_for_google_account", return_value=inactive):
            res_inactive = self.client.get(
                reverse("accounts:google_login_callback"),
                {"state": "st3", "code": "code3"},
                follow=True,
            )
        self.assertContains(res_inactive, "Confirm your invitation first")

        # Connect flow with different logged-in user rejects mismatched session
        self.client.force_login(self.admin)
        sess = self.client.session
        sess["google_login_oauth"] = {
            "state": "st4",
            "code_verifier": "cv4",
            "connect_user_id": self.parent2.pk,
        }
        sess.save()
        with patch(
            "accounts.views.google.verify_login",
            return_value={"sub": "sub-other", "email": "other@example.test"},
        ):
            res_mismatch = self.client.get(
                reverse("accounts:google_login_callback"),
                {"state": "st4", "code": "code4"},
                follow=False,
            )
        self.assertRedirects(
            res_mismatch, reverse("accounts:login"), fetch_redirect_response=False
        )
