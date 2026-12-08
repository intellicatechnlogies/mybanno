# Thread & Co. clothing store

A Django and SQLite clothing catalog. Visitors can search, filter, and browse products; admins can sign in to add, edit, and delete products with photos.

## Run locally (Windows)

1. Create a virtual environment: `py -m venv .venv`
2. Activate it: `.venv\\Scripts\\activate`
3. Install dependencies: `pip install -r requirements.txt`
4. Apply database migrations: `py manage.py migrate`
5. Start the app: `py manage.py runserver`
6. Open http://127.0.0.1:8000

For deployment, collect static assets into `staticfiles/` with `py manage.py collectstatic`. Django writes this directory using the `STATIC_ROOT` setting.

The existing `store.db` database is retained. The first migration copies existing products and admin accounts into Django-managed tables without deleting the original tables. Existing Werkzeug password hashes are accepted at sign-in and upgraded to Django's password hash format after a successful login. The local admin account uses username `test` and password `test`; the password is stored as a secure hash, not as plaintext. Change it before deployment.

Product photos and videos are stored in the SQLite database as base64 data URLs. Admins can upload multiple JPEG, PNG, or WebP photos and MP4, WebM, or MOV videos for each product. Each file is limited to 5 MB. Existing product photos remain in the database.

Products can be tagged with an occasion (such as Casual, Office, Party, Wedding, Festive, or Vacation). Occasion tags can also be added as custom options and are available in the shop filters and search.

The product-name choices are hardcoded in the product form and do not come from saved products. A name entered with “Other” is saved only on that individual product and is not added to the choices. Admins can remove a hardcoded product-name option from the dashboard without changing existing products; removals are kept outside the database in `.product-name-catalog.json` (or the path set by `PRODUCT_NAME_CATALOG_PATH`). Other catalog options are unchanged.

Admins choose sizes from a single horizontal row and select colors from searchable checkboxes within each size. Stock is entered per selected size/color combination, and each size total and product total are calculated automatically from those color quantities. Uploaded photos can optionally be associated with a color so selecting that swatch opens its photo; new uploads offer color associations even when added before choosing inventory variants. Shop and product-modal stock counts subtract quantities already in the visitor's cart, and unavailable color/size choices are disabled or hidden. Cart and order details show the swatch and color name, with the chosen color and size saved on each order item.

Set a strong `SECRET_KEY`, `DEBUG=False`, and suitable `ALLOWED_HOSTS` values before deploying publicly.

## Razorpay payments

Checkout groups payment choices like a familiar hosted checkout: PhonePe, Google Pay, or any supported UPI app; debit or credit card; and Cash on Delivery. COD does not access Razorpay. Online choices are validated only after selection; Razorpay Checkout is configured to display the selected app or card type, and the selected choice is stored with the order. The corresponding payment method must also be enabled for the merchant account in Razorpay. Inventory is reserved for 15 minutes while online payment is pending; failed or expired attempts release it. Schedule `py manage.py expire_pending_payments` every few minutes in production to clean up abandoned checkouts even when nobody starts a new checkout. The private key secret is decrypted only on the server; only the public key ID is sent to the browser. Payment signatures are checked server-side, and captured/failed webhook notifications are verified against the raw request body. Payment attempts, selected method, Razorpay order IDs, each returned payment/transaction ID, status, failure code/reason, and verified webhook event IDs are persisted in the database. Payment status is separate from the order's fulfillment status.

If Razorpay reports access denied, the failure message advises checking that `key_id` and `key_secret` are from the same Razorpay account and both use test mode or both use live mode. In test mode, UPI is simulated: real PhonePe/Google Pay scans cannot pay the test QR, and Razorpay's test UPI IDs (`success@razorpay` and `failure@razorpay`) should be used when prompted. Real UPI Intent/QR payments require live keys and UPI enabled on the Razorpay merchant account. COD remains available while online credentials are corrected.

Save credentials in the existing `Credential` table with the encrypted credential API (`/api/credentials`, authenticated with `CREDENTIAL_API_KEY`) or your existing secure database administration process. Use service `payment`, leave `account` blank for the active account, and use credential types `key_id`, `key_secret`, and `webhook_secret`. Each value is encrypted by `Credential.set_plain_value()` before storage; the application decrypts it server-side when needed. Do not put these values in templates, JavaScript, source control, or logs. Configure a separate webhook signing secret in the Razorpay dashboard and save that same secret as `webhook_secret`.

## Order email notifications

Order notifications are sent to the configured recipient for COD orders when placed and for online orders after payment is verified. For Gmail SMTP, save credentials with service `email`: use credential type `app_password` for the sender's Google app password and set its `account` to the sender email address, then use credential type `to` (or `to_email`) for the notification recipient email (blank `account`). The sender email can be set using credential type `from` (or `from_email`), or by using the app password's `account`. The app password is used with Gmail SMTP over TLS on port 587. Store all values through the encrypted credential API or secure database administration; never put the password in source code.

Configure the Razorpay webhook URL as `https://<your-domain>/payments/razorpay/webhook/` and subscribe to `payment.captured`, `payment.failed`, and `order.paid`. Serve the site over HTTPS in production and protect the database, backups, `SECRET_KEY`, `CREDENTIAL_ENCRYPTION_KEY`, and `CREDENTIAL_API_KEY`; losing or changing the encryption key without a planned rotation makes saved credentials unreadable. Test with Razorpay test-mode credentials before switching to live keys.

## AWS S3 database backups

Keep AWS credentials and bucket settings in `aws.json`:

```json
{
  "Access_key_ID": "your-access-key-id",
  "Secret_Access_Key": "your-secret-access-key",
  "Region": "ap-southeast-2",
  "Bucket": "your-bucket-name"
}
```

`aws.json` is ignored by Git. Upload one backup immediately with:

```powershell
.venv\Scripts\python.exe manage.py backup_store_db_s3
```

For a local/test upload, add an explicit source label:

```powershell
.venv\Scripts\python.exe manage.py backup_store_db_s3 --source local
```

The application uploads a consistent SQLite snapshot immediately at startup and every 10 minutes. It uploads one complete backup object, with boto3 multipart transfer for large databases:

- Local: `backups/local/store.db-YYYYMMDD-HHMMSS-microseconds.db`
- Server: `backups/server/store.db-YYYYMMDD-HHMMSS-microseconds.db`
- Test/other explicit source: `backups/test/store.db-...db`

Each backup cycle uploads exactly one database file. Backups older than 48 hours are deleted automatically. Local and server backups are stored in separate folders so they are easy to verify.

Set `MYBANNO_DISABLE_S3_BACKUP=1` to disable automatic uploads. The worker interval can be changed with `MYBANNO_S3_BACKUP_INTERVAL_SECONDS`.

Automatic workers check the newest existing S3 backup before uploading. If one is less than the configured interval old, the worker skips that cycle. This prevents multiple Django/Gunicorn worker processes from creating extra backups during simultaneous startup. The manual backup command always uploads explicitly and does not apply the automatic cooldown.

Automatic workers also acquire a short-lived conditional S3 lock before checking the 10-minute schedule. Only one process can create the lock, so another worker cannot run a duplicate backup at startup. The lock is released after the upload or failure.

The AWS IAM identity needs `s3:ListBucket` for the bucket so it can identify and delete database backups older than 48 hours, plus `s3:PutObject` for uploads and `s3:DeleteObject` for retention cleanup.

## Product image and video storage

New product images and videos are uploaded to the `Clothimg_bucket` configured in `aws.json` and stored as S3 URLs in the existing `Product.image_data` and `ProductMedia.data_url` fields:

- Images: `products/<product-id>/images/<unique-file-name>`
- Videos: `products/<product-id>/videos/<unique-file-name>`

The existing product, color, filename, sort order, and media relationships are not changed.

Preview the base64-to-S3 conversion without changing data:

```powershell
python manage.py migrate_product_media_to_s3 --dry-run
```

Run the conversion after configuring valid AWS credentials and S3 permissions:

```powershell
python manage.py migrate_product_media_to_s3
```
