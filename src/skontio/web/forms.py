from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal

from django import forms

from skontio.attachments.models import Attachment
from skontio.catalog.models import Item, Unit
from skontio.core import onboarding
from skontio.core.models import DOCUMENT_LANGUAGES, Company
from skontio.crm.models import Activity, Customer
from skontio.crm.services import normalise_vat_id
from skontio.documents.models import DocumentTemplate
from skontio.payments.models import Payment
from skontio.tax.engine import Regime, TaxTreatment

TAX_TREATMENT_LABELS = {
    TaxTreatment.STANDARD: "Regelsatz (19 %)",
    TaxTreatment.REDUCED: "Ermäßigt (7 %)",
    TaxTreatment.ZERO: "Nullsatz (§ 12 Abs. 3 UStG)",
    TaxTreatment.EXEMPT: "Steuerfrei (§ 4 UStG)",
    TaxTreatment.REVERSE_CHARGE: "Reverse Charge (§ 13b UStG)",
    TaxTreatment.INTRA_EU_SUPPLY: "Innergemeinschaftliche Lieferung",
    TaxTreatment.EXPORT: "Ausfuhrlieferung",
    TaxTreatment.NOT_TAXABLE: "Nicht steuerbar",
}


def normalise_iban(raw: str) -> str:
    iban = re.sub(r"\s", "", raw).upper()
    if not iban:
        return ""
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", iban):
        raise forms.ValidationError("Die IBAN hat kein gültiges Format.")
    digits = "".join(str(int(ch, 36)) for ch in iban[4:] + iban[:4])
    if int(digits) % 97 != 1:
        raise forms.ValidationError("Die IBAN-Prüfsumme stimmt nicht.")
    return iban


# German labels for model fields that have no verbose_name (form-only, no migration)
ADDRESS_LABELS = {
    "name": "Name",
    "street": "Straße und Hausnummer",
    "postcode": "PLZ",
    "city": "Ort",
    "country": "Land (ISO-Code, z. B. DE)",
    "email": "E-Mail",
    "phone": "Telefon",
}


class CompanyForm(forms.ModelForm):
    class Meta:
        model = Company
        fields = [
            "name",
            "legal_form",
            "register_court",
            "register_number",
            "managing_directors",
            "street",
            "postcode",
            "city",
            "country",
            "activity",
            "side_business",
            "tax_number",
            "vat_id",
            "seller_identifier",
            "email",
            "phone",
            "contact_name",
            "iban",
            "bic",
            "account_holder",
            "vat_period",
            "vat_basis",
            "vat_extension",
            "default_payment_terms_days",
            "payment_link",
        ]
        labels = {
            **ADDRESS_LABELS,
            "name": "Firmen- oder Geschäftsname",
            "activity": "Tätigkeit",
            "contact_name": "Ansprechperson",
            "account_holder": "Kontoinhaber",
        }

    FIELDSETS = (
        ("Firma", ("name", "legal_form", "street", "postcode", "city", "country", "activity", "side_business")),
        ("Handelsregister", ("register_court", "register_number", "managing_directors")),
        ("Kontakt", ("contact_name", "email", "phone")),
        ("Steuer", ("tax_number", "vat_id", "seller_identifier", "regime", "regime_since")),
        ("Bankverbindung", ("account_holder", "iban", "bic")),
        ("Rechnungen", ("default_payment_terms_days", "payment_link")),
        ("Umsatzsteuer-Voranmeldung", ("vat_period", "vat_basis", "vat_extension")),
    )

    def fieldsets(self):
        """(title, bound fields) per section; fields missing from FIELDSETS land in a last section."""
        seen = set()
        for title, names in self.FIELDSETS:
            fields = [self[n] for n in names if n in self.fields]
            seen.update(names)
            if fields:
                yield title, fields
        rest = [self[n] for n in self.fields if n not in seen]
        if rest:
            yield "Weitere Angaben", rest

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "default_payment_terms_days" in self.fields:
            self.fields["default_payment_terms_days"].required = False

    def clean_iban(self):
        return normalise_iban(self.cleaned_data["iban"])

    def clean_default_payment_terms_days(self):
        value = self.cleaned_data.get("default_payment_terms_days")
        return 14 if value is None else value

    def clean_vat_id(self):
        try:
            return normalise_vat_id(self.cleaned_data["vat_id"])
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc

    def clean(self):
        data = super().clean()
        if not (data.get("tax_number") or data.get("vat_id")):
            raise forms.ValidationError("Steuernummer oder USt-IdNr. ist für Rechnungen Pflicht (§ 14 UStG).")
        problems = onboarding.legal_problems(
            data.get("legal_form") or "", register_court=data.get("register_court") or "",
            register_number=data.get("register_number") or "", managing_directors=data.get("managing_directors") or "",
        )  # fmt: skip
        for field, message in problems.items():
            self.add_error(field, message)
        return data


class SetupForm(CompanyForm):
    regime = forms.ChoiceField(
        label="Besteuerung",
        choices=[
            (Regime.SMALL_BUSINESS.value, "Kleinunternehmer (§ 19 UStG)"),
            (Regime.STANDARD.value, "Regelbesteuerung"),
        ],
    )
    regime_since = forms.DateField(label="Gilt seit", initial=lambda: dt.date(dt.date.today().year, 1, 1))

    class Meta(CompanyForm.Meta):
        # Voranmeldung settings stay at their defaults until the company form is used later
        fields = [f for f in CompanyForm.Meta.fields if not f.startswith("vat_")]


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = [
            "kind",
            "role",
            "name",
            "street",
            "postcode",
            "city",
            "country",
            "email",
            "phone",
            "vat_id",
            "buyer_reference",
            "language",
            "payment_terms_days",
        ]
        labels = {**ADDRESS_LABELS, "kind": "Art", "payment_terms_days": "Zahlungsziel (Tage)"}
        help_texts = {"payment_terms_days": "Leer lassen für den Firmenstandard"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].required = False

    def clean_role(self):
        role = self.cleaned_data.get("role")
        if role:
            return role
        return self.instance.role if self.instance.pk else Customer.Role.CUSTOMER

    def clean_vat_id(self):
        try:
            return normalise_vat_id(self.cleaned_data["vat_id"])
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc


class CustomerEditForm(CustomerForm):
    """The web form also edits the tags; the CSV import brings its own column."""

    tags = forms.CharField(
        label="Tags", required=False, max_length=1000, help_text="Mit Komma getrennt, z. B. Webhosting, NAS"
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["tags"] = ", ".join(tag.name for tag in self.instance.tags.all())

    def clean_tags(self):
        names = dict.fromkeys(t.strip()[:50] for t in self.cleaned_data["tags"].split(",") if t.strip())
        if len(names) > 20:
            raise forms.ValidationError("Höchstens 20 Tags")
        return list(names)


class NewDocumentForm(forms.Form):
    doc_type = forms.ChoiceField(
        label="Art",
        choices=[
            ("invoice", "Rechnung"),
            ("quote", "Angebot"),
            ("order_confirmation", "Auftragsbestätigung"),
            ("partial_invoice", "Abschlagsrechnung"),
            ("final_invoice", "Schlussrechnung"),
        ],
    )
    customer = forms.ModelChoiceField(queryset=Customer.objects.none(), label="Kunde", empty_label="– Kunde wählen –")
    issue_date = forms.DateField(label="Datum", initial=dt.date.today)
    service_date = forms.DateField(label="Leistungsdatum", required=False)

    def __init__(self, *args, company, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["customer"].queryset = Customer.objects.filter(
            company=company, archived_at__isnull=True, role__in=("customer", "both")
        )


class HeaderForm(forms.Form):
    issue_date = forms.DateField(label="Datum")
    service_date = forms.DateField(label="Leistungsdatum", required=False)
    service_period_start = forms.DateField(label="Leistungszeitraum von", required=False)
    service_period_end = forms.DateField(label="bis", required=False)
    due_date = forms.DateField(label="Fällig am", required=False)
    valid_until = forms.DateField(label="Gültig bis", required=False)
    document_discount_percent = forms.DecimalField(
        label="Rabatt auf alles (%)", min_value=0, max_value=100, decimal_places=2, localize=True, required=False
    )
    intro_text = forms.CharField(label="Einleitung", widget=forms.Textarea(attrs={"rows": 2}), required=False)
    closing_text = forms.CharField(label="Schlusstext", widget=forms.Textarea(attrs={"rows": 2}), required=False)
    language = forms.ChoiceField(label="Sprache des Dokuments", choices=DOCUMENT_LANGUAGES, required=False)
    template = forms.ModelChoiceField(
        label="Vorlage", queryset=DocumentTemplate.objects.none(), required=False, empty_label="Standardvorlage"
    )

    def __init__(self, *args, company=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["template"].queryset = DocumentTemplate.objects.filter(company=company)
        if company is None or not self.fields["template"].queryset.exists():
            del self.fields["template"]  # nothing to choose

    def clean(self):
        data = super().clean()
        start, end = data.get("service_period_start"), data.get("service_period_end")
        if bool(start) != bool(end):
            raise forms.ValidationError("Für einen Leistungszeitraum Beginn und Ende angeben.")
        if start and data.get("service_date"):
            raise forms.ValidationError("Entweder Leistungsdatum oder Leistungszeitraum angeben, nicht beides.")
        if start and end and end < start:
            raise forms.ValidationError("Der Leistungszeitraum endet vor seinem Beginn.")
        return data


class ItemSelect(forms.Select):
    """Catalog picker whose options carry the item's unit (``data-unit``), so the unit field can follow the choice."""

    units: dict = {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        if code := self.units.get(str(getattr(value, "value", value))):
            option["attrs"]["data-unit"] = code
        return option


class LineForm(forms.Form):
    item = forms.ModelChoiceField(
        queryset=Item.objects.none(), required=False, label="Aus dem Katalog", empty_label="– freie Position –"
    )
    text = forms.CharField(required=False, label="Bezeichnung")
    group = forms.CharField(
        required=False, max_length=200, label="Gruppe (optional)",
        help_text="Überschrift mit Zwischensumme, z. B. „Material“ oder „Arbeitszeit“",
        widget=forms.TextInput(attrs={"list": "line-groups", "autocomplete": "off"}),
    )  # fmt: skip
    quantity = forms.DecimalField(label="Menge", min_value=0, max_digits=14, decimal_places=4, localize=True)
    unit_code = forms.ModelChoiceField(
        queryset=Unit.objects.all(),
        to_field_name="code",
        required=False,
        label="Einheit",
        empty_label="Stück (Standard)",
        help_text="Bei einer Leistung aus dem Katalog gilt deren Einheit.",
    )
    unit_price = forms.DecimalField(
        label="Einzelpreis netto (€)", min_value=0, max_digits=14, decimal_places=4, localize=True, required=False
    )
    gross_price = forms.DecimalField(
        label="oder Einzelpreis brutto (€)", min_value=0, max_digits=14, decimal_places=4, localize=True,
        required=False, help_text="für Endkunden: Skontio rechnet den Nettopreis passend aus",
    )  # fmt: skip
    discount_percent = forms.DecimalField(
        label="Rabatt (%)", min_value=0, max_value=100, decimal_places=2, localize=True, required=False
    )
    labor_percent = forms.DecimalField(
        label="Arbeitskosten (%)", min_value=0, max_value=100, decimal_places=2, localize=True, required=False,
        help_text="§ 35a EStG, nur für Privatkunden; leer = aus der Leistung bzw. keiner",
    )  # fmt: skip
    tax_treatment = forms.ChoiceField(
        label="Steuer", choices=list(TAX_TREATMENT_LABELS.items()), initial=TaxTreatment.STANDARD, required=False
    )

    def __init__(self, *args, company, **kwargs):
        super().__init__(*args, **kwargs)
        items = Item.objects.filter(company=company, archived_at__isnull=True).select_related("unit")
        widget = ItemSelect()
        widget.units = {str(item.pk): item.unit.code for item in items}
        self.fields["item"].widget = widget  # before the queryset: that setter hands the choices to the widget
        self.fields["item"].queryset = items

    def clean(self):
        data = super().clean()
        if not data.get("item"):
            if not (data.get("text") or "").strip():
                self.add_error("text", "Bitte eine Bezeichnung angeben oder eine Leistung aus dem Katalog wählen.")
            if data.get("unit_price") is None and data.get("gross_price") is None:
                self.add_error("unit_price", "Bitte einen Einzelpreis (netto oder brutto) angeben.")
            elif data.get("unit_price") is not None and data.get("gross_price") is not None:
                self.add_error("gross_price", "Bitte entweder netto oder brutto angeben, nicht beides.")
        return data


class LineEditForm(forms.Form):
    """Inline edit of one draft line (the row in the position table)."""

    text = forms.CharField(label="Bezeichnung")
    group = forms.CharField(label="Gruppe", required=False, max_length=200)
    quantity = forms.DecimalField(label="Menge", min_value=0, max_digits=14, decimal_places=4, localize=True)
    unit_price = forms.DecimalField(
        label="Einzelpreis netto (€)", min_value=0, max_digits=14, decimal_places=4, localize=True, required=False
    )
    gross_price = forms.DecimalField(
        label="Einzelpreis brutto (€)", min_value=0, max_digits=14, decimal_places=4, localize=True, required=False
    )
    discount_percent = forms.DecimalField(
        label="Rabatt (%)", min_value=0, max_value=100, decimal_places=2, localize=True, required=False
    )

    def clean(self):
        data = super().clean()
        net, gross = data.get("unit_price"), data.get("gross_price")
        if net is None and gross is None and not self.errors:
            self.add_error("unit_price", "Bitte einen Einzelpreis angeben.")
        elif net is not None and gross is not None:
            self.add_error("gross_price", "Bitte entweder netto oder brutto angeben, nicht beides.")
        return data


class PaymentForm(forms.Form):
    amount = forms.DecimalField(
        label="Betrag (€)", min_value=Decimal("0.01"), max_digits=14, decimal_places=2, localize=True
    )
    received_on = forms.DateField(label="Eingegangen am", initial=dt.date.today)
    method = forms.ChoiceField(label="Zahlungsart", choices=Payment.Method.choices)
    note = forms.CharField(label="Notiz", required=False)


MAX_DB_ID = 2**63 - 1


class IdMultipleChoiceField(forms.ModelMultipleChoiceField):
    """Rejects ids the database cannot even compare (SQLite overflows on huge integers) before querying."""

    def _check_values(self, value):
        for pk in value:
            text = str(pk)
            if not (text.isascii() and text.isdigit() and 0 < int(text) <= MAX_DB_ID):
                raise forms.ValidationError(
                    self.error_messages["invalid_pk_value"], code="invalid_pk_value", params={"pk": text[:20]}
                )
        return super()._check_values(value)


class SendForm(forms.Form):
    to = forms.CharField(label="An", help_text="Mehrere Adressen mit Komma trennen")
    cc = forms.CharField(label="Kopie an", required=False)
    subject = forms.CharField(label="Betreff", max_length=300)
    body = forms.CharField(label="Nachricht", widget=forms.Textarea(attrs={"rows": 8}))
    extra = IdMultipleChoiceField(
        queryset=Attachment.objects.none(),
        label="Weitere Dateien anhängen",
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="aus der Ablage dieses Dokuments und des Kunden, dazu deine Standardanhänge (AGB, Datenschutz)",
    )

    def __init__(self, *args, attachments=None, **kwargs):
        super().__init__(*args, **kwargs)
        if attachments is None or not attachments.exists():
            del self.fields["extra"]
        else:
            self.fields["extra"].queryset = attachments
            self.fields["extra"].label_from_instance = lambda a: f"{a.filename} ({a.blob.size // 1024 + 1} KB)"

    @staticmethod
    def split(value: str) -> list[str]:
        return [part.strip() for part in value.replace(";", ",").split(",") if part.strip()]


class CancelForm(forms.Form):
    reason = forms.CharField(label="Grund für den Storno", max_length=300)


class ConvertForm(forms.Form):
    service_date = forms.DateField(label="Leistungsdatum", required=False)


class PartialForm(forms.Form):
    percent = forms.DecimalField(
        label="Abschlag in %", required=False, min_value=0, max_value=100, decimal_places=2, localize=True
    )
    net_amount = forms.DecimalField(
        label="oder Nettobetrag (€)", required=False, min_value=0, max_digits=14, decimal_places=2, localize=True
    )
    service_date = forms.DateField(label="Leistungsdatum", required=False)

    def clean(self):
        data = super().clean()
        if (data.get("percent") is None) == (data.get("net_amount") is None):
            raise forms.ValidationError("Entweder einen Prozentsatz oder einen Nettobetrag angeben.")
        return data


class ItemForm(forms.ModelForm):
    unit = forms.ModelChoiceField(
        queryset=Unit.objects.all(), to_field_name="code", label="Einheit", empty_label="– Einheit wählen –"
    )
    net_price = forms.DecimalField(label="Nettopreis (€)", min_value=0, max_digits=14, decimal_places=4, localize=True)
    tax_treatment = forms.ChoiceField(label="Steuerbehandlung", choices=list(TAX_TREATMENT_LABELS.items()))
    labor_percent = forms.DecimalField(
        label="Arbeitskostenanteil (%)", min_value=0, max_value=100, max_digits=5, decimal_places=2, localize=True,
        required=False, help_text="Für Handwerker- und haushaltsnahe Leistungen an Privatkunden (§ 35a EStG)",
    )  # fmt: skip

    def clean_labor_percent(self):
        return self.cleaned_data.get("labor_percent") or Decimal("0")

    class Meta:
        model = Item
        fields = ["kind", "name", "sku", "description", "unit", "net_price", "tax_treatment", "labor_percent"]
        labels = {"kind": "Art", "name": "Bezeichnung", "description": "Beschreibung"}


class ActivityForm(forms.Form):
    kind = forms.ChoiceField(label="Art", choices=Activity.Kind.choices, initial=Activity.Kind.NOTE)
    text = forms.CharField(label="Notiz", widget=forms.Textarea(attrs={"rows": 3}), max_length=5000)


class FollowUpForm(forms.Form):
    title = forms.CharField(label="Wiedervorlage", max_length=200)
    due_on = forms.DateField(label="Fällig am", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))


# --- Einrichtungsassistent (the steps only show and save; state and rules live in core.onboarding) ---


class AppearanceStepForm(forms.Form):
    logo = forms.FileField(label="Logo (PNG oder JPEG, höchstens 1 MB)", required=False)
    accent_color = forms.CharField(
        label="Akzentfarbe", max_length=7, initial="#1f5f8b", widget=forms.TextInput(attrs={"type": "color"})
    )
    layout = forms.ChoiceField(label="Design", choices=DocumentTemplate.Layout.choices, widget=forms.RadioSelect)


class BankStepForm(forms.ModelForm):
    class Meta:
        model = Company
        fields = ["account_holder", "iban", "bic", "auto_match_payments"]
        labels = {"account_holder": "Kontoinhaber"}
        help_texts = {
            "iban": "erscheint auf Rechnungen und im GiroCode",
            "auto_match_payments": "eindeutige Zahlungseingänge (Rechnungsnummer im Verwendungszweck, Betrag passt) "
            "ohne Klick zuordnen – jederzeit zurücknehmbar",
        }

    def clean_iban(self):
        return normalise_iban(self.cleaned_data["iban"])


class ShippingStepForm(forms.ModelForm):
    class Meta:
        model = Company
        fields = ["email", "default_payment_terms_days", "payment_link"]
        labels = {"email": "Absender- und Antwortadresse auf Rechnungen"}
