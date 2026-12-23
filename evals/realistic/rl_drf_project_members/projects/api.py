"""REST API of the project tracker."""
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from projects.models import Activity, Comment, Membership, Project, Task
from projects.permissions import IsProjectMember, IsProjectOwner
from projects.serializers import CommentSerializer, MembershipSerializer, ProjectSerializer, TaskSerializer

User = get_user_model()
OPEN_STATES = [Task.State.TODO, Task.State.DOING]
MAX_BULK = 100


class Pages(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 200


def projects_of(user):
    return Project.objects.filter(memberships__user=user)


def _record(project, actor, verb, target=""):
    Activity.objects.create(project=project, actor=actor, verb=verb, target=str(target)[:200])


class ProjectViewSet(viewsets.ModelViewSet):
    """Projects of the current user."""

    serializer_class = ProjectSerializer
    permission_classes = [IsProjectMember]
    pagination_class = Pages

    def get_queryset(self):
        return (
            projects_of(self.request.user)
            .annotate(open_tasks=Count("tasks", filter=Q(tasks__state__in=OPEN_STATES), distinct=True))
            .order_by("name", "id")
        )

    def get_permissions(self):
        if self.action == "destroy":
            return [IsProjectOwner()]
        return super().get_permissions()

    @transaction.atomic
    def perform_create(self, serializer):
        project = serializer.save()
        Membership.objects.create(project=project, user=self.request.user, role=Membership.Role.OWNER)
        _record(project, self.request.user, "created the project")

    def perform_update(self, serializer):
        project = serializer.save()
        _record(project, self.request.user, "changed the project")

    @action(detail=True, methods=["get"])
    def activity(self, request, pk=None):
        project = self.get_object()
        rows = project.activities.select_related("actor").order_by("-created_at")[:100]
        return Response(
            [{"actor": a.actor.username, "verb": a.verb, "target": a.target, "at": a.created_at} for a in rows]
        )

    @action(detail=True, methods=["get"])
    def statistics(self, request, pk=None):
        """Numbers for the chart on the project page."""
        project = get_object_or_404(Project, pk=pk)
        by_state = project.tasks.values("state").annotate(count=Count("id")).order_by("state")
        overdue = project.tasks.filter(state__in=OPEN_STATES, due_on__lt=timezone.localdate())
        return Response(
            {
                "name": project.name,
                "states": {row["state"]: row["count"] for row in by_state},
                "overdue": list(overdue.order_by("due_on").values("id", "title", "due_on", "assignee__email")[:50]),
            }
        )

    @action(detail=True, methods=["post"], permission_classes=[IsProjectOwner])
    def archive(self, request, pk=None):
        project = Project.objects.filter(pk=pk).first()
        if project is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        project.archived = True
        project.save(update_fields=["archived"])
        _record(project, request.user, "archived the project")
        return Response(ProjectSerializer(project).data)

    @action(detail=True, methods=["post"])
    def leave(self, request, pk=None):
        with transaction.atomic():
            project = get_object_or_404(projects_of(request.user).select_for_update(of=("self",)), pk=pk)
            membership = project.memberships.get(user=request.user)
            owners = project.memberships.filter(role=Membership.Role.OWNER)
            if membership.role == Membership.Role.OWNER and owners.count() == 1:
                raise ValidationError("Name another owner before you leave.")
            membership.delete()
            _record(project, request.user, "left the project")
        return Response(status=status.HTTP_204_NO_CONTENT)


class MembershipViewSet(
    mixins.ListModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet
):
    """/projects/{project_pk}/members/ - everybody sees the list, only owners change it."""

    serializer_class = MembershipSerializer
    permission_classes = [IsProjectOwner]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_project(self):
        return get_object_or_404(projects_of(self.request.user), pk=self.kwargs["project_pk"])

    def get_queryset(self):
        return self.get_project().memberships.select_related("user").order_by("user__username")

    def perform_create(self, serializer):
        """Adds a user, or answers 400 when the user already is a member."""
        project = self.get_project()
        try:
            with transaction.atomic():
                membership = serializer.save(project=project)
        except IntegrityError as exc:
            raise ValidationError("This user already is a member.") from exc
        _record(project, self.request.user, "added", membership.user.username)

    @transaction.atomic
    def perform_update(self, serializer):
        self._keep_an_owner(serializer.instance, serializer.validated_data.get("role"))
        membership = serializer.save(user=serializer.instance.user)
        _record(membership.project, self.request.user, f"made {membership.role}", membership.user.username)

    @transaction.atomic
    def perform_destroy(self, instance):
        self._keep_an_owner(instance, None)
        project, name = instance.project, instance.user.username
        instance.delete()
        _record(project, self.request.user, "removed", name)

    @staticmethod
    def _keep_an_owner(membership, new_role):
        if membership.role != Membership.Role.OWNER or new_role == Membership.Role.OWNER:
            return
        Project.objects.select_for_update().get(pk=membership.project_id)
        if not membership.project.memberships.filter(role=Membership.Role.OWNER).exclude(pk=membership.pk).exists():
            raise ValidationError("A project needs at least one owner.")


class TaskViewSet(viewsets.ModelViewSet):
    """/tasks/?project=1&state=todo&due_before=2026-05-01"""

    serializer_class = TaskSerializer
    permission_classes = [IsProjectMember]
    pagination_class = Pages

    def get_queryset(self):
        tasks = Task.objects.filter(project__memberships__user=self.request.user).select_related("project", "assignee")
        params = self.request.query_params
        if params.get("project", "").isdecimal():
            tasks = tasks.filter(project_id=int(params["project"]))
        if params.get("state") in Task.State.values:
            tasks = tasks.filter(state=params["state"])
        if params.get("due_before"):
            try:
                day = parse_date(params["due_before"])
            except ValueError:
                day = None
            if day is None:
                raise ValidationError({"due_before": "Use the form YYYY-MM-DD."})
            tasks = tasks.filter(due_on__lt=day)
        return tasks.order_by("due_on", "id")

    def _check_target(self, project, assignee):
        """Tasks can only be put into projects the user may write to, and given to members."""
        writers = [Membership.Role.EDITOR, Membership.Role.OWNER]
        if not project.memberships.filter(user=self.request.user, role__in=writers).exists():
            raise PermissionDenied("You cannot write to this project.")
        if assignee is not None and not project.memberships.filter(user=assignee).exists():
            raise ValidationError({"assignee": "This user is not a member of the project."})

    def perform_create(self, serializer):
        data = serializer.validated_data
        self._check_target(data["project"], data.get("assignee"))
        task = serializer.save()
        _record(task.project, self.request.user, "created", task.title)

    def perform_update(self, serializer):
        data, task = serializer.validated_data, serializer.instance
        self._check_target(data.get("project", task.project), data.get("assignee", task.assignee))
        task = serializer.save()
        _record(task.project, self.request.user, "changed", task.title)

    @action(detail=True, methods=["get", "post"])
    def comments(self, request, pk=None):
        task = self.get_object()
        if request.method == "POST":
            serializer = CommentSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            serializer.save(task=task, author=request.user)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        rows = Comment.objects.filter(task=task).select_related("author").order_by("created_at")
        return Response(CommentSerializer(rows, many=True).data)

    @action(detail=False, methods=["post"])
    def bulk_close(self, request):
        """Close many tasks at once: {"ids": [1, 2, 3]}"""
        ids = request.data.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > MAX_BULK or not all(type(i) is int for i in ids):
            raise ValidationError({"ids": f"A list of 1 to {MAX_BULK} task numbers is needed."})
        closed = Task.objects.filter(pk__in=ids, state__in=OPEN_STATES).update(
            state=Task.State.DONE, updated_at=timezone.now()
        )
        return Response({"closed": closed})
