from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404

from events.access import caregiver_workspace_or_deny, family_workspaces

from .models import Checklist


def accessible_workspaces(user):
    """Workspaces the user is authorized to view."""
    return family_workspaces(user)


def caregiver_workspaces(user):
    """Workspaces where the user has caregiver permissions."""
    return family_workspaces(user, caregivers_only=True)


def get_viewable_workspace(user, workspace_id):
    return get_object_or_404(
        accessible_workspaces(user),
        pk=workspace_id,
    )


def get_manageable_workspace(user, workspace_id):
    # 404 outside the user's families, 403 for a kid in this one (#192).
    return caregiver_workspace_or_deny(user, workspace_id)


def get_viewable_checklist(user, checklist_id):
    return get_object_or_404(
        Checklist.objects.filter(workspace__in=accessible_workspaces(user)),
        pk=checklist_id,
    )


def get_manageable_checklist(user, checklist_id):
    """A checklist a parent may change: 404 if the user can't see it, 403 if they
    can see it but aren't a parent in its family (#192)."""
    checklist = get_viewable_checklist(user, checklist_id)
    if not caregiver_workspaces(user).filter(pk=checklist.workspace_id).exists():
        raise PermissionDenied("Only parents can change this checklist.")
    return checklist
