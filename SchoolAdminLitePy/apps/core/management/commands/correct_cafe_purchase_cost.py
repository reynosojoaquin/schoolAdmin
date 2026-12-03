from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.core.cafeteria.services import correct_closed_purchase_cost


class Command(BaseCommand):
    help = "Correct a closed-cut purchase unit cost with a full audit record."

    def add_arguments(self, parser):
        parser.add_argument("purchase_line_id", type=int)
        parser.add_argument("cut_id", type=int)
        parser.add_argument("package_cost")
        parser.add_argument("reason")
        parser.add_argument("--username", required=True)

    def handle(self, *args, **options):
        try:
            package_cost = Decimal(options["package_cost"])
        except InvalidOperation as error:
            raise CommandError("package_cost must be a valid decimal amount.") from error

        user_model = get_user_model()
        user = user_model.objects.filter(username=options["username"]).first()
        if user is None:
            raise CommandError("The audit user does not exist.")
        if not (user.is_superuser or user.has_perm("core.manage_users_roles")):
            raise CommandError("The audit user must be an administrator.")

        try:
            correction = correct_closed_purchase_cost(
                purchase_line_id=options["purchase_line_id"],
                cut_id=options["cut_id"],
                corrected_package_cost=package_cost,
                reason=options["reason"],
                user=user,
            )
        except (ObjectDoesNotExist, ValidationError) as error:
            raise CommandError(str(error)) from error

        self.stdout.write(
            self.style.SUCCESS(
                "Correction {} applied: package RD${} -> RD${}; unit RD${} -> RD${}; "
                "cut cost RD${} -> RD${}.".format(
                    correction.pk,
                    correction.old_package_cost,
                    correction.new_package_cost,
                    correction.old_unit_cost,
                    correction.new_unit_cost,
                    correction.old_cut_period_cost,
                    correction.new_cut_period_cost,
                )
            )
        )
