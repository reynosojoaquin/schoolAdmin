from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.core.cafeteria.domain import (
    QUANTITY_SCALE,
    calculate_cut,
    calculate_weighted_average_cost,
    convert_packages_to_base_units,
)
from apps.core.models import (
    CafeInventoryCut,
    CafeInventoryCutLine,
    CafeInventoryMovement,
    CafeLocation,
    CafeProduct,
    CafePurchase,
    CafePurchaseLine,
    CafePurchaseCostCorrection,
    CafeRevenueClosure,
    CafeStockAdjustment,
    CafeStockBalance,
    CafeTransfer,
    CafeWasteRecord,
    CafeMovement,
)


ZERO = Decimal("0")


def _decimal(value: Decimal, field: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValidationError({field: "Ingresa un valor decimal valido."})
    return value


def get_default_location() -> CafeLocation:
    try:
        return CafeLocation.objects.get(is_default=True)
    except CafeLocation.DoesNotExist as error:
        raise ValidationError("No existe la ubicacion inicial de cafeteria.") from error


def _get_or_create_balance(
    product: CafeProduct, location: CafeLocation, *, lock: bool = True
) -> CafeStockBalance:
    initial_quantity = (
        Decimal(product.stock_quantity)
        if location.is_default
        else ZERO
    )
    balance, created = CafeStockBalance.objects.get_or_create(
        product=product,
        location=location,
        defaults={
            "quantity": initial_quantity,
            "minimum_quantity": (
                Decimal(product.minimum_stock) if location.is_default else ZERO
            ),
        },
    )
    if lock:
        balance = CafeStockBalance.objects.select_for_update().get(pk=balance.pk)
    if created and initial_quantity:
        CafeInventoryMovement.objects.create(
            product=product,
            location=location,
            movement_type=CafeInventoryMovement.TYPE_OPENING,
            quantity_delta=initial_quantity,
            unit_cost=product.average_unit_cost or product.purchase_price,
            effective_date=date.today(),
            notes="Existencia inicial trasladada del inventario anterior.",
        )
    return balance


def _sync_legacy_stock(product: CafeProduct) -> None:
    total = CafeStockBalance.objects.filter(product=product).aggregate(
        total=Sum("quantity")
    )["total"] or ZERO
    legacy_total = int(total)
    if total != Decimal(legacy_total):
        raise ValidationError(
            f"La existencia de {product.name} debe expresarse en unidades completas."
        )
    if product.stock_quantity != legacy_total:
        product.stock_quantity = legacy_total
        product.save(update_fields=["stock_quantity", "updated_at"])


def _lock_products(product_ids: set[int]) -> dict[int, CafeProduct]:
    products = CafeProduct.objects.select_for_update().filter(
        pk__in=sorted(product_ids)
    ).order_by("pk")
    locked = {product.pk: product for product in products}
    if len(locked) != len(product_ids):
        raise ValidationError("Uno o mas productos ya no existen.")
    return locked


def _ensure_open_cut_line(
    product: CafeProduct, location: CafeLocation, opening_quantity: Decimal
) -> None:
    cut = CafeInventoryCut.objects.filter(
        location=location, status=CafeInventoryCut.STATUS_OPEN
    ).first()
    if not cut:
        return
    CafeInventoryCutLine.objects.get_or_create(
        cut=cut,
        product=product,
        defaults={"opening_quantity": opening_quantity},
    )


def post_purchase(purchase_id: int, *, user=None) -> CafePurchase:
    with transaction.atomic():
        purchase = CafePurchase.objects.select_for_update().get(pk=purchase_id)
        if purchase.status != CafePurchase.STATUS_DRAFT:
            raise ValidationError("Solo se pueden aplicar compras en borrador.")
        lines = list(purchase.lines.select_related("product").order_by("product_id", "pk"))
        if not lines:
            raise ValidationError("La compra debe contener al menos un producto.")
        products = _lock_products({line.product_id for line in lines})
        if not purchase.location.active:
            raise ValidationError("La ubicacion de recepcion esta inactiva.")

        total_amount = ZERO
        for line in lines:
            product = products[line.product_id]
            if not product.active:
                raise ValidationError(
                    {"product": f"{product.name} esta inactivo y no puede recibirse."}
                )
            quantity = convert_packages_to_base_units(
                line.package_quantity, line.base_units_per_package
            )
            if line.package_cost < ZERO:
                raise ValidationError({"package_cost": "El costo no puede ser negativo."})
            unit_cost = (
                line.package_cost / line.base_units_per_package
            ).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            )
            balance = _get_or_create_balance(product, purchase.location)
            _ensure_open_cut_line(product, purchase.location, balance.quantity)
            old_total = CafeStockBalance.objects.filter(product=product).aggregate(
                total=Sum("quantity")
            )["total"] or ZERO
            old_cost = product.average_unit_cost
            if old_cost == ZERO and old_total:
                old_cost = product.purchase_price
            line.average_cost_before = old_cost
            line.save(update_fields=["average_cost_before", "updated_at"])
            new_average = calculate_weighted_average_cost(
                old_total, old_cost, quantity, unit_cost
            )

            balance.quantity += quantity
            balance.save(update_fields=["quantity", "updated_at"])
            _sync_legacy_stock(product)
            line.received_quantity = quantity
            line.unit_cost = unit_cost
            line.save(update_fields=["received_quantity", "unit_cost", "updated_at"])
            CafeInventoryMovement.objects.create(
                product=product,
                location=purchase.location,
                movement_type=CafeInventoryMovement.TYPE_PURCHASE,
                quantity_delta=quantity,
                unit_cost=unit_cost,
                effective_date=purchase.date,
                purchase_line=line,
                recorded_by=user,
            )
            product.average_unit_cost = new_average
            product.save(update_fields=["average_unit_cost", "updated_at"])
            total_amount += line.package_quantity * line.package_cost

        purchase.total_amount = total_amount.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        purchase.status = CafePurchase.STATUS_POSTED
        purchase.posted_at = timezone.now()
        if user is not None:
            purchase.created_by = user
        purchase.save(
            update_fields=[
                "total_amount",
                "status",
                "posted_at",
                "created_by",
                "updated_at",
            ]
        )
        return purchase


def correct_closed_purchase_cost(
    *,
    purchase_line_id: int,
    cut_id: int,
    corrected_package_cost: Decimal,
    reason: str,
    user,
) -> CafePurchaseCostCorrection:
    corrected_package_cost = _decimal(
        corrected_package_cost, "corrected_package_cost"
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    reason = reason.strip()
    if corrected_package_cost < ZERO:
        raise ValidationError({"corrected_package_cost": "El costo no puede ser negativo."})
    if not reason:
        raise ValidationError({"reason": "Explica por que se corrige el costo."})
    if user is None or not user.is_authenticated or not (
        user.is_superuser or user.has_perm("core.manage_users_roles")
    ):
        raise ValidationError("Solo un administrador puede corregir costos históricos.")

    with transaction.atomic():
        purchase_line = (
            CafePurchaseLine.objects.select_for_update()
            .select_related("purchase", "product")
            .get(pk=purchase_line_id)
        )
        purchase = CafePurchase.objects.select_for_update().get(
            pk=purchase_line.purchase_id
        )
        cut = CafeInventoryCut.objects.select_for_update().get(pk=cut_id)
        product = CafeProduct.objects.select_for_update().get(
            pk=purchase_line.product_id
        )
        if purchase.status != CafePurchase.STATUS_POSTED:
            raise ValidationError("Solo se pueden corregir compras aplicadas.")
        if cut.status != CafeInventoryCut.STATUS_CLOSED:
            raise ValidationError("La corrección solicitada requiere un corte cerrado.")
        if CafePurchaseCostCorrection.objects.filter(
            purchase_line=purchase_line
        ).exists():
            raise ValidationError("Esta línea ya tiene una corrección histórica.")

        cut_line = CafeInventoryCutLine.objects.select_for_update().get(
            cut=cut, product=product
        )
        if cut_line.unit_cost_snapshot != purchase_line.unit_cost:
            raise ValidationError(
                "El costo del corte no coincide con esta compra; no se puede corregir "
                "sin recalcular otros movimientos."
            )
        if product.average_unit_cost != purchase_line.unit_cost:
            raise ValidationError(
                "El costo promedio actual difiere del costo de esta compra."
            )
        if purchase_line.base_units_per_package <= ZERO:
            raise ValidationError("La conversión de unidades por paquete no es válida.")
        if CafePurchaseLine.objects.filter(product=product).exclude(
            pk=purchase_line.pk
        ).exists():
            raise ValidationError(
                "El producto tiene otras compras; su costo promedio requiere una "
                "reconciliación completa."
            )
        if CafeInventoryCutLine.objects.filter(product=product).exclude(
            pk=cut_line.pk
        ).exists():
            raise ValidationError(
                "El producto aparece en otros cortes; no se puede recalcular un solo corte."
            )
        if product.stock_quantity != 0 or CafeStockBalance.objects.filter(
            product=product
        ).exclude(quantity=ZERO).exists():
            raise ValidationError(
                "El producto tiene existencia disponible; el costo debe reconciliarse "
                "con todos los saldos."
            )

        movements = list(
            CafeInventoryMovement.objects.select_for_update()
            .filter(product=product)
            .order_by("created_at", "pk")
        )
        purchase_movements = [
            movement
            for movement in movements
            if movement.movement_type == CafeInventoryMovement.TYPE_PURCHASE
            and movement.purchase_line_id == purchase_line.pk
        ]
        cut_adjustments = [
            movement
            for movement in movements
            if movement.movement_type == CafeInventoryMovement.TYPE_COUNT_ADJUSTMENT
            and movement.cut_line_id == cut_line.pk
        ]
        if (
            len(purchase_movements) != 1
            or len(cut_adjustments) > 1
            or len(movements) != len(purchase_movements) + len(cut_adjustments)
        ):
            raise ValidationError(
                "Hay movimientos adicionales para este producto; se requiere "
                "reconciliación completa del historial."
            )
        purchase_movement = purchase_movements[0]
        if purchase_movement.quantity_delta != purchase_line.received_quantity:
            raise ValidationError("La entrada de compra no coincide con su detalle.")

        corrected_unit_cost = (
            corrected_package_cost / purchase_line.base_units_per_package
        ).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        purchase_total = (
            purchase.total_amount
            + (corrected_package_cost - purchase_line.package_cost)
            * purchase_line.package_quantity
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        period_cost = (
            max(cut_line.total_consumption, ZERO) * corrected_unit_cost
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        corrected_at = timezone.now()
        correction = CafePurchaseCostCorrection.objects.create(
            purchase=purchase,
            purchase_line=purchase_line,
            cut=cut,
            cut_line=cut_line,
            old_package_cost=purchase_line.package_cost,
            new_package_cost=corrected_package_cost,
            old_unit_cost=purchase_line.unit_cost,
            new_unit_cost=corrected_unit_cost,
            old_purchase_total=purchase.total_amount,
            new_purchase_total=purchase_total,
            old_cut_period_cost=cut_line.period_cost,
            new_cut_period_cost=period_cost,
            reason=reason,
            adjusted_by=user,
            corrected_at=corrected_at,
        )

        CafePurchaseLine.objects.filter(pk=purchase_line.pk).update(
            package_cost=corrected_package_cost,
            unit_cost=corrected_unit_cost,
            updated_at=corrected_at,
        )
        CafePurchase.objects.filter(pk=purchase.pk).update(
            total_amount=purchase_total,
            updated_at=corrected_at,
        )
        CafeInventoryMovement.objects.filter(pk=purchase_movement.pk).update(
            unit_cost=corrected_unit_cost,
            updated_at=corrected_at,
        )
        if cut_adjustments:
            CafeInventoryMovement.objects.filter(pk=cut_adjustments[0].pk).update(
                unit_cost=corrected_unit_cost,
                updated_at=corrected_at,
            )
        CafeInventoryCutLine.objects.filter(pk=cut_line.pk).update(
            unit_cost_snapshot=corrected_unit_cost,
            period_cost=period_cost,
            updated_at=corrected_at,
        )
        CafeProduct.objects.filter(pk=product.pk).update(
            average_unit_cost=corrected_unit_cost,
            updated_at=corrected_at,
        )
        return correction


def reverse_purchase(
    purchase_id: int,
    *,
    reason: str,
    user=None,
) -> CafePurchase:
    reason = reason.strip()
    if not reason:
        raise ValidationError({"reason": "Indica por que se revierte la compra."})

    with transaction.atomic():
        purchase = CafePurchase.objects.select_for_update().get(pk=purchase_id)
        if purchase.status != CafePurchase.STATUS_POSTED:
            raise ValidationError("Solo se pueden revertir compras aplicadas.")
        if purchase.posted_at is None:
            raise ValidationError(
                "La compra no tiene fecha de aplicación en el historial."
            )
        lines = list(
            purchase.lines.select_related("product")
            .order_by("product_id", "pk")
        )
        if not lines:
            raise ValidationError("La compra aplicada no tiene detalles que revertir.")

        product_ids = {line.product_id for line in lines}
        products = _lock_products(product_ids)
        latest_purchase_movements = {}

        for line in lines:
            movements = list(
                CafeInventoryMovement.objects.filter(purchase_line=line).order_by(
                    "created_at", "pk"
                )
            )
            purchase_movements = [
                movement
                for movement in movements
                if movement.movement_type == CafeInventoryMovement.TYPE_PURCHASE
            ]
            if len(purchase_movements) != 1:
                raise ValidationError(
                    f"No se puede revertir la línea de {line.product.name}: "
                    "el historial de entradas está incompleto."
                )
            movement = purchase_movements[0]
            if movement.quantity_delta != line.received_quantity:
                raise ValidationError(
                    f"No se puede revertir la línea de {line.product.name}: "
                    "la cantidad del movimiento no coincide con la compra."
                )
            latest_for_product = latest_purchase_movements.get(line.product_id)
            if latest_for_product is None or (
                movement.created_at,
                movement.pk,
            ) > (latest_for_product.created_at, latest_for_product.pk):
                latest_purchase_movements[line.product_id] = movement

        if not latest_purchase_movements:
            raise ValidationError("La compra no tiene entradas de inventario registradas.")

        if CafeInventoryCut.objects.filter(
            location_id__in={line.purchase.location_id for line in lines},
            status=CafeInventoryCut.STATUS_OPEN,
        ).exists():
            raise ValidationError(
                "No se puede revertir mientras haya un corte abierto en la "
                "ubicación de recepción."
            )

        for product_id, latest_movement in latest_purchase_movements.items():
            later_movements = CafeInventoryMovement.objects.filter(
                product_id=product_id,
            ).filter(
                Q(created_at__gt=latest_movement.created_at)
                | Q(
                    created_at=latest_movement.created_at,
                    pk__gt=latest_movement.pk,
                )
            ).exclude(
                movement_type=CafeInventoryMovement.TYPE_PURCHASE,
                purchase_line__purchase=purchase,
            )
            if later_movements.exists():
                raise ValidationError(
                    "No se puede revertir: uno o más productos tienen movimientos "
                    "posteriores. Registra un ajuste auditado o cierra el periodo primero."
                )

        later_legacy_movements = CafeMovement.objects.filter(
            product_id__in=product_ids,
            created_at__gt=purchase.posted_at,
        )
        if later_legacy_movements.exists():
            raise ValidationError(
                "No se puede revertir: hay movimientos del historial anterior "
                "posteriores a esta compra."
            )

        for product_id, product in products.items():
            product_lines = [line for line in lines if line.product_id == product_id]
            line_ids = [line.pk for line in product_lines]
            product_movements = list(
                CafeInventoryMovement.objects.filter(
                    purchase_line_id__in=line_ids,
                    movement_type=CafeInventoryMovement.TYPE_PURCHASE,
                )
            )
            location_ids = {movement.location_id for movement in product_movements}
            if len(location_ids) != 1:
                raise ValidationError(
                    f"No se puede revertir la compra de {product.name}: "
                    "las entradas están distribuidas en varias ubicaciones."
                )
            location_id = location_ids.pop()
            balance = CafeStockBalance.objects.select_for_update().filter(
                product=product,
                location_id=location_id,
            ).first()
            if balance is None:
                raise ValidationError(
                    f"No existe el saldo de inventario de {product.name}."
                )
            received_quantity = sum(
                (line.received_quantity for line in product_lines), ZERO
            )
            if balance.quantity < received_quantity:
                raise ValidationError(
                    f"No se puede revertir: quedan {balance.quantity} unidades de "
                    f"{product.name} en {balance.location}, menos de las "
                    f"{received_quantity} unidades recibidas en esta compra."
                )

            first_line = min(product_lines, key=lambda line: line.pk)
            previous_average_cost = first_line.average_cost_before
            if previous_average_cost is None:
                first_movement = min(
                    (
                        movement
                        for movement in product_movements
                    ),
                    key=lambda movement: (movement.created_at, movement.pk),
                )
                previous_inventory = CafeInventoryMovement.objects.filter(
                    product=product,
                ).filter(
                    Q(created_at__lt=first_movement.created_at)
                    | Q(
                        created_at=first_movement.created_at,
                        pk__lt=first_movement.pk,
                    )
                ).exclude(
                    movement_type=CafeInventoryMovement.TYPE_PURCHASE,
                    purchase_line__purchase=purchase,
                )
                previous_legacy = CafeMovement.objects.filter(
                    product=product,
                    created_at__lte=purchase.posted_at,
                )
                if previous_inventory.exists() or previous_legacy.exists():
                    raise ValidationError(
                        f"No se puede revertir {product.name}: falta el costo "
                        "promedio histórico y existen movimientos previos."
                    )
                previous_average_cost = ZERO

            balance.quantity -= received_quantity
            balance.save(update_fields=["quantity", "updated_at"])
            _sync_legacy_stock(product)
            product.average_unit_cost = previous_average_cost
            product.save(update_fields=["average_unit_cost", "updated_at"])

            for line in product_lines:
                CafeInventoryMovement.objects.create(
                    product=product,
                    location=balance.location,
                    movement_type=CafeInventoryMovement.TYPE_PURCHASE_REVERSAL,
                    quantity_delta=-line.received_quantity,
                    unit_cost=line.unit_cost,
                    effective_date=date.today(),
                    purchase_line=line,
                    recorded_by=user,
                    notes=f"Reversión de compra #{purchase.pk}: {reason}",
                )

        CafePurchase.objects.filter(pk=purchase.pk).update(
            status=CafePurchase.STATUS_REVERSED,
            reversal_reason=reason,
            reversed_at=timezone.now(),
            reversed_by=user,
            updated_at=timezone.now(),
        )
        purchase.refresh_from_db()
        return purchase


def post_transfer(transfer_id: int, *, user=None) -> CafeTransfer:
    with transaction.atomic():
        transfer = CafeTransfer.objects.select_for_update().select_related(
            "source", "destination"
        ).get(pk=transfer_id)
        if transfer.status != CafeTransfer.STATUS_DRAFT:
            raise ValidationError("Solo se pueden aplicar traspasos en borrador.")
        if transfer.source_id == transfer.destination_id:
            raise ValidationError("El origen y el destino deben ser distintos.")
        if not transfer.source.active or not transfer.destination.active:
            raise ValidationError("Las ubicaciones del traspaso deben estar activas.")
        lines = list(transfer.lines.order_by("product_id", "pk"))
        if not lines:
            raise ValidationError("El traspaso debe contener al menos un producto.")
        products = _lock_products({line.product_id for line in lines})

        for line in lines:
            quantity = Decimal(line.quantity).quantize(QUANTITY_SCALE)
            if quantity <= ZERO or quantity != quantity.to_integral_value():
                raise ValidationError({"quantity": "El traspaso debe usar unidades completas."})
            product = products[line.product_id]
            source_balance = _get_or_create_balance(product, transfer.source)
            destination_balance = _get_or_create_balance(product, transfer.destination)
            if source_balance.quantity < quantity:
                raise ValidationError(
                    {"quantity": f"Existencia insuficiente de {product.name} en el origen."}
                )
            _ensure_open_cut_line(product, transfer.source, source_balance.quantity)
            _ensure_open_cut_line(
                product, transfer.destination, destination_balance.quantity
            )
            source_balance.quantity -= quantity
            destination_balance.quantity += quantity
            source_balance.save(update_fields=["quantity", "updated_at"])
            destination_balance.save(update_fields=["quantity", "updated_at"])
            _sync_legacy_stock(product)
            unit_cost = product.average_unit_cost or product.purchase_price
            for location, movement_type, delta in (
                (
                    transfer.source,
                    CafeInventoryMovement.TYPE_TRANSFER_OUT,
                    -quantity,
                ),
                (
                    transfer.destination,
                    CafeInventoryMovement.TYPE_TRANSFER_IN,
                    quantity,
                ),
            ):
                CafeInventoryMovement.objects.create(
                    product=product,
                    location=location,
                    movement_type=movement_type,
                    quantity_delta=delta,
                    unit_cost=unit_cost,
                    effective_date=transfer.date,
                    transfer_line=line,
                    recorded_by=user,
                )

        transfer.status = CafeTransfer.STATUS_POSTED
        transfer.posted_at = timezone.now()
        if user is not None:
            transfer.created_by = user
        transfer.save(update_fields=["status", "posted_at", "created_by", "updated_at"])
        return transfer


def record_waste(
    *,
    product_id: int,
    location_id: int,
    quantity: Decimal,
    reason: str,
    user=None,
    cut_id: int | None = None,
    notes: str = "",
) -> CafeWasteRecord:
    quantity = _decimal(quantity, "quantity").quantize(QUANTITY_SCALE)
    if quantity <= ZERO or quantity != quantity.to_integral_value():
        raise ValidationError({"quantity": "La merma debe ser una cantidad entera mayor que cero."})
    if not reason.strip():
        raise ValidationError({"reason": "Indica la causa de la merma."})
    with transaction.atomic():
        product = CafeProduct.objects.select_for_update().get(pk=product_id)
        location = CafeLocation.objects.get(pk=location_id)
        if not location.active:
            raise ValidationError("La ubicacion esta inactiva.")
        if cut_id is not None:
            cut = CafeInventoryCut.objects.select_for_update().get(pk=cut_id)
            if cut.location_id != location.pk or cut.status != CafeInventoryCut.STATUS_OPEN:
                raise ValidationError("La merma debe pertenecer a un corte abierto de la ubicacion.")
        else:
            cut = CafeInventoryCut.objects.filter(
                location=location, status=CafeInventoryCut.STATUS_OPEN
            ).first()
        balance = _get_or_create_balance(product, location)
        if balance.quantity < quantity:
            raise ValidationError({"quantity": "La merma supera las existencias disponibles."})
        _ensure_open_cut_line(product, location, balance.quantity)
        record = CafeWasteRecord.objects.create(
            product=product,
            location=location,
            cut=cut,
            quantity=quantity,
            reason=reason.strip(),
            notes=notes.strip(),
            recorded_by=user,
        )
        balance.quantity -= quantity
        balance.save(update_fields=["quantity", "updated_at"])
        _sync_legacy_stock(product)
        CafeInventoryMovement.objects.create(
            product=product,
            location=location,
            movement_type=CafeInventoryMovement.TYPE_WASTE,
            quantity_delta=-quantity,
            unit_cost=product.average_unit_cost or product.purchase_price,
            waste_record=record,
            recorded_by=user,
            notes=record.reason,
        )
        return record


def register_stock_adjustment(
    *,
    product_id: int,
    location_id: int,
    quantity_delta: Decimal,
    reason: str,
    user=None,
    cut_id: int | None = None,
) -> CafeStockAdjustment:
    quantity_delta = _decimal(quantity_delta, "quantity_delta").quantize(QUANTITY_SCALE)
    if quantity_delta == ZERO:
        raise ValidationError({"quantity_delta": "El ajuste debe modificar las existencias."})
    if quantity_delta != quantity_delta.to_integral_value():
        raise ValidationError({"quantity_delta": "El ajuste debe usar unidades completas."})
    if not reason.strip():
        raise ValidationError({"reason": "Indica el motivo del ajuste."})
    with transaction.atomic():
        product = CafeProduct.objects.select_for_update().get(pk=product_id)
        location = CafeLocation.objects.get(pk=location_id)
        if not location.active:
            raise ValidationError("La ubicacion esta inactiva.")
        cut = None
        if cut_id is not None:
            cut = CafeInventoryCut.objects.select_for_update().get(pk=cut_id)
            if cut.status != CafeInventoryCut.STATUS_CLOSED:
                raise ValidationError("Solo se puede relacionar un ajuste con un corte cerrado.")
        balance = _get_or_create_balance(product, location)
        if balance.quantity + quantity_delta < ZERO:
            raise ValidationError({"quantity_delta": "El ajuste no puede dejar existencia negativa."})
        _ensure_open_cut_line(product, location, balance.quantity)
        adjustment = CafeStockAdjustment.objects.create(
            product=product,
            location=location,
            cut=cut,
            quantity_delta=quantity_delta,
            reason=reason.strip(),
            recorded_by=user,
        )
        balance.quantity += quantity_delta
        balance.save(update_fields=["quantity", "updated_at"])
        _sync_legacy_stock(product)
        CafeInventoryMovement.objects.create(
            product=product,
            location=location,
            movement_type=CafeInventoryMovement.TYPE_ADJUSTMENT,
            quantity_delta=quantity_delta,
            unit_cost=product.average_unit_cost or product.purchase_price,
            stock_adjustment=adjustment,
            recorded_by=user,
            notes=adjustment.reason,
        )
        return adjustment


def open_inventory_cut(
    *,
    location_id: int,
    opened_by=None,
    period_type: str = CafeInventoryCut.PERIOD_DAY,
    label: str = "",
    notes: str = "",
) -> CafeInventoryCut:
    if period_type not in {choice[0] for choice in CafeInventoryCut.PERIOD_CHOICES}:
        raise ValidationError({"period_type": "Selecciona un tipo de periodo valido."})
    with transaction.atomic():
        location = CafeLocation.objects.select_for_update().get(pk=location_id)
        if not location.active:
            raise ValidationError("No se puede abrir un corte en una ubicacion inactiva.")
        if CafeInventoryCut.objects.filter(
            location=location, status=CafeInventoryCut.STATUS_OPEN
        ).exists():
            raise ValidationError("Ya existe un corte abierto para esta ubicacion.")
        product_ids = set(
            CafeProduct.objects.filter(
                Q(active=True)
                | Q(stock_quantity__gt=0)
                | Q(
                    location_balances__location=location,
                    location_balances__quantity__gt=0,
                )
            ).values_list("pk", flat=True)
        )
        if not product_ids:
            raise ValidationError("Agrega al menos un producto antes de abrir un corte.")
        products = _lock_products(product_ids)
        cut = CafeInventoryCut.objects.create(
            location=location,
            period_type=period_type,
            label=label.strip(),
            notes=notes.strip(),
            opened_by=opened_by,
        )
        for product in products.values():
            balance = _get_or_create_balance(product, location)
            CafeInventoryCutLine.objects.create(
                cut=cut,
                product=product,
                opening_quantity=balance.quantity,
            )
        return cut


def record_physical_count(
    *, cut_id: int, product_id: int, quantity: Decimal
) -> CafeInventoryCutLine:
    quantity = _decimal(quantity, "quantity").quantize(QUANTITY_SCALE)
    if quantity < ZERO or quantity != quantity.to_integral_value():
        raise ValidationError({"quantity": "El conteo debe ser un entero no negativo."})
    with transaction.atomic():
        cut = CafeInventoryCut.objects.select_for_update().get(pk=cut_id)
        if cut.status != CafeInventoryCut.STATUS_OPEN:
            raise ValidationError("Solo se pueden capturar cantidades en un corte abierto.")
        try:
            line = CafeInventoryCutLine.objects.select_for_update().get(
                cut=cut, product_id=product_id
            )
        except CafeInventoryCutLine.DoesNotExist as error:
            raise ValidationError("El producto no pertenece a este corte.") from error
        line.physical_quantity = quantity
        line.save(update_fields=["physical_quantity", "updated_at"])
        return line


def record_sale_consumption(
    *,
    cut_id: int,
    product_id: int,
    quantity: Decimal,
    user=None,
    notes: str = "",
) -> CafeInventoryMovement:
    quantity = _decimal(quantity, "quantity").quantize(QUANTITY_SCALE)
    if quantity <= ZERO or quantity != quantity.to_integral_value():
        raise ValidationError(
            {"quantity": "El uso debe ser una cantidad entera mayor que cero."}
        )
    with transaction.atomic():
        cut = CafeInventoryCut.objects.select_for_update().get(pk=cut_id)
        if cut.status != CafeInventoryCut.STATUS_OPEN:
            raise ValidationError("Solo se pueden registrar usos en un corte abierto.")
        product = CafeProduct.objects.select_for_update().get(pk=product_id)
        if not product.is_sale_consumable:
            raise ValidationError("Selecciona un material gastable usado en ventas.")
        try:
            line = CafeInventoryCutLine.objects.select_for_update().get(
                cut=cut, product=product
            )
        except CafeInventoryCutLine.DoesNotExist as error:
            raise ValidationError(
                "El material no pertenece al corte de inventario actual."
            ) from error
        balance = CafeStockBalance.objects.select_for_update().filter(
            product=product,
            location=cut.location,
        ).first()
        if balance is None or balance.quantity < quantity:
            raise ValidationError(
                {"quantity": "El uso supera las existencias disponibles en esta ubicacion."}
            )

        balance.quantity -= quantity
        balance.save(update_fields=["quantity", "updated_at"])
        _sync_legacy_stock(product)
        line.physical_quantity = None
        line.save(update_fields=["physical_quantity", "updated_at"])
        return CafeInventoryMovement.objects.create(
            product=product,
            location=cut.location,
            movement_type=CafeInventoryMovement.TYPE_SALE_USE,
            quantity_delta=-quantity,
            unit_cost=product.average_unit_cost or product.purchase_price,
            effective_date=date.today(),
            cut_line=line,
            recorded_by=user,
            notes=notes.strip(),
        )


def record_cut_revenue(
    *,
    cut_id: int,
    cash_amount: Decimal = ZERO,
    card_amount: Decimal = ZERO,
    other_amount: Decimal = ZERO,
    recorded_by=None,
    notes: str = "",
) -> CafeRevenueClosure:
    cash_amount = _decimal(cash_amount, "cash_amount")
    card_amount = _decimal(card_amount, "card_amount")
    other_amount = _decimal(other_amount, "other_amount")
    with transaction.atomic():
        cut = CafeInventoryCut.objects.select_for_update().get(pk=cut_id)
        if cut.status != CafeInventoryCut.STATUS_OPEN:
            raise ValidationError("Solo se pueden registrar ingresos en un corte abierto.")
        revenue, created = CafeRevenueClosure.objects.get_or_create(
            cut=cut,
            defaults={
                "cash_amount": cash_amount,
                "card_amount": card_amount,
                "other_amount": other_amount,
                "recorded_by": recorded_by,
                "notes": notes.strip(),
            },
        )
        if not created:
            revenue.cash_amount = cash_amount
            revenue.card_amount = card_amount
            revenue.other_amount = other_amount
            revenue.recorded_by = recorded_by
            revenue.notes = notes.strip()
        revenue.full_clean()
        if not created:
            revenue.save()
        return revenue


def close_inventory_cut(*, cut_id: int, closed_by=None) -> CafeInventoryCut:
    with transaction.atomic():
        cut = CafeInventoryCut.objects.select_related("location").get(pk=cut_id)
        if cut.status != CafeInventoryCut.STATUS_OPEN:
            raise ValidationError("El corte ya esta cerrado.")
        line_product_ids = list(
            cut.lines.order_by("product_id").values_list("product_id", flat=True)
        )
        products = _lock_products(set(line_product_ids))
        cut = CafeInventoryCut.objects.select_for_update().get(pk=cut_id)
        lines = list(
            cut.lines.select_for_update().select_related("product").order_by("product_id")
        )
        if not lines:
            raise ValidationError("No se puede cerrar un corte sin productos.")
        if any(line.physical_quantity is None for line in lines):
            raise ValidationError("Completa el conteo fisico de todos los productos antes de cerrar.")
        try:
            revenue = cut.revenue
        except CafeRevenueClosure.DoesNotExist as error:
            raise ValidationError("Registra los ingresos del periodo antes de cerrar el corte.") from error

        movements_by_product: dict[int, dict[str, Decimal]] = {
            product_id: {
                CafeInventoryMovement.TYPE_PURCHASE: ZERO,
                CafeInventoryMovement.TYPE_TRANSFER_IN: ZERO,
                CafeInventoryMovement.TYPE_TRANSFER_OUT: ZERO,
                CafeInventoryMovement.TYPE_WASTE: ZERO,
                CafeInventoryMovement.TYPE_SALE_USE: ZERO,
                CafeInventoryMovement.TYPE_ADJUSTMENT: ZERO,
            }
            for product_id in line_product_ids
        }
        movements = CafeInventoryMovement.objects.filter(
            location=cut.location,
            product_id__in=line_product_ids,
            created_at__gte=cut.opened_at,
        ).values_list("product_id", "movement_type", "quantity_delta")
        for product_id, movement_type, quantity_delta in movements:
            if movement_type in movements_by_product[product_id]:
                movements_by_product[product_id][movement_type] += Decimal(quantity_delta)

        for line in lines:
            quantities = movements_by_product[line.product_id]
            purchases = quantities[CafeInventoryMovement.TYPE_PURCHASE]
            transfer_in = quantities[CafeInventoryMovement.TYPE_TRANSFER_IN]
            transfer_out = -quantities[CafeInventoryMovement.TYPE_TRANSFER_OUT]
            waste = -quantities[CafeInventoryMovement.TYPE_WASTE]
            sales_consumption = -quantities[CafeInventoryMovement.TYPE_SALE_USE]
            adjustments = quantities[CafeInventoryMovement.TYPE_ADJUSTMENT]
            product = products[line.product_id]
            cost = product.average_unit_cost or product.purchase_price
            calculation = calculate_cut(
                opening_quantity=line.opening_quantity,
                purchase_quantity=purchases,
                transfer_in_quantity=transfer_in,
                transfer_out_quantity=transfer_out,
                documented_waste_quantity=waste,
                sales_consumption_quantity=sales_consumption,
                adjustment_quantity=adjustments,
                physical_quantity=line.physical_quantity,
                unit_cost=cost,
            )
            balance = CafeStockBalance.objects.select_for_update().get(
                product=product, location=cut.location
            )
            if balance.quantity != calculation.expected_stock:
                raise ValidationError(
                    f"La existencia registrada de {product.name} no coincide con los movimientos. "
                    "Revisa las entradas y ajustes antes de cerrar."
                )
            line.purchase_quantity = purchases
            line.transfer_in_quantity = transfer_in
            line.transfer_out_quantity = transfer_out
            line.documented_waste_quantity = waste
            line.sales_consumption_quantity = sales_consumption
            line.adjustment_quantity = adjustments
            line.total_consumption = calculation.total_consumption
            line.unexplained_shortage = calculation.unexplained_shortage
            line.unit_cost_snapshot = cost
            line.period_cost = calculation.period_cost
            line.save()

            count_delta = line.physical_quantity - calculation.expected_stock
            if count_delta:
                CafeInventoryMovement.objects.create(
                    product=product,
                    location=cut.location,
                    movement_type=CafeInventoryMovement.TYPE_COUNT_ADJUSTMENT,
                    quantity_delta=count_delta,
                    unit_cost=cost,
                    effective_date=date.today(),
                    cut_line=line,
                    recorded_by=closed_by,
                    notes="Ajuste de existencia aplicado al cierre del conteo fisico.",
                )
                balance.quantity = line.physical_quantity
                balance.save(update_fields=["quantity", "updated_at"])
            _sync_legacy_stock(product)

        cut.status = CafeInventoryCut.STATUS_CLOSED
        cut.closed_at = timezone.now()
        cut.closed_by = closed_by
        cut.save(update_fields=["status", "closed_at", "closed_by", "updated_at"])
        return cut
