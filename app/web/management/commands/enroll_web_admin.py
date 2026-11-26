import os
import stat
from getpass import getpass
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django_otp.plugins.otp_totp.models import TOTPDevice


def read_private_password(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise CommandError(
                    "Use a private password file owned by the current user (mode 0600)."
                )
            password = stream.read(258).removesuffix("\n")
    except (OSError, UnicodeError):
        raise CommandError("Could not read the private password file.") from None
    if not password or "\n" in password or len(password) > 256:
        raise CommandError("Use one password of at most 256 characters in the private file.")
    return password


class Command(BaseCommand):
    help = "Enroll a staff account and write its TOTP setup URI to a new private file."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--create", action="store_true", help="Create a staff-only account.")
        parser.add_argument(
            "--password-file", type=Path, help="Read the first password from a private file."
        )

    def handle(self, username, output, create, password_file, **options):
        users = get_user_model().objects
        new_user = None
        if password_file and not create:
            raise CommandError("--password-file requires --create.")
        if create:
            new_user = users.model(username=username, is_staff=True)
            if password_file:
                password = read_private_password(password_file)
            else:
                password = getpass("Password: ")
                if password != getpass("Repeat password: "):
                    raise CommandError("Passwords differ.")
            if len(password) > 256:
                raise CommandError("Use at most 256 characters.")
            try:
                validate_password(password, new_user)
                new_user.set_password(password)
                new_user.full_clean()
            except ValidationError as exc:
                raise CommandError(" ".join(exc.messages)) from exc

        fd = None
        created = False
        try:
            with transaction.atomic():
                user = new_user
                if user is None:
                    user = (
                        users.select_for_update()
                        .filter(
                            username=username,
                            is_active=True,
                            is_staff=True,
                        )
                        .first()
                    )
                else:
                    user.save(force_insert=True)
                if user is None or not user.has_usable_password():
                    raise CommandError("Create an active staff account with a password first.")
                fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                created = True
                TOTPDevice.objects.filter(user=user).delete()
                device = TOTPDevice.objects.create(user=user, name="Authenticator")
                with os.fdopen(fd, "w", encoding="utf-8") as private_file:
                    fd = None
                    private_file.write(device.config_url + "\n")
        except OSError as exc:
            if created:
                output.unlink(missing_ok=True)
            raise CommandError("Could not write the private enrollment file.") from exc
        except Exception:
            if created:
                output.unlink(missing_ok=True)
            raise
        finally:
            if fd is not None:
                os.close(fd)
        self.stdout.write("Enrollment file created. Import it privately and remove it after setup.")
