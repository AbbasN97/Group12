from django.urls import path

from . import views

app_name = "aiops"

urlpatterns = [
    path("", views.index, name="index"),
    path("interactions/", views.interaction_list, name="interactions"),
    path("interactions/<int:pk>/", views.interaction_detail, name="interaction_detail"),
    path("health-check/", views.health_check, name="health_check"),
]
