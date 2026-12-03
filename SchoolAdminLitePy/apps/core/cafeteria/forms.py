from datetime import date
from decimal import Decimal

from django import forms
from django.forms import formset_factory

from apps.core.cafeteria.domain import convert_packages_to_base_units
from apps.core.models import (
    CafeInventoryCut,
    CafeLocation,
    CafeProduct,
    CafeSupplier,
)


class CafeFormMixin:
    def apply_widgets(self):
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-control")


class CafeLocationForm(CafeFormMixin, forms.ModelForm):
    class Meta:
        model = CafeLocation
        fields = ["name", "active", "notes"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_widgets()

    def clean_active(self):
        active = self.cleaned_data["active"]
        if self.instance.pk and self.instance.is_default and not active:
            raise forms.ValidationError("La ubicación inicial debe permanecer activa.")
        return active


class CafePurchaseForm(CafeFormMixin, forms.Form):
    supplier = forms.ModelChoiceField(
        label="Proveedor",
        queryset=CafeSupplier.objects.none(),
    )
    location = forms.ModelChoiceField(
        label="Recibir en",
        queryset=CafeLocation.objects.none(),
    )
    date = forms.DateField(
        label="Fecha de compra",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        initial=date.today,
    )
    invoice_number = forms.CharField(
        label="Factura o referencia",
        max_length=120,
        required=False,
    )
    notes = forms.CharField(label="Notas", required=False, widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["supplier"].queryset = CafeSupplier.objects.filter(active=True)
        self.fields["location"].queryset = CafeLocation.objects.filter(active=True)
        self.apply_widgets()


class CafePurchaseCorrectionForm(CafePurchaseForm):
    reason = forms.CharField(
        label="Motivo de la corrección",
        max_length=240,
        help_text="Quedará guardado en el historial de la compra.",
    )


class CafePurchaseReversalForm(CafeFormMixin, forms.Form):
    reason = forms.CharField(
        label="Motivo de anulación",
        max_length=240,
        help_text="Explica por qué la compra debe revertirse.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_widgets()


class CafePurchaseLineForm(CafeFormMixin, forms.Form):
    product = forms.ModelChoiceField(
        label="Producto o material gastable",
        queryset=CafeProduct.objects.none(),
    )
    purchase_unit = forms.CharField(
        label="Presentación",
        max_length=80,
        help_text="Ejemplo: caja de 24 unidades.",
    )
    package_quantity = forms.DecimalField(
        label="Cantidad de paquetes",
        min_value=Decimal("0.001"),
        max_digits=14,
        decimal_places=3,
    )
    base_units_per_package = forms.DecimalField(
        label="Unidades por paquete",
        min_value=Decimal("0.001"),
        max_digits=14,
        decimal_places=3,
    )
    package_cost = forms.DecimalField(
        label="Costo por paquete",
        min_value=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = CafeProduct.objects.filter(active=True)
        self.apply_widgets()

    def clean(self):
        cleaned_data = super().clean()
        package_quantity = cleaned_data.get("package_quantity")
        base_units_per_package = cleaned_data.get("base_units_per_package")
        if package_quantity is not None and base_units_per_package is not None:
            try:
                convert_packages_to_base_units(
                    package_quantity, base_units_per_package
                )
            except forms.ValidationError as error:
                raise forms.ValidationError(error.messages) from error
        if not cleaned_data.get("purchase_unit", "").strip():
            self.add_error("purchase_unit", "Describe la presentación de compra.")
        return cleaned_data


CafePurchaseLineFormSet = formset_factory(
    CafePurchaseLineForm,
    extra=2,
    min_num=1,
    validate_min=True,
)

CafePurchaseEditLineFormSet = formset_factory(
    CafePurchaseLineForm,
    extra=0,
    min_num=1,
    validate_min=True,
)


class CafeTransferForm(CafeFormMixin, forms.Form):
    source = forms.ModelChoiceField(
        label="Ubicación de origen",
        queryset=CafeLocation.objects.none(),
    )
    destination = forms.ModelChoiceField(
        label="Ubicación de destino",
        queryset=CafeLocation.objects.none(),
    )
    date = forms.DateField(
        label="Fecha",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        initial=date.today,
    )
    notes = forms.CharField(label="Notas", required=False, widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        locations = CafeLocation.objects.filter(active=True)
        self.fields["source"].queryset = locations
        self.fields["destination"].queryset = locations
        self.apply_widgets()

    def clean(self):
        cleaned_data = super().clean()
        source = cleaned_data.get("source")
        destination = cleaned_data.get("destination")
        if source and destination and source.pk == destination.pk:
            self.add_error("destination", "Elige una ubicación distinta al origen.")
        return cleaned_data


class CafeTransferLineForm(CafeFormMixin, forms.Form):
    product = forms.ModelChoiceField(
        label="Producto o material gastable",
        queryset=CafeProduct.objects.none(),
    )
    quantity = forms.IntegerField(
        label="Unidades a trasladar",
        min_value=1,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = CafeProduct.objects.filter(active=True)
        self.apply_widgets()


CafeTransferLineFormSet = formset_factory(
    CafeTransferLineForm,
    extra=2,
    min_num=1,
    validate_min=True,
)


class CafeSaleConsumableUseForm(CafeFormMixin, forms.Form):
    product = forms.ModelChoiceField(
        label="Material gastable",
        queryset=CafeProduct.objects.none(),
    )
    quantity = forms.IntegerField(label="Cantidad usada", min_value=1)
    notes = forms.CharField(label="Detalle", required=False)

    def __init__(self, *args, cut_lines, **kwargs):
        super().__init__(*args, **kwargs)
        supply_ids = [
            line.product_id
            for line in cut_lines
            if line.product.is_sale_consumable
        ]
        self.fields["product"].queryset = CafeProduct.objects.filter(
            pk__in=supply_ids
        ).order_by("name")
        self.apply_widgets()


class CafeInventoryCutForm(CafeFormMixin, forms.Form):
    location = forms.ModelChoiceField(
        label="Ubicación",
        queryset=CafeLocation.objects.none(),
    )
    period_type = forms.ChoiceField(
        label="Periodo",
        choices=CafeInventoryCut.PERIOD_CHOICES,
    )
    label = forms.CharField(label="Turno o referencia", max_length=100, required=False)
    notes = forms.CharField(label="Notas", required=False, widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["location"].queryset = CafeLocation.objects.filter(active=True)
        self.apply_widgets()


class CafePhysicalCountsForm(CafeFormMixin, forms.Form):
    def __init__(self, *args, cut_lines, **kwargs):
        super().__init__(*args, **kwargs)
        self.cut_lines = list(cut_lines)
        for line in self.cut_lines:
            self.fields[f"product_{line.product_id}"] = forms.IntegerField(
                label=line.product.name,
                min_value=0,
                required=True,
                widget=forms.NumberInput(
                    attrs={"min": "0", "step": "1", "inputmode": "numeric"}
                ),
            )
            if not self.is_bound and line.physical_quantity is not None:
                self.initial[f"product_{line.product_id}"] = int(
                    line.physical_quantity
                )
        self.apply_widgets()


class CafeRevenueForm(CafeFormMixin, forms.Form):
    cash_amount = forms.DecimalField(
        label="Efectivo",
        min_value=Decimal("0"),
        max_digits=14,
        decimal_places=2,
        initial=Decimal("0.00"),
    )
    card_amount = forms.DecimalField(
        label="Tarjeta",
        min_value=Decimal("0"),
        max_digits=14,
        decimal_places=2,
        initial=Decimal("0.00"),
    )
    other_amount = forms.DecimalField(
        label="Otros ingresos",
        min_value=Decimal("0"),
        max_digits=14,
        decimal_places=2,
        initial=Decimal("0.00"),
    )
    notes = forms.CharField(label="Notas", required=False, widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_widgets()


class CafeRevenueAdjustmentForm(CafeFormMixin, forms.Form):
    adjustment_amount = forms.DecimalField(
        label="Ajuste al ingreso",
        max_digits=14,
        decimal_places=2,
        help_text="Usa un monto positivo para sumar o negativo para restar.",
    )
    reason = forms.CharField(
        label="Explicación del ajuste",
        max_length=300,
        widget=forms.Textarea,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_widgets()

    def clean_adjustment_amount(self):
        amount = self.cleaned_data["adjustment_amount"]
        if amount == ZERO:
            raise forms.ValidationError("El ajuste debe modificar el ingreso.")
        return amount

    def clean_reason(self):
        reason = self.cleaned_data["reason"].strip()
        if not reason:
            raise forms.ValidationError("Explica la manera en que se realizó el ajuste.")
        return reason


class CafeWasteForm(CafeFormMixin, forms.Form):
    product = forms.ModelChoiceField(
        label="Producto",
        queryset=CafeProduct.objects.none(),
    )
    quantity = forms.IntegerField(label="Unidades", min_value=1)
    reason = forms.CharField(label="Causa", max_length=120)
    notes = forms.CharField(label="Notas", required=False, widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = CafeProduct.objects.filter(active=True)
        self.apply_widgets()


class CafeStockAdjustmentForm(CafeFormMixin, forms.Form):
    product = forms.ModelChoiceField(
        label="Producto terminado",
        queryset=CafeProduct.objects.none(),
    )
    location = forms.ModelChoiceField(
        label="Ubicación",
        queryset=CafeLocation.objects.none(),
    )
    quantity_delta = forms.DecimalField(
        label="Ajuste de unidades",
        max_digits=16,
        decimal_places=3,
        help_text="Usa una cantidad positiva para sumar o negativa para restar.",
    )
    reason = forms.CharField(label="Motivo", max_length=200)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = CafeProduct.objects.all()
        self.fields["location"].queryset = CafeLocation.objects.filter(active=True)
        self.apply_widgets()

    def clean_quantity_delta(self):
        quantity_delta = self.cleaned_data["quantity_delta"]
        if quantity_delta == 0:
            raise forms.ValidationError("El ajuste debe modificar la existencia.")
        if quantity_delta != quantity_delta.to_integral_value():
            raise forms.ValidationError("El ajuste debe usar unidades completas.")
        return quantity_delta

    def clean_reason(self):
        reason = self.cleaned_data["reason"].strip()
        if not reason:
            raise forms.ValidationError("Indica el motivo del ajuste.")
        return reason
