import unittest

from download_icons import _icon_filename, _item_passes_filter


class EquipmentIconsTest(unittest.TestCase):
    def test_all_complete_t1_equipment_uses_plain_icons(self):
        categories = ('Hat', 'Gloves', 'Shoes', 'Bag', 'Badge', 'Hairpin', 'Charm', 'Watch', 'Necklace')
        for index, category in enumerate(categories, start=1):
            with self.subTest(category=category):
                icon = f'equipment_icon_{category.lower()}_tier1'
                item = {'Id': index * 1000, 'Category': category, 'Tier': 1, 'Icon': icon}
                self.assertTrue(_item_passes_filter(item, 'equipment'))
                self.assertEqual(_icon_filename(item, 'equipment'), f'{icon}.webp')

    def test_blueprints_and_enhancement_stones_keep_existing_icons(self):
        for item, filename in (
            ({'Id': 1001, 'Category': 'Hat', 'Tier': 2, 'RecipeCost': 1500,
              'Icon': 'equipment_icon_hat_tier2'}, 'equipment_icon_hat_tier2_piece.webp'),
            ({'Id': 501000, 'Category': 'Hat', 'Tier': 0,
              'Icon': 'equipment_icon_hat_piece'}, 'equipment_icon_hat_piece.webp'),
            ({'Id': 3, 'Category': 'Exp', 'Icon': 'equipment_icon_exp_3'}, 'equipment_icon_exp_3.webp'),
        ):
            with self.subTest(item_id=item['Id']):
                self.assertTrue(_item_passes_filter(item, 'equipment'))
                self.assertEqual(_icon_filename(item, 'equipment'), filename)
