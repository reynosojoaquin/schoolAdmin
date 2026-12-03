from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.urls import reverse
from django.test import TestCase, TransactionTestCase
from django.contrib.auth.models import User
from django.utils import timezone

from apps.core.cafeteria.domain import (
    calculate_cut,
    calculate_expected_revenue,
    calculate_gross_operating_profit,
    calculate_weighted_average_cost,
    convert_packages_to_base_units,
)
from apps.core.cafeteria.services import (
    close_inventory_cut,
    correct_closed_purchase_cost,
    get_default_location,
    open_inventory_cut,
    post_purchase,
    post_transfer,
    record_cut_revenue,
    record_physical_count,
    record_sale_consumption,
    record_waste,
    reverse_purchase,
)
from apps.core.models import (
    CafeCategory,
    CafeInventoryCut,
    CafeInventoryCutLine,
    CafeInventoryMovement,
    CafeLocation,
    CafeProduct,
    CafePurchase,
    CafePurchaseCostCorrection,
    CafePurchaseLine,
    CafeStockAdjustment,
    CafeStockBalance,
    CafeSupplier,
    CafeTransfer,
    CafeTransferLine,
)


class CafeInventoryDomainTests(TestCase):
    def test_calculates_expected_revenue_from_consumed_products(self):
        category = CafeCategory.objects.create(name="Bebidas")
        product = CafeProduct.objects.create(
            name="Jugo",
            category=category,
            sale_price=Decimal("5.00"),
        )
        cut = CafeInventoryCut.objects.create(
            location=CafeLocation.objects.create(name="Barra"),
        )
        line = CafeInventoryCutLine.objects.create(
            cut=cut,
            product=product,
            unexplained_shortage=Decimal("4.000"),
            unit_cost_snapshot=Decimal("3.00"),
        )

        self.assertEqual(line.expected_sales_amount, Decimal("8.00"))
        self.assertEqual(calculate_expected_revenue([line]), Decimal("8.00"))

    def test_converts_whole_packages_to_finished_product_units(self):
        quantity = convert_packages_to_base_units(
            Decimal("2.000"), Decimal("24.000")
        )

        self.assertEqual(quantity, Decimal("48.000"))

    def test_rejects_fractional_finished_product_units_and_float_quantities(self):
        with self.assertRaises(ValidationError):
            convert_packages_to_base_units(Decimal("0.500"), Decimal("1.000"))

        with self.assertRaises(ValidationError):
            convert_packages_to_base_units(1.0, Decimal("12.000"))

    def test_calculates_weighted_average_cost_with_decimal_precision(self):
        average = calculate_weighted_average_cost(
            Decimal("10"),
            Decimal("2.500000"),
            Decimal("24"),
            Decimal("5.000000"),
        )

        self.assertEqual(average, Decimal("4.264706"))

    def test_calculates_cut_consumption_waste_shortage_and_cost(self):
        calculation = calculate_cut(
            opening_quantity=Decimal("10"),
            purchase_quantity=Decimal("2"),
            transfer_in_quantity=Decimal("3"),
            transfer_out_quantity=Decimal("1"),
            documented_waste_quantity=Decimal("1"),
            adjustment_quantity=Decimal("1"),
            physical_quantity=Decimal("8"),
            unit_cost=Decimal("2.500000"),
        )

        self.assertEqual(calculation.expected_stock, Decimal("14.000"))
        self.assertEqual(calculation.total_consumption, Decimal("7.000"))
        self.assertEqual(calculation.unexplained_shortage, Decimal("6.000"))
        self.assertEqual(calculation.period_cost, Decimal("17.50"))

    def test_calculates_declared_sales_material_use_as_cost_not_shortage(self):
        calculation = calculate_cut(
            opening_quantity=Decimal("10"),
            purchase_quantity=Decimal("0"),
            transfer_in_quantity=Decimal("0"),
            transfer_out_quantity=Decimal("0"),
            documented_waste_quantity=Decimal("0"),
            adjustment_quantity=Decimal("0"),
            physical_quantity=Decimal("7"),
            unit_cost=Decimal("2.500000"),
            sales_consumption_quantity=Decimal("3"),
        )

        self.assertEqual(calculation.expected_stock, Decimal("7.000"))
        self.assertEqual(calculation.total_consumption, Decimal("3.000"))
        self.assertEqual(calculation.unexplained_shortage, Decimal("0.000"))
        self.assertEqual(calculation.period_cost, Decimal("7.50"))

    def test_surplus_does_not_create_negative_consumption_cost(self):
        calculation = calculate_cut(
            opening_quantity=Decimal("5"),
            purchase_quantity=Decimal("0"),
            transfer_in_quantity=Decimal("0"),
            transfer_out_quantity=Decimal("0"),
            documented_waste_quantity=Decimal("0"),
            adjustment_quantity=Decimal("0"),
            physical_quantity=Decimal("7"),
            unit_cost=Decimal("4.250000"),
        )

        self.assertEqual(calculation.total_consumption, Decimal("-2.000"))
        self.assertEqual(calculation.unexplained_shortage, Decimal("-2.000"))
        self.assertEqual(calculation.period_cost, Decimal("0.00"))

    def test_calculates_gross_operating_profit(self):
        self.assertEqual(
            calculate_gross_operating_profit(
                Decimal("110.00"), Decimal("13.75")
            ),
            Decimal("96.25"),
        )


class CafeInventoryServiceTests(TestCase):
    def setUp(self):
        self.category = CafeCategory.objects.create(name="Productos terminados")
        self.supplier = CafeSupplier.objects.create(name="Proveedor de prueba")
        self.product = CafeProduct.objects.create(
            name="Galleta empacada",
            category=self.category,
            purchase_price=Decimal("2.50"),
            sale_price=Decimal("5.00"),
            stock_quantity=10,
        )
        self.location = get_default_location()
        self.bar = CafeLocation.objects.create(name="Barra")

    def make_purchase(self, *, packages, units_per_package, package_cost):
        purchase = CafePurchase.objects.create(
            supplier=self.supplier,
            location=self.location,
        )
        CafePurchaseLine.objects.create(
            purchase=purchase,
            product=self.product,
            purchase_unit="caja",
            package_quantity=Decimal(packages),
            base_units_per_package=Decimal(units_per_package),
            package_cost=Decimal(package_cost),
        )
        return purchase

    def test_corrects_purchase_unit_cost_and_closed_cut_with_audit(self):
        quipes = CafeProduct.objects.create(
            name="Quipes",
            category=self.category,
            sale_price=Decimal("40.00"),
            stock_quantity=0,
        )
        cut = CafeInventoryCut.objects.create(location=self.location)
        purchase = CafePurchase.objects.create(
            supplier=self.supplier,
            location=self.location,
        )
        purchase_line = CafePurchaseLine.objects.create(
            purchase=purchase,
            product=quipes,
            purchase_unit="paquete",
            package_quantity=Decimal("1"),
            base_units_per_package=Decimal("454"),
            package_cost=Decimal("25.00"),
        )
        post_purchase(purchase.pk)
        record_physical_count(
            cut_id=cut.pk,
            product_id=quipes.pk,
            quantity=Decimal("0"),
        )
        record_cut_revenue(cut_id=cut.pk, cash_amount=Decimal("100"))
        user = User.objects.create_superuser(
            username="cost-admin",
            email="cost-admin@example.com",
            password="password",
        )
        close_inventory_cut(cut_id=cut.pk, closed_by=user)

        correction = correct_closed_purchase_cost(
            purchase_line_id=purchase_line.pk,
            cut_id=cut.pk,
            corrected_package_cost=Decimal("11350.00"),
            reason="El costo ingresado correspondía a cada unidad, no al paquete.",
            user=user,
        )

        purchase.refresh_from_db()
        purchase_line.refresh_from_db()
        quipes.refresh_from_db()
        cut_line = CafeInventoryCutLine.objects.get(cut=cut, product=quipes)
        self.assertEqual(purchase.total_amount, Decimal("11350.00"))
        self.assertEqual(purchase_line.package_cost, Decimal("11350.00"))
        self.assertEqual(purchase_line.unit_cost, Decimal("25.000000"))
        self.assertEqual(quipes.average_unit_cost, Decimal("25.000000"))
        self.assertEqual(cut_line.unit_cost_snapshot, Decimal("25.000000"))
        self.assertEqual(cut_line.period_cost, Decimal("11350.00"))
        self.assertEqual(correction.old_purchase_total, Decimal("25.00"))
        self.assertEqual(correction.new_purchase_total, Decimal("11350.00"))
        self.assertEqual(CafePurchaseCostCorrection.objects.count(), 1)

    def test_purchase_posts_stock_ledger_and_weighted_average_atomically(self):
        purchase = self.make_purchase(
            packages="2", units_per_package="12", package_cost="60.00"
        )

        result = post_purchase(purchase.pk)
        balance = CafeStockBalance.objects.get(
            product=self.product, location=self.location
        )
        line = result.lines.get()

        self.assertEqual(result.status, CafePurchase.STATUS_POSTED)
        self.assertEqual(result.total_amount, Decimal("120.00"))
        self.assertEqual(line.received_quantity, Decimal("24.000"))
        self.assertEqual(line.unit_cost, Decimal("5.000000"))
        self.assertEqual(balance.quantity, Decimal("34.000"))
        self.product.refresh_from_db()
        self.assertEqual(self.product.average_unit_cost, Decimal("4.264706"))
        self.assertEqual(
            CafeInventoryMovement.objects.filter(
                purchase_line=line,
                movement_type=CafeInventoryMovement.TYPE_PURCHASE,
            ).count(),
            1,
        )

        with self.assertRaises(ValidationError):
            post_purchase(purchase.pk)
        self.assertEqual(CafeInventoryMovement.objects.filter(purchase_line=line).count(), 1)

    def test_declared_sales_material_use_updates_stock_and_cut_cost(self):
        supply = CafeProduct.objects.create(
            name="Vaso desechable",
            category=self.product.category,
            purchase_price=Decimal("2.50"),
            is_sale_consumable=True,
            stock_quantity=5,
        )
        cut = open_inventory_cut(location_id=self.location.pk)

        movement = record_sale_consumption(
            cut_id=cut.pk,
            product_id=supply.pk,
            quantity=Decimal("3"),
            notes="Bebidas servidas",
        )

        self.assertEqual(movement.movement_type, CafeInventoryMovement.TYPE_SALE_USE)
        self.assertEqual(movement.quantity_delta, Decimal("-3.000"))
        self.assertEqual(
            CafeStockBalance.objects.get(product=supply, location=self.location).quantity,
            Decimal("2.000"),
        )
        record_physical_count(
            cut_id=cut.pk,
            product_id=supply.pk,
            quantity=Decimal("2"),
        )
        record_physical_count(
            cut_id=cut.pk,
            product_id=self.product.pk,
            quantity=Decimal("10"),
        )
        record_cut_revenue(cut_id=cut.pk, cash_amount=Decimal("20.00"))

        close_inventory_cut(cut_id=cut.pk)

        line = cut.lines.get(product=supply)
        self.assertEqual(line.sales_consumption_quantity, Decimal("3.000"))
        self.assertEqual(line.total_consumption, Decimal("3.000"))
        self.assertEqual(line.unexplained_shortage, Decimal("0.000"))
        self.assertEqual(line.period_cost, Decimal("7.50"))
        self.assertEqual(
            calculate_gross_operating_profit(
                Decimal("20.00"),
                line.period_cost,
            ),
            Decimal("12.50"),
        )

    def test_sale_consumption_rejects_regular_products(self):
        cut = open_inventory_cut(location_id=self.location.pk)

        with self.assertRaises(ValidationError):
            record_sale_consumption(
                cut_id=cut.pk,
                product_id=self.product.pk,
                quantity=Decimal("1"),
            )

    def test_sale_consumption_cannot_exceed_available_stock(self):
        supply = CafeProduct.objects.create(
            name="Servilleta",
            category=self.product.category,
            is_sale_consumable=True,
            stock_quantity=2,
        )
        cut = open_inventory_cut(location_id=self.location.pk)

        with self.assertRaises(ValidationError):
            record_sale_consumption(
                cut_id=cut.pk,
                product_id=supply.pk,
                quantity=Decimal("3"),
            )

        balance = CafeStockBalance.objects.get(
            product=supply,
            location=self.location,
        )
        self.assertEqual(balance.quantity, Decimal("2.000"))
        self.assertFalse(
            CafeInventoryMovement.objects.filter(
                product=supply,
                movement_type=CafeInventoryMovement.TYPE_SALE_USE,
            ).exists()
        )

    def test_purchase_reversal_restores_stock_cost_and_audit_history(self):
        purchase = self.make_purchase(
            packages="2", units_per_package="12", package_cost="60.00"
        )
        post_purchase(purchase.pk)
        line = purchase.lines.get()

        reversed_purchase = reverse_purchase(
            purchase.pk,
            reason="La compra no ocurrió.",
        )

        balance = CafeStockBalance.objects.get(
            product=self.product,
            location=self.location,
        )
        self.product.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual(reversed_purchase.status, CafePurchase.STATUS_REVERSED)
        self.assertEqual(reversed_purchase.reversal_reason, "La compra no ocurrió.")
        self.assertEqual(balance.quantity, Decimal("10.000"))
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(self.product.average_unit_cost, Decimal("2.500000"))
        self.assertEqual(line.average_cost_before, Decimal("2.500000"))
        self.assertEqual(
            CafeInventoryMovement.objects.filter(
                purchase_line=line,
                movement_type=CafeInventoryMovement.TYPE_PURCHASE_REVERSAL,
                quantity_delta=Decimal("-24.000"),
            ).count(),
            1,
        )

    def test_purchase_reversal_without_legacy_cost_snapshot_requires_no_prior_stock(self):
        self.product.stock_quantity = 0
        self.product.save(update_fields=["stock_quantity"])
        purchase = self.make_purchase(
            packages="1", units_per_package="12", package_cost="60.00"
        )
        post_purchase(purchase.pk)
        purchase.lines.update(average_cost_before=None)

        reverse_purchase(purchase.pk, reason="Compra duplicada.")

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 0)
        self.assertEqual(self.product.average_unit_cost, Decimal("0"))

    def test_purchase_reversal_rejects_products_with_later_movements(self):
        purchase = self.make_purchase(
            packages="2", units_per_package="12", package_cost="60.00"
        )
        post_purchase(purchase.pk)
        record_waste(
            product_id=self.product.pk,
            location_id=self.location.pk,
            quantity=Decimal("1"),
            reason="Producto dañado",
        )

        with self.assertRaises(ValidationError):
            reverse_purchase(purchase.pk, reason="Compra incorrecta.")

        purchase.refresh_from_db()
        self.assertEqual(purchase.status, CafePurchase.STATUS_POSTED)
        self.assertEqual(
            CafeStockBalance.objects.get(
                product=self.product,
                location=self.location,
            ).quantity,
            Decimal("33.000"),
        )

    def test_purchase_reversal_checks_later_movements_per_product(self):
        second_product = CafeProduct.objects.create(
            name="Jugo empacado",
            category=self.category,
            purchase_price=Decimal("3.00"),
            sale_price=Decimal("5.00"),
            stock_quantity=0,
        )
        purchase = CafePurchase.objects.create(
            supplier=self.supplier,
            location=self.location,
        )
        first_line = CafePurchaseLine.objects.create(
            purchase=purchase,
            product=self.product,
            purchase_unit="caja",
            package_quantity=Decimal("1"),
            base_units_per_package=Decimal("12"),
            package_cost=Decimal("30.00"),
        )
        CafePurchaseLine.objects.create(
            purchase=purchase,
            product=second_product,
            purchase_unit="caja",
            package_quantity=Decimal("1"),
            base_units_per_package=Decimal("12"),
            package_cost=Decimal("36.00"),
        )
        post_purchase(purchase.pk)
        record_waste(
            product_id=self.product.pk,
            location_id=self.location.pk,
            quantity=Decimal("1"),
            reason="Producto dañado",
        )

        now = timezone.now()
        CafeInventoryMovement.objects.filter(
            purchase_line__purchase=purchase,
            product=self.product,
            movement_type=CafeInventoryMovement.TYPE_PURCHASE,
        ).update(created_at=now - timedelta(seconds=3))
        CafeInventoryMovement.objects.filter(
            product=self.product,
            movement_type=CafeInventoryMovement.TYPE_WASTE,
        ).update(created_at=now - timedelta(seconds=2))
        CafeInventoryMovement.objects.filter(
            purchase_line__purchase=purchase,
            product=second_product,
            movement_type=CafeInventoryMovement.TYPE_PURCHASE,
        ).update(created_at=now - timedelta(seconds=1))

        with self.assertRaises(ValidationError):
            reverse_purchase(purchase.pk, reason="Compra incorrecta.")

        purchase.refresh_from_db()
        self.assertEqual(purchase.status, CafePurchase.STATUS_POSTED)
        self.assertEqual(
            CafeInventoryMovement.objects.filter(
                purchase_line=first_line,
                movement_type=CafeInventoryMovement.TYPE_PURCHASE_REVERSAL,
            ).count(),
            0,
        )

    def test_invalid_purchase_conversion_rolls_back_without_stock_change(self):
        purchase = self.make_purchase(
            packages="1", units_per_package="1.5", package_cost="10.00"
        )

        with self.assertRaises(ValidationError):
            post_purchase(purchase.pk)

        purchase.refresh_from_db()
        self.assertEqual(purchase.status, CafePurchase.STATUS_DRAFT)
        self.assertFalse(CafeStockBalance.objects.filter(product=self.product).exists())
        self.assertFalse(
            CafeInventoryMovement.objects.filter(
                movement_type=CafeInventoryMovement.TYPE_PURCHASE
            ).exists()
        )

    def test_transfer_moves_stock_and_creates_paired_immutable_movements(self):
        transfer = CafeTransfer.objects.create(
            source=self.location,
            destination=self.bar,
        )
        line = CafeTransferLine.objects.create(
            transfer=transfer,
            product=self.product,
            quantity=Decimal("3"),
        )

        post_transfer(transfer.pk)

        source = CafeStockBalance.objects.get(
            product=self.product, location=self.location
        )
        destination = CafeStockBalance.objects.get(
            product=self.product, location=self.bar
        )
        self.assertEqual(source.quantity, Decimal("7.000"))
        self.assertEqual(destination.quantity, Decimal("3.000"))
        self.assertEqual(
            set(
                CafeInventoryMovement.objects.filter(transfer_line=line).values_list(
                    "movement_type", flat=True
                )
            ),
            {
                CafeInventoryMovement.TYPE_TRANSFER_IN,
                CafeInventoryMovement.TYPE_TRANSFER_OUT,
            },
        )
        with self.assertRaises(ValidationError):
            line.quantity = Decimal("2")
            line.save()

    def test_cut_closing_snapshots_consumption_cost_and_physical_balance(self):
        cut = open_inventory_cut(location_id=self.location.pk)
        product_line = cut.lines.get(product=self.product)
        self.assertEqual(product_line.opening_quantity, Decimal("10.000"))
        self.assertNotIn("expected_quantity", {
            field.name for field in CafeInventoryCutLine._meta.fields
        })

        purchase = self.make_purchase(
            packages="2", units_per_package="1", package_cost="4.00"
        )
        post_purchase(purchase.pk)
        waste = record_waste(
            product_id=self.product.pk,
            location_id=self.location.pk,
            quantity=Decimal("1"),
            reason="Paquete vencido",
        )
        self.assertEqual(waste.cut_id, cut.pk)
        record_physical_count(
            cut_id=cut.pk,
            product_id=self.product.pk,
            quantity=Decimal("7"),
        )
        revenue = record_cut_revenue(
            cut_id=cut.pk,
            cash_amount=Decimal("100.00"),
            card_amount=Decimal("10.00"),
        )
        self.assertEqual(revenue.total_amount, Decimal("110.00"))

        closed_cut = close_inventory_cut(cut_id=cut.pk)
        product_line.refresh_from_db()
        balance = CafeStockBalance.objects.get(
            product=self.product, location=self.location
        )

        self.assertEqual(closed_cut.status, CafeInventoryCut.STATUS_CLOSED)
        self.assertEqual(product_line.purchase_quantity, Decimal("2.000"))
        self.assertEqual(product_line.documented_waste_quantity, Decimal("1.000"))
        self.assertEqual(product_line.total_consumption, Decimal("5.000"))
        self.assertEqual(product_line.unexplained_shortage, Decimal("4.000"))
        self.assertEqual(product_line.unit_cost_snapshot, Decimal("2.750000"))
        self.assertEqual(product_line.period_cost, Decimal("13.75"))
        self.assertEqual(balance.quantity, Decimal("7.000"))

        count_adjustment = CafeInventoryMovement.objects.get(
            cut_line=product_line,
            movement_type=CafeInventoryMovement.TYPE_COUNT_ADJUSTMENT,
        )
        self.assertEqual(count_adjustment.quantity_delta, Decimal("-4.000"))
        with self.assertRaises(ValidationError):
            closed_cut.notes = "No se puede editar"
            closed_cut.save()
        with self.assertRaises(ValidationError):
            record_cut_revenue(
                cut_id=cut.pk,
                cash_amount=Decimal("1.00"),
            )

    def test_cut_requires_complete_count_and_revenue_before_closing(self):
        cut = open_inventory_cut(location_id=self.location.pk)

        with self.assertRaises(ValidationError):
            close_inventory_cut(cut_id=cut.pk)

        record_physical_count(
            cut_id=cut.pk,
            product_id=self.product.pk,
            quantity=Decimal("10"),
        )
        with self.assertRaises(ValidationError):
            close_inventory_cut(cut_id=cut.pk)

        record_cut_revenue(cut_id=cut.pk)
        close_inventory_cut(cut_id=cut.pk)
        self.assertEqual(
            CafeInventoryCut.objects.get(pk=cut.pk).status,
            CafeInventoryCut.STATUS_CLOSED,
        )

    def test_only_one_cut_can_be_open_for_a_location(self):
        open_inventory_cut(location_id=self.location.pk)

        with self.assertRaises(ValidationError):
            open_inventory_cut(location_id=self.location.pk)

    def test_waste_cannot_exceed_available_stock(self):
        with self.assertRaises(ValidationError):
            record_waste(
                product_id=self.product.pk,
                location_id=self.location.pk,
                quantity=Decimal("11"),
                reason="Daño",
            )

        self.assertFalse(CafeStockBalance.objects.filter(product=self.product).exists())
        self.assertFalse(CafeInventoryMovement.objects.exists())


class CafeInventoryWorkflowViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            "cafe-workflow-admin",
            "cafe-workflow@example.com",
            "password",
        )
        self.client.force_login(self.user)
        self.category = CafeCategory.objects.create(name="Empacados")
        self.supplier = CafeSupplier.objects.create(name="Distribuidora")
        self.product = CafeProduct.objects.create(
            name="Galletas de prueba",
            category=self.category,
            purchase_price=Decimal("1.00"),
            sale_price=Decimal("2.00"),
            stock_quantity=0,
        )
        self.location = get_default_location()

    def test_purchase_workflow_posts_multiple_package_units_and_syncs_legacy_stock(self):
        response = self.client.post(
            reverse("core:cafe_purchase_create"),
            {
                "supplier": self.supplier.pk,
                "location": self.location.pk,
                "date": date.today().isoformat(),
                "invoice_number": "F-100",
                "notes": "",
                "lines-TOTAL_FORMS": "2",
                "lines-INITIAL_FORMS": "0",
                "lines-MIN_NUM_FORMS": "1",
                "lines-MAX_NUM_FORMS": "1000",
                "lines-0-product": self.product.pk,
                "lines-0-purchase_unit": "Caja",
                "lines-0-package_quantity": "2",
                "lines-0-base_units_per_package": "12",
                "lines-0-package_cost": "30.00",
            },
        )

        self.assertRedirects(response, reverse("core:cafe_purchase_list"))
        purchase = CafePurchase.objects.get(invoice_number="F-100")
        self.assertEqual(purchase.status, CafePurchase.STATUS_POSTED)
        self.assertEqual(purchase.total_amount, Decimal("60.00"))
        balance = CafeStockBalance.objects.get(
            product=self.product,
            location=self.location,
        )
        self.assertEqual(balance.quantity, Decimal("24.000"))
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 24)

    def test_administrator_correction_reverses_original_and_posts_replacement(self):
        create_response = self.client.post(
            reverse("core:cafe_purchase_create"),
            {
                "supplier": self.supplier.pk,
                "location": self.location.pk,
                "date": date.today().isoformat(),
                "invoice_number": "F-ORIGINAL",
                "notes": "",
                "lines-TOTAL_FORMS": "1",
                "lines-INITIAL_FORMS": "0",
                "lines-MIN_NUM_FORMS": "1",
                "lines-MAX_NUM_FORMS": "1000",
                "lines-0-product": self.product.pk,
                "lines-0-purchase_unit": "Caja",
                "lines-0-package_quantity": "2",
                "lines-0-base_units_per_package": "12",
                "lines-0-package_cost": "60.00",
            },
        )
        self.assertRedirects(create_response, reverse("core:cafe_purchase_list"))
        original = CafePurchase.objects.get(invoice_number="F-ORIGINAL")

        get_response = self.client.get(
            reverse("core:cafe_purchase_correct", kwargs={"pk": original.pk})
        )
        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, "Corregir compra")

        response = self.client.post(
            reverse("core:cafe_purchase_correct", kwargs={"pk": original.pk}),
            {
                "supplier": self.supplier.pk,
                "location": self.location.pk,
                "date": date.today().isoformat(),
                "invoice_number": "F-CORREGIDA",
                "notes": "",
                "reason": "La cantidad original era incorrecta.",
                "lines-TOTAL_FORMS": "1",
                "lines-INITIAL_FORMS": "1",
                "lines-MIN_NUM_FORMS": "1",
                "lines-MAX_NUM_FORMS": "1000",
                "lines-0-product": self.product.pk,
                "lines-0-purchase_unit": "Caja",
                "lines-0-package_quantity": "1",
                "lines-0-base_units_per_package": "12",
                "lines-0-package_cost": "30.00",
            },
        )

        self.assertRedirects(response, reverse("core:cafe_purchase_list"))
        original.refresh_from_db()
        replacement = CafePurchase.objects.get(invoice_number="F-CORREGIDA")
        self.assertEqual(original.status, CafePurchase.STATUS_REVERSED)
        self.assertEqual(
            original.reversal_reason,
            "La cantidad original era incorrecta.",
        )
        self.assertEqual(replacement.correction_of, original)
        self.assertEqual(replacement.status, CafePurchase.STATUS_POSTED)
        self.assertEqual(
            CafeStockBalance.objects.get(
                product=self.product,
                location=self.location,
            ).quantity,
            Decimal("12.000"),
        )

    def test_administrator_can_anul_purchase_that_never_occurred(self):
        purchase = CafePurchase.objects.create(
            supplier=self.supplier,
            location=self.location,
            invoice_number="F-ANULAR",
        )
        CafePurchaseLine.objects.create(
            purchase=purchase,
            product=self.product,
            purchase_unit="Caja",
            package_quantity=Decimal("2"),
            base_units_per_package=Decimal("12"),
            package_cost=Decimal("60.00"),
        )
        post_purchase(purchase.pk, user=self.user)

        response = self.client.post(
            reverse("core:cafe_purchase_reverse", kwargs={"pk": purchase.pk}),
            {"reason": "La compra nunca ocurrió."},
        )

        self.assertRedirects(response, reverse("core:cafe_purchase_list"))
        purchase.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(purchase.status, CafePurchase.STATUS_REVERSED)
        self.assertEqual(self.product.stock_quantity, 0)
        self.assertEqual(
            CafeInventoryMovement.objects.filter(
                purchase_line__purchase=purchase,
                movement_type=CafeInventoryMovement.TYPE_PURCHASE_REVERSAL,
            ).count(),
            1,
        )

    def test_purchase_form_rejects_fractional_finished_product_packages(self):
        response = self.client.post(
            reverse("core:cafe_purchase_create"),
            {
                "supplier": self.supplier.pk,
                "location": self.location.pk,
                "date": date.today().isoformat(),
                "invoice_number": "F-INVALID",
                "notes": "",
                "lines-TOTAL_FORMS": "1",
                "lines-INITIAL_FORMS": "0",
                "lines-MIN_NUM_FORMS": "1",
                "lines-MAX_NUM_FORMS": "1000",
                "lines-0-product": self.product.pk,
                "lines-0-purchase_unit": "Paquete",
                "lines-0-package_quantity": "1",
                "lines-0-base_units_per_package": "0.5",
                "lines-0-package_cost": "5.00",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(CafePurchase.objects.filter(invoice_number="F-INVALID").exists())
        self.assertTrue(response.context["line_formset"].forms[0].non_field_errors())

    def test_purchase_form_renders_iso_date_for_html_date_input(self):
        response = self.client.get(reverse("core:cafe_purchase_create"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'value="{date.today().isoformat()}"')

    def test_transfer_workflow_moves_stock_between_locations(self):
        self.product.stock_quantity = 10
        self.product.save(update_fields=["stock_quantity"])
        destination = CafeLocation.objects.create(name="Vitrina")

        response = self.client.post(
            reverse("core:cafe_transfer_create"),
            {
                "source": self.location.pk,
                "destination": destination.pk,
                "date": date.today().isoformat(),
                "notes": "",
                "lines-TOTAL_FORMS": "2",
                "lines-INITIAL_FORMS": "0",
                "lines-MIN_NUM_FORMS": "1",
                "lines-MAX_NUM_FORMS": "1000",
                "lines-0-product": self.product.pk,
                "lines-0-quantity": "3",
            },
        )

        self.assertRedirects(response, reverse("core:cafe_transfer_list"))
        self.assertEqual(
            CafeStockBalance.objects.get(
                product=self.product, location=self.location
            ).quantity,
            Decimal("7.000"),
        )
        self.assertEqual(
            CafeStockBalance.objects.get(
                product=self.product, location=destination
            ).quantity,
            Decimal("3.000"),
        )

    def test_blind_cut_captures_count_revenue_and_closes_with_profit_report(self):
        self.product.stock_quantity = 12
        self.product.save(update_fields=["stock_quantity"])
        open_response = self.client.post(
            reverse("core:cafe_cut_list"),
            {
                "location": self.location.pk,
                "period_type": CafeInventoryCut.PERIOD_DAY,
                "label": "Turno mañana",
                "notes": "",
            },
        )
        cut = CafeInventoryCut.objects.get(status=CafeInventoryCut.STATUS_OPEN)
        self.assertRedirects(
            open_response,
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
        )

        detail_response = self.client.get(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk})
        )
        self.assertContains(detail_response, "Conteo ciego activo")
        self.assertNotContains(detail_response, "Existencia al abrir")
        self.assertNotContains(detail_response, ">12<")

        count_response = self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {"action": "save_counts", f"product_{self.product.pk}": "8"},
        )
        self.assertRedirects(
            count_response,
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
        )
        self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {
                "action": "save_revenue",
                "cash_amount": "30.00",
                "card_amount": "0.00",
                "other_amount": "0.00",
                "notes": "",
            },
        )
        close_response = self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {"action": "close_cut"},
        )

        self.assertRedirects(
            close_response,
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
        )
        cut.refresh_from_db()
        line = cut.lines.get(product=self.product)
        self.assertEqual(cut.status, CafeInventoryCut.STATUS_CLOSED)
        self.assertEqual(line.total_consumption, Decimal("4.000"))
        self.assertEqual(line.period_cost, Decimal("4.00"))
        closed_response = self.client.get(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk})
        )
        self.assertEqual(closed_response.context["gross_profit"], Decimal("26.00"))
        report_response = self.client.get(reverse("core:cafe_report"))
        self.assertEqual(report_response.context["sales_total"], Decimal("30.00"))
        self.assertEqual(report_response.context["period_cost"], Decimal("4.00"))
        self.assertEqual(report_response.context["gross_profit"], Decimal("26.00"))

    def test_closed_cut_updates_stock_and_reports_cost_of_damaged_goods(self):
        self.product.stock_quantity = 12
        self.product.save(update_fields=["stock_quantity"])
        cut = open_inventory_cut(location_id=self.location.pk)

        count_response = self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {"action": "save_counts", f"product_{self.product.pk}": "8"},
        )
        self.assertRedirects(
            count_response,
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
        )
        self.assertEqual(
            CafeStockBalance.objects.get(
                product=self.product, location=self.location
            ).quantity,
            Decimal("12.000"),
        )

        self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {
                "action": "save_revenue",
                "cash_amount": "30.00",
                "card_amount": "0.00",
                "other_amount": "0.00",
                "notes": "",
            },
        )
        self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {
                "action": "record_waste",
                "product": self.product.pk,
                "quantity": "1",
                "reason": "Producto dañado",
                "notes": "",
            },
        )
        close_response = self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {"action": "close_cut"},
        )

        self.assertRedirects(
            close_response,
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 8)
        report_response = self.client.get(reverse("core:cafe_report"))
        self.assertEqual(report_response.context["period_cost"], Decimal("4.00"))
        self.assertEqual(report_response.context["gross_profit"], Decimal("26.00"))
        self.assertEqual(
            report_response.context["waste_quantity_total"], Decimal("1.000")
        )
        self.assertEqual(report_response.context["waste_cost_total"], Decimal("1.00"))
        self.assertContains(report_response, "Mercancía averiada reportada")
        self.assertContains(report_response, "Costo de mercancía averiada")
        self.assertEqual(
            report_response.context["waste_lines"].get().waste_cost,
            Decimal("1.000000"),
        )

    def test_audited_adjustment_workflow_updates_stock_and_keeps_reason(self):
        self.product.stock_quantity = 8
        self.product.save(update_fields=["stock_quantity"])

        response = self.client.post(
            reverse("core:cafe_adjustments"),
            {
                "product": self.product.pk,
                "location": self.location.pk,
                "quantity_delta": "-2",
                "reason": "Conteo de verificación",
            },
        )

        self.assertRedirects(response, reverse("core:cafe_adjustments"))
        adjustment = CafeStockAdjustment.objects.get()
        self.assertEqual(adjustment.quantity_delta, Decimal("-2.000"))
        self.assertEqual(adjustment.reason, "Conteo de verificación")
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 6)

    def test_inventory_pages_render_for_cafeteria_manager(self):
        destination = CafeLocation.objects.create(name="Barra de prueba")
        cut = open_inventory_cut(location_id=self.location.pk)
        urls = [
            reverse("core:cafe_location_list"),
            reverse("core:cafe_location_update", kwargs={"pk": destination.pk}),
            reverse("core:cafe_adjustments"),
            reverse("core:cafe_purchase_list"),
            reverse("core:cafe_purchase_create"),
            reverse("core:cafe_transfer_list"),
            reverse("core:cafe_transfer_create"),
            reverse("core:cafe_cut_list"),
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            reverse("core:cafe_report"),
        ]

        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)


class CafeInventoryMigrationTests(TransactionTestCase):
    migrate_from = ("core", "0059_alter_cafemovement_unit_value_and_more")
    migrate_to = ("core", "0060_cafe_inventory_core")

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_from])
        old_apps = executor.loader.project_state([self.migrate_from]).apps
        category = old_apps.get_model("core", "CafeCategory").objects.create(
            name="Legacy"
        )
        legacy_product = old_apps.get_model("core", "CafeProduct").objects.create(
            name="Existencia inicial",
            category=category,
            unit="unidad",
            purchase_price=Decimal("3.25"),
            stock_quantity=7,
            minimum_stock=2,
        )
        old_apps.get_model("core", "CafeMovement").objects.create(
            product=legacy_product,
            movement_type="purchase",
            quantity=100,
            unit_value=Decimal("3.25"),
        )
        self.product_id = legacy_product.pk

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_backfills_current_stock_without_replaying_legacy_movements(self):
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_to])
        new_apps = executor.loader.project_state([self.migrate_to]).apps
        product = new_apps.get_model("core", "CafeProduct").objects.get(
            pk=self.product_id
        )
        location = new_apps.get_model("core", "CafeLocation").objects.get(
            is_default=True
        )
        balance = new_apps.get_model("core", "CafeStockBalance").objects.get(
            product_id=product.pk,
            location_id=location.pk,
        )
        opening_movements = new_apps.get_model(
            "core", "CafeInventoryMovement"
        ).objects.filter(
            product_id=product.pk,
            movement_type="opening",
        )

        self.assertEqual(product.base_unit, "ud")
        self.assertEqual(product.average_unit_cost, Decimal("3.25"))
        self.assertEqual(balance.quantity, Decimal("7.000"))
        self.assertEqual(balance.minimum_quantity, Decimal("2.000"))
        self.assertEqual(opening_movements.count(), 1)
        self.assertEqual(
            opening_movements.get().quantity_delta,
            Decimal("7.000"),
        )
        self.assertEqual(
            new_apps.get_model("core", "CafeMovement").objects.filter(
                product_id=product.pk
            ).count(),
            1,
        )
