from rest_framework import serializers

from projects.models import Comment, Membership, Project, Task


class ProjectSerializer(serializers.ModelSerializer):
    open_tasks = serializers.IntegerField(read_only=True)

    class Meta:
        model = Project
        fields = ["id", "name", "description", "archived", "created_at", "open_tasks"]
        read_only_fields = ["archived", "created_at"]


class MembershipSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username", read_only=True)

    class Meta:
        model = Membership
        fields = ["id", "user", "username", "role", "joined_at"]
        read_only_fields = ["joined_at"]


class TaskSerializer(serializers.ModelSerializer):
    class Meta:
        model = Task
        fields = ["id", "project", "title", "body", "state", "assignee", "due_on", "updated_at"]
        read_only_fields = ["updated_at"]


class CommentSerializer(serializers.ModelSerializer):
    author = serializers.CharField(source="author.username", read_only=True)

    class Meta:
        model = Comment
        fields = ["id", "author", "text", "created_at"]
        read_only_fields = ["created_at"]
