from __future__ import annotations

import re

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from skontio.crm.models import Customer, Tag
from skontio.numbering.models import NumberSequence
from skontio.numbering.services import allocate_number

CUSTOMER_SEQUENCE = "customer"
DEFAULT_CUSTOMER_PATTERN = "K-{#####}"
SUPPLIER_SEQUENCE = "supplier"
DEFAULT_SUPPLIER_PATTERN = "L-{#####}"
CUSTOMER_ROLES = (Customer.Role.CUSTOMER, Customer.Role.BOTH)
SUPPLIER_ROLES = (Customer.Role.SUPPLIER, Customer.Role.BOTH)

_VAT_ID = re.compile(r"^[A-Z]{2}[A-Z0-9+*]{2,12}$")
_VAT_ID_DE = re.compile(r"^DE\d{9}$")


def normalise_vat_id(raw: str) -> str:
    """Syntactic check only; online validation (BZSt/VIES) follows later."""
    vat_id = re.sub(r"[\s.\-]", "", raw).upper()
    if not vat_id:
        return ""
    if not _VAT_ID.match(vat_id) or (vat_id.startswith("DE") and not _VAT_ID_DE.match(vat_id)):
        raise ValueError(f"{raw!r} ist keine gültige USt-IdNr.")
    return vat_id


def set_tags(customer: Customer, names: list[str]) -> None:
    """Replace the customer's tags; "webhosting" and "Webhosting" are the same tag."""
    tags = []
    for name in (n.strip() for n in names):
        if not name:
            continue
        tag = Tag.objects.filter(company=customer.company, name__iexact=name).first()
        tags.append(tag or Tag.objects.create(company=customer.company, name=name))
    customer.tags.set(tags)


def _free_number(company, sequence: str) -> str:
    """Skip numbers that imported contacts already hold."""
    while True:
        number = allocate_number(company, sequence, timezone.localdate())
        if not Customer.objects.filter(company=company, number=number).exists():
            return number


def create_customer(
    company,
    *,
    name: str,
    tags: list[str] | None = None,
    vat_id: str = "",
    role: str = Customer.Role.CUSTOMER,
    number: str = "",
    **fields,
) -> Customer:
    """Contacts that are only suppliers get their own number range (L-…), all others K-…."""
    if role not in Customer.Role.values:
        raise ValueError(f"Unbekannte Rolle {role!r}")
    supplier_only = role == Customer.Role.SUPPLIER
    sequence = SUPPLIER_SEQUENCE if supplier_only else CUSTOMER_SEQUENCE
    pattern = DEFAULT_SUPPLIER_PATTERN if supplier_only else DEFAULT_CUSTOMER_PATTERN
    with transaction.atomic():
        NumberSequence.objects.get_or_create(
            company=company, doc_type=sequence, defaults={"pattern": pattern, "reset": NumberSequence.Reset.NEVER}
        )
        customer = Customer.objects.create(
            company=company,
            number=number or _free_number(company, sequence),
            name=name.strip(),
            vat_id=normalise_vat_id(vat_id),
            role=role,
            **fields,
        )
        set_tags(customer, tags or [])
    return customer


def search_customers(
    company, query: str = "", *, include_archived: bool = False, roles: tuple[str, ...] | None = None
) -> QuerySet[Customer]:
    customers = Customer.objects.filter(company=company)
    if roles:
        customers = customers.filter(role__in=roles)
    if not include_archived:
        customers = customers.filter(archived_at__isnull=True)
    if query.strip():
        q = query.strip()
        customers = customers.filter(
            Q(name__icontains=q) | Q(number__iexact=q) | Q(city__icontains=q) | Q(email__icontains=q)
        )
    return customers.order_by("name")
