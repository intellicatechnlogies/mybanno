import time
import base64
import hashlib
import hmac
import json
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import patch
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.contrib.auth.hashers import make_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .forms import DEFAULT_PRODUCT_NAMES, ProductForm
from .models import (
    AdminAccount,
    Credential,
    Customer,
    CustomerCartItem,
    PaymentAttempt,
    PaymentTransaction,
    PaymentWebhookEvent,
    Product,
    ProductMedia,
    ShopOrder,
    ShopOrderItem,
)
from .payments import PaymentProviderError
from .s3_media import extract_s3_key, delete_media_url


class StorefrontTests(TestCase):
    def setUp(self):
        catalog_path = Path(__file__).with_name(
            f".test-product-name-catalog-{id(self)}.json"
        )
        settings_override = override_settings(PRODUCT_NAME_CATALOG_PATH=catalog_path)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        catalog_path.unlink(missing_ok=True)
        self.addCleanup(lambda: catalog_path.unlink(missing_ok=True))
        self.addCleanup(lambda: catalog_path.with_name(f"{catalog_path.name}.tmp").unlink(missing_ok=True))
        self.client.defaults["HTTP_HOST"] = "localhost"
        self.first_product = Product.objects.create(
            name="Linen Shirt",
            cloth_type="Linen",
            category="Shirts",
            price="80.00",
            actual_price="80.00",
            offer_price="60.00",
            stock=4,
            sizes="S, M",
            on_offer=False,
        )
        Product.objects.create(
            name="Cotton Dress",
            cloth_type="Cotton",
            category="Dresses",
            price="100.00",
            actual_price="100.00",
            stock=0,
            sizes="Free Size",
        )
        self.test_customer = Customer.objects.create(
            first_name="Test",
            last_name="Customer",
            email="test@example.com",
            mobile_number="9876543211",
        )
        self.test_customer.set_password("TestPassword123!")
        self.test_customer.save(update_fields=["password_hash"])
        for credential_type, value in (
            ("key_id", "rzp_test_public_key"),
            ("key_secret", "test-private-secret"),
            ("webhook_secret", "test-webhook-secret"),
        ):
            credential = Credential(service="payment", credential_type=credential_type)
            credential.set_plain_value(value)
            credential.save()
        self.razorpay_order_patch = patch(
            "store.views.create_razorpay_order",
            side_effect=lambda _credentials, amount, _receipt, _notes: {
                "id": "order_test_123",
                "amount": int(amount * 100),
                "currency": "INR",
            },
        )
        self.razorpay_order_mock = self.razorpay_order_patch.start()
        self.addCleanup(self.razorpay_order_patch.stop)
        session = self.client.session
        session["customer_id"] = self.test_customer.pk
        session["customer_name"] = self.test_customer.first_name
        session.save()

    def test_s3_media_url_formats_extract_the_object_key(self):
        self.assertEqual(
            extract_s3_key(
                "https://mybannocloth.s3.amazonaws.com/products/169/images/front.jpg",
                "mybannocloth",
            ),
            "products/169/images/front.jpg",
        )
        self.assertEqual(
            extract_s3_key(
                "https://mybannocloth.s3.ap-south-1.amazonaws.com/products/169/videos/demo.mp4",
                "mybannocloth",
            ),
            "products/169/videos/demo.mp4",
        )
        self.assertEqual(
            extract_s3_key(
                "https://s3.ap-south-1.amazonaws.com/mybannocloth/products/169/images/front.jpg",
                "mybannocloth",
            ),
            "products/169/images/front.jpg",
        )

    @patch("store.s3_media.get_media_s3_client")
    @patch("store.s3_media.load_media_config")
    def test_delete_media_url_removes_original_and_thumbnail(self, load_config, get_client):
        load_config.return_value = {"bucket": "mybannocloth"}
        delete_media_url(
            "https://mybannocloth.s3.amazonaws.com/products/169/images/front.jpg"
        )
        self.assertEqual(
            get_client.return_value.delete_object.call_count,
            2,
        )
        get_client.return_value.delete_object.assert_any_call(
            Bucket="mybannocloth",
            Key="products/169/images/front.jpg",
        )
        get_client.return_value.delete_object.assert_any_call(
            Bucket="mybannocloth",
            Key="products/169/thumbnails/front.webp",
        )

    @patch("store.views.get_media_s3_client")
    @patch("store.views.load_media_config")
    def test_s3_media_proxy_redirects_to_signed_url(self, load_config, get_client):
        load_config.return_value = {"bucket": "mybannocloth", "region": "ap-south-1"}
        get_client.return_value.generate_presigned_url.return_value = (
            "https://mybannocloth.s3.amazonaws.com/products/169/images/front.jpg?signature=test"
        )

        response = self.client.get(
            reverse("serve_s3_media", args=["products/169/images/front.jpg"])
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("mybannocloth.s3.amazonaws.com", response["Location"])
        get_client.return_value.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={"Bucket": "mybannocloth", "Key": "products/169/images/front.jpg"},
            ExpiresIn=24 * 60 * 60,
        )

    def checkout_details(self, **overrides):
        details = {
            "payment_method": PaymentAttempt.Method.UPI,
            "recipient_name": "Asha Sharma",
            "mobile_number": "9876543210",
            "address_line": "12 Example Road",
            "locality": "Arera Colony",
            "landmark": "Near City Park",
            "postal_code": "462016",
        }
        details.update(overrides)
        return details

    def test_signup_ajax_reports_password_validation_errors(self):
        session = self.client.session
        session.pop("customer_id", None)
        session.pop("customer_name", None)
        session.save()
        response = self.client.post(
            reverse("customer_signup"),
            {
                "first_name": "Asha",
                "last_name": "Sharma",
                "email": "asha@example.com",
                "mobile_number": "9876543219",
                "password": "short",
                "confirm_password": "short",
                "security_answer": "12",
            },
            HTTP_ACCEPT="application/json",
        )

        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn("password", data["errors"])

    def test_signup_accepts_numeric_password_with_eight_characters(self):
        session = self.client.session
        session.pop("customer_id", None)
        session.pop("customer_name", None)
        session["customer_security_challenge"] = {
            "answer": "12",
            "question": "3 + 9",
            "expires": time.time() + 600,
        }
        session.save()
        response = self.client.post(
            reverse("customer_signup"),
            {
                "first_name": "Asha",
                "last_name": "Sharma",
                "email": "simple@example.com",
                "mobile_number": "9876543218",
                "password": "12345678",
                "confirm_password": "12345678",
                "security_answer": "12",
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Customer.objects.get(mobile_number="9876543218").check_password("12345678"))

    def test_guest_cannot_place_order(self):
        session = self.client.session
        session.pop("customer_id", None)
        session.pop("customer_name", None)
        session["shop_cart"] = {
            f"{self.first_product.pk}|S": {
                "product_id": self.first_product.pk,
                "color": "",
                "color_code": "",
                "size": "S",
                "quantity": 1,
            }
        }
        session.save()

        get_response = self.client.get(reverse("checkout"))
        self.assertEqual(get_response.status_code, 302)
        self.assertEqual(get_response["Location"], "/?login=1&next=%2Fcheckout%2F")

        post_response = self.client.post(reverse("checkout"), self.checkout_details())
        self.assertEqual(post_response.status_code, 302)
        self.assertEqual(post_response["Location"], "/?login=1&next=%2Fcheckout%2F")
        self.assertEqual(ShopOrder.objects.count(), 0)

    def test_customer_signup_login_and_order_history(self):
        session = self.client.session
        session.pop("customer_id", None)
        session.pop("customer_name", None)
        session["customer_security_challenge"] = {
            "answer": "12",
            "question": "3 + 9",
            "expires": time.time() + 600,
        }
        session.save()
        signup_response = self.client.post(
            reverse("customer_signup"),
            {
                "first_name": "Asha",
                "last_name": "Sharma",
                "email": "asha@example.com",
                "mobile_number": "9876543210",
                "password": "StrongPass123!",
                "confirm_password": "StrongPass123!",
                "security_answer": "12",
            },
        )
        self.assertRedirects(signup_response, reverse("index"))
        customer = Customer.objects.get(mobile_number="9876543210")
        self.assertTrue(customer.check_password("StrongPass123!"))

        self.client.post(reverse("customer_logout"))
        session = self.client.session
        session["customer_security_challenge"] = {
            "answer": "12",
            "question": "3 + 9",
            "expires": time.time() + 600,
        }
        session.save()
        login_response = self.client.post(
            reverse("customer_login"),
            {"login": "asha@example.com", "password": "StrongPass123!", "security_answer": "12"},
        )
        self.assertRedirects(login_response, reverse("index"))

        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "S", "quantity": "1"},
        )
        checkout_response = self.client.post(
            reverse("checkout"),
            self.checkout_details(payment_method=PaymentAttempt.Method.COD),
        )
        self.assertRedirects(checkout_response, reverse("checkout_complete"))
        order = ShopOrder.objects.get(customer=customer)
        self.assertTrue(order.order_number.startswith("MB-"))
        self.assertEqual(len(order.order_number), 15)

        history_response = self.client.get(reverse("order_history"))
        self.assertContains(history_response, order.order_number)

    def test_size_inventory_and_discount_are_displayed(self):
        self.first_product.size_stock = {"S": 2, "M": 1}
        self.first_product.stock = 3
        self.first_product.save(update_fields=["size_stock", "stock"])

        response = self.client.get(reverse("index"), {"q": "Linen"})
        self.assertContains(response, "Wear your day.")
        self.assertContains(response, "Your way.")
        self.assertContains(response, 'class="hero-cta"')
        self.assertContains(response, 'class="hero-background-image"', count=2)
        self.assertContains(response, 'class="mobile-category-nav"')
        self.assertContains(response, 'href="/static/mobile.css?v=1"')
        self.assertNotContains(response, 'class="hero-showcase"')
        self.assertContains(response, "25% OFF")
        self.assertContains(response, "S · 2")
        self.assertContains(response, "M · 1")

        detail_response = self.client.get(
            reverse("product_detail", args=[self.first_product.pk])
        )
        self.assertContains(detail_response, "S · 2 in stock")
        self.assertContains(detail_response, "M · 1 in stock")

        modal_response = self.client.get(
            reverse("product_modal_data", args=[self.first_product.pk])
        )
        self.assertEqual(modal_response.json()["discount_percentage"], 25)
        self.assertEqual(modal_response.json()["size_stock"], {"S": 2, "M": 1})

    def test_out_of_stock_products_and_sizes_remain_visible(self):
        self.first_product.sizes = "M, L"
        self.first_product.size_stock = {"M": 1, "L": 0}
        self.first_product.stock = 1
        self.first_product.save(update_fields=["sizes", "size_stock", "stock"])

        catalog = self.client.get(reverse("index"))
        self.assertContains(catalog, "Linen Shirt")
        self.assertContains(catalog, "L · Out of stock")
        self.assertContains(catalog, "Cotton Dress")
        self.assertContains(
            catalog,
            f'aria-label="Add Cotton Dress to cart" disabled>Out of stock</button>',
        )

        detail = self.client.get(
            reverse("product_detail", args=[self.first_product.pk])
        )
        self.assertContains(detail, "L · Out of stock")
        out_of_stock_product = Product.objects.get(name="Cotton Dress")
        out_of_stock_detail = self.client.get(
            reverse("product_detail", args=[out_of_stock_product.pk])
        )
        self.assertContains(out_of_stock_detail, "Out of stock")

        modal = self.client.get(
            reverse(
                "product_modal_data",
                args=[out_of_stock_product.pk],
            )
        ).json()
        self.assertEqual(modal["stock"], 0)
        self.assertEqual(modal["size_stock"], {})

        unavailable_size = self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "L", "quantity": "1"},
        )
        self.assertEqual(unavailable_size.status_code, 400)
        out_of_stock_add = self.client.post(
            reverse("cart_add"),
            {
                "product_id": out_of_stock_product.pk,
                "size": "Free Size",
                "quantity": "1",
            },
        )
        self.assertEqual(out_of_stock_add.status_code, 400)

    def test_size_inventory_limits_cart_and_decrements_selected_sizes(self):
        self.first_product.size_stock = {"S": 1, "M": 2}
        self.first_product.stock = 3
        self.first_product.save(update_fields=["size_stock", "stock"])
        add_url = reverse("cart_add")
        response = self.client.post(
            add_url,
            {"product_id": self.first_product.pk, "size": "M", "quantity": "2"},
        )
        self.assertEqual(response.status_code, 200)
        overstock_response = self.client.post(
            add_url,
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.assertEqual(overstock_response.status_code, 400)
        self.assertEqual(
            self.client.post(
                add_url,
                {"product_id": self.first_product.pk, "size": "S", "quantity": "1"},
            ).status_code,
            200,
        )

        response = self.client.post(
            reverse("checkout"),
            self.checkout_details(),
        )
        self.assertRedirects(response, reverse("checkout_complete"))
        self.first_product.refresh_from_db()
        self.assertEqual(self.first_product.size_stock, {"S": 0, "M": 0})
        self.assertEqual(self.first_product.stock, 0)

    def test_homepage_and_modal_show_stock_remaining_after_cart_reservation(self):
        self.first_product.size_stock = {"S": 2, "M": 1}
        self.first_product.stock = 3
        self.first_product.save(update_fields=["size_stock", "stock"])
        self.assertEqual(
            self.client.post(
                reverse("cart_add"),
                {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
            ).status_code,
            200,
        )

        homepage = self.client.get(reverse("index"), {"q": "Linen"})
        self.assertContains(homepage, "2 in stock")
        self.assertContains(homepage, "S · 2")
        self.assertContains(homepage, "M · Out of stock")

        modal = self.client.get(
            reverse("product_modal_data", args=[self.first_product.pk])
        ).json()
        self.assertEqual(modal["stock"], 2)
        self.assertEqual(modal["size_stock"], {"S": 2, "M": 0})

    def test_color_and_size_inventory_are_selected_reserved_and_decremented_independently(self):
        self.first_product.color_stock = {
            "Black": {"S": 1, "M": 2},
            "Blue": {"S": 3, "M": 0},
        }
        self.first_product.size_stock = {"S": 4, "M": 2}
        self.first_product.stock = 6
        self.first_product.save(update_fields=["color_stock", "size_stock", "stock"])

        modal = self.client.get(reverse("product_modal_data", args=[self.first_product.pk])).json()
        self.assertEqual(
            [color["name"] for color in modal["colors"]],
            ["Black", "Blue"],
        )
        self.assertEqual(modal["color_stock"]["Black"]["S"], 1)
        self.assertEqual(modal["size_stock"], {"S": 4, "M": 2})
        self.assertContains(self.client.get(reverse("index")), "Available colors")
        self.assertContains(
            self.client.get(reverse("product_detail", args=[self.first_product.pk])),
            "S · 1 in stock",
        )

        add_url = reverse("cart_add")
        missing_color_response = self.client.post(
            add_url,
            {"product_id": self.first_product.pk, "size": "S", "quantity": "1"},
        )
        self.assertEqual(missing_color_response.status_code, 400)
        add_response = self.client.post(
            add_url,
            {"product_id": self.first_product.pk, "color": "Blue", "size": "S", "quantity": "2"},
        )
        self.assertEqual(add_response.status_code, 200)
        self.assertEqual(add_response.json()["color_code"], "#2563eb")
        self.assertEqual(
            self.client.post(
                add_url,
                {"product_id": self.first_product.pk, "color": "Black", "size": "S", "quantity": "1"},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                add_url,
                {"product_id": self.first_product.pk, "color": "Black", "size": "S", "quantity": "1"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                add_url,
                {"product_id": self.first_product.pk, "color": "Green", "size": "S", "quantity": "1"},
            ).status_code,
            400,
        )
        self.assertContains(self.client.get(reverse("cart")), "Color: Blue")
        self.assertContains(self.client.get(reverse("cart")), "--swatch:#2563eb")

        response = self.client.post(
            reverse("checkout"),
            self.checkout_details(),
        )
        self.assertRedirects(response, reverse("checkout_complete"))
        self.assertContains(self.client.get(reverse("checkout_complete")), "Blue")
        self.assertContains(self.client.get(reverse("checkout_complete")), "S × 2")
        ordered_items = {
            (item.color, item.size): item.quantity
            for item in ShopOrderItem.objects.all()
        }
        self.assertEqual(ordered_items, {("Blue", "S"): 2, ("Black", "S"): 1})
        self.assertEqual(
            ShopOrderItem.objects.get(color="Blue", size="S").color_code,
            "#2563eb",
        )
        self.first_product.refresh_from_db()
        self.assertEqual(self.first_product.color_stock["Black"]["S"], 0)
        self.assertEqual(self.first_product.color_stock["Blue"]["S"], 1)
        self.assertEqual(self.first_product.stock, 3)

    def test_modal_hides_colors_with_no_remaining_stock_for_current_cart(self):
        self.first_product.color_stock = {
            "Black": {"S": 1, "M": 0},
            "Blue": {"S": 2, "M": 0},
        }
        self.first_product.size_stock = {"S": 3, "M": 0}
        self.first_product.stock = 3
        self.first_product.save(update_fields=["color_stock", "size_stock", "stock"])
        self.assertEqual(
            self.client.post(
                reverse("cart_add"),
                {
                    "product_id": self.first_product.pk,
                    "color": "Blue",
                    "size": "S",
                    "quantity": "2",
                },
            ).status_code,
            200,
        )

        modal = self.client.get(
            reverse("product_modal_data", args=[self.first_product.pk])
        ).json()
        self.assertEqual([color["name"] for color in modal["colors"]], ["Black"])
        self.assertEqual(modal["color_stock"]["Blue"]["S"], 0)
        self.assertEqual(modal["size_stock"], {"S": 1, "M": 0})

    def test_search_filters_and_more_products(self):
        response = self.client.get(reverse("index"), {"q": "Linen"})
        self.assertContains(response, "Linen Shirt")
        self.assertNotContains(response, "Cotton Dress")

        response = self.client.get(reverse("index"), {"size": "Free Size"})
        self.assertContains(response, "Cotton Dress")
        self.assertNotContains(response, "Linen Shirt")

        response = self.client.get(reverse("index"), {"offer": "1"})
        self.assertContains(response, "Linen Shirt")
        self.assertNotContains(response, "Cotton Dress")

        response = self.client.get(reverse("index"), {"min_price": "70"})
        self.assertContains(response, "Cotton Dress")
        self.assertNotContains(response, "Linen Shirt")

        response = self.client.get(reverse("more_products"), {"offset": "0"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Has-More"], "0")

    def test_occasion_is_saved_displayed_searchable_and_filterable_for_sale_and_regular_products(self):
        self.first_product.occasion_category = "Wedding"
        self.first_product.save(update_fields=["occasion_category"])
        regular_product = Product.objects.get(name="Cotton Dress")
        regular_product.occasion_category = "Wedding"
        regular_product.save(update_fields=["occasion_category"])

        response = self.client.get(reverse("index"), {"occasion": "Wedding"})
        self.assertContains(response, "Linen Shirt")
        self.assertContains(response, "Cotton Dress")
        self.assertContains(response, "Wedding")

        response = self.client.get(reverse("index"), {"q": "Wedding"})
        self.assertContains(response, "Linen Shirt")
        self.assertContains(response, "Cotton Dress")

        response = self.client.get(reverse("index"), {"offer": "1", "occasion": "Wedding"})
        self.assertContains(response, "Linen Shirt")
        self.assertNotContains(response, "Cotton Dress")

        response = self.client.get(
            reverse("product_modal_data", args=[self.first_product.pk])
        )
        self.assertEqual(response.json()["occasion_category"], "Wedding")

    def test_product_card_opens_detail_gallery(self):
        ProductMedia.objects.create(
            product=self.first_product,
            media_type=ProductMedia.IMAGE,
            data_url="https://example.com/products/front.png",
            filename="front.png",
            sort_order=0,
        )
        ProductMedia.objects.create(
            product=self.first_product,
            media_type=ProductMedia.VIDEO,
            data_url="https://example.com/products/walkthrough.mp4",
            filename="walkthrough.mp4",
            sort_order=1,
        )

        catalog_response = self.client.get(reverse("index"))
        self.assertContains(catalog_response, 'rel="icon" type="image/png" href="/static/mibanno-logo-white.png?v=2"')
        self.assertContains(catalog_response, 'src="/static/mibanno-logo-white.png?v=2" alt="Mybanno"')
        self.assertContains(catalog_response, "Shop · Mybanno")
        self.assertContains(
            catalog_response,
            reverse("product_modal_data", args=[self.first_product.pk]),
        )
        self.assertContains(catalog_response, '<button class="product-card-link" type="button"')
        self.assertContains(catalog_response, 'class="product-card-add"')
        self.assertNotContains(catalog_response, 'class="product-card-link" href=')
        self.assertContains(catalog_response, '<dialog class="product-modal"')
        self.assertContains(catalog_response, "<summary>Product description</summary>")
        self.assertContains(
            catalog_response,
            'href="https://intellicatechnology.com/" target="_blank" rel="noopener noreferrer"',
        )

        modal_response = self.client.get(
            reverse("product_modal_data", args=[self.first_product.pk])
        )
        self.assertEqual(modal_response.status_code, 200)
        modal_product = modal_response.json()
        self.assertEqual(modal_product["name"], "Linen Shirt")
        self.assertEqual(
            [media["type"] for media in modal_product["media"]],
            ["image", "video"],
        )
        self.assertEqual(modal_product["sizes"], ["S", "M"])

        detail_response = self.client.get(reverse("product_detail", args=[self.first_product.pk]))
        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(detail_response, "Linen Shirt")
        self.assertContains(detail_response, "https://example.com/products/front.png")
        self.assertContains(detail_response, "https://example.com/products/walkthrough.mp4")
        self.assertContains(detail_response, "detail-main-video")
        self.assertContains(detail_response, 'aria-label="Previous photo or video"')
        self.assertContains(detail_response, 'aria-label="Next photo or video"')
        self.assertContains(detail_response, "1 / 2")
        self.assertNotContains(detail_response, "detail-thumbnail")
        self.assertContains(detail_response, "product-detail.js")

    def test_cart_add_update_remove_and_stock_validation(self):
        self.assertIn(
            ("XXXL", "XXXL"),
            ProductForm().fields["sizes"].choices,
        )
        catalog_response = self.client.get(reverse("index"))
        self.assertNotContains(catalog_response, "5 items")
        self.assertNotContains(catalog_response, "2 items")
        add_url = reverse("cart_add")
        response = self.client.post(
            add_url,
            {"product_id": self.first_product.pk, "size": "M", "quantity": "2"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["cart_count"], 2)
        invalid_size_response = self.client.post(
            add_url,
            {"product_id": self.first_product.pk, "size": "XXL", "quantity": "1"},
        )
        self.assertEqual(invalid_size_response.status_code, 400)

        cart_url = reverse("cart")
        response = self.client.get(cart_url)
        self.assertContains(response, "Linen Shirt")
        self.assertContains(response, "120.00")

        cart_key = f"{self.first_product.pk}|M"
        response = self.client.post(
            cart_url,
            {"action": "update", "key": cart_key, "quantity": "3"},
        )
        self.assertRedirects(response, cart_url)
        self.assertEqual(self.client.session["shop_cart"][cart_key]["quantity"], 3)

        response = self.client.post(
            add_url,
            {"product_id": self.first_product.pk, "size": "M", "quantity": "2"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.session["shop_cart"][cart_key]["quantity"], 3)

        response = self.client.post(
            cart_url,
            {"action": "remove", "key": cart_key},
        )
        self.assertRedirects(response, cart_url)
        self.assertEqual(self.client.session["shop_cart"], {})

    def test_single_color_product_can_be_added_without_selecting_color(self):
        product = Product.objects.create(
            name="Single color shirt",
            cloth_type="Cotton",
            category="Shirts",
            price="50.00",
            stock=2,
            sizes="M",
            size_stock={"M": 2},
            color_stock={"Blue": {"M": 2}},
        )
        modal = self.client.get(reverse("product_modal_data", args=[product.pk])).json()
        self.assertEqual([color["name"] for color in modal["colors"]], ["Blue"])

        response = self.client.post(
            reverse("cart_add"),
            {"product_id": product.pk, "size": "M", "quantity": "1"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["color"], "Blue")
        self.assertIn(f"{product.pk}|Blue|M", self.client.session["shop_cart"])

    def test_single_in_stock_color_can_be_added_without_selecting_color(self):
        product = Product.objects.create(
            name="One available color shirt",
            cloth_type="Cotton",
            category="Shirts",
            price="50.00",
            stock=2,
            sizes="M",
            size_stock={"M": 2},
            color_stock={"Blue": {"M": 2}, "Black": {"M": 0}},
        )
        modal = self.client.get(reverse("product_modal_data", args=[product.pk])).json()
        self.assertEqual([color["name"] for color in modal["colors"]], ["Blue"])

        response = self.client.post(
            reverse("cart_add"),
            {"product_id": product.pk, "size": "M", "quantity": "1"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["color"], "Blue")
        self.assertIn(f"{product.pk}|Blue|M", self.client.session["shop_cart"])

    def test_checkout_saves_contact_order_items_and_decrements_stock(self):
        add_response = self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "2"},
        )
        self.assertEqual(add_response.status_code, 200)

        checkout_url = reverse("checkout")
        response = self.client.post(
            checkout_url,
            self.checkout_details(),
        )
        self.assertRedirects(response, reverse("checkout_complete"))
        order = ShopOrder.objects.get()
        item = ShopOrderItem.objects.get(order=order)
        self.assertEqual(order.mobile_number, "9876543210")
        self.assertEqual(
            order.delivery_address,
            "Asha Sharma\n12 Example Road\nArera Colony\n"
            "Landmark: Near City Park\nBhopal, Madhya Pradesh - 462016",
        )
        self.assertEqual(order.subtotal, Decimal("120.00"))
        self.assertEqual(item.product, self.first_product)
        self.assertEqual(item.product_name, "Linen Shirt")
        self.assertEqual(item.size, "M")
        self.assertEqual(item.quantity, 2)
        self.assertEqual(item.unit_price, Decimal("60.00"))
        self.first_product.refresh_from_db()
        self.assertEqual(self.first_product.stock, 2)
        self.assertEqual(
            self.client.session["shop_cart"][f"{self.first_product.pk}|M"]["quantity"],
            2,
        )
        self.assertTrue(CustomerCartItem.objects.filter(customer=self.test_customer).exists())

        response = self.client.get(reverse("checkout_complete"))
        self.assertContains(response, "Complete your payment")
        self.assertContains(response, "Razorpay test mode")
        self.assertContains(response, "random@razorpay")
        self.assertContains(response, "Linen Shirt")
        instruments = response.context["payment_config"]["checkout_config"]["display"]["blocks"]["selected"]["instruments"]
        self.assertEqual(instruments, [{"method": "upi"}])

    def test_checkout_offers_cash_upi_and_card_methods(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        response = self.client.get(reverse("checkout"))
        self.assertContains(response, "Cash on Delivery")
        self.assertContains(response, "PhonePe")
        self.assertContains(response, "Google Pay")
        self.assertContains(response, "Pay by any supported UPI app")
        self.assertContains(response, "UPI")
        self.assertContains(response, "Debit card")
        self.assertContains(response, "Credit card")

    def test_pending_online_payment_stays_in_cart_and_is_hidden_from_order_history(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        first_checkout = self.client.post(reverse("checkout"), self.checkout_details())
        self.assertRedirects(first_checkout, reverse("checkout_complete"))
        order = ShopOrder.objects.get()

        self.assertEqual(self.client.session["shop_cart"][f"{self.first_product.pk}|M"]["quantity"], 1)
        self.assertTrue(CustomerCartItem.objects.filter(customer=self.test_customer).exists())
        history = self.client.get(reverse("order_history"))
        self.assertNotContains(history, order.order_number)
        self.assertEqual(
            self.client.get(reverse("order_invoice_pdf", args=[order.order_number])).status_code,
            404,
        )
        self.assertContains(self.client.get(reverse("cart")), "Linen Shirt")

        second_checkout = self.client.post(reverse("checkout"), self.checkout_details())
        self.assertRedirects(second_checkout, reverse("checkout_complete"))
        self.assertEqual(ShopOrder.objects.count(), 1)

    def test_cash_on_delivery_skips_razorpay_access_and_confirms_order(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        with (
            patch("store.views.get_razorpay_credentials", side_effect=AssertionError("COD must not access gateway credentials")),
            patch("store.views.send_order_received_email") as send_order_email,
        ):
            response = self.client.post(
                reverse("checkout"),
                self.checkout_details(payment_method=PaymentAttempt.Method.COD),
            )

        self.assertRedirects(response, reverse("checkout_complete"))
        attempt = PaymentAttempt.objects.get()
        send_order_email.assert_called_once_with(attempt.order_id)
        self.assertEqual(attempt.payment_method, PaymentAttempt.Method.COD)
        self.assertEqual(attempt.provider, "cash_on_delivery")
        self.assertEqual(attempt.status, PaymentAttempt.Status.COD_PENDING)
        self.razorpay_order_mock.assert_not_called()
        self.assertEqual(self.client.session["shop_cart"], {})
        receipt = self.client.get(reverse("checkout_complete"))
        self.assertContains(receipt, "Cash on delivery")
        self.assertContains(receipt, "pay")

    def test_paid_order_notification_is_registered_only_on_first_paid_transition(self):
        order = ShopOrder.objects.create(
            customer=self.test_customer,
            mobile_number=self.test_customer.mobile_number,
            delivery_address="12 Example Road",
            subtotal="60.00",
        )
        attempt = PaymentAttempt.objects.create(
            order=order,
            customer=self.test_customer,
            order_number=order.order_number,
            amount=order.subtotal,
            payment_method=PaymentAttempt.Method.UPI,
        )
        from .views import mark_payment_paid

        with patch("store.views.send_order_received_email") as send_order_email:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                mark_payment_paid(attempt.pk, payment_id="pay_notification_test")
                mark_payment_paid(attempt.pk, payment_id="pay_notification_test")

        self.assertEqual(len(callbacks), 1)
        send_order_email.assert_called_once_with(order.pk)

    def test_order_notification_email_includes_admin_order_and_payment_details(self):
        for credential_type, account, value in (
            ("app_password", "smtp", "abcd efgh ijkl mnop"),
            ("from", "smtp", "orders@example.com"),
            ("to", "smtp", "admin@example.net"),
        ):
            credential = Credential(
                service="email",
                account=account,
                credential_type=credential_type,
            )
            credential.set_plain_value(value)
            credential.save()

        order = ShopOrder.objects.create(
            customer=self.test_customer,
            mobile_number=self.test_customer.mobile_number,
            delivery_address="12 Example Road\nAuckland",
            subtotal="60.00",
            remarks="Gift wrap requested",
        )
        ShopOrderItem.objects.create(
            order=order,
            product=self.first_product,
            product_name="Linen Shirt",
            color="Blue",
            color_code="#123abc",
            size="M",
            quantity=1,
            unit_price="60.00",
        )
        attempt = PaymentAttempt.objects.create(
            order=order,
            customer=self.test_customer,
            order_number=order.order_number,
            amount=order.subtotal,
            payment_method=PaymentAttempt.Method.UPI,
            provider_order_id="order_email_123",
            status=PaymentAttempt.Status.PAID,
        )
        PaymentTransaction.objects.create(
            payment_attempt=attempt,
            provider_payment_id="pay_email_notification",
            status=PaymentTransaction.Status.PAID,
            amount=order.subtotal,
        )

        with (
            patch("store.order_notifications.get_connection") as get_connection,
            patch("store.order_notifications.EmailMultiAlternatives") as email_message,
        ):
            from .order_notifications import send_order_received_email
            self.assertTrue(send_order_received_email(order.pk))

        get_connection.assert_called_once_with(
            host="smtp.gmail.com",
            port=587,
            username="orders@example.com",
            password="abcdefghijklmnop",
            use_tls=True,
            timeout=15,
        )
        email_message.assert_called_once()
        message = email_message.call_args.kwargs
        self.assertEqual(message["to"], ["admin@example.net"])
        self.assertIn(order.order_number, message["body"])
        self.assertIn("Gift wrap requested", message["body"])
        email_message.return_value.send.assert_called_once_with(fail_silently=False)
        html_body = email_message.return_value.attach_alternative.call_args.args[0]
        for expected in (
            order.order_number,
            "Linen Shirt",
            "Blue",
            "#123abc",
            "Auckland",
            "UPI",
            "Paid",
            "order_email_123",
            "pay_email_notification",
            "Gift wrap requested",
        ):
            self.assertIn(expected, html_body)

    def test_credit_card_choice_is_restricted_to_credit_card_at_razorpay(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.client.post(
            reverse("checkout"),
            self.checkout_details(payment_method=PaymentAttempt.Method.CREDIT_CARD),
        )
        attempt = PaymentAttempt.objects.get()
        self.assertEqual(attempt.payment_method, PaymentAttempt.Method.CREDIT_CARD)
        receipt = self.client.get(reverse("checkout_complete"))
        instruments = receipt.context["payment_config"]["checkout_config"]["display"]["blocks"]["selected"]["instruments"]
        self.assertEqual(instruments, [{"method": "card", "types": ["credit"]}])

    def test_phonepe_choice_is_restricted_to_phonepe_upi_at_razorpay(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.client.post(
            reverse("checkout"),
            self.checkout_details(payment_method=PaymentAttempt.Method.PHONEPE),
        )
        attempt = PaymentAttempt.objects.get()
        self.assertEqual(attempt.payment_method, PaymentAttempt.Method.PHONEPE)
        receipt = self.client.get(reverse("checkout_complete"))
        instruments = receipt.context["payment_config"]["checkout_config"]["display"]["blocks"]["selected"]["instruments"]
        self.assertEqual(instruments, [{"method": "upi", "apps": ["phonepe"]}])

    def test_google_pay_choice_is_restricted_to_google_pay_upi_at_razorpay(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.client.post(
            reverse("checkout"),
            self.checkout_details(payment_method=PaymentAttempt.Method.GOOGLE_PAY),
        )
        attempt = PaymentAttempt.objects.get()
        self.assertEqual(attempt.payment_method, PaymentAttempt.Method.GOOGLE_PAY)
        receipt = self.client.get(reverse("checkout_complete"))
        instruments = receipt.context["payment_config"]["checkout_config"]["display"]["blocks"]["selected"]["instruments"]
        self.assertEqual(instruments, [{"method": "upi", "apps": ["google_pay"]}])

    def test_access_denied_from_razorpay_has_safe_key_mode_guidance(self):
        body = json.dumps({
            "error": {"code": "BAD_REQUEST_ERROR", "description": "Access Denied"}
        }).encode("utf-8")
        denied = HTTPError("https://api.razorpay.com/v1/orders", 403, "Forbidden", {}, BytesIO(body))
        with patch("store.payments.urlopen", side_effect=denied):
            with self.assertRaises(PaymentProviderError) as error:
                from .payments import create_razorpay_order
                create_razorpay_order(
                    {"key_id": "public-id", "key_secret": "never-display-this"},
                    Decimal("10.00"),
                    "MB-TEST",
                    {},
                )

        self.assertEqual(error.exception.code, "razorpay_access_denied")
        self.assertIn("same test/live mode", error.exception.reason)
        self.assertNotIn("never-display-this", error.exception.reason)

    def test_verified_razorpay_checkout_stores_payment_transaction(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.client.post(reverse("checkout"), self.checkout_details())
        attempt = PaymentAttempt.objects.get()
        self.assertEqual(attempt.status, PaymentAttempt.Status.PENDING)
        self.assertEqual(attempt.amount, Decimal("60.00"))

        payment_id = "pay_test_123"
        signature = hmac.new(
            b"test-private-secret",
            f"{attempt.provider_order_id}|{payment_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        response = self.client.post(
            reverse("verify_razorpay_payment"),
            data=json.dumps({
                "attempt_id": attempt.pk,
                "razorpay_order_id": attempt.provider_order_id,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": signature,
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.PAID)
        payment_transaction = PaymentTransaction.objects.get(provider_payment_id=payment_id)
        self.assertEqual(payment_transaction.payment_attempt, attempt)
        self.assertEqual(payment_transaction.status, PaymentTransaction.Status.PAID)
        complete_page = self.client.get(reverse("checkout_complete"))
        self.assertContains(complete_page, "Payment confirmed")
        self.assertContains(complete_page, payment_id)
        self.assertNotContains(complete_page, "test-private-secret")
        self.assertEqual(self.client.session["shop_cart"], {})
        self.assertFalse(CustomerCartItem.objects.filter(customer=self.test_customer).exists())
        history_page = self.client.get(reverse("order_history"))
        self.assertContains(history_page, "Payment: <strong>Paid</strong>")
        self.assertContains(history_page, payment_id)

    def test_invalid_razorpay_signature_does_not_confirm_payment(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.client.post(reverse("checkout"), self.checkout_details())
        attempt = PaymentAttempt.objects.get()
        response = self.client.post(
            reverse("verify_razorpay_payment"),
            data=json.dumps({
                "attempt_id": attempt.pk,
                "razorpay_order_id": attempt.provider_order_id,
                "razorpay_payment_id": "pay_forged",
                "razorpay_signature": "not-a-valid-signature",
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.PENDING)
        self.assertFalse(PaymentTransaction.objects.exists())

    def test_customer_failure_callback_records_reported_transaction_and_reason(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.client.post(reverse("checkout"), self.checkout_details())
        attempt = PaymentAttempt.objects.get()
        response = self.client.post(
            reverse("report_razorpay_failure"),
            data=json.dumps({
                "attempt_id": attempt.pk,
                "error": {
                    "code": "BAD_REQUEST_ERROR",
                    "description": "The bank declined the payment.",
                    "metadata": {"payment_id": "pay_reported_123"},
                },
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.FAILED)
        self.assertIn("bank declined", attempt.failure_reason)
        payment_transaction = PaymentTransaction.objects.get(provider_payment_id="pay_reported_123")
        self.assertEqual(payment_transaction.source, "checkout_report")
        self.assertEqual(payment_transaction.status, PaymentTransaction.Status.FAILED)

    def test_verified_failure_webhook_records_reason_and_restores_stock_idempotently(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.client.post(reverse("checkout"), self.checkout_details())
        attempt = PaymentAttempt.objects.get()
        event_body = json.dumps({
            "event": "payment.failed",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_failed_123",
                        "order_id": attempt.provider_order_id,
                        "amount": 6000,
                        "currency": "INR",
                        "error_code": "BAD_REQUEST_ERROR",
                        "error_description": "The bank declined the payment.",
                    }
                }
            },
        }).encode("utf-8")
        signature = hmac.new(
            b"test-webhook-secret", event_body, hashlib.sha256
        ).hexdigest()
        headers = {
            "HTTP_X_RAZORPAY_SIGNATURE": signature,
            "HTTP_X_RAZORPAY_EVENT_ID": "evt_payment_failed_123",
        }

        first_response = self.client.post(
            reverse("razorpay_webhook"), data=event_body, content_type="application/json", **headers
        )
        second_response = self.client.post(
            reverse("razorpay_webhook"), data=event_body, content_type="application/json", **headers
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.FAILED)
        self.assertIn("bank declined", attempt.failure_reason)
        self.assertTrue(attempt.stock_released)
        self.assertIn(f"{self.first_product.pk}|M", self.client.session["shop_cart"])
        self.assertTrue(CustomerCartItem.objects.filter(customer=self.test_customer).exists())
        self.assertNotContains(
            self.client.get(reverse("order_history")),
            attempt.order_number,
        )
        self.assertEqual(
            PaymentTransaction.objects.get(provider_payment_id="pay_failed_123").status,
            PaymentTransaction.Status.FAILED,
        )
        self.assertEqual(PaymentWebhookEvent.objects.count(), 1)
        self.first_product.refresh_from_db()
        self.assertEqual(self.first_product.stock, 4)

    def test_razorpay_order_creation_failure_is_saved_and_releases_stock(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        with patch(
            "store.views.create_razorpay_order",
            side_effect=PaymentProviderError("Gateway is unavailable.", "provider_unavailable"),
        ):
            response = self.client.post(reverse("checkout"), self.checkout_details())

        self.assertRedirects(response, reverse("checkout_complete"))
        attempt = PaymentAttempt.objects.get()
        self.assertEqual(attempt.status, PaymentAttempt.Status.FAILED)
        self.assertEqual(attempt.failure_code, "provider_unavailable")
        self.assertIn("Gateway is unavailable", attempt.failure_reason)
        self.assertTrue(attempt.stock_released)
        self.assertTrue(self.client.session["shop_cart"])
        self.first_product.refresh_from_db()
        self.assertEqual(self.first_product.stock, 4)

    def test_expired_payment_restores_stock_and_cart(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )
        self.client.post(reverse("checkout"), self.checkout_details())
        attempt = PaymentAttempt.objects.get()
        attempt.expires_at = timezone.now() - timedelta(minutes=1)
        attempt.save(update_fields=["expires_at"])

        response = self.client.get(reverse("checkout_complete"))

        self.assertContains(response, "Your payment failed")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.FAILED)
        self.assertEqual(attempt.failure_code, "payment_window_expired")
        self.assertEqual(self.client.session["shop_cart"][f"{self.first_product.pk}|M"]["quantity"], 1)
        self.first_product.refresh_from_db()
        self.assertEqual(self.first_product.stock, 4)

    def test_checkout_shows_bhopal_delivery_scope_and_validates_pin_code(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "1"},
        )

        checkout_url = reverse("checkout")
        page = self.client.get(checkout_url)
        self.assertContains(page, "Bhopal city only")
        self.assertContains(page, "Full name")
        self.assertContains(page, "Area / locality")
        self.assertContains(page, "Landmark (optional)")
        self.assertContains(page, "Bhopal, Madhya Pradesh")

        response = self.client.post(
            checkout_url,
            self.checkout_details(postal_code="46201A"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "valid 6-digit PIN code")
        self.assertFalse(ShopOrder.objects.exists())

    def test_checkout_rejects_invalid_mobile_and_insufficient_stock(self):
        self.client.post(
            reverse("cart_add"),
            {"product_id": self.first_product.pk, "size": "M", "quantity": "2"},
        )
        for mobile_number in ("123", "12345678901", "98765 43210", "abcdefghij", "１２３４５６７８９０"):
            with self.subTest(mobile_number=mobile_number):
                response = self.client.post(
                    reverse("checkout"),
                    self.checkout_details(mobile_number=mobile_number),
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "exactly 10 digits")
        self.assertFalse(ShopOrder.objects.exists())

        self.first_product.stock = 1
        self.first_product.save(update_fields=["stock"])
        response = self.client.post(
            reverse("checkout"),
            self.checkout_details(),
        )
        self.assertRedirects(response, reverse("cart"))
        self.assertFalse(ShopOrder.objects.exists())
        self.assertEqual(self.client.session["shop_cart"][f"{self.first_product.pk}|M"]["quantity"], 2)

    def test_checkout_counts_stock_across_sizes_of_same_product(self):
        session = self.client.session
        session["shop_cart"] = {
            f"{self.first_product.pk}|S": {
                "product_id": self.first_product.pk,
                "size": "S",
                "quantity": 3,
            },
            f"{self.first_product.pk}|M": {
                "product_id": self.first_product.pk,
                "size": "M",
                "quantity": 3,
            },
        }
        session.save()

        response = self.client.post(
            reverse("checkout"),
            self.checkout_details(),
        )

        self.assertRedirects(response, reverse("cart"))
        self.assertFalse(ShopOrder.objects.exists())
        self.first_product.refresh_from_db()
        self.assertEqual(self.first_product.stock, 4)

    def test_admin_can_view_order_details(self):
        order = ShopOrder.objects.create(
            mobile_number="9876543210",
            delivery_address="12 Example Road\nJaipur",
            subtotal=Decimal("120.00"),
        )
        ShopOrderItem.objects.create(
            order=order,
            product=self.first_product,
            product_name=self.first_product.name,
            color="Navy",
            size="M",
            quantity=2,
            unit_price=Decimal("60.00"),
        )

        orders_url = reverse("admin_orders")
        response = self.client.get(orders_url)
        self.assertRedirects(response, f"{reverse('admin_login')}?next=%2Fadmin%2Forders")

        session = self.client.session
        session["admin_id"] = 42
        session["admin_last_activity"] = time.time()
        session.save()
        response = self.client.get(orders_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"Order #{order.pk}")
        self.assertContains(response, "9876543210")
        self.assertContains(response, "12 Example Road")
        self.assertContains(response, "Linen Shirt")
        self.assertContains(response, "M × 2")
        self.assertContains(response, "Navy")
        self.assertContains(
            response,
            f'href="{reverse("product_detail", args=[self.first_product.pk])}"',
        )
        self.assertContains(response, "120.00")
        self.assertContains(response, reverse("admin_orders"))
        self.assertContains(response, "In progress")
        self.assertContains(response, "<th>Status</th>")
        self.assertContains(response, "<th>Remarks</th>")
        self.assertContains(response, "<th>Actions</th>")
        self.assertContains(response, f'id="order-update-{order.pk}"')
        self.assertContains(response, f'form="order-update-{order.pk}"')
        self.assertContains(response, 'type="submit" disabled>Save</button>')
        self.assertContains(
            response,
            f"Are you sure you want to delete order #{order.pk}? This cannot be undone.",
        )
        self.assertContains(response, "admin-orders.js")

    def test_admin_can_update_filter_and_order_orders(self):
        now = timezone.now()
        orders = [
            ShopOrder.objects.create(
                mobile_number=f"987654321{index}",
                delivery_address=f"{index} Example Road",
                subtotal=Decimal("60.00"),
                created_at=now + timedelta(minutes=index),
            )
            for index in range(3)
        ]
        orders[1].status = ShopOrder.Status.COMPLETED
        orders[1].remarks = "Packed"
        orders[1].save(update_fields=["status", "remarks"])

        session = self.client.session
        session["admin_id"] = 42
        session["admin_last_activity"] = time.time()
        session.save()

        response = self.client.get(reverse("admin_orders"))
        self.assertEqual(
            [order.pk for order in response.context["page"].object_list],
            [order.pk for order in orders],
        )
        self.assertContains(response, "In progress")

        response = self.client.get(reverse("admin_orders"), {"status": ShopOrder.Status.COMPLETED})
        self.assertEqual(response.context["page"].paginator.count, 1)
        self.assertContains(response, "Packed")

        update_url = reverse("admin_order_update", args=[orders[0].pk])
        response = self.client.post(
            update_url,
            {"status": ShopOrder.Status.CANCELLED, "remarks": "Customer requested cancellation"},
        )
        self.assertRedirects(response, reverse("admin_orders"))
        orders[0].refresh_from_db()
        self.assertEqual(orders[0].status, ShopOrder.Status.CANCELLED)
        self.assertEqual(orders[0].remarks, "Customer requested cancellation")

    def test_admin_can_delete_order_only_with_post(self):
        order = ShopOrder.objects.create(
            mobile_number="9876543210",
            delivery_address="12 Example Road",
            subtotal=Decimal("60.00"),
        )
        item = ShopOrderItem.objects.create(
            order=order,
            product=self.first_product,
            product_name=self.first_product.name,
            size="M",
            quantity=1,
            unit_price=Decimal("60.00"),
        )
        delete_url = reverse("admin_order_delete", args=[order.pk])

        response = self.client.post(
            delete_url,
            {"return_status": ShopOrder.Status.IN_PROGRESS},
        )
        self.assertRedirects(
            response,
            f"{reverse('admin_login')}?next=%2Fadmin%2Forders%2F{order.pk}%2Fdelete",
        )

        session = self.client.session
        session["admin_id"] = 42
        session["admin_last_activity"] = time.time()
        session.save()

        response = self.client.get(delete_url)
        self.assertEqual(response.status_code, 405)

        response = self.client.post(
            delete_url,
            {"return_status": ShopOrder.Status.IN_PROGRESS},
        )
        self.assertRedirects(
            response,
            f"{reverse('admin_orders')}?status={ShopOrder.Status.IN_PROGRESS}",
        )
        self.assertFalse(ShopOrder.objects.filter(pk=order.pk).exists())
        self.assertFalse(ShopOrderItem.objects.filter(pk=item.pk).exists())

    def test_missing_product_detail_returns_404(self):
        response = self.client.get(reverse("product_detail", args=[999999]))
        self.assertEqual(response.status_code, 404)

    @patch("store.views.delete_media_url")
    @patch("store.forms.delete_media_url")
    @patch(
        "store.forms.upload_media",
        side_effect=lambda product_id, media_type, filename, content_type, content: (
            f"https://mybannocloth.s3.ap-southeast-2.amazonaws.com/products/{product_id}/{media_type}s/{filename}",
            f"products/{product_id}/{media_type}s/{filename}",
        ),
    )
    def test_admin_login_product_creation_and_delete(
        self,
        mock_upload_media,
        mock_delete_form_media,
        mock_delete_view_media,
    ):
        AdminAccount.objects.create(
            username="manager",
            password_hash=make_password("secure-password"),
        )
        response = self.client.post(
            reverse("admin_login"),
            {"username": "manager", "password": "secure-password"},
        )
        self.assertRedirects(response, reverse("admin_dashboard"))

        create_form_response = self.client.get(reverse("create_product"))
        self.assertContains(create_form_response, 'style="--swatch:#dc2626"')
        self.assertContains(create_form_response, 'style="--swatch:#2563eb"')
        self.assertNotContains(create_form_response, "data-save-size")

        images = [
            SimpleUploadedFile("shirt.png", b"test image", content_type="image/png"),
            SimpleUploadedFile("shirt-back.jpg", b"back image", content_type="image/jpeg"),
        ]
        videos = [
            SimpleUploadedFile("shirt.mp4", b"test video", content_type="video/mp4"),
        ]
        response = self.client.post(
            reverse("create_product"),
            {
                "name": "__other__",
                "name_other": "New Shirt",
                "cloth_type": "__other__",
                "cloth_type_other": "Woven blend",
                "category": "__other__",
                "category_other": "Festive wear",
                "occasion_category": "__other__",
                "occasion_category_other": "Graduation",
                "actual_price": "45.00",
                "offer_price": "",
                "stock": "3",
                "sizes": ["M"],
                "size_color_2_0": "1",
                "size_color_2_3": "1",
                "color_stock_2_0": "1",
                "color_stock_2_3": "2",
                "image_colors": ["Black", "Blue"],
                "images": images,
                "videos": videos,
            },
        )
        self.assertRedirects(response, reverse("admin_dashboard"))
        product = Product.objects.get(name="New Shirt")
        self.assertNotIn(
            "New Shirt",
            [value for value, _ in ProductForm().fields["name"].choices],
        )
        self.assertEqual(product.cloth_type, "Woven blend")
        self.assertEqual(product.category, "Festive wear")
        self.assertEqual(product.occasion_category, "Graduation")
        self.assertEqual(product.size_stock, {"M": 3})
        self.assertEqual(product.color_stock, {"Black": {"M": 1}, "Blue": {"M": 2}})
        self.assertEqual(product.color_values, {"Black": "#000000", "Blue": "#2563eb"})
        self.assertEqual(product.stock, 3)
        self.assertEqual(product.media_items.count(), 3)
        self.assertEqual(
            list(product.media_items.filter(media_type="image").values_list("color", flat=True)),
            ["Black", "Blue"],
        )
        media_response = self.client.get(reverse("product_modal_data", args=[product.pk]))
        self.assertEqual(
            [media["color"] for media in media_response.json()["media"][:2]],
            ["Black", "Blue"],
        )
        self.assertEqual(
            list(product.media_items.values_list("media_type", flat=True)),
            ["image", "image", "video"],
        )
        first_image = product.media_items.filter(media_type="image").first()
        first_video = product.media_items.filter(media_type="video").get()
        self.assertIn("/images/", first_image.data_url)
        self.assertIn("/videos/", first_video.data_url)
        self.assertTrue(first_image.data_url.startswith("https://mybannocloth.s3."))
        self.assertTrue(first_video.data_url.startswith("https://mybannocloth.s3."))

        response = self.client.get(reverse("index"), {"q": "New Shirt"})
        self.assertContains(response, reverse("product_detail", args=[product.pk]))

        response = self.client.get(reverse("edit_product", args=[product.pk]))
        self.assertNotContains(response, 'id="colors"')
        self.assertNotContains(response, "Available colors")
        self.assertContains(response, 'name="color_stock_2_0"')
        self.assertContains(response, 'name="color_stock_2_1"')
        self.assertContains(response, 'class="form-group full size-color-panels"')
        self.assertNotContains(response, 'name="size_stock_2"')
        self.assertNotContains(response, 'class="legacy-size-quantity"')
        self.assertContains(response, 'type="search" class="size-color-search"')
        self.assertContains(response, 'class="color-picker-dropdown"')
        self.assertContains(response, 'class="color-selection-display">Color</span>')
        self.assertContains(response, 'data-color="Black" name="size_color_2_0" value="1" checked>')
        self.assertContains(response, 'class="selected-color-stock-list"')
        self.assertContains(response, 'aria-label="Black quantity in size M"')
        self.assertContains(response, 'style="--swatch:#000000"')
        self.assertContains(response, 'class="size-total-stock"')
        self.assertNotContains(response, 'data-save-size')
        self.assertContains(response, '<output class="size-total-quantity">3</output>')
        self.assertContains(response, 'id="cloth_type"')
        self.assertContains(response, 'id="category"')
        self.assertContains(response, 'id="occasion_category"')
        self.assertContains(response, 'value="Woven blend" selected')
        self.assertContains(response, 'value="Festive wear" selected')
        self.assertContains(response, 'value="Graduation" selected')

        response = self.client.post(
            reverse("edit_product", args=[product.pk]),
            {
                "name": "__other__",
                "name_other": "New Shirt",
                "cloth_type": "Cotton",
                "category": "Tops",
                "occasion_category": "Party",
                "actual_price": "55.00",
                "offer_price": "",
                "stock": "6",
                "sizes": ["M"],
                "description": "Updated details",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose at least one color and quantity for size M.")
        product.refresh_from_db()
        self.assertEqual(product.color_stock, {"Black": {"M": 1}, "Blue": {"M": 2}})

        response = self.client.post(
            reverse("edit_product", args=[product.pk]),
            {
                "name": "__other__",
                "name_other": "New Shirt",
                "cloth_type": "Cotton",
                "category": "Tops",
                "occasion_category": "Party",
                "actual_price": "55.00",
                "offer_price": "",
                "stock": "6",
                "sizes": ["M"],
                "size_color_2_0": "1",
                "color_stock_2_0": "6",
                "description": "Updated details",
                "remove_media": [str(first_image.pk)],
            },
        )
        self.assertRedirects(response, reverse("admin_dashboard"))
        product.refresh_from_db()
        self.assertEqual(str(product.actual_price), "55.00")
        self.assertEqual(product.description, "Updated details")
        self.assertEqual(product.occasion_category, "Party")
        self.assertEqual(product.size_stock, {"M": 6})
        self.assertEqual(product.color_stock, {"Black": {"M": 6}})
        self.assertEqual(product.stock, 6)
        self.assertEqual(product.media_items.count(), 2)
        self.assertFalse(product.media_items.filter(pk=first_image.pk).exists())

        response = self.client.post(reverse("delete_product", args=[product.pk]))
        self.assertRedirects(response, reverse("admin_dashboard"))
        self.assertFalse(Product.objects.filter(pk=product.pk).exists())

    def test_product_names_are_hardcoded_and_other_name_is_not_added_to_options(self):
        product = Product.objects.create(
            name=DEFAULT_PRODUCT_NAMES[0],
            cloth_type="Linen",
            category="Shirts",
            price="80.00",
            occasion_category="Casual",
        )
        private_product = Product.objects.create(
            name="One-off label",
            cloth_type="Custom cloth",
            category="Custom category",
            price="80.00",
            occasion_category="Custom occasion",
        )
        choices = [value for value, _ in ProductForm().fields["name"].choices]
        self.assertEqual(choices[1:-1], sorted(DEFAULT_PRODUCT_NAMES, key=str.casefold))
        self.assertNotIn("One-off label", choices)
        self.assertIn("__other__", choices)
        self.assertIn(
            "Custom cloth",
            [value for value, _ in ProductForm().fields["cloth_type"].choices],
        )
        self.assertIn(
            "Custom category",
            [value for value, _ in ProductForm().fields["category"].choices],
        )
        self.assertIn(
            "Custom occasion",
            [value for value, _ in ProductForm().fields["occasion_category"].choices],
        )

        session = self.client.session
        session["admin_id"] = 42
        session["admin_last_activity"] = time.time()
        session.save()
        response = self.client.post(
            reverse("delete_product_name_option"),
            {"name": DEFAULT_PRODUCT_NAMES[0]},
        )
        self.assertRedirects(response, reverse("admin_dashboard"))
        self.assertTrue(Product.objects.filter(pk=product.pk).exists())
        self.assertNotIn(
            DEFAULT_PRODUCT_NAMES[0],
            [value for value, _ in ProductForm().fields["name"].choices],
        )
        self.assertTrue(Product.objects.filter(pk=private_product.pk).exists())

        response = self.client.post(
            reverse("delete_product_name_option"),
            {"name": "__other__"},
        )
        self.assertRedirects(response, reverse("admin_dashboard"))
        self.assertIn(
            "__other__",
            [value for value, _ in ProductForm().fields["name"].choices],
        )

    def test_admin_session_expires_after_inactivity(self):
        session = self.client.session
        session["admin_id"] = 42
        session["admin_last_activity"] = time.time() - (31 * 60)
        session.save()

        response = self.client.get(reverse("admin_dashboard"))
        self.assertRedirects(response, f"{reverse('admin_login')}?next=%2Fadmin")

    def test_offer_price_must_be_below_actual_price(self):
        AdminAccount.objects.create(
            username="manager",
            password_hash=make_password("secure-password"),
        )
        self.client.post(
            reverse("admin_login"),
            {"username": "manager", "password": "secure-password"},
        )
        response = self.client.post(
            reverse("create_product"),
            {
                "name": "__other__",
                "name_other": "Invalid Offer",
                "cloth_type": "Cotton",
                "category": "Tops",
                "occasion_category": "Casual",
                "actual_price": "45.00",
                "offer_price": "50.00",
                "stock": "3",
                "sizes": ["M"],
                "images": [SimpleUploadedFile("invalid.png", b"image", content_type="image/png")],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(name="Invalid Offer").exists())

    def test_product_stock_must_be_greater_than_zero(self):
        AdminAccount.objects.create(
            username="manager",
            password_hash=make_password("secure-password"),
        )
        self.client.post(
            reverse("admin_login"),
            {"username": "manager", "password": "secure-password"},
        )
        response = self.client.post(
            reverse("create_product"),
            {
                "name": "__other__",
                "name_other": "No Stock Product",
                "cloth_type": "Cotton",
                "category": "Tops",
                "occasion_category": "Casual",
                "actual_price": "45.00",
                "offer_price": "",
                "stock": "0",
                "sizes": ["M"],
                "size_color_2_0": "1",
                "color_stock_2_0": "0",
                "images": [SimpleUploadedFile("stock.png", b"image", content_type="image/png")],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Total stock across colors and sizes must be at least 1.")
        self.assertFalse(Product.objects.filter(name="No Stock Product").exists())

    @override_settings(CREDENTIAL_API_KEY="test-api-key")
    def test_add_credential_api_encrypts_value(self):
        response = self.client.post(
            reverse("add_credential"),
            data=json.dumps({
                "service": "AWS",
                "account": "production",
                "credential_type": "secret_access_key",
                "description": "S3 secret key",
                "value": "plain-secret-value",
            }),
            content_type="application/json",
            HTTP_X_API_KEY="test-api-key",
        )
        self.assertEqual(response.status_code, 201)
        credential = Credential.objects.get(
            service="AWS",
            account="production",
            credential_type="secret_access_key",
        )
        self.assertEqual(credential.plain_value, "plain-secret-value")
        self.assertNotEqual(bytes(credential.encrypted_value), b"plain-secret-value")
        self.assertNotIn("plain-secret-value", response.content.decode())
