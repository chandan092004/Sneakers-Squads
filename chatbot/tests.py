import json
from decimal import Decimal
from django.contrib.auth.models import User
from django.test import Client, TestCase

from accounts.models import Category, Order, Product, ProductImage, SubCategory
from chatbot.engine import detect_intent, extract_entities, get_df, get_reply
from chatbot.models import Offer


class ChatbotEngineTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.cat_men = Category.objects.create(name='men', slug='men', is_active=True)
        self.cat_women = Category.objects.create(name='women', slug='women', is_active=True)
        self.cat_acc = Category.objects.create(name='accessories', slug='accessories', is_active=True)

        self.men_shoe = Product.objects.create(
            code='cb-men-nike',
            title='Nike Air Max White',
            name='Nike Air Max White',
            brand='Nike',
            category=self.cat_men,
            gender='men',
            price=Decimal('4500.00'),
            stock_quantity=10,
            is_in_stock=True,
            is_active=True,
            rating=Decimal('4.9'),
            reviews_count=40,
            image_url='/static/img/shoe-1.jpg',
        )
        ProductImage.objects.create(product=self.men_shoe, image_url='/static/img/shoe-1.jpg', is_primary=True)

        self.women_shoe = Product.objects.create(
            code='cb-women-adidas',
            title='Adidas Forum Pink',
            name='Adidas Forum Pink',
            brand='Adidas',
            category=self.cat_women,
            gender='women',
            price=Decimal('3800.00'),
            stock_quantity=8,
            is_in_stock=True,
            is_active=True,
            rating=Decimal('4.8'),
            reviews_count=30,
            image_url='/static/img/shoe-2.jpg',
        )
        ProductImage.objects.create(product=self.women_shoe, image_url='/static/img/shoe-2.jpg', is_primary=True)

        self.acc_item = Product.objects.create(
            code='cb-acc-spray',
            title='Hydro Shield Spray',
            name='Hydro Shield Spray',
            brand='SquadCare',
            category=self.cat_acc,
            gender='unisex',
            price=Decimal('699.00'),
            stock_quantity=15,
            is_in_stock=True,
            is_active=True,
            rating=Decimal('4.7'),
            reviews_count=20,
            image_url='/static/img/accessories/acc-hs-13-hydro-shield-nano-waterproof-spray.jpg',
        )
        ProductImage.objects.create(product=self.acc_item, image_url='/static/img/accessories/acc-hs-13-hydro-shield-nano-waterproof-spray.jpg', is_primary=True)

        Offer.objects.create(code='SQUAD20', description='20% off', discount_percent=20, active=True)

    def test_empty_catalog_graceful_handling(self):
        Product.objects.all().delete()
        df = get_df()
        self.assertTrue(df.empty)
        resp = get_reply('Trending sneakers dikhao')
        self.assertEqual(resp['products'], [])
        self.assertTrue(isinstance(resp['text'], str))

    def test_women_context_never_misclassified_as_men(self):
        # Explicitly verify Referer '/women/' selects women's kicks, NOT men's
        resp = self.client.post(
            '/chatbot/api/',
            data=json.dumps({'message': 'Trending sneakers dikhao'}),
            content_type='application/json',
            HTTP_REFERER='http://127.0.0.1:8000/women/',
        )
        self.assertEqual(resp.status_code, 200)
        ids = [p['id'] for p in resp.json()['products']]
        self.assertIn('cb-women-adidas', ids)
        self.assertNotIn('cb-men-nike', ids)

    def test_search_vfm_quiz_and_order_tracking(self):
        self.assertEqual(detect_intent('Nike shoes under 5000'), 'product_search')
        entities = extract_entities('Nike white shoes under 5000')
        self.assertEqual(entities['brand'], 'nike')
        self.assertEqual(entities['color'], 'white')
        self.assertEqual(entities['max_price'], 5000.0)
        self.assertIsNone(entities['size'])

        acc_resp = get_reply('Cleaning spray kit', page_context='accessory')
        self.assertTrue(len(acc_resp['products']) > 0)
        self.assertEqual(acc_resp['products'][0]['id'], 'cb-acc-spray')

        vfm_resp = get_reply('Paisa vasool sneakers under 5000')
        self.assertTrue(len(vfm_resp['products']) > 0)

        quiz_step = get_reply('quiz:start')
        self.assertTrue(len(quiz_step.get('quick_replies', [])) >= 3)

        # Guest order tracking asks to login; authenticated returns real order
        guest_order = get_reply('Mera order kahan hai?')
        self.assertIn('login', guest_order['text'].lower())

        user = User.objects.create_user(username='cbuser', email='cb@example.com', password='Password123')
        Order.objects.create(
            user=user,
            full_name='CB User',
            email='cb@example.com',
            phone='9876543210',
            street_address='Main St',
            city='Mumbai',
            total_amount=Decimal('4500.00'),
        )
        auth_order = get_reply('Mera order kahan hai?', user=user)
        self.assertIn('SQUAD-', auth_order['text'])
