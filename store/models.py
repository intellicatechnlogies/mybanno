from django.db import models
from django.utils import timezone
from django.contrib.auth.hashers import check_password, make_password
from datetime import timedelta
from decimal import Decimal
import re
import uuid
from .s3_media import display_media_url, thumbnail_media_url
from .credential_crypto import decrypt_credential_value, encrypt_credential_value


def payment_attempt_expiry():
    return timezone.now() + timedelta(minutes=15)


class Product(models.Model):
    name = models.CharField(max_length=200)
    cloth_type = models.CharField(max_length=100, db_index=True)
    category = models.CharField(max_length=100, db_index=True)
    occasion_category = models.CharField(max_length=100, blank=True, default="", db_index=True)
    description = models.TextField(blank=True, default="")
    price = models.DecimalField(max_digits=12, decimal_places=2)
    actual_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    offer_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    stock = models.PositiveIntegerField(default=0)
    size_stock = models.JSONField(default=dict, blank=True)
    color_stock = models.JSONField(default=dict, blank=True)
    color_values = models.JSONField(default=dict, blank=True)
    sizes = models.CharField(max_length=200, blank=True, default="")
    image_data = models.TextField(blank=True, null=True)
    image_color = models.CharField(max_length=100, blank=True, default="")
    on_offer = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    def save(self, *args, **kwargs):
        if isinstance(self.image_data, str) and self.image_data.startswith("data:"):
            raise ValueError("Base64 product images must be uploaded to S3, not stored in the database.")
        super().save(*args, **kwargs)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"], name="product_created_idx"),
        ]

    def __str__(self):
        return self.name

    @property
    def size_list(self):
        return [size.strip() for size in self.sizes.split(",") if size.strip()]

    @property
    def has_size_stock(self):
        return bool(self.color_stock or self.size_stock)

    @property
    def colors(self):
        return list(self.color_stock)

    @property
    def color_options(self):
        defaults = {
            "black": "#000000",
            "white": "#ffffff",
            "red": "#dc2626",
            "blue": "#2563eb",
            "green": "#16a34a",
            "yellow": "#eab308",
            "orange": "#ea580c",
            "purple": "#9333ea",
            "pink": "#ec4899",
            "brown": "#854d0e",
            "gray": "#6b7280",
            "grey": "#6b7280",
            "navy": "#1e3a8a",
            "beige": "#d6c6a5",
            "cream": "#f5f0dc",
            "magenta": "#d946ef",
        }
        options = []
        for color in self.colors:
            value = self.color_values.get(color, "")
            if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                value = defaults.get(color.casefold(), "#b8b8b8")
            options.append({"name": color, "value": value.lower()})
        return options

    def color_value_for(self, color):
        return next(
            (
                option["value"]
                for option in self.color_options
                if option["name"] == color
            ),
            "",
        )

    def stock_for_size(self, size, color=None):
        if self.color_stock:
            if color is not None:
                return int(self.color_stock.get(color, {}).get(size, 0))
            return sum(int(inventory.get(size, 0)) for inventory in self.color_stock.values())
        if not self.has_size_stock:
            return self.stock
        return int(self.size_stock.get(size, 0))

    @property
    def total_stock(self):
        if self.color_stock:
            return sum(
                int(quantity)
                for inventory in self.color_stock.values()
                for quantity in inventory.values()
            )
        if not self.has_size_stock:
            return self.stock
        return sum(int(quantity) for quantity in self.size_stock.values())

    @property
    def size_inventory(self):
        return [
            {"size": size, "stock": self.stock_for_size(size)}
            for size in self.size_list
        ]

    @property
    def color_inventory(self):
        return [
            {
                "color": color,
                "value": self.color_value_for(color),
                "sizes": [
                    {"size": size, "stock": self.stock_for_size(size, color)}
                    for size in self.size_list
                ],
            }
            for color in self.colors
        ]

    @property
    def discount_percentage(self):
        actual_price = self.actual_price if self.actual_price is not None else self.price
        if self.offer_price is None or actual_price <= 0:
            return 0
        from decimal import ROUND_HALF_UP

        percentage = (actual_price - self.offer_price) * 100 / actual_price
        return int(percentage.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    @property
    def gallery_items(self):
        items = []
        if self.image_data:
            items.append({
                "id": None,
                "media_type": "image",
                "data_url": display_media_url(self.image_data),
                "thumbnail_url": thumbnail_media_url(self.image_data),
                "filename": "Product photo",
                "color": self.image_color,
                "is_legacy": True,
            })
        items.extend(
            {
                "id": media.pk,
                "media_type": media.media_type,
                "data_url": display_media_url(media.data_url),
                "thumbnail_url": thumbnail_media_url(media.data_url),
                "filename": media.filename,
                "color": media.color,
                "is_legacy": False,
            }
            for media in self.media_items.all()
        )
        return items

    def media_for_color(self, color=""):
        items = self.gallery_items
        if color:
            matching = next(
                (
                    item
                    for item in items
                    if item["media_type"] == ProductMedia.IMAGE
                    and item["color"] == color
                ),
                None,
            )
            if matching:
                return matching
            generic = next(
                (
                    item
                    for item in items
                    if item["media_type"] == ProductMedia.IMAGE
                    and not item["color"]
                ),
                None,
            )
            if generic:
                return generic
        return items[0] if items else None


class ProductMedia(models.Model):
    IMAGE = "image"
    VIDEO = "video"
    MEDIA_TYPES = [
        (IMAGE, "Image"),
        (VIDEO, "Video"),
    ]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="media_items")
    media_type = models.CharField(max_length=5, choices=MEDIA_TYPES)
    data_url = models.TextField()
    filename = models.CharField(max_length=255)
    color = models.CharField(max_length=100, blank=True, default="")
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)

    def save(self, *args, **kwargs):
        if not self.order_number:
            self.order_number = "MB-" + uuid.uuid4().hex[:12].upper()
        super().save(*args, **kwargs)

    class Meta:
        ordering = ["sort_order", "id"]
        indexes = [
            models.Index(
                fields=["product", "media_type", "sort_order"],
                name="media_product_type_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        if isinstance(self.data_url, str) and self.data_url.startswith("data:"):
            raise ValueError("Base64 product media must be uploaded to S3, not stored in the database.")
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.product.name}: {self.filename}"


class Credential(models.Model):
    service = models.CharField(max_length=100, db_index=True)
    account = models.CharField(max_length=150, blank=True, default="")
    credential_type = models.CharField(max_length=100, blank=True, default="")
    description = models.CharField(max_length=500, blank=True, default="")
    encrypted_value = models.BinaryField()
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["service", "account", "credential_type", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["service", "account", "credential_type"],
                name="credential_unique_entry",
            )
        ]
        indexes = [
            models.Index(fields=["service", "account"], name="credential_lookup_idx"),
        ]

    def set_plain_value(self, plain_value):
        self.encrypted_value = encrypt_credential_value(plain_value)

    @property
    def plain_value(self):
        encrypted = bytes(self.encrypted_value) if isinstance(self.encrypted_value, memoryview) else self.encrypted_value
        return decrypt_credential_value(encrypted)

    def __str__(self):
        return f"{self.service}: {self.account or self.credential_type or 'credential'}"


class Customer(models.Model):
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    email = models.EmailField(max_length=254, blank=True, default="")
    mobile_number = models.CharField(max_length=10, unique=True)
    password_hash = models.CharField(max_length=512)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    def set_password(self, raw_password):
        self.password_hash = make_password(raw_password)

    def check_password(self, raw_password):
        return check_password(raw_password, self.password_hash)

    def __str__(self):
        return f"{self.first_name} {self.last_name}".strip()


class ShopOrder(models.Model):
    class Status(models.TextChoices):
        IN_PROGRESS = "in_progress", "In progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    order_number = models.CharField(max_length=32, unique=True, editable=False)
    customer = models.ForeignKey(
        Customer,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="orders",
    )
    mobile_number = models.CharField(max_length=24)
    delivery_address = models.TextField(max_length=1000)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.IN_PROGRESS, db_index=True)
    remarks = models.TextField(max_length=2000, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    def save(self, *args, **kwargs):
        if not self.order_number:
            self.order_number = "MB-" + uuid.uuid4().hex[:12].upper()
        super().save(*args, **kwargs)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [
            models.Index(fields=["status", "-created_at"], name="order_status_date_idx"),
        ]

    def __str__(self):
        return f"Order #{self.pk}"


class ShopOrderItem(models.Model):
    order = models.ForeignKey(ShopOrder, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(
        Product,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="order_items",
    )
    product_name = models.CharField(max_length=200)
    color = models.CharField(max_length=100, blank=True)
    color_code = models.CharField(max_length=7, blank=True, default="")
    size = models.CharField(max_length=100, blank=True)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)

    def __str__(self):
        return f"{self.product_name} × {self.quantity}"


class PaymentAttempt(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        COD_PENDING = "cod_pending", "Cash on delivery"
        PAID = "paid", "Paid"
        FAILED = "failed", "Failed"

    class Method(models.TextChoices):
        PHONEPE = "phonepe", "PhonePe"
        GOOGLE_PAY = "google_pay", "Google Pay"
        UPI = "upi", "UPI"
        DEBIT_CARD = "debit_card", "Debit card"
        CREDIT_CARD = "credit_card", "Credit card"
        COD = "cod", "Cash on Delivery"

    order = models.ForeignKey(ShopOrder, on_delete=models.CASCADE, related_name="payment_attempts")
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, related_name="payment_attempts")
    provider = models.CharField(max_length=30, default="razorpay")
    payment_method = models.CharField(max_length=12, choices=Method.choices, default=Method.UPI)
    order_number = models.CharField(max_length=32, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="INR")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    provider_order_id = models.CharField(max_length=100, null=True, blank=True, unique=True)
    failure_code = models.CharField(max_length=100, blank=True, default="")
    failure_reason = models.TextField(blank=True, default="")
    stock_released = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)
    paid_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(default=payment_attempt_expiry, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="payment_status_date_idx"),
        ]

    def __str__(self):
        return f"{self.provider}: {self.order_number} ({self.status})"


class PaymentTransaction(models.Model):
    class Status(models.TextChoices):
        AUTHORIZED = "authorized", "Authorized"
        PAID = "paid", "Paid"
        FAILED = "failed", "Failed"

    payment_attempt = models.ForeignKey(
        PaymentAttempt,
        on_delete=models.CASCADE,
        related_name="transactions",
    )
    provider_payment_id = models.CharField(max_length=100, null=True, blank=True, unique=True)
    status = models.CharField(max_length=12, choices=Status.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="INR")
    failure_code = models.CharField(max_length=100, blank=True, default="")
    failure_reason = models.TextField(blank=True, default="")
    source = models.CharField(max_length=20, default="checkout")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self):
        return f"{self.provider_payment_id or 'unidentified'}: {self.status}"


class PaymentWebhookEvent(models.Model):
    event_id = models.CharField(max_length=64, unique=True)
    event_type = models.CharField(max_length=100)
    payment_attempt = models.ForeignKey(
        PaymentAttempt,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="webhook_events",
    )
    processed = models.BooleanField(default=False)
    received_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-received_at", "-pk"]

    def __str__(self):
        return f"{self.event_type}: {self.event_id}"


class CustomerCartItem(models.Model):
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name="cart_items",
    )
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    color = models.CharField(max_length=100, blank=True, default="")
    color_code = models.CharField(max_length=7, blank=True, default="")
    size = models.CharField(max_length=100, blank=True, default="")
    quantity = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("customer", "product", "color", "size")


class AdminAccount(models.Model):
    username = models.CharField(max_length=150, unique=True)
    password_hash = models.CharField(max_length=512)
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return self.username
