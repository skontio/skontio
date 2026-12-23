"""A removed position (or a discarded draft) must not leave its time marked as billed."""

from __future__ import annotations

from django.db.models.signals import pre_delete
from django.dispatch import receiver

from skontio.documents.models import DocumentLine
from skontio.timetracking.models import TimeEntry


@receiver(pre_delete, sender=DocumentLine)
def free_time_of_removed_line(sender, instance, **kwargs):
    TimeEntry.objects.filter(line=instance).update(document=None, line=None)
