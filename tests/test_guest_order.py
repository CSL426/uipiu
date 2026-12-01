import json
import re

import httpx
import pytest

from app.nidin import (
    NidinClient,
    _extract_product_image_urls,
    build_group_buy_cart_payload,
    extract_group_buy_target,
    _normalize_store_delivery_summary,
    normalize_menu_from_api,
)
from app.parser import parse_order_lines, parse_order_text
from tests.fixtures import GROUP_BUY_BRIEF, RAW_GROUP_MENU


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_extract_group_buy_target_from_gb_urls():
    target = extract_group_buy_target("https://order.nidin.shop/gb/menu/1717/TESTCODE01")
    assert target.store_id == "1717"
    assert target.group_buy_code == "TESTCODE01"

    login_target = extract_group_buy_target("https://order.nidin.shop/gb/login/1717/TESTCODE01")
    assert login_target.store_id == "1717"
    assert login_target.group_buy_code == "TESTCODE01"


def test_build_group_buy_cart_payload_from_parsed_order():
    menu = normalize_menu_from_api(RAW_GROUP_MENU, "1717")
    parsed = parse_order_text("+2 中●阿薩姆紅茶 正常冰 正常甜", menu)

    payload = build_group_buy_cart_payload(
        group_buy_code="TESTCODE01",
        group_buy_brief=GROUP_BUY_BRIEF["group_buy_brief"],
        menu_payload=RAW_GROUP_MENU,
        parsed_order=parsed,
    )

    assert payload["group_buy_code"] == "TESTCODE01"
    assert payload["brand_id"] == 43
    assert payload["menu_id"] == 2358673
    assert payload["store_id"] == 1717
    assert payload["menu_ver_stamp"] == 672773986
    assert payload["total_money"] == 70

    products = json.loads(payload["products"])
    assert products["items"][0]["product_id"] == 1950362347
    assert products["items"][0]["amount"] == 2
    assert products["items"][0]["combine_id"] == 837481216
    assert products["items"][0]["adjusts"] == [
        {"adjust_id": 1950362842, "options": [{"option_id": 1950362926, "amount": 1}]},
        {"adjust_id": 1950362845, "options": [{"option_id": 1950362968, "amount": 1}]},
    ]


def test_build_group_buy_cart_payload_from_multiple_items_with_toppings():
    menu = normalize_menu_from_api(RAW_GROUP_MENU, "1717")
    parsed_orders = parse_order_lines(
        "+1 中●阿薩姆紅茶 正常冰 正常甜 珍珠\n+2 中●奶茶 正常冰 半糖",
        menu,
    )

    payload = build_group_buy_cart_payload(
        group_buy_code="TESTCODE01",
        group_buy_brief=GROUP_BUY_BRIEF["group_buy_brief"],
        menu_payload=RAW_GROUP_MENU,
        parsed_orders=parsed_orders,
    )

    assert payload["total_money"] == 145

    products = json.loads(payload["products"])
    assert len(products["items"]) == 2
    assert products["items"][0]["product_id"] == 1950362347
    assert products["items"][0]["amount"] == 1
    assert products["items"][0]["adjusts"] == [
        {"adjust_id": 1950362842, "options": [{"option_id": 1950362926, "amount": 1}]},
        {"adjust_id": 1950362845, "options": [{"option_id": 1950362968, "amount": 1}]},
        {"adjust_id": 1950362863, "options": [{"option_id": 1950363133, "amount": 1}]},
    ]
    assert products["items"][1]["product_id"] == 1950362390
    assert products["items"][1]["amount"] == 2
    assert products["items"][1]["combine_id"] == 837481217
    assert products["items"][1]["adjusts"] == [
        {"adjust_id": 1950362842, "options": [{"option_id": 1950362926, "amount": 1}]},
        {"adjust_id": 1950362845, "options": [{"option_id": 1950362950, "amount": 1}]},
    ]


def test_parse_order_text_supports_item_aliases_derived_from_live_menu_names():
    menu = normalize_menu_from_api(RAW_GROUP_MENU, "1717")

    parsed = parse_order_text("+1 阿薩姆紅茶 正常冰 正常甜 珍珠", menu)

    assert parsed.item.name == "中●阿薩姆紅茶"


def test_parse_order_text_rejects_ambiguous_item_keyword():
    menu = normalize_menu_from_api(RAW_GROUP_MENU, "1717")

    with pytest.raises(ValueError, match="Ambiguous item"):
        parse_order_text("+1 奶茶 正常冰 半糖", menu)


def test_normalize_menu_from_api_includes_item_categories():
    menu = normalize_menu_from_api(RAW_GROUP_MENU, "1717")

    assert [category.name for category in menu.categories] == ["找好茶", "找奶茶"]
    assert menu.items[0].category_name == "找好茶"
    assert menu.items[1].category_name == "找奶茶"
    assert menu.items[2].category_name == "找奶茶"


def test_normalize_menu_from_api_includes_product_images():
    menu = normalize_menu_from_api(
        RAW_GROUP_MENU,
        "1717",
        product_image_urls={
            "1950362347": "https://cdn-order-v3.nidin.shop/product/images/red-tea.png",
        },
    )

    assert menu.items[0].image_url == "https://cdn-order-v3.nidin.shop/product/images/red-tea.png"
    assert menu.items[1].image_url is None


def test_extract_product_image_urls_prefers_large_sub_image():
    payload = {
        "product_list": {
            "123": {
                "main_image": {
                    "url": "https://cdn-order-v3.nidin.shop/product/images/main-small.png",
                },
                "sub_image_list": [
                    {
                        "url": "https://cdn-order-v3.nidin.shop/product/images/sub-large.png",
                    }
                ],
            }
        }
    }

    image_urls = _extract_product_image_urls(payload)

    assert image_urls["123"] == "https://cdn-order-v3.nidin.shop/product/images/sub-large.png"


def test_normalize_store_delivery_summary_tolerates_null_strings():
    summary = _normalize_store_delivery_summary(
        {
            "name": "南港昆陽店",
            "order_status_reason": None,
            "delivery_way_description": None,
            "delivery_info": [{"order_min_price": 300}],
        },
        "14224",
    )

    assert summary.store_id == "14224"
    assert summary.store_name == "南港昆陽店"
    assert summary.delivery_minimum == 300
    assert summary.delivery_description == ""
    assert summary.order_status_reason == ""


def test_normalize_menu_from_api_uses_combine_price_when_product_price_is_zero():
    payload = {
        "product_list_json": {
            "schema": {
                "product_id": 0,
                "name": 1,
                "price": 2,
                "type": 3,
                "is_enable": 4,
                "is_visible": 5,
                "adjust_list": 6,
                "combine_list": 7,
            },
            "data": {
                "drink_1": [1001, "極品紅茶", 0, 1, True, True, [], [9001]],
            },
        },
        "adjust_list_json": {
            "schema": {
                "product_id": 0,
                "name": 1,
                "min_limit": 2,
                "max_limit": 3,
            },
            "data": {},
        },
        "option_list_json": {
            "schema": {
                "product_id": 0,
                "name": 1,
                "price": 2,
                "adjust_id": 3,
            },
            "data": {},
        },
        "combine_list_json": {
            "schema": {
                "combine_id": 0,
                "name": 1,
                "price": 2,
                "price_type": 3,
                "is_common": 4,
                "edge_list": 5,
                "common_list": 6,
            },
            "data": {
                "9001": [
                    9001,
                    "北A",
                    None,
                    3,
                    False,
                    {"1001": [1001, 1, 40, 3, 1]},
                    [],
                ]
            },
        },
    }

    menu = normalize_menu_from_api(payload, "14224")

    assert menu.items[0].name == "極品紅茶"
    assert menu.items[0].price == 40


def test_normalize_menu_from_api_prefers_submitted_combine_regional_price():
    """Nidin 用送單的那個價格組合驗總金額；底價 35、北區組合 40 時要算 40。"""
    payload = {
        "product_list_json": {
            "schema": {"product_id": 0, "name": 1, "price": 2, "type": 3, "is_enable": 4,
                       "is_visible": 5, "adjust_list": 6, "combine_list": 7},
            "data": {"drink_1": [1001, "青茶", 35, 1, True, True, [], [9001, 9002]],
                     "drink_2": [1002, "可可", 85, 1, True, True, [], [9003]]},
        },
        "adjust_list_json": {"schema": {"product_id": 0, "name": 1, "min_limit": 2, "max_limit": 3},
                             "data": {}},
        "option_list_json": {"schema": {"product_id": 0, "name": 1, "price": 2, "adjust_id": 3},
                             "data": {}},
        "combine_list_json": {
            "schema": {"combine_id": 0, "name": 1, "price": 2, "price_type": 3, "is_common": 4,
                       "edge_list": 5, "common_list": 6},
            "data": {
                "9001": [9001, "北區冰", None, 3, False, {"1001": [1001, 1, 40, 3, 1]}, []],
                "9002": [9002, "北區熱", None, 3, False, {"1001": [1001, 1, 45, 3, 1]}, []],
                "9003": [9003, "一般", None, 3, False, {"1002": [1002, 1, None, 3, 1]}, []],
            },
        },
    }

    prices = {item.name: item.price for item in normalize_menu_from_api(payload, "19092").items}

    assert prices == {"青茶": 40, "可可": 85}


@pytest.mark.anyio
async def test_order_guest_once_calls_nidin_sequence():
    seen: list[tuple[str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        payload = json.loads(request.content.decode()) if request.content else None

        if path.endswith("/groupBuy/TESTCODE01/brief"):
            seen.append(("brief", None))
            return httpx.Response(200, json=GROUP_BUY_BRIEF)

        if path.endswith("/store/1717/onShelfMenu"):
            seen.append(("menu", None))
            return httpx.Response(200, json=RAW_GROUP_MENU)

        if path.endswith("/user/registerGuest"):
            seen.append(("register", payload))
            return httpx.Response(
                200,
                json={
                    "token": "register-token",
                    "user_id": 9000001,
                    "guest_id": 5000001,
                    "account": "guest-account",
                    "password": "guest-password",
                    "nickname": "Codex測試",
                },
            )

        if path.endswith("/user/loginWebGuest"):
            seen.append(("login", payload))
            return httpx.Response(
                200,
                json={
                    "token": "login-token",
                    "user_id": 9000001,
                    "guest_id": 5000001,
                    "nickname": "Codex測試",
                },
            )

        if path.endswith("/carts/subItem"):
            seen.append(("cart", payload))
            assert request.headers["mc-api-token"] == "login-token"
            assert request.headers["mc-api-user"] == "9000001"
            return httpx.Response(
                200,
                json={
                    "order_id": 300000001,
                    "order_sn": "M0300000001",
                    "sharing_code": "TESTCODE01",
                },
            )

        if path.endswith("/order/productCouponFlow"):
            seen.append(("submit", payload))
            assert request.headers["mc-api-token"] == "login-token"
            assert request.headers["mc-api-user"] == "9000001"
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "message": "Order success!",
                    "order_id": 300000001,
                    "order_status": 31,
                },
            )

        raise AssertionError(f"Unexpected request path: {path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://loctw-service-api.nidin.shop/shopper/v2") as client:
        nidin_client = NidinClient(client=client, base_url="https://loctw-service-api.nidin.shop/shopper/v2")
        receipt = await nidin_client.order_guest_once(
            group_buy_url="https://order.nidin.shop/gb/menu/1717/TESTCODE01",
            guest_name="Codex測試",
            guest_phone="0987654321",
            order_text="+1 中●阿薩姆紅茶 正常冰 正常甜 珍珠\n+2 中●奶茶 正常冰 半糖",
        )

    assert [step for step, _ in seen] == ["menu", "brief", "register", "login", "cart", "submit"]
    assert receipt.order_id == 300000001
    assert receipt.order_status == 31
    assert receipt.store_id == "1717"
    assert receipt.group_buy_code == "TESTCODE01"
    assert receipt.total_money == 145


@pytest.mark.anyio
@pytest.mark.parametrize(("given", "expected"), [("", None), ("+886 912-345-678", "0912345678")])
async def test_register_guest_sends_a_phone_only_when_the_orderer_gave_one(given, expected):
    # 以前沒填就亂數產生一支 09 號碼，團長會在 Nidin 上看到陌生人的電話；官網沒填時也不帶
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "token": "register-token",
                "user_id": 9000001,
                "guest_id": 5000001,
                "account": "guest-account",
                "password": "guest-password",
                "nickname": "Codex測試",
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://loctw-service-api.nidin.shop/shopper/v2") as client:
        nidin_client = NidinClient(client=client, base_url="https://loctw-service-api.nidin.shop/shopper/v2")
        registration = await nidin_client.register_guest(
            guest_name="Codex測試",
            guest_phone=given,
            device_id="NIDINShopperWeb_test123456",
        )

    assert registration["account"] == "guest-account"
    assert seen.get("phone") == expected


def test_not_sent_message_includes_platform_reason():
    import httpx

    from app.routers.live_orders import _not_sent_message

    request = httpx.Request("POST", "https://nidin.example/order")
    with_reason = httpx.HTTPStatusError(
        "bad", request=request,
        response=httpx.Response(400, json={"status": 400, "message": "總付款金額不正確!"}, request=request),
    )
    no_json = httpx.HTTPStatusError(
        "bad", request=request, response=httpx.Response(400, text="<html>", request=request)
    )

    assert _not_sent_message(with_reason, "Nidin") == (
        502, "Nidin 回傳錯誤（HTTP 400：總付款金額不正確!），這筆沒有送出。"
    )
    assert _not_sent_message(no_json, "Nidin") == (502, "Nidin 回傳錯誤（HTTP 400），這筆沒有送出。")


# 得正內湖江南計劃的實際門檻表（只取外送列），Nidin 對 2957 公尺的團顯示門檻 600
TIERED_DELIVERY_INFO = [
    {"delivery_type": 1, "order_min_price": 0, "order_min_distance_m": 0},
    *({"delivery_type": 3, "order_min_price": price, "order_min_distance_m": dist} for price, dist in [
        (400, 0), (400, 1999), (500, 2499), (600, 2999), (800, 3499), (1000, 3999),
        (1500, 4999), (2000, 5999), (2500, 6999), (3000, 7999), (4000, 9999), (5000, 10000),
    ]),
]


@pytest.mark.parametrize(
    ("distance_m", "expected"),
    [(2957, 600), (1500, 400), (1999, 400), (2050, 500), (3050, 800), (11000, 5000)],
)
def test_delivery_minimum_follows_nidin_distance_tiers(distance_m, expected):
    from app.nidin.normalizer import delivery_minimum_for_distance

    assert delivery_minimum_for_distance(TIERED_DELIVERY_INFO, distance_m) == expected


def test_delivery_minimum_without_tiers_is_left_to_the_store_default():
    from app.nidin.normalizer import delivery_minimum_for_distance

    single = [{"delivery_type": 3, "order_min_price": 300, "order_min_distance_m": 0}]
    assert delivery_minimum_for_distance(single, 2957) is None
    assert delivery_minimum_for_distance(TIERED_DELIVERY_INFO, None) is None
