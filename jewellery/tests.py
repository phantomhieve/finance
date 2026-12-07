import time
import shutil
import tempfile
from decimal import Decimal
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.core.files.uploadedfile import SimpleUploadedFile
from tracker.models import AccountGroup, User
from portfolio.models import CommodityPrice
from jewellery.models import JewelleryItem

_TEST_MEDIA = tempfile.mkdtemp(prefix='jewellery_test_media_')


@override_settings(MEDIA_ROOT=_TEST_MEDIA)
class JewelleryTrackerTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_TEST_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        # Create an AccountGroup
        self.group = AccountGroup.objects.create(name="Test Group")
        self.group.set_portfolio_password("portfolio123")
        self.group.save()
        self.group.config.feature_jewellery = True
        self.group.config.save()

        # Create a user
        self.user = User.objects.create_user(
            username="testuser",
            password="password123",
            user_type="PRIMARY",
            group=self.group
        )

        # Set up CommodityPrices
        self.gold_price = CommodityPrice.objects.create(
            commodity_type="GOLD",
            rate_per_gram=Decimal("6000.00")
        )
        self.silver_price = CommodityPrice.objects.create(
            commodity_type="SILVER",
            rate_per_gram=Decimal("75.00")
        )

        # Set up client and authenticate
        self.client = Client()
        self.client.login(username="testuser", password="password123")

        # Bypass portfolio password unlock gating in session
        session = self.client.session
        session['portfolio_unlocked_at'] = time.time()
        session.save()

    def test_dashboard_loads_empty(self):
        response = self.client.get(reverse('jewellery_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No jewellery items found")

    def _count_dashboard_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(reverse('jewellery_dashboard'))
        return len(ctx.captured_queries)

    def test_dashboard_queries_do_not_grow_with_items(self):
        def add(n, location):
            for _ in range(n):
                JewelleryItem.objects.create(group=self.group, category='RING', metal_type='GOLD',
                                             purity='22k', weight_grams=Decimal('5'), location=location)
        add(2, 'BANK_LOCKER')
        # Warm up HouseholdConfig cache and sliding session touch
        self.client.get(reverse('jewellery_dashboard'))
        few = self._count_dashboard_queries()
        add(10, 'HOME_SAFE')
        response = self.client.get(reverse('jewellery_dashboard'))
        self.assertEqual(self._count_dashboard_queries(), few)
        # 12 × 5g × ₹6000 × 0.916, split 2:10 between locker and home
        self.assertEqual(response.context['total_estimated_value'], Decimal('329760.00'))
        self.assertEqual([loc['pct'] for loc in response.context['value_by_location']], [17, 83])
        self.assertContains(response, "Jewellery Collection")

    def test_add_item_and_calculations(self):
        # Post to add_item
        post_data = {
            'category': 'RING',
            'location': 'BANK_LOCKER',
            'metal_type': 'GOLD',
            'purity': '22k',
            'weight_grams': '10.00',
            'notes': ''
        }
        response = self.client.post(reverse('add_jewellery'), data=post_data)
        self.assertRedirects(response, reverse('jewellery_dashboard'))

        # Check in DB
        self.assertEqual(JewelleryItem.objects.count(), 1)
        item = JewelleryItem.objects.first()
        self.assertEqual(item.location, 'BANK_LOCKER')
        self.assertEqual(item.display_label, '22k Gold Ring')
        self.assertEqual(item.category_icon, 'diamond')
        self.assertEqual(item.weight_grams, Decimal('10.00'))
        
        # Purity factor is 22k (0.916), gold rate is 6000.00. 
        # Estimated value = 10 * 6000 * 0.916 = 54960.00
        self.assertEqual(item.estimated_value, Decimal('54960.00'))
        self.assertEqual(item.pnl, Decimal('0.00'))

        # Now load dashboard to check numbers
        response = self.client.get(reverse('jewellery_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "54,960") # Indian formatted total value

    def test_edit_item(self):
        # Create an item first
        item = JewelleryItem.objects.create(
            group=self.group,
            category='CHAIN',
            metal_type='GOLD',
            purity='18k',
            weight_grams=Decimal('20.00'),
            location='HOME_SAFE'
        )
        # Edit details
        edit_data = {
            'category': 'CHAIN',
            'location': 'BANK_LOCKER',
            'metal_type': 'GOLD',
            'purity': '18k',
            'weight_grams': '20.00',
            'notes': 'Resized chain'
        }
        response = self.client.post(
            reverse('edit_jewellery', kwargs={'pk': item.pk}),
            data=edit_data
        )
        self.assertRedirects(response, reverse('jewellery_dashboard'))

        item.refresh_from_db()
        self.assertEqual(item.location, 'BANK_LOCKER')
        # Estimated value = 20 * 6000 * 0.750 = 90000.00
        self.assertEqual(item.estimated_value, Decimal('90000.00'))
        self.assertEqual(item.pnl, Decimal('0.00'))

    def test_diamond_other_valuation(self):
        # DIAMOND_OTHER should use GOLD rate (6000.00) and support gold purity
        item = JewelleryItem.objects.create(
            group=self.group,
            category='RING',
            metal_type='DIAMOND_OTHER',
            purity='18k',
            weight_grams=Decimal('10.00'),
            location='BANK_LOCKER'
        )
        # Purity factor is 18k (0.750), gold rate is 6000.00. 
        # Estimated value = 10 * 6000 * 0.750 = 45000.00
        self.assertEqual(item.estimated_value, Decimal('45000.00'))
        self.assertEqual(item.pnl, Decimal('0.00'))

    def test_delete_item(self):
        item = JewelleryItem.objects.create(
            group=self.group,
            category='COIN',
            metal_type='SILVER',
            purity='999',
            weight_grams=Decimal('100.00'),
            location='HOME_SAFE'
        )
        response = self.client.post(reverse('delete_jewellery', kwargs={'pk': item.pk}))
        self.assertRedirects(response, reverse('jewellery_dashboard'))
        self.assertEqual(JewelleryItem.objects.count(), 0)

    def test_serve_photo_secure(self):
        # Create item with dummy photo
        photo_file = SimpleUploadedFile("ring.jpg", b"file_content", content_type="image/jpeg")
        item = JewelleryItem.objects.create(
            group=self.group,
            category='RING',
            metal_type='GOLD',
            purity='22k',
            weight_grams=Decimal('5.00'),
            location='BANK_LOCKER',
            photo=photo_file
        )

        response = self.client.get(reverse('jewellery_photo', kwargs={'pk': item.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"file_content")

        # Log in as a different user in a different group to check secure access control
        other_group = AccountGroup.objects.create(name="Other Group")
        other_group.config.feature_jewellery = True
        other_group.config.save()
        other_user = User.objects.create_user(
            username="otheruser",
            password="password123",
            user_type="PRIMARY",
            group=other_group
        )
        self.client.force_login(other_user)
        session = self.client.session
        session['portfolio_unlocked_at'] = time.time()
        session.save()

        # Should get 404 since item belongs to self.group, not other_group!
        response = self.client.get(reverse('jewellery_photo', kwargs={'pk': item.pk}))
        self.assertEqual(response.status_code, 404)

    def test_heic_photo_conversion(self):
        from io import BytesIO
        from PIL import Image
        import pillow_heif
        pillow_heif.register_heif_opener()
        
        im = Image.new("RGB", (10, 10), color="blue")
        heif_io = BytesIO()
        im.save(heif_io, format="HEIF")
        heif_io.seek(0)
        
        photo_file = SimpleUploadedFile("iphone_photo.heic", heif_io.read(), content_type="image/heic")
        
        post_data = {
            'category': 'RING',
            'location': 'BANK_LOCKER',
            'metal_type': 'GOLD',
            'purity': '22k',
            'weight_grams': '5.00',
            'photo': photo_file
        }
        response = self.client.post(reverse('add_jewellery'), data=post_data)
        self.assertRedirects(response, reverse('jewellery_dashboard'))
        
        item = JewelleryItem.objects.latest('created_at')
        self.assertTrue(item.photo.name.endswith('.jpg'))
        self.assertFalse(item.photo.name.endswith('.heic'))

    def test_serve_photo_webp_caching_and_etag(self):
        import os
        from io import BytesIO
        from PIL import Image
        from django.core.management import call_command

        # Create a valid JPEG image
        im = Image.new("RGB", (600, 600), color="gold")
        buf = BytesIO()
        im.save(buf, format="JPEG")
        buf.seek(0)

        photo_file = SimpleUploadedFile("chain.jpg", buf.read(), content_type="image/jpeg")
        item = JewelleryItem.objects.create(
            group=self.group,
            category='CHAIN',
            metal_type='GOLD',
            purity='22k',
            weight_grams=Decimal('15.50'),
            location='BANK_LOCKER',
            photo=photo_file
        )

        # 1. Request thumb variant
        url = reverse('jewellery_photo', kwargs={'pk': item.pk})
        response = self.client.get(f"{url}?size=thumb")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/webp')
        self.assertIn('ETag', response)
        etag = response['ETag']

        # Verify cached file was written under cache/
        cache_dir = os.path.join(os.path.dirname(item.photo.path), 'cache')
        base_name = os.path.splitext(os.path.basename(item.photo.path))[0]
        thumb_path = os.path.join(cache_dir, f"{base_name}_thumb.webp")
        self.assertTrue(os.path.exists(thumb_path))

        # 2. Conditional request with matching If-None-Match should return 304 Not Modified
        cached_response = self.client.get(f"{url}?size=thumb", HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(cached_response.status_code, 304)

        # 3. Request full variant
        full_response = self.client.get(f"{url}?size=full")
        self.assertEqual(full_response.status_code, 200)
        self.assertEqual(full_response['Content-Type'], 'image/webp')
        full_path = os.path.join(cache_dir, f"{base_name}_full.webp")
        self.assertTrue(os.path.exists(full_path))

        # 4. Management command test
        call_command('generate_jewellery_thumbnails', force=True)
        self.assertTrue(os.path.exists(thumb_path))
        self.assertTrue(os.path.exists(full_path))

        # 5. On item deletion, cached thumbnails should be cleaned up
        item.delete()
        self.assertFalse(os.path.exists(thumb_path))
        self.assertFalse(os.path.exists(full_path))



class JewelleryAccessControlTests(TestCase):
    def setUp(self):
        self.group = AccountGroup.objects.create(name="Household")
        self.group.config.feature_jewellery = True
        self.group.config.save()
        self.spouse = User.objects.create_user(
            username="spouse", password="pw-123456", user_type="ACCOUNT_HOLDER", group=self.group)
        self.client = Client()
        self.client.force_login(self.spouse)
        session = self.client.session
        session['portfolio_unlocked_at'] = time.time()
        session.save()

    def test_account_holder_cannot_add_or_edit(self):
        item = JewelleryItem.objects.create(
            group=self.group, category="RING", metal_type="GOLD", purity="22K", weight_grams=Decimal("5"))
        add = self.client.post(reverse('add_jewellery'), {'category': 'RING'})
        edit = self.client.post(reverse('edit_jewellery', args=[item.pk]), {'category': 'RING'})
        self.assertEqual(add.status_code, 403)
        self.assertEqual(edit.status_code, 403)

    def test_disabled_feature_returns_404(self):
        config = self.group.config
        config.feature_jewellery = False
        config.save()
        self.assertEqual(self.client.get(reverse('jewellery_dashboard')).status_code, 404)


class JewelleryEdgeCasesAndValuationTests(TestCase):
    def setUp(self):
        self.group = AccountGroup.objects.create(name="Household")
        self.group.config.feature_jewellery = True
        self.group.config.save()
        self.primary = User.objects.create_user(
            username="primary_j", password="pw", user_type="PRIMARY", group=self.group
        )
        self.client = Client()
        self.client.force_login(self.primary)
        session = self.client.session
        session['portfolio_unlocked_at'] = time.time()
        session.save()

        # Seed commodity prices
        CommodityPrice.objects.create(commodity_type='GOLD', rate_per_gram=Decimal('7200.00'))
        CommodityPrice.objects.create(commodity_type='SILVER', rate_per_gram=Decimal('90.00'))

    def test_zero_weight_and_unsupported_metals_return_zero_valuation(self):
        zero_gold = JewelleryItem.objects.create(
            group=self.group, category="COIN", metal_type="GOLD", purity="24k", weight_grams=Decimal("0.00")
        )
        self.assertEqual(zero_gold.estimated_value, Decimal('0.00'))

        platinum = JewelleryItem.objects.create(
            group=self.group, category="RING", metal_type="PLATINUM", weight_grams=Decimal("5.00")
        )
        self.assertEqual(platinum.estimated_value, Decimal('0.00'))

    def test_silver_valuation_with_purity_factors(self):
        silver_bar = JewelleryItem.objects.create(
            group=self.group, category="OTHER", metal_type="SILVER", purity="925", weight_grams=Decimal("100.00")
        )
        # 100g * 90 Rs/g * 0.925 = 8325.00
        self.assertEqual(silver_bar.estimated_value, Decimal('8325.00'))

    def test_attach_rates_efficiency(self):
        items = [
            JewelleryItem.objects.create(
                group=self.group, category="CHAIN", metal_type="GOLD", purity="22k", weight_grams=Decimal("10.00")
            ),
            JewelleryItem.objects.create(
                group=self.group, category="RING", metal_type="GOLD", purity="18k", weight_grams=Decimal("5.00")
            ),
        ]
        rates = JewelleryItem.attach_rates(items)
        self.assertIn('GOLD', rates)
        # Calling estimated_value should not execute queries because _rates is cached on items
        with self.assertNumQueries(0):
            val1 = items[0].estimated_value
            val2 = items[1].estimated_value
            self.assertGreater(val1, 0)
            self.assertGreater(val2, 0)

    def test_autocomplete_search_endpoints(self):
        JewelleryItem.objects.create(
            group=self.group,
            category="NECKLACE",
            metal_type="GOLD",
            purity="22k",
            weight_grams=Decimal("25.00"),
            location="BANK_LOCKER",
            notes="Heirloom necklace from grandmother",
        )

        # Empty search
        resp = self.client.get(reverse('jewellery_autocomplete') + '?q=')
        self.assertEqual(resp.json(), {'results': []})

        # Match by notes keyword
        resp = self.client.get(reverse('jewellery_autocomplete') + '?q=heirloom')
        results = resp.json().get('results', [])
        self.assertEqual(len(results), 1)
        self.assertIn('Necklace', results[0]['label'])
        self.assertEqual(results[0]['location'], 'Bank Locker')

    def test_security_negative_weight_and_decompression_bomb_rejected(self):
        from io import BytesIO
        from unittest import mock
        from PIL import Image
        from jewellery.forms import JewelleryItemForm

        # 1. Negative weight_grams rejected
        neg_form = JewelleryItemForm(data={
            'category': 'RING',
            'location': 'BANK_LOCKER',
            'metal_type': 'GOLD',
            'purity': '22k',
            'weight_grams': '-5.00',
        })
        self.assertFalse(neg_form.is_valid())
        self.assertIn('weight_grams', neg_form.errors)

        # 2. Image exceeding MAX_PHOTO_PIXELS rejected cleanly
        im = Image.new('RGB', (100, 100), color='gold')
        buf = BytesIO()
        im.save(buf, format='JPEG')
        buf.seek(0)
        photo = SimpleUploadedFile('huge.jpg', buf.read(), content_type='image/jpeg')

        with mock.patch('jewellery.forms.MAX_PHOTO_PIXELS', 1000):
            bomb_form = JewelleryItemForm(
                data={
                    'category': 'RING',
                    'location': 'BANK_LOCKER',
                    'metal_type': 'GOLD',
                    'purity': '22k',
                    'weight_grams': '5.00',
                },
                files={'photo': photo},
            )
            self.assertFalse(bomb_form.is_valid())
            self.assertIn('photo', bomb_form.errors)

    def test_cross_household_edit_and_delete_return_404(self):
        other_group = AccountGroup.objects.create(name="OtherJewelleryGroup")
        other_item = JewelleryItem.objects.create(
            group=other_group, category='RING', metal_type='GOLD',
            purity='22k', weight_grams=Decimal('8.00'), location='HOME_SAFE',
        )
        self.assertEqual(
            self.client.post(reverse('edit_jewellery', kwargs={'pk': other_item.pk}), {}).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse('delete_jewellery', kwargs={'pk': other_item.pk})).status_code,
            404,
        )
        self.assertTrue(JewelleryItem.objects.filter(pk=other_item.pk).exists())

    def test_upload_strips_exif_and_checks_pixels_before_verify(self):
        from io import BytesIO
        from unittest import mock
        from PIL import Image
        from jewellery.forms import JewelleryItemForm

        # 1. EXIF metadata is stripped on JPEG upload while orientation is applied
        im = Image.new('RGB', (40, 20), color='gold')
        exif = im.getexif()
        exif[0x010F] = 'SecretCameraMake'  # Make tag
        exif[0x0112] = 6                   # Orientation: rotate 90° CW -> becomes 20x40
        buf = BytesIO()
        im.save(buf, format='JPEG', exif=exif.tobytes())
        buf.seek(0)
        uploaded = SimpleUploadedFile('ring.jpg', buf.read(), content_type='image/jpeg')

        form = JewelleryItemForm(
            data={
                'category': 'RING', 'location': 'BANK_LOCKER',
                'metal_type': 'GOLD', 'purity': '22k', 'weight_grams': '5.00',
            },
            files={'photo': uploaded},
        )
        self.assertTrue(form.is_valid(), form.errors)
        cleaned_photo = form.cleaned_data['photo']
        cleaned_photo.seek(0)
        with Image.open(cleaned_photo) as out_img:
            self.assertEqual(out_img.size, (20, 40))
            self.assertNotIn(0x010F, out_img.getexif())

        # 2. Decompression-bomb pixel cap runs BEFORE Image.verify()
        buf.seek(0)
        huge = SimpleUploadedFile('huge.jpg', buf.read(), content_type='image/jpeg')
        with mock.patch('jewellery.forms.MAX_PHOTO_PIXELS', 100), \
             mock.patch('PIL.Image.Image.verify') as mock_verify:
            bomb_form = JewelleryItemForm(
                data={
                    'category': 'RING', 'location': 'BANK_LOCKER',
                    'metal_type': 'GOLD', 'purity': '22k', 'weight_grams': '5.00',
                },
                files={'photo': huge},
            )
            self.assertFalse(bomb_form.is_valid())
            mock_verify.assert_not_called()

    def test_serve_photo_uses_private_no_cache_with_etag_revalidation(self):
        from io import BytesIO
        import tempfile
        from PIL import Image
        from django.test import override_settings

        im = Image.new('RGB', (32, 32), color='gold')
        buf = BytesIO()
        im.save(buf, format='JPEG')
        buf.seek(0)

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=tmpdir):
            item = JewelleryItem.objects.create(
                group=self.group, category='RING', metal_type='GOLD',
                purity='22k', weight_grams=Decimal('5.00'), location='BANK_LOCKER',
                photo=SimpleUploadedFile('p.jpg', buf.read(), content_type='image/jpeg'),
            )
            url = reverse('jewellery_photo', args=[item.pk])
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp['Cache-Control'], 'private, no-cache')
            self.assertNotIn('immutable', resp['Cache-Control'])
            etag = resp['ETag']
            resp.close()

            resp_304 = self.client.get(url, HTTP_IF_NONE_MATCH=etag)
            self.assertEqual(resp_304.status_code, 304)
            self.assertEqual(resp_304['Cache-Control'], 'private, no-cache')

    def test_detail_back_url_blocks_javascript_and_external_next(self):
        item = JewelleryItem.objects.create(
            group=self.group, category='RING', metal_type='GOLD',
            purity='22k', weight_grams=Decimal('5.00'), location='HOME_SAFE',
        )
        dashboard_url = reverse('jewellery_dashboard')
        for evil in ('javascript:alert(1)', 'https://evil.example/phish', '//evil.example/phish'):
            resp = self.client.get(reverse('jewellery_detail', kwargs={'pk': item.pk}), {'next': evil})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.context['back_url'], dashboard_url)
            self.assertNotContains(resp, f'href="{evil}"')

        valid_next = f'{dashboard_url}?metal=GOLD'
        resp_ok = self.client.get(reverse('jewellery_detail', kwargs={'pk': item.pk}), {'next': valid_next})
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.context['back_url'], valid_next)



