from django.db import models


class RequestWindow(models.Model):
    key = models.CharField(primary_key=True, max_length=80)
    hits = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)


class UsedConfirmation(models.Model):
    digest = models.CharField(primary_key=True, max_length=64)
    expires_at = models.DateTimeField(db_index=True)
