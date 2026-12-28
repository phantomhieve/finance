"""Merchant and category knowledge base service: cached lookups, database catalog, and continuous AI expansion."""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .models import BrandKnowledge

logger = logging.getLogger(__name__)

# Canonical streamlined taxonomy: 10 user core categories + 3 required TRANSFER system categories.
# (name, kind, icon, hue, sort_order)
CANONICAL_CATEGORIES: list[tuple[str, str, str, int, int]] = [
    ('Groceries', 'SPEND', 'shopping_basket', 120, 10),
    ('Eating Out', 'SPEND', 'restaurant', 20, 20),
    ('Shopping', 'SPEND', 'shopping_bag', 300, 30),
    ('Fuel', 'SPEND', 'local_gas_station', 30, 40),
    ('Travel', 'SPEND', 'flight', 190, 50),
    ('Bills & Utilities', 'SPEND', 'receipt_long', 45, 60),
    ('Subscriptions', 'SPEND', 'subscriptions', 280, 70),
    ('Kids', 'SPEND', 'child_care', 50, 80),
    ('Househelp', 'SPEND', 'cleaning_services', 170, 90),
    ('Refunds', 'INCOME', 'replay', 140, 100),
    ('Investments', 'TRANSFER', 'trending_up', 150, 200),
    ('Transfers', 'TRANSFER', 'swap_horiz', 215, 210),
    ('Credit Card Payment', 'TRANSFER', 'credit_score', 250, 220),
]

OLD_TO_NEW_CATEGORY_MAP: dict[str, str] = {
    'Food & Dining': 'Eating Out',
    'Transport': 'Travel',
    'Rent & Housing': 'Bills & Utilities',
    'Household & Services': 'Househelp',
    'Health': 'Bills & Utilities',
    'Personal Care': 'Shopping',
    'Entertainment': 'Shopping',
    'Education': 'Kids',
    'Insurance': 'Bills & Utilities',
    'EMI & Loans': 'Bills & Utilities',
    'Gifts & Donations': 'Shopping',
    'Fees & Charges': 'Bills & Utilities',
    'Cash Withdrawal': 'Bills & Utilities',
    'Other': 'Shopping',
    'Income & Refunds': 'Refunds',
}

# Multi-category quick-commerce & e-commerce platforms whose single-transaction category
# overrides (apply_to_similar=False) apply only to that order without hijacking or
# conflicting the platform's default category for future orders.
MULTI_CATEGORY_PLATFORM_KEYS: frozenset[str] = frozenset({
    # Quick-commerce & grocery super-apps (default: Groceries)
    'BLINKIT',
    'ZEPTO',
    'SWIGGYINSTAMART',
    'BIGBASKET',
    'DMART',
    'JIOMART',
    'FLIPKARTMINUTES',
    'AMAZONFRESH',
    # General e-commerce & multi-category marketplaces (default: Shopping)
    'AMAZON',
    'MEESHO',
    'FLIPKART',
    'MYNTRA',
    'AJIO',
    'NYKAA',
    'TATACLIQ',
    'CROMA',
    'RELIANCEDIGITAL',
    'IKEA',
})

# (merchant_key, display_name, category_name, icon)
CANONICAL_BRANDS: list[tuple[str, str, str, str]] = [
    ('SWIGGYINSTAMART', 'Swiggy Instamart', 'Groceries', 'shopping_basket'),
    ('INSTAMART', 'Swiggy Instamart', 'Groceries', 'shopping_basket'),
    ('SCOOTSY', 'Swiggy Instamart', 'Groceries', 'shopping_basket'),
    ('SWIGGY', 'Swiggy', 'Eating Out', 'delivery_dining'),
    ('BUNDL', 'Swiggy', 'Eating Out', 'delivery_dining'),
    ('ZOMATO', 'Zomato', 'Eating Out', 'lunch_dining'),
    ('BLINKIT', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('BLINKCOMMERCE', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('BLINKITCOMMERCE', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('GROFERS', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('GROFERSINDIA', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('HANDSONTRADES', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('ZEPTO', 'Zepto', 'Groceries', 'shopping_bag'),
    ('ZEPTONOW', 'Zepto', 'Groceries', 'shopping_bag'),
    ('ZEPTOCAFE', 'Zepto', 'Groceries', 'shopping_bag'),
    ('ZEPTOMARKETPLACE', 'Zepto', 'Groceries', 'shopping_bag'),
    ('KIRANAKART', 'Zepto', 'Groceries', 'shopping_bag'),
    ('GEDDITCONVENIENCE', 'Zepto', 'Groceries', 'shopping_bag'),
    ('BIGBASKET', 'BigBasket', 'Groceries', 'storefront'),
    ('BBNOW', 'BigBasket', 'Groceries', 'shopping_basket'),
    ('BBDAILY', 'BigBasket', 'Groceries', 'shopping_basket'),
    ('SUPERMARKETGROCERY', 'BigBasket', 'Groceries', 'storefront'),
    ('INNOVATIVERETAIL', 'BigBasket', 'Groceries', 'storefront'),
    ('DMART', 'DMart', 'Groceries', 'storefront'),
    ('DMARTREADY', 'DMart', 'Groceries', 'storefront'),
    ('AVENUESUPERMART', 'DMart', 'Groceries', 'storefront'),
    ('JIOMART', 'JioMart', 'Groceries', 'shopping_cart'),
    ('FLIPKARTMINUTES', 'Flipkart Minutes', 'Groceries', 'shopping_basket'),
    ('COUNTRYDELIGHT', 'Country Delight', 'Groceries', 'egg'),
    ('LICIOUS', 'Licious', 'Groceries', 'shopping_basket'),
    ('DELIGHTFULGOURMET', 'Licious', 'Groceries', 'shopping_basket'),
    ('AMAZONFRESH', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
    ('AMZNFRESH', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
    ('AMAZONPRIME', 'Amazon Prime', 'Subscriptions', 'video_camera_front'),
    ('AMAZONPRIMEVIDEO', 'Amazon Prime', 'Subscriptions', 'video_camera_front'),
    ('AMZNPRIME', 'Amazon Prime', 'Subscriptions', 'video_camera_front'),
    ('AWS', 'AWS', 'Subscriptions', 'cloud'),
    ('AMAZONWEBSERVICES', 'AWS', 'Subscriptions', 'cloud'),
    ('AWSEMEA', 'AWS', 'Subscriptions', 'cloud'),
    ('AWSINDIA', 'AWS', 'Subscriptions', 'cloud'),
    ('AWSCLOUD', 'AWS', 'Subscriptions', 'cloud'),
    ('AMAZONPAY', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONIN', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONINDIA', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONSELLER', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONRETAIL', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONBUSINESS', 'Amazon', 'Shopping', 'package_2'),
    ('AMZN', 'Amazon', 'Shopping', 'package_2'),
    ('AMZNMKTP', 'Amazon', 'Shopping', 'package_2'),
    ('AMZNMKTPL', 'Amazon', 'Shopping', 'package_2'),
    ('AMZNPAY', 'Amazon', 'Shopping', 'package_2'),
    ('ASSPL', 'Amazon', 'Shopping', 'package_2'),
    ('CLOUDTAIL', 'Amazon', 'Shopping', 'package_2'),
    ('APPARIO', 'Amazon', 'Shopping', 'package_2'),
    ('CLICKTECH', 'Amazon', 'Shopping', 'package_2'),
    ('COCOBLU', 'Amazon', 'Shopping', 'package_2'),
    ('RKWORLDINFOCOM', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZON', 'Amazon', 'Shopping', 'package_2'),
    ('FLIPKART', 'Flipkart', 'Shopping', 'shopping_cart'),
    ('FKRT', 'Flipkart', 'Shopping', 'shopping_cart'),
    ('EKART', 'Flipkart', 'Shopping', 'shopping_cart'),
    ('EKARTLOGISTICS', 'Flipkart', 'Shopping', 'shopping_cart'),
    ('MYNTRA', 'Myntra', 'Shopping', 'apparel'),
    ('AJIO', 'Ajio', 'Shopping', 'checkroom'),
    ('NYKAA', 'Nykaa', 'Shopping', 'spa'),
    ('FSNECOMMERCE', 'Nykaa', 'Shopping', 'spa'),
    ('FSNRETAIL', 'Nykaa', 'Shopping', 'spa'),
    ('MEESHO', 'Meesho', 'Shopping', 'shopping_bag'),
    ('FASHNEAR', 'Meesho', 'Shopping', 'shopping_bag'),
    ('FASHNEARTECH', 'Meesho', 'Shopping', 'shopping_bag'),
    ('TATACLIQ', 'Tata CLiQ', 'Shopping', 'shopping_bag'),
    ('CROMA', 'Croma', 'Shopping', 'devices'),
    ('RELIANCEDIGITAL', 'Reliance Digital', 'Shopping', 'devices'),
    ('IKEA', 'IKEA', 'Shopping', 'chair'),
    ('FIRSTCRY', 'FirstCry', 'Kids', 'child_care'),
    ('BRAINBEES', 'FirstCry', 'Kids', 'child_care'),
    ('UBER', 'Uber', 'Travel', 'local_taxi'),
    ('OLACABS', 'Ola', 'Travel', 'directions_car'),
    ('ANITECHNOLOGIES', 'Ola', 'Travel', 'directions_car'),
    ('RAPIDO', 'Rapido', 'Travel', 'two_wheeler'),
    ('ROPPEN', 'Rapido', 'Travel', 'two_wheeler'),
    ('NAMMAYATRI', 'Namma Yatri', 'Travel', 'directions_car'),
    ('METRO', 'Metro', 'Travel', 'subway'),
    ('FASTAG', 'FASTag', 'Travel', 'toll'),
    ('IRCTC', 'IRCTC', 'Travel', 'train'),
    ('MAKEMYTRIP', 'MakeMyTrip', 'Travel', 'travel_explore'),
    ('GOIBIBO', 'Goibibo', 'Travel', 'travel_explore'),
    ('CLEARTRIP', 'Cleartrip', 'Travel', 'flight_takeoff'),
    ('INDIGO', 'IndiGo', 'Travel', 'flight'),
    ('INTERGLOBE', 'IndiGo', 'Travel', 'flight'),
    ('AIRINDIA', 'Air India', 'Travel', 'flight'),
    ('AKASA', 'Akasa Air', 'Travel', 'flight'),
    ('AIRBNB', 'Airbnb', 'Travel', 'hotel'),
    ('OYO', 'OYO', 'Travel', 'hotel'),
    ('REDBUS', 'redBus', 'Travel', 'directions_bus'),
    ('NETFLIX', 'Netflix', 'Subscriptions', 'tv'),
    ('SPOTIFY', 'Spotify', 'Subscriptions', 'headphones'),
    ('HOTSTAR', 'Disney+ Hotstar', 'Subscriptions', 'tv'),
    ('JIOHOTSTAR', 'JioHotstar', 'Subscriptions', 'tv'),
    ('YOUTUBE', 'YouTube Premium', 'Subscriptions', 'smart_display'),
    ('GOOGLEGEMINI', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIADVANCED', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIPRO', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIULTRA', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIPLUS', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIAI', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIPLAN', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEAI', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEAIPRO', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEAIULTRA', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEAIPLUS', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEONE', 'Google One', 'Subscriptions', 'cloud'),
    ('GOOGLEWORKSPACE', 'Google Workspace', 'Subscriptions', 'cloud'),
    ('GOOGLECLOUD', 'Google Cloud', 'Subscriptions', 'cloud'),
    ('GOOGLEPLAY', 'Google Play', 'Subscriptions', 'play_arrow'),
    ('APPLECOMBILL', 'Apple', 'Subscriptions', 'phone_iphone'),
    ('APPLECOM', 'Apple', 'Subscriptions', 'phone_iphone'),
    ('APPLEONE', 'Apple One', 'Subscriptions', 'phone_iphone'),
    ('ICLOUD', 'Apple iCloud', 'Subscriptions', 'cloud'),
    ('ITUNES', 'Apple', 'Subscriptions', 'music_note'),
    ('OPENAI', 'OpenAI', 'Subscriptions', 'smart_toy'),
    ('CHATGPT', 'OpenAI', 'Subscriptions', 'smart_toy'),
    ('CLAUDE', 'Claude', 'Subscriptions', 'smart_toy'),
    ('ANTHROPIC', 'Claude', 'Subscriptions', 'smart_toy'),
    ('PERPLEXITY', 'Perplexity', 'Subscriptions', 'smart_toy'),
    ('CURSOR', 'Cursor', 'Subscriptions', 'code'),
    ('MIDJOURNEY', 'Midjourney', 'Subscriptions', 'palette'),
    ('GITHUBCOPILOT', 'GitHub', 'Subscriptions', 'terminal'),
    ('GITHUB', 'GitHub', 'Subscriptions', 'terminal'),
    ('JETBRAINS', 'JetBrains', 'Subscriptions', 'code'),
    ('ELEVENLABS', 'ElevenLabs', 'Subscriptions', 'graphic_eq'),
    ('REPLIT', 'Replit', 'Subscriptions', 'code'),
    ('SUPERGROK', 'Grok', 'Subscriptions', 'smart_toy'),
    ('XAI', 'Grok', 'Subscriptions', 'smart_toy'),
    ('PRIMEVIDEO', 'Prime Video', 'Subscriptions', 'video_camera_front'),
    ('MICROSOFT365', 'Microsoft 365', 'Subscriptions', 'laptop_mac'),
    ('OFFICE365', 'Microsoft 365', 'Subscriptions', 'laptop_mac'),
    ('SONYLIV', 'SonyLIV', 'Subscriptions', 'tv'),
    ('ZEE5', 'ZEE5', 'Subscriptions', 'tv'),
    ('AUDIBLE', 'Audible', 'Subscriptions', 'auto_stories'),
    ('ADOBE', 'Adobe', 'Subscriptions', 'brush'),
    ('CANVA', 'Canva', 'Subscriptions', 'palette'),
    ('NOTION', 'Notion', 'Subscriptions', 'description'),
    ('FIGMA', 'Figma', 'Subscriptions', 'design_services'),
    ('LINKEDINPREMIUM', 'LinkedIn Premium', 'Subscriptions', 'work'),
    ('DROPBOX', 'Dropbox', 'Subscriptions', 'cloud'),
    ('ZOOM', 'Zoom', 'Subscriptions', 'videocam'),
    ('SLACK', 'Slack', 'Subscriptions', 'forum'),
    ('CLOUDFLARE', 'Cloudflare', 'Subscriptions', 'cloud'),
    ('DIGITALOCEAN', 'DigitalOcean', 'Subscriptions', 'dns'),
    ('VERCEL', 'Vercel', 'Subscriptions', 'cloud'),
    ('YOUSTABLE', 'YouStable', 'Subscriptions', 'dns'),
    ('STRAVA', 'Strava', 'Subscriptions', 'directions_run'),
    ('DUOLINGO', 'Duolingo', 'Subscriptions', 'school'),
    ('SUBSTACK', 'Substack', 'Subscriptions', 'article'),
    ('GRAMMARLY', 'Grammarly', 'Subscriptions', 'edit_note'),
    ('MEDIUMCOM', 'Medium', 'Subscriptions', 'article'),
    ('PROTONMAIL', 'Proton', 'Subscriptions', 'shield'),
    ('PROTONVPN', 'Proton', 'Subscriptions', 'vpn_lock'),
    ('NORDVPN', 'NordVPN', 'Subscriptions', 'vpn_lock'),
    ('EXPRESSVPN', 'ExpressVPN', 'Subscriptions', 'vpn_lock'),
    ('1PASSWORD', '1Password', 'Subscriptions', 'password'),
    ('TIMESPRIME', 'Times Prime', 'Subscriptions', 'loyalty'),
    ('SWIGGYONE', 'Swiggy One', 'Subscriptions', 'loyalty'),
    ('ZOMATOGOLD', 'Zomato Gold', 'Subscriptions', 'loyalty'),
    ('CULTFIT', 'cult.fit', 'Subscriptions', 'fitness_center'),
    ('CUREFIT', 'cult.fit', 'Subscriptions', 'fitness_center'),
    ('BOOKMYSHOW', 'BookMyShow', 'Shopping', 'confirmation_number'),
    ('PVR', 'PVR INOX', 'Shopping', 'movie'),
    ('INOX', 'PVR INOX', 'Shopping', 'movie'),
    ('DISTRICT', 'District', 'Shopping', 'theater_comedy'),
    ('STARBUCKS', 'Starbucks', 'Eating Out', 'coffee'),
    ('MCDONALD', "McDonald's", 'Eating Out', 'fastfood'),
    ('DOMINOS', "Domino's", 'Eating Out', 'local_pizza'),
    ('KFC', 'KFC', 'Eating Out', 'lunch_dining'),
    ('BURGERKING', 'Burger King', 'Eating Out', 'fastfood'),
    ('EATCLUB', 'EatClub', 'Eating Out', 'restaurant'),
    ('HALDIRAM', "Haldiram's", 'Eating Out', 'bakery_dining'),
    ('APOLLO', 'Apollo', 'Bills & Utilities', 'medication'),
    ('PHARMEASY', 'PharmEasy', 'Bills & Utilities', 'prescriptions'),
    ('NETMEDS', 'Netmeds', 'Bills & Utilities', 'prescriptions'),
    ('TATA1MG', 'Tata 1mg', 'Bills & Utilities', 'medication'),
    ('PRACTO', 'Practo', 'Bills & Utilities', 'stethoscope'),
    ('URBANCOMPANY', 'Urban Company', 'Househelp', 'cleaning_services'),
    ('URBANCLAP', 'Urban Company', 'Househelp', 'cleaning_services'),
    ('JIO', 'Jio', 'Bills & Utilities', 'wifi'),
    ('AIRTEL', 'Airtel', 'Bills & Utilities', 'cell_tower'),
    ('VODAFONE', 'Vi', 'Bills & Utilities', 'cell_tower'),
    ('BSNL', 'BSNL', 'Bills & Utilities', 'cell_tower'),
    ('ACTFIBERNET', 'ACT Fibernet', 'Bills & Utilities', 'router'),
    ('TATAPOWER', 'Tata Power', 'Bills & Utilities', 'bolt'),
    ('BESCOM', 'BESCOM', 'Bills & Utilities', 'bolt'),
    ('ADANIELECTRIC', 'Adani Electricity', 'Bills & Utilities', 'bolt'),
    ('BSES', 'BSES', 'Bills & Utilities', 'bolt'),
    ('MAHANAGARGAS', 'Mahanagar Gas', 'Bills & Utilities', 'propane_tank'),
    ('INDRAPRASTHAGAS', 'IGL', 'Bills & Utilities', 'propane_tank'),
    ('BBPS', 'Bill payment', 'Bills & Utilities', 'receipt_long'),
    ('INDIANOIL', 'Indian Oil', 'Fuel', 'local_gas_station'),
    ('IOCL', 'Indian Oil', 'Fuel', 'local_gas_station'),
    ('HPCL', 'HP Petrol', 'Fuel', 'local_gas_station'),
    ('BPCL', 'Bharat Petroleum', 'Fuel', 'local_gas_station'),
    ('BHARATPETROLEUM', 'Bharat Petroleum', 'Fuel', 'local_gas_station'),
    ('SHELL', 'Shell', 'Fuel', 'local_gas_station'),
    ('NAYARA', 'Nayara', 'Fuel', 'local_gas_station'),
    ('LIC', 'LIC', 'Bills & Utilities', 'shield'),
    ('ACKO', 'Acko', 'Bills & Utilities', 'shield'),
    ('POLICYBAZAAR', 'PolicyBazaar', 'Bills & Utilities', 'shield'),
    ('HDFCERGO', 'HDFC Ergo', 'Bills & Utilities', 'shield'),
    ('ICICILOMBARD', 'ICICI Lombard', 'Bills & Utilities', 'shield'),
    ('STARHEALTH', 'Star Health', 'Bills & Utilities', 'shield'),
    ('ZERODHA', 'Zerodha', 'Investments', 'show_chart'),
    ('GROWW', 'Groww', 'Investments', 'trending_up'),
    ('KUVERA', 'Kuvera', 'Investments', 'trending_up'),
    ('COIN', 'Zerodha Coin', 'Investments', 'monetization_on'),
    ('NPSTRUST', 'NPS', 'Investments', 'account_balance'),
    ('INDIANCLEARINGCORP', 'Mutual fund SIP', 'Investments', 'currency_rupee'),
    ('BSESTARMF', 'Mutual fund SIP', 'Investments', 'currency_rupee'),
    ('CRED', 'CRED', 'Credit Card Payment', 'credit_card'),
    ('CLUBAXISB', 'CRED', 'Credit Card Payment', 'credit_card'),
    ('CREDCLUB', 'CRED', 'Credit Card Payment', 'credit_card'),
    ('DREAMPLUG', 'CRED', 'Credit Card Payment', 'credit_card'),
    ('CHEQ', 'Cheq', 'Credit Card Payment', 'credit_card'),
    ('EXCCHDFCBANK', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('EXCC', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('AMEXCC', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('AMEXCCHDFCBANK', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('AEBC', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('UPICC', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('BPPY', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('CCPAY', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('PAYTMCC', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('CREDITCARDPAYMENT', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('CREDITCARD', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('CCPAYMENT', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('CCPMT', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
]

# (keyword, category_name, icon, sort_order)
# ATM/CASHWDL/ATMWDL intentionally omitted so cash withdrawals ask the user instead of auto-filing.
CANONICAL_KEYWORDS: list[tuple[str, str, str, int]] = [
    ('RESTAURANT', 'Eating Out', 'restaurant', 40),
    ('CAFE', 'Eating Out', 'local_cafe', 50),
    ('BAKERY', 'Eating Out', 'bakery_dining', 60),
    ('FOODS', 'Eating Out', 'fastfood', 70),
    ('KITCHEN', 'Eating Out', 'kitchen', 80),
    ('DHABA', 'Eating Out', 'restaurant', 90),
    ('BIRYANI', 'Eating Out', 'lunch_dining', 100),
    ('SUPERMARKET', 'Groceries', 'storefront', 110),
    ('HYPERMARKET', 'Groceries', 'storefront', 120),
    ('SUPERMART', 'Groceries', 'storefront', 130),
    ('KIRANA', 'Groceries', 'storefront', 140),
    ('MART', 'Groceries', 'storefront', 150),
    ('FRESH', 'Groceries', 'shopping_basket', 160),
    ('DAIRY', 'Groceries', 'egg', 170),
    ('VEGETABLE', 'Groceries', 'nutrition', 180),
    ('PETROL', 'Fuel', 'local_gas_station', 190),
    ('FUEL', 'Fuel', 'local_gas_station', 200),
    ('FILLING', 'Fuel', 'local_gas_station', 210),
    ('PHARMA', 'Bills & Utilities', 'medication', 220),
    ('MEDICAL', 'Bills & Utilities', 'medical_services', 230),
    ('CHEMIST', 'Bills & Utilities', 'medication', 240),
    ('HOSPITAL', 'Bills & Utilities', 'local_hospital', 250),
    ('CLINIC', 'Bills & Utilities', 'health_and_safety', 260),
    ('DIAGNOSTIC', 'Bills & Utilities', 'biotechnology', 270),
    ('DENTAL', 'Bills & Utilities', 'dentistry', 280),
    ('LAB', 'Bills & Utilities', 'science', 290),
    ('SALON', 'Shopping', 'content_cut', 300),
    ('SPA', 'Shopping', 'spa', 310),
    ('SCHOOL', 'Kids', 'school', 320),
    ('COLLEGE', 'Kids', 'school', 330),
    ('ACADEMY', 'Kids', 'school', 340),
    ('TUITION', 'Kids', 'menu_book', 350),
    ('ELECTRICITY', 'Bills & Utilities', 'bolt', 360),
    ('BROADBAND', 'Bills & Utilities', 'router', 370),
    ('RECHARGE', 'Bills & Utilities', 'phone_android', 380),
    ('WATER', 'Bills & Utilities', 'water_drop', 390),
    ('GAS', 'Bills & Utilities', 'propane_tank', 400),
    ('DTH', 'Bills & Utilities', 'tv', 410),
    ('SUBSCRIPTION', 'Subscriptions', 'subscriptions', 415),
    ('MEMBERSHIP', 'Subscriptions', 'card_membership', 416),
    ('INSURANCE', 'Bills & Utilities', 'shield', 420),
    ('PREMIUM', 'Bills & Utilities', 'shield', 430),
    ('EMI', 'Bills & Utilities', 'account_balance', 440),
    ('LOAN', 'Bills & Utilities', 'account_balance', 450),
    ('NACH', 'Bills & Utilities', 'account_balance', 460),
    ('MAID', 'Househelp', 'cleaning_services', 465),
    ('COOK', 'Househelp', 'cleaning_services', 466),
    ('DRIVER', 'Househelp', 'cleaning_services', 467),
    ('HOUSEHELP', 'Househelp', 'cleaning_services', 468),
    ('CARWASH', 'Househelp', 'cleaning_services', 469),
    ('RENT', 'Bills & Utilities', 'home', 470),
    ('MAINTENANCE', 'Bills & Utilities', 'home_repair_service', 480),
    ('SOCIETY', 'Bills & Utilities', 'apartment', 490),
    ('HOTEL', 'Travel', 'hotel', 500),
    ('AIRLINE', 'Travel', 'flight', 510),
    ('AIRWAYS', 'Travel', 'flight', 520),
    ('TRAVEL', 'Travel', 'travel_explore', 530),
    ('RAILWAY', 'Travel', 'train', 540),
    ('CAB', 'Travel', 'local_taxi', 550),
    ('TAXI', 'Travel', 'local_taxi', 560),
    ('PARKING', 'Travel', 'local_parking', 570),
    ('TOLL', 'Travel', 'toll', 580),
    ('MUTUALFUND', 'Investments', 'show_chart', 590),
    ('SIP', 'Investments', 'trending_up', 600),
    ('SECURITIES', 'Investments', 'monitoring', 610),
    ('DONATION', 'Shopping', 'volunteer_activism', 620),
    ('TEMPLE', 'Shopping', 'temple_hindu', 630),
    ('TRUST', 'Shopping', 'handshake', 640),
    ('CHARGES', 'Bills & Utilities', 'request_quote', 650),
    ('FEE', 'Bills & Utilities', 'request_quote', 660),
    ('GST', 'Bills & Utilities', 'percent', 670),
    ('PENALTY', 'Bills & Utilities', 'warning', 680),
    ('FASHION', 'Shopping', 'apparel', 690),
    ('APPAREL', 'Shopping', 'apparel', 700),
    ('ELECTRONICS', 'Shopping', 'devices', 710),
    ('STORE', 'Shopping', 'store', 720),
    ('RETAIL', 'Shopping', 'shopping_bag', 730),
    ('JEWELLER', 'Shopping', 'diamond', 740),
    ('MOVIE', 'Shopping', 'movie', 750),
    ('CINEMA', 'Shopping', 'theaters', 760),
    ('GAMING', 'Shopping', 'sports_esports', 770),
]

# In-memory fast caches populated from database
_BRAND_CACHE: dict[str, tuple[str, str, str]] = {}
_BRAND_TOKENS_CACHE: list[str] = []
_KEYWORD_CACHE: list[tuple[str, str, str]] = []
_CATEGORY_CACHE: dict[str, dict[str, Any]] = {}
_CATEGORY_TEMPLATES: list[tuple[str, str, str, int]] = []
_CACHE_INITIALIZED: bool = False


def ensure_seed_knowledge(force: bool = False) -> None:
    """Ensure database has canonical seed records if tables are empty (e.g. during isolated tests)."""
    if _CACHE_INITIALIZED and not force:
        return
    from .models import BrandKnowledge, CategoryTemplate, KeywordKnowledge

    try:
        need_cats = not CategoryTemplate.objects.exists()
        need_brands = not BrandKnowledge.objects.filter(merchant_key='SWIGGY').exists()
        need_kws = not KeywordKnowledge.objects.exists()

        if need_cats or need_brands or need_kws:
            if need_cats:
                CategoryTemplate.objects.bulk_create([
                    CategoryTemplate(name=n, kind=k, icon=i, hue=h, sort_order=s)
                    for n, k, i, h, s in CANONICAL_CATEGORIES
                ], ignore_conflicts=True)

            if need_brands:
                BrandKnowledge.objects.bulk_create([
                    BrandKnowledge(
                        merchant_key=k,
                        display_name=d,
                        category_name=c,
                        icon=i,
                        source='SEED',
                        confidence=1.0,
                    )
                    for k, d, c, i in CANONICAL_BRANDS
                ], ignore_conflicts=True)

            if need_kws:
                KeywordKnowledge.objects.bulk_create([
                    KeywordKnowledge(keyword=kw, category_name=cat, icon=ic, sort_order=so)
                    for kw, cat, ic, so in CANONICAL_KEYWORDS
                ], ignore_conflicts=True)

            invalidate_caches()
    except Exception as exc:
        logger.debug("ensure_seed_knowledge skipped: %s", exc)


def load_knowledge_cache(force: bool = False) -> None:
    """Load all brand knowledge, keywords, and category templates into memory for zero-latency lookups."""
    global _BRAND_CACHE, _BRAND_TOKENS_CACHE, _KEYWORD_CACHE
    global _CATEGORY_CACHE, _CATEGORY_TEMPLATES, _CACHE_INITIALIZED

    if _CACHE_INITIALIZED and not force:
        return

    from .models import BrandKnowledge, CategoryTemplate, KeywordKnowledge

    ensure_seed_knowledge(force=force)

    try:
        # 1. Load CategoryTemplate
        cat_templates: list[tuple[str, str, str, int]] = []
        cat_map: dict[str, dict[str, Any]] = {}
        for c in CategoryTemplate.objects.all().order_by('sort_order', 'id'):
            cat_templates.append((c.name, c.kind, c.icon, c.hue))
            cat_map[c.name] = {
                'kind': c.kind,
                'icon': c.icon,
                'hue': c.hue,
                'sort_order': c.sort_order,
            }
        _CATEGORY_TEMPLATES = cat_templates
        _CATEGORY_CACHE = cat_map

        # 2. Load BrandKnowledge
        brand_cache: dict[str, tuple[str, str, str]] = {}
        for r in BrandKnowledge.objects.all():
            brand_cache[r.merchant_key] = (r.display_name, r.category_name, r.icon)
        _BRAND_CACHE = brand_cache
        _BRAND_TOKENS_CACHE = sorted(brand_cache.keys(), key=len, reverse=True)

        # 3. Load KeywordKnowledge
        keyword_rules: list[tuple[str, str, str]] = []
        for kw in KeywordKnowledge.objects.all().order_by('sort_order', 'id'):
            keyword_rules.append((kw.keyword, kw.category_name, kw.icon))
        _KEYWORD_CACHE = keyword_rules

        _CACHE_INITIALIZED = True
    except Exception as exc:
        logger.debug("Failed to load knowledge tables from DB (migrations may be pending): %s", exc)


def invalidate_caches() -> None:
    """Clear memory caches so next lookup refreshes from the database."""
    global _CACHE_INITIALIZED
    _CACHE_INITIALIZED = False


def get_category_templates() -> list[tuple[str, str, str, int]]:
    """Return system-level default category specifications from CategoryTemplate table."""
    load_knowledge_cache()
    return list(_CATEGORY_TEMPLATES)


def get_category_icon(category_name: str) -> str:
    """Return default Material Symbols icon for a category from CategoryTemplate table."""
    load_knowledge_cache()
    info = _CATEGORY_CACHE.get(category_name)
    if info and info.get('icon'):
        return info['icon']
    return 'category'


def get_category_hue(category_name: str) -> int:
    """Return default color hue (0-360) for a category from CategoryTemplate table."""
    load_knowledge_cache()
    info = _CATEGORY_CACHE.get(category_name)
    if info and 'hue' in info:
        return info['hue']
    return 230


def lookup_brand(merchant_key: str) -> tuple[str, str, str] | None:
    """Find brand info (display_name, category_name, icon) for a given normalized merchant key."""
    if not merchant_key:
        return None
    load_knowledge_cache()
    return _BRAND_CACHE.get(merchant_key)


def get_brand_tokens() -> list[str]:
    """Return all known brand tokens sorted longest-first for substring matching."""
    load_knowledge_cache()
    return _BRAND_TOKENS_CACHE


def get_keyword_rules() -> list[tuple[str, str, str]]:
    """Return all keyword rules ordered by sort_order: (keyword, category_name, icon)."""
    load_knowledge_cache()
    return _KEYWORD_CACHE


def record_ai_brand(
    merchant_key: str,
    display_name: str,
    category_name: str,
    icon: str | None = None,
    confidence: float = 1.0,
    source: str = 'AI',
) -> BrandKnowledge | None:
    """Expand the database knowledge base when AI categorizes a merchant or a user teaches a mapping."""
    if not merchant_key or not category_name:
        return None

    clean_key = re.sub(r'[^A-Z0-9]', '', merchant_key.upper())[:60]
    if not clean_key or len(clean_key) < 3:
        return None

    from .models import BrandKnowledge

    target_icon = icon or get_category_icon(category_name)
    clean_display = (display_name or clean_key).strip()
    if clean_display.isupper() or clean_display.islower():
        clean_display = clean_display.title()
    clean_source = 'USER' if source == 'USER' else 'AI'
    clean_confidence = 1.0 if clean_source == 'USER' else max(0.0, min(1.0, float(confidence)))

    try:
        obj, created = BrandKnowledge.objects.get_or_create(
            merchant_key=clean_key,
            defaults={
                'display_name': clean_display[:120],
                'category_name': category_name[:60],
                'icon': target_icon[:40],
                'source': clean_source,
                'confidence': clean_confidence,
                'hits': 1,
            },
        )
        if not created:
            if clean_source == 'USER' and obj.source != 'SEED':
                obj.display_name = clean_display[:120]
                obj.category_name = category_name[:60]
                obj.icon = target_icon[:40]
                obj.source = 'USER'
                obj.confidence = 1.0
                obj.hits = obj.hits + 1
                obj.save(update_fields=[
                    'display_name', 'category_name', 'icon', 'source', 'confidence', 'hits', 'updated_at',
                ])
            else:
                BrandKnowledge.objects.filter(pk=obj.pk).update(hits=obj.hits + 1)

        # Update in-memory caches dynamically
        _BRAND_CACHE[clean_key] = (obj.display_name, obj.category_name, obj.icon)
        if clean_key not in _BRAND_TOKENS_CACHE:
            _BRAND_TOKENS_CACHE.append(clean_key)
            _BRAND_TOKENS_CACHE.sort(key=len, reverse=True)

        return obj
    except Exception as exc:
        logger.warning("Could not record AI-discovered brand knowledge for %s: %s", clean_key, exc)
        return None


def record_user_brand(
    merchant_key: str,
    display_name: str,
    category_name: str,
    icon: str | None = None,
) -> BrandKnowledge | None:
    """Persist a user-confirmed merchant brand mapping without overriding global SEED entries."""
    return record_ai_brand(
        merchant_key=merchant_key,
        display_name=display_name,
        category_name=category_name,
        icon=icon,
        confidence=1.0,
        source='USER',
    )


class _CategoryDefaultIconsProxy(dict):
    """Dynamic dictionary proxy that retrieves icons directly from CategoryTemplate in database."""

    def __getitem__(self, key: str) -> str:
        return get_category_icon(key)

    def get(self, key: str, default: str = 'category') -> str:  # type: ignore[override]
        icon = get_category_icon(key)
        return icon if icon != 'category' else default

    def __contains__(self, key: object) -> bool:
        load_knowledge_cache()
        return key in _CATEGORY_CACHE


# Dynamic dictionary proxy so legacy code referencing CATEGORY_DEFAULT_ICONS pulls directly from DB
CATEGORY_DEFAULT_ICONS = _CategoryDefaultIconsProxy()
