from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError


QUANTITY_SCALE = Decimal("0.001")
UNIT_COST_SCALE = Decimal("0.000001")
MONEY_SCALE = Decimal("0.01")
ZERO = Decimal("0")


@dataclass(frozen=True)
class CutCalculation:
    expected_stock: Decimal
    total_consumption: Decimal
    unexplained_shortage: Decimal
    period_cost: Decimal


def _quantity(value: Decimal, field: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValidationError({field: "Ingresa una cantidad decimal valida."})
    normalized = value.quantize(QUANTITY_SCALE)
    if normalized != value or normalized < ZERO:
        raise ValidationError({field: "La cantidad debe ser no negativa y tener hasta tres decimales."})
    return normalized


def _decimal(value: Decimal, field: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValidationError({field: "El valor debe ser un decimal valido."})
    return value


def convert_packages_to_base_units(
    package_quantity: Decimal, base_units_per_package: Decimal
) -> Decimal:
    packages = _quantity(package_quantity, "package_quantity")
    units_per_package = _quantity(base_units_per_package, "base_units_per_package")
    if packages <= ZERO or units_per_package <= ZERO:
        raise ValidationError("La cantidad de paquetes y su conversion deben ser mayores que cero.")
    if units_per_package != units_per_package.to_integral_value():
        raise ValidationError("Los paquetes deben convertirse a unidades completas.")
    base_quantity = packages * units_per_package
    if base_quantity != base_quantity.to_integral_value():
        raise ValidationError(
            "Los productos terminados se controlan en unidades completas."
        )
    return base_quantity.quantize(QUANTITY_SCALE)


def calculate_weighted_average_cost(
    current_quantity: Decimal,
    current_unit_cost: Decimal,
    incoming_quantity: Decimal,
    incoming_unit_cost: Decimal,
) -> Decimal:
    current_quantity = _quantity(current_quantity, "current_quantity")
    incoming_quantity = _quantity(incoming_quantity, "incoming_quantity")
    current_unit_cost = _decimal(current_unit_cost, "current_unit_cost")
    incoming_unit_cost = _decimal(incoming_unit_cost, "incoming_unit_cost")
    if current_unit_cost < ZERO or incoming_unit_cost < ZERO:
        raise ValidationError("El costo unitario no puede ser negativo.")
    if incoming_quantity <= ZERO:
        raise ValidationError({"incoming_quantity": "La entrada debe ser mayor que cero."})
    total_quantity = current_quantity + incoming_quantity
    total_cost = current_quantity * current_unit_cost + incoming_quantity * incoming_unit_cost
    return (total_cost / total_quantity).quantize(
        UNIT_COST_SCALE, rounding=ROUND_HALF_UP
    )


def calculate_cut(
    *,
    opening_quantity: Decimal,
    purchase_quantity: Decimal,
    transfer_in_quantity: Decimal,
    transfer_out_quantity: Decimal,
    documented_waste_quantity: Decimal,
    adjustment_quantity: Decimal,
    physical_quantity: Decimal,
    unit_cost: Decimal,
    sales_consumption_quantity: Decimal = ZERO,
) -> CutCalculation:
    opening_quantity = _quantity(opening_quantity, "opening_quantity")
    purchase_quantity = _quantity(purchase_quantity, "purchase_quantity")
    transfer_in_quantity = _quantity(transfer_in_quantity, "transfer_in_quantity")
    transfer_out_quantity = _quantity(transfer_out_quantity, "transfer_out_quantity")
    documented_waste_quantity = _quantity(
        documented_waste_quantity, "documented_waste_quantity"
    )
    sales_consumption_quantity = _quantity(
        sales_consumption_quantity, "sales_consumption_quantity"
    )
    physical_quantity = _quantity(physical_quantity, "physical_quantity")
    if not isinstance(adjustment_quantity, Decimal) or not adjustment_quantity.is_finite():
        raise ValidationError({"adjustment_quantity": "El ajuste debe ser un decimal valido."})
    adjustment_quantity = adjustment_quantity.quantize(QUANTITY_SCALE)
    unit_cost = _decimal(unit_cost, "unit_cost")
    if unit_cost < ZERO:
        raise ValidationError({"unit_cost": "El costo unitario no puede ser negativo."})

    expected_stock = (
        opening_quantity
        + purchase_quantity
        + transfer_in_quantity
        - transfer_out_quantity
        - documented_waste_quantity
        - sales_consumption_quantity
        + adjustment_quantity
    )
    total_consumption = (
        opening_quantity
        + purchase_quantity
        + transfer_in_quantity
        - transfer_out_quantity
        + adjustment_quantity
        - physical_quantity
    )
    unexplained_shortage = (
        total_consumption - documented_waste_quantity - sales_consumption_quantity
    )
    period_cost = (max(total_consumption, ZERO) * unit_cost).quantize(
        MONEY_SCALE, rounding=ROUND_HALF_UP
    )
    return CutCalculation(
        expected_stock=expected_stock,
        total_consumption=total_consumption,
        unexplained_shortage=unexplained_shortage,
        period_cost=period_cost,
    )


def calculate_gross_operating_profit(
    reported_revenue: Decimal, period_cost: Decimal
) -> Decimal:
    revenue = _decimal(reported_revenue, "reported_revenue")
    cost = _decimal(period_cost, "period_cost")
    if revenue < ZERO or cost < ZERO:
        raise ValidationError("Los ingresos y costos del periodo no pueden ser negativos.")
    return (revenue - cost).quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)


def calculate_expected_revenue(lines) -> Decimal:
    expected = ZERO
    for line in lines:
        if line.product.is_sale_consumable:
            continue
        sold_quantity = line.unexplained_shortage
        if sold_quantity > ZERO:
            expected += sold_quantity * (
                line.product.sale_price - line.unit_cost_snapshot
            )
    return expected.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)
