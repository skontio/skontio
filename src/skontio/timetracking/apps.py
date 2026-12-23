from django.apps import AppConfig


class TimetrackingConfig(AppConfig):
    name = "skontio.timetracking"
    verbose_name = "Zeiterfassung"

    def ready(self):
        from skontio.timetracking import signals  # noqa: F401
