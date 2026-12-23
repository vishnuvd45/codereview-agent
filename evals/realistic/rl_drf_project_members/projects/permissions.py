"""Permissions of the project API."""
from rest_framework.permissions import SAFE_METHODS, BasePermission

from projects.models import Membership


class IsProjectMember(BasePermission):
    """Members may read, editors and owners may write.

    The project is only known once the object has been loaded, so the real check is made per object:
    generic views do that in get_object().
    """

    message = "You are not a member of this project."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        project = getattr(obj, "project", obj)
        membership = Membership.objects.filter(project=project, user=request.user).first()
        if membership is None:
            return False
        return request.method in SAFE_METHODS or membership.role in (Membership.Role.EDITOR, Membership.Role.OWNER)


class IsProjectOwner(IsProjectMember):
    message = "Only the owner of the project can do this."

    def has_object_permission(self, request, view, obj):
        project = getattr(obj, "project", obj)
        return Membership.objects.filter(project=project, user=request.user, role=Membership.Role.OWNER).exists()
