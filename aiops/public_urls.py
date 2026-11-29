"""AI endpoints that patients and visitors may call (mounted at /ai/)."""

from django.urls import path

from . import views

app_name = "ai"

urlpatterns = [
    path("feedback/<int:pk>/", views.feedback, name="feedback"),
]
