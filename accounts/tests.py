import io
import json
import tempfile
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from PIL import Image

from accounts.models import (
    Category,
    ContactMessage,
    NewsletterSubscriber,
    Order,
    PasswordResetToken,
    Product,
    ProductImage,
    ProductReview,
    SubCategory,
    UserAddress,
    WishlistItem,
)
from chatbot.models import Offer


def make_test_image_bytes(fmt='PNG'):
    buf = io.BytesIO()
    img = Image.new('RGB', (10, 10), color=(255, 90, 31))
    img.save(buf, format=fmt)
    buf.seek(0)
    return buf.getvalue()


class SneakerSquadFullStackTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.cat_men = Category.objects.create(name='men', slug='men', is_active=True)
        self.cat_women = Category.objects.create(name='women', slug='women', is_active=True)
        self.cat_acc = Category.objects.create(name='accessories', slug='accessories', is_active=True)

        self.sub_ht = SubCategory.objects.create(category=self.cat_men, name='High-Tops', slug='high-tops')
        self.sub_plat = SubCategory.objects.create(category=self.cat_women, name='Platform Sneakers', slug='platform-sneakers')
        self.sub_clean = SubCategory.objects.create(category=self.cat_acc, name='Cleaning Kits', slug='cleaning-kits')

        self.men_shoe = Product.objects.create(
            code='test-men-jordan-1',
            title='Nike Air Jordan 1 Test',
            name='Nike Air Jordan 1 Test',
            brand='Nike',
            category=self.cat_men,
            subcategory=self.sub_ht,
            gender='men',
            price=Decimal('4999.00'),
            original_price=Decimal('5999.00'),
            stock_quantity=5,
            is_in_stock=True,
            is_active=True,
            is_featured=True,
            image_url='/static/img/shoe-1.jpg',
        )
        ProductImage.objects.create(
            product=self.men_shoe,
            image_url='/static/img/shoe-1.jpg',
            is_primary=True,
        )

        self.women_shoe = Product.objects.create(
            code='test-women-platform',
            title='Puma Platform White Test',
            name='Puma Platform White Test',
            brand='Puma',
            category=self.cat_women,
            subcategory=self.sub_plat,
            gender='women',
            price=Decimal('3499.00'),
            stock_quantity=4,
            is_in_stock=True,
            is_active=True,
            image_url='/static/img/shoe-2.jpg',
        )
        ProductImage.objects.create(
            product=self.women_shoe,
            image_url='/static/img/shoe-2.jpg',
            is_primary=True,
        )

        self.accessory = Product.objects.create(
            code='test-acc-cleaning-kit',
            title='Pro Sneaker Cleaning Kit',
            name='Pro Sneaker Cleaning Kit',
            brand='SquadCare',
            category=self.cat_acc,
            subcategory=self.sub_clean,
            gender='unisex',
            price=Decimal('799.00'),
            stock_quantity=10,
            is_in_stock=True,
            is_active=True,
            image_url='/static/img/accessories/acc-ck-09-pro-clean-ultimate-sneaker-kit.jpg',
        )
        ProductImage.objects.create(
            product=self.accessory,
            image_url='/static/img/accessories/acc-ck-09-pro-clean-ultimate-sneaker-kit.jpg',
            is_primary=True,
        )

        self.offer = Offer.objects.create(
            code='SQUAD20',
            description='20% off entire bag',
            discount_percent=20,
            active=True,
        )

        self.user = User.objects.create_user(
            username='sneakerhead',
            email='buyer@example.com',
            password='Password123',
            first_name='Rahul',
            last_name='Sharma',
        )
        self.other_user = User.objects.create_user(
            username='otheruser',
            email='other@example.com',
            password='Password123',
        )
        self.staff_user = User.objects.create_user(
            username='adminstaff',
            email='admin@example.com',
            password='Password123',
            is_staff=True,
        )

    def test_storefront_pages_and_category_isolation(self):
        for url in ['/', '/men/', '/women/', '/accessories/', '/about/', '/contact/', '/api/products/', '/api/products/data.js', '/manifest.json', '/sw.js']:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {url}")

        men_resp = self.client.get('/men/')
        self.assertContains(men_resp, 'Nike Air Jordan 1 Test')
        self.assertNotContains(men_resp, 'Puma Platform White Test')
        self.assertNotContains(men_resp, 'Pro Sneaker Cleaning Kit')

        women_resp = self.client.get('/women/')
        self.assertContains(women_resp, 'Puma Platform White Test')
        self.assertNotContains(women_resp, 'Nike Air Jordan 1 Test')
        self.assertNotContains(women_resp, 'Pro Sneaker Cleaning Kit')

        acc_resp = self.client.get('/accessories/')
        self.assertContains(acc_resp, 'Pro Sneaker Cleaning Kit')
        self.assertNotContains(acc_resp, 'Nike Air Jordan 1 Test')

        detail_resp = self.client.get(f'/product-detail?id={self.men_shoe.code}')
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'Nike Air Jordan 1 Test')

    def test_registration_login_logout_and_middleware_security(self):
        # Reject weak numeric password
        weak_resp = self.client.post(
            '/accounts/api/register/',
            data=json.dumps({'email': 'new@example.com', 'password': '123456', 'full_name': 'New User'}),
            content_type='application/json',
        )
        self.assertEqual(weak_resp.status_code, 400)

        reg_resp = self.client.post(
            '/accounts/api/register/',
            data=json.dumps({'email': 'new@example.com', 'password': 'StrongPass9', 'full_name': 'New User'}),
            content_type='application/json',
        )
        self.assertEqual(reg_resp.status_code, 200)
        reg_data = reg_resp.json()
        self.assertTrue(reg_data['success'])
        token = reg_data['token']

        # Logout clears auth
        self.client.post('/accounts/api/logout/')
        state_out = self.client.get('/accounts/api/user-state/')
        self.assertFalse(state_out.json()['isAuthenticated'])

        # Query-param token MUST NOT authenticate
        q_resp = self.client.get(f'/accounts/api/user-state/?auth_token={token}')
        self.assertFalse(q_resp.json()['isAuthenticated'])

        # Header token authenticates properly
        h_resp = self.client.get('/accounts/api/user-state/', HTTP_X_SQUAD_AUTH_TOKEN=token)
        self.assertTrue(h_resp.json()['isAuthenticated'])

    def test_profile_image_upload_validation(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                bad_file = SimpleUploadedFile('evil.txt', b'not an image', content_type='text/plain')
                bad_resp = self.client.post('/accounts/api/profile/update/', {'first_name': 'Rahul', 'avatar': bad_file})
                self.assertEqual(bad_resp.status_code, 400)

                good_file = SimpleUploadedFile('avatar.png', make_test_image_bytes(), content_type='image/png')
                good_resp = self.client.post('/accounts/api/profile/update/', {'first_name': 'RahulUpdated', 'avatar': good_file})
                self.assertEqual(good_resp.status_code, 200)
                self.user.refresh_from_db()
                self.assertEqual(self.user.first_name, 'RahulUpdated')

    def test_otp_scoped_verification_and_bruteforce_protection(self):
        # Generate OTP for user
        req_resp = self.client.post(
            '/accounts/api/forgot-password/',
            data=json.dumps({'identifier': self.user.email}),
            content_type='application/json',
        )
        self.assertEqual(req_resp.status_code, 200)
        token_obj = PasswordResetToken.objects.filter(user=self.user, is_used=False).latest('created_at')

        # Signed OTP challenge token must never expose plaintext OTP in base64 payload or unlock reset-password URL
        import base64
        b64_part = req_resp.json()['token'].split(':', 1)[0]
        padded = b64_part + '=' * (-len(b64_part) % 4)
        decoded_json = base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8')
        self.assertNotIn(token_obj.otp_code, decoded_json)
        self.assertIn('otp_hash', decoded_json)
        link_bypass = self.client.get(f"/accounts/reset-password/{req_resp.json()['token']}/")
        self.assertContains(link_bypass, 'Link Expired', status_code=200)

        # Cross-account verification without matching identifier/token must fail
        cross_resp = self.client.post(
            '/accounts/api/verify-otp/',
            data=json.dumps({'otp': token_obj.otp_code, 'identifier': self.other_user.email}),
            content_type='application/json',
        )
        self.assertEqual(cross_resp.status_code, 400)

        # Missing token & identifier must fail (no unscoped otp_code lookup)
        unscoped_resp = self.client.post(
            '/accounts/api/verify-otp/',
            data=json.dumps({'otp': token_obj.otp_code}),
            content_type='application/json',
        )
        self.assertEqual(unscoped_resp.status_code, 400)

        # Delayed OTP resilience: if user clicked Resend OTP (issuing token_2), OTP #1 still verifies via backup_tokens
        resend_resp = self.client.post(
            '/accounts/api/forgot-password/',
            data=json.dumps({'identifier': self.user.email}),
            content_type='application/json',
        )
        self.assertEqual(resend_resp.status_code, 200)
        verify_delayed = self.client.post(
            '/accounts/api/verify-otp/',
            data=json.dumps({
                'otp': token_obj.otp_code,
                'token': resend_resp.json()['token'],
                'backup_tokens': [resend_resp.json()['token'], req_resp.json()['token']],
            }),
            content_type='application/json',
        )
        self.assertEqual(verify_delayed.status_code, 200)

        # Valid OTP verification & password reset succeeds
        verify_resp = self.client.post(
            '/accounts/api/verify-otp/',
            data=json.dumps({'otp': token_obj.otp_code, 'token': req_resp.json()['token']}),
            content_type='application/json',
        )
        self.assertEqual(verify_resp.status_code, 200)
        unlocked = verify_resp.json()['token']

        reset_resp = self.client.post(
            '/accounts/api/reset-password/submit/',
            data=json.dumps({'token': unlocked, 'new_password': 'NewStrongPass9', 'confirm_password': 'NewStrongPass9'}),
            content_type='application/json',
        )
        self.assertEqual(reset_resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('NewStrongPass9'))

        # Verify SMTP failure returns 502 with email_sent=False
        with patch('accounts.views.send_mail', side_effect=OSError('SMTP unreachable')):
            fail_resp = self.client.post(
                '/accounts/api/forgot-password/',
                data=json.dumps({'identifier': self.other_user.email}),
                content_type='application/json',
            )
            self.assertEqual(fail_resp.status_code, 502)
            self.assertFalse(fail_resp.json()['success'])
            self.assertFalse(fail_resp.json()['email_sent'])

        # Verify Google Apps Script webhook works cleanly and rejects HTML responses
        mock_webhook_resp = MagicMock()
        mock_webhook_resp.status = 200
        mock_webhook_resp.read.return_value = b'{"ok": true}'
        mock_webhook_resp.__enter__.return_value = mock_webhook_resp
        mock_webhook_resp.__exit__.return_value = False
        with self.settings(EMAIL_WEBHOOK_URL='https://script.google.com/macros/s/demo/exec'):
            with patch('accounts.views.urllib.request.urlopen', return_value=mock_webhook_resp) as mock_hook:
                hook_resp = self.client.post(
                    '/accounts/api/forgot-password/',
                    data=json.dumps({'identifier': self.other_user.email}),
                    content_type='application/json',
                )
                self.assertEqual(hook_resp.status_code, 200)
                self.assertTrue(hook_resp.json()['success'])
                self.assertTrue(hook_resp.json()['email_sent'])
                self.assertTrue(mock_hook.called)

            html_webhook_resp = MagicMock()
            html_webhook_resp.status = 200
            html_webhook_resp.read.return_value = b'<!DOCTYPE html><html>Sign in</html>'
            html_webhook_resp.__enter__.return_value = html_webhook_resp
            html_webhook_resp.__exit__.return_value = False
            with self.settings(EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend', DEBUG=False):
                with patch('accounts.views.urllib.request.urlopen', return_value=html_webhook_resp):
                    bad_hook = self.client.post(
                        '/accounts/api/forgot-password/',
                        data=json.dumps({'identifier': self.other_user.email}),
                        content_type='application/json',
                    )
                    self.assertEqual(bad_hook.status_code, 502)
                    self.assertFalse(bad_hook.json()['email_sent'])
                    self.assertEqual(bad_hook.json()['error_code'], 'WEBHOOK_HTML_RESPONSE')

        # Verify Resend fast transactional HTTPS API works cleanly when configured
        resend_resp_mock = MagicMock()
        resend_resp_mock.status = 200
        resend_resp_mock.__enter__.return_value = resend_resp_mock
        resend_resp_mock.__exit__.return_value = False
        with self.settings(RESEND_API_KEY='re_test_key_only'):
            with patch('accounts.views.urllib.request.urlopen', return_value=resend_resp_mock) as mock_resend:
                fast_resp = self.client.post(
                    '/accounts/api/forgot-password/',
                    data=json.dumps({'identifier': self.other_user.email}),
                    content_type='application/json',
                )
                self.assertEqual(fast_resp.status_code, 200)
                self.assertTrue(fast_resp.json()['success'])
                self.assertTrue(fast_resp.json()['email_sent'])
                self.assertTrue(mock_resend.called)

    def test_wishlist_and_addresses(self):
        self.client.force_login(self.user)
        toggle_resp = self.client.post(
            '/accounts/api/wishlist/toggle/',
            data=json.dumps({'product_id': self.men_shoe.code, 'product_name': self.men_shoe.name, 'product_price': 4999}),
            content_type='application/json',
        )
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertEqual(WishlistItem.objects.filter(user=self.user).count(), 1)

        addr_resp = self.client.post(
            '/accounts/api/address/save/',
            data=json.dumps({
                'full_name': 'Rahul Sharma',
                'phone': '9876543210',
                'street_address': '221B Baker St',
                'city': 'Mumbai',
                'state': 'MH',
                'pincode': '400050',
            }),
            content_type='application/json',
        )
        self.assertEqual(addr_resp.status_code, 200)
        self.assertEqual(UserAddress.objects.filter(user=self.user).count(), 1)

    def test_checkout_authoritative_pricing_stock_and_cancel_restore(self):
        self.client.force_login(self.user)

        # Cannot bypass Razorpay via COD checkout endpoint
        bypass_resp = self.client.post(
            '/api/checkout/',
            data=json.dumps({
                'full_name': 'Rahul', 'phone': '9876543210', 'address': 'Street 1', 'city': 'Delhi',
                'payment_method': 'UPI',
                'items': [{'id': self.men_shoe.code, 'quantity': 1}],
            }),
            content_type='application/json',
        )
        self.assertEqual(bypass_resp.status_code, 400)

        # Tampered client total_amount=1 is ignored; server computes 4999 * 0.80 = 3999.20
        cod_resp = self.client.post(
            '/api/checkout/',
            data=json.dumps({
                'full_name': 'Rahul', 'phone': '9876543210', 'address': 'Street 1', 'city': 'Delhi',
                'postal_code': '110001',
                'payment_method': 'COD',
                'coupon_code': 'SQUAD20',
                'total_amount': 1,
                'items': [{'id': self.men_shoe.code, 'quantity': 1, 'size': 'UK 9'}],
            }),
            content_type='application/json',
        )
        self.assertEqual(cod_resp.status_code, 200)
        order_id = cod_resp.json()['order_id']
        order = Order.objects.get(order_id=order_id)
        self.assertEqual(order.total_amount, Decimal('3999.20'))
        self.assertEqual(order.discount_amount, Decimal('999.80'))
        self.men_shoe.refresh_from_db()
        self.assertEqual(self.men_shoe.stock_quantity, 4)

        # Invoice security check: guest blocked (401), other user blocked (403), owner allowed (200)
        anon = Client()
        self.assertEqual(anon.get(f'/accounts/order/{order_id}/invoice/').status_code, 401)
        other_client = Client()
        other_client.force_login(self.other_user)
        self.assertEqual(other_client.get(f'/accounts/order/{order_id}/invoice/').status_code, 403)
        self.assertEqual(self.client.get(f'/accounts/order/{order_id}/invoice/').status_code, 200)

        # Cancel preserves audit record and restores stock
        cancel_resp = self.client.post(f'/accounts/api/order/{order_id}/cancel/')
        self.assertEqual(cancel_resp.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, 'CANCELLED')
        self.men_shoe.refresh_from_db()
        self.assertEqual(self.men_shoe.stock_quantity, 5)

    @override_settings(RAZORPAY_KEY_ID='rzp_test_livekey123', RAZORPAY_KEY_SECRET='secret123', RAZORPAY_ALLOW_TEST_SIMULATOR=False)
    @patch('accounts.views.razorpay')
    def test_razorpay_signature_verification_strictness(self, mock_rzp):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {'id': 'order_rzp_999'}
        mock_rzp.Client.return_value = mock_client

        self.client.force_login(self.user)
        create_resp = self.client.post(
            '/api/payment/create-order/',
            data=json.dumps({
                'full_name': 'Rahul', 'phone': '9876543210', 'address': 'Street 1', 'city': 'Delhi',
                'items': [{'id': self.women_shoe.code, 'quantity': 2}],
            }),
            content_type='application/json',
        )
        self.assertEqual(create_resp.status_code, 200)
        order_id = create_resp.json()['order_id']
        self.women_shoe.refresh_from_db()
        self.assertEqual(self.women_shoe.stock_quantity, 2)

        # Missing signature must fail & restore stock
        bad_verify = self.client.post(
            '/api/payment/verify/',
            data=json.dumps({'order_id': order_id, 'razorpay_order_id': 'order_rzp_999'}),
            content_type='application/json',
        )
        self.assertEqual(bad_verify.status_code, 400)
        self.women_shoe.refresh_from_db()
        self.assertEqual(self.women_shoe.stock_quantity, 4)

    def test_reviews_contact_and_newsletter(self):
        self.client.force_login(self.user)
        rev_resp = self.client.post(
            '/api/reviews/submit/',
            {
                'product_code': self.men_shoe.code,
                'rating': '5',
                'title': 'Clean pair',
                'comment': 'Great fit and cushioning.',
            },
        )
        self.assertEqual(rev_resp.status_code, 200)
        rev_data = rev_resp.json()['review']
        self.assertIn('userName', rev_data)
        self.assertFalse(rev_data['isVerified'])  # user hasn't ordered this shoe yet

        c_resp = self.client.post(
            '/contact',
            data=json.dumps({'name': 'Rahul', 'email': 'buyer@example.com', 'message': 'Sizing question'}),
            content_type='application/json',
        )
        self.assertEqual(c_resp.status_code, 200)
        self.assertEqual(ContactMessage.objects.count(), 1)

        n_resp = self.client.post(
            '/api/newsletter/subscribe/',
            data=json.dumps({'email': 'drops@example.com'}),
            content_type='application/json',
        )
        self.assertEqual(n_resp.status_code, 200)
        self.assertTrue(NewsletterSubscriber.objects.filter(email='drops@example.com').exists())
