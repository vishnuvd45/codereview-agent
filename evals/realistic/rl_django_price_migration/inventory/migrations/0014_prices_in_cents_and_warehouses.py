"""Prices as integer cents, stock per warehouse, and a public id for the shop API.

Production is MySQL 8 with about 1.8 million products. The shop is in maintenance mode while this runs, so it has to be
quick, and it has to be reversible in case the smoke test after the deploy fails.
"""
import uuid
from decimal import Decimal

import django.db.models.deletion
from django.db import migrations, models

BATCH = 2000
DEFAULT_WAREHOUSE = "MAIN"
CURRENCY_BY_REGION = {
    "eu": "EUR",
    "uk": "GBP",
    "us": "USD",
    "ch": "CHF",
}


def create_default_warehouse(apps, schema_editor):
    Warehouse = apps.get_model("inventory", "Warehouse")
    db = schema_editor.connection.alias
    Warehouse.objects.using(db).get_or_create(
        code=DEFAULT_WAREHOUSE,
        defaults={"name": "Main warehouse", "is_default": True},
    )


def delete_default_warehouse(apps, schema_editor):
    Warehouse = apps.get_model("inventory", "Warehouse")
    db = schema_editor.connection.alias
    Warehouse.objects.using(db).filter(code=DEFAULT_WAREHOUSE).delete()


def fill_currency(apps, schema_editor):
    """One UPDATE per region instead of one per product."""
    Product = apps.get_model("inventory", "Product")
    db = schema_editor.connection.alias
    for region, currency in CURRENCY_BY_REGION.items():
        Product.objects.using(db).filter(region=region).exclude(currency=currency).update(currency=currency)


def copy_prices(apps, schema_editor):
    """Fill price_cents from the old decimal column."""
    Product = apps.get_model("inventory", "Product")
    db = schema_editor.connection.alias
    for product in Product.objects.using(db).all():
        product.price_cents = int(float(product.price) * 100)
        product.save()


def copy_prices_back(apps, schema_editor):
    Product = apps.get_model("inventory", "Product")
    db = schema_editor.connection.alias
    exact = models.ExpressionWrapper(
        models.F("price_cents") / models.Value(Decimal("100")),
        output_field=models.DecimalField(max_digits=10, decimal_places=2),
    )
    Product.objects.using(db).update(price=exact)


def move_stock(apps, schema_editor):
    """Everything that was counted on the product itself is in the main warehouse."""
    Product = apps.get_model("inventory", "Product")
    StockLevel = apps.get_model("inventory", "StockLevel")
    Warehouse = apps.get_model("inventory", "Warehouse")
    db = schema_editor.connection.alias
    main = Warehouse.objects.using(db).get(code=DEFAULT_WAREHOUSE)

    rows = []
    stocked = Product.objects.using(db).exclude(stock=0).values_list("pk", "stock")
    for product_id, stock in stocked.iterator(chunk_size=BATCH):
        rows.append(StockLevel(product_id=product_id, warehouse_id=main.pk, quantity=stock))
        if len(rows) >= BATCH:
            StockLevel.objects.using(db).bulk_create(rows, batch_size=BATCH)
            rows = []
    if rows:
        StockLevel.objects.using(db).bulk_create(rows, batch_size=BATCH)


def move_stock_back(apps, schema_editor):
    Product = apps.get_model("inventory", "Product")
    StockLevel = apps.get_model("inventory", "StockLevel")
    db = schema_editor.connection.alias
    totals = (
        StockLevel.objects.using(db)
        .order_by()
        .values("product_id")
        .annotate(total=models.Sum("quantity"))
        .values_list("product_id", "total")
    )
    changed = []
    for product_id, total in totals.iterator(chunk_size=BATCH):
        changed.append(Product(pk=product_id, stock=total))
        if len(changed) >= BATCH:
            Product.objects.using(db).bulk_update(changed, ["stock"], batch_size=BATCH)
            changed = []
    if changed:
        Product.objects.using(db).bulk_update(changed, ["stock"], batch_size=BATCH)
    StockLevel.objects.using(db).all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0013_product_region"),
    ]

    operations = [
        # ---- new tables ----
        migrations.CreateModel(
            name="Warehouse",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=12, unique=True)),
                ("name", models.CharField(max_length=120)),
                ("is_default", models.BooleanField(default=False)),
            ],
        ),
        migrations.CreateModel(
            name="StockLevel",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("quantity", models.IntegerField(default=0)),
                ("reserved", models.IntegerField(default=0)),
                (
                    "product",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="stock_levels",
                        to="inventory.product",
                    ),
                ),
                (
                    "warehouse",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="stock_levels",
                        to="inventory.warehouse",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PriceChange",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("old_cents", models.PositiveIntegerField()),
                ("new_cents", models.PositiveIntegerField()),
                ("changed_at", models.DateTimeField(auto_now_add=True)),
                (
                    "product",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="price_changes",
                        to="inventory.product",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="stocklevel",
            constraint=models.UniqueConstraint(fields=("product", "warehouse"), name="one_level_per_warehouse"),
        ),
        migrations.AddIndex(
            model_name="pricechange",
            index=models.Index(fields=["product", "-changed_at"], name="price_change_latest"),
        ),
        # ---- new columns on products ----
        migrations.AddField(
            model_name="product",
            name="public_id",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
        migrations.AddField(
            model_name="product",
            name="currency",
            field=models.CharField(default="EUR", max_length=3),
        ),
        migrations.AddField(
            model_name="product",
            name="price_cents",
            field=models.PositiveIntegerField(default=0),
        ),
        # ---- data ----
        migrations.RunPython(create_default_warehouse, delete_default_warehouse),
        migrations.RunPython(move_stock, move_stock_back),
        migrations.RunPython(fill_currency, migrations.RunPython.noop),
        # ---- old columns ----
        migrations.RemoveField(model_name="product", name="stock"),
        migrations.RemoveField(model_name="product", name="price"),
        migrations.RunPython(copy_prices, copy_prices_back),
        migrations.RemoveField(model_name="product", name="region"),
        # ---- small clean-ups that waited for a quiet moment ----
        migrations.AlterField(
            model_name="product",
            name="name",
            field=models.CharField(max_length=200),
        ),
        migrations.AlterModelOptions(
            name="product",
            options={"ordering": ["name", "id"]},
        ),
    ]
