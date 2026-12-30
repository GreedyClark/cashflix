from django.urls import path

from . import views

app_name = "core"

urlpatterns = [
    path("", views.home, name="home"),
    path("first-steps/hide/", views.hide_first_steps, name="hide_first_steps"),
    path("demo/", views.demo_login, name="demo_login"),
    path("health/", views.health, name="health"),
    path("tasks/daily/<str:secret>/", views.daily_task, name="daily_task"),
]