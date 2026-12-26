"""Tests for the MCP server tools.

The tools are exercised directly with a mocked RohlikAPI client, so no network
access or credentials are required.
"""

import json
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from fastmcp import Client
from rohlik_api import (
    APIRequestFailedError,
    Cart,
    CartItem,
    DeliverySlot,
    DeliveryTracking,
    NextDelivery,
    OrderItem,
    ProductCard,
    ProductComposition,
    SessionExpiredError,
    UpcomingOrder,
)

from rohlik_mcp import server


@pytest.fixture(autouse=True)
def clean_config(monkeypatch):
    """Read the shop settings from a clean environment, not the developer's shell."""
    monkeypatch.delenv("ROHLIK_SITE", raising=False)
    monkeypatch.delenv("ROHLIK_BASE_URL", raising=False)
    monkeypatch.delenv("ROHLIK_INCLUDE_IMAGES", raising=False)
    server.get_config.cache_clear()
    yield
    server.get_config.cache_clear()


@pytest.fixture
def mock_client(monkeypatch):
    """Patch server.get_client to return a fully mocked RohlikAPI client."""
    client = MagicMock()
    client.products = MagicMock()
    client.cart = MagicMock()
    client.recipes = MagicMock()
    client.orders = MagicMock()
    client.delivery = MagicMock()
    client.account = MagicMock()

    async def _get_client():
        return client

    monkeypatch.setattr(server, "get_client", _get_client)
    return client


class TestSerialize:
    def test_datetimes_become_iso_strings_at_any_depth(self):
        when = datetime(2026, 11, 24, 13, 0, tzinfo=timezone(timedelta(hours=1)))
        order = UpcomingOrder(
            id=1,
            slot_id=None,
            slot_type=None,
            slot_since=when,
            slot_till=None,
            order_time=None,
            items_count=None,
            items_total_quantity=None,
            total_price=None,
            currency=None,
        )
        result = server._serialize({"orders": [order], "at": (when,)})

        assert result["orders"][0]["slot_since"] == "2026-11-24T13:00:00+01:00"
        assert result["at"] == ["2026-11-24T13:00:00+01:00"]
        json.dumps(result)

    def test_dataclass_to_dict(self):
        item = CartItem(id="1", cart_item_id="f1", name="Milk", quantity=2, price=20.0)
        assert server._serialize(item) == {
            "id": "1",
            "cart_item_id": "f1",
            "name": "Milk",
            "quantity": 2,
            "price": 20.0,
            "category_name": "",
            "brand": "",
            "currency": "",
            "image": None,
        }

    def test_images_can_be_left_out_at_any_depth(self):
        item = CartItem("1", "f1", "Milk", 1, 10.0, image="https://cdn.rohlik.cz/m.jpg")
        cart = Cart(total_price=10.0, total_items=1, can_make_order=True, products=[item])

        result = server._serialize({"cart": cart}, images=False)

        assert "image" not in result["cart"]["products"][0]
        assert result["cart"]["products"][0]["name"] == "Milk"
        # Raw payloads are the shop's own and pass through untouched.
        assert server._serialize({"image": "x"}, images=False) == {"image": "x"}

    def test_images_follow_the_server_setting(self, monkeypatch):
        item = CartItem("1", "f1", "Milk", 1, 10.0, image="https://cdn.rohlik.cz/m.jpg")
        assert server._serialize(item)["image"] == "https://cdn.rohlik.cz/m.jpg"

        monkeypatch.setenv("ROHLIK_INCLUDE_IMAGES", "false")
        server.get_config.cache_clear()

        assert "image" not in server._serialize(item)

    def test_list_of_dataclasses(self):
        items = [CartItem("1", "f1", "Milk", 1, 10.0)]
        result = server._serialize(items)
        assert isinstance(result, list)
        assert result[0]["name"] == "Milk"

    def test_passthrough(self):
        assert server._serialize({"a": 1}) == {"a": 1}
        assert server._serialize(None) is None


class TestProductTools:
    async def test_get_product_composition_bulk(self, mock_client):
        comp = ProductComposition(product_id=1, ingredients="milk")
        mock_client.products.get_composition = AsyncMock(side_effect=[comp, None])
        result = await server.get_product_composition([1, 2])
        assert result["1"]["product_id"] == 1
        assert result["1"]["ingredients"] == "milk"
        assert result["2"] is None

    async def test_get_product_detail_bulk_trims_noise(self, mock_client):
        mock_client.products.get_detail = AsyncMock(
            return_value={
                "id": 123,
                "name": "Milk",
                "images": ["/images/grocery/products/123/a.jpg", "b"],
                "badges": ["x"],
            }
        )
        result = await server.get_product_detail([123])
        assert result == {
            "123": {
                "id": 123,
                "name": "Milk",
                "image": "https://cdn.rohlik.cz/images/grocery/products/123/a.jpg",
            }
        }
        mock_client.products.get_detail.assert_awaited_once_with(123)

    async def test_get_product_detail_image_uses_the_shops_cdn(self, mock_client, monkeypatch):
        monkeypatch.setattr(server, "get_http_headers", lambda: {"x-rohlik-site": "at"})
        mock_client.products.get_detail = AsyncMock(
            return_value={"id": 1, "imgPath": "/images/grocery/products/1/1.jpg"}
        )
        result = await server.get_product_detail([1])
        assert result["1"]["image"] == "https://cdn.gurkerl.at/images/grocery/products/1/1.jpg"
        assert "imgPath" not in result["1"]

    async def test_get_product_detail_image_follows_a_pinned_url(self, mock_client, monkeypatch):
        """Same host as the library gives the typed models, so tools agree."""
        monkeypatch.setenv("ROHLIK_BASE_URL", "https://www.proxy.test")
        server.get_config.cache_clear()
        mock_client.products.get_detail = AsyncMock(return_value={"id": 1, "imgPath": "/a.jpg"})

        result = await server.get_product_detail([1])

        assert result["1"]["image"] == "https://cdn.proxy.test/a.jpg"

    async def test_get_product_detail_without_images(self, mock_client, monkeypatch):
        monkeypatch.setenv("ROHLIK_INCLUDE_IMAGES", "false")
        server.get_config.cache_clear()
        mock_client.products.get_detail = AsyncMock(
            return_value={"id": 1, "name": "Milk", "images": ["/a.jpg"]}
        )
        assert await server.get_product_detail([1]) == {"1": {"id": 1, "name": "Milk"}}

    async def test_get_product_detail_without_a_picture(self, mock_client):
        mock_client.products.get_detail = AsyncMock(return_value={"id": 1, "images": []})
        assert (await server.get_product_detail([1]))["1"]["image"] is None

    async def test_get_product_detail_missing_is_null(self, mock_client):
        mock_client.products.get_detail = AsyncMock(return_value=None)
        result = await server.get_product_detail([999])
        assert result == {"999": None}

    async def test_get_product_categories_bulk(self, mock_client):
        mock_client.products.get_categories = AsyncMock(return_value=[{"id": 1, "name": "Dairy"}])
        result = await server.get_product_categories([123])
        assert result == {"123": [{"id": 1, "name": "Dairy"}]}
        mock_client.products.get_categories.assert_awaited_once_with(123)

    async def test_bulk_empty_ids_returns_empty_map(self, mock_client):
        mock_client.products.get_categories = AsyncMock()
        result = await server.get_product_categories([])
        assert result == {}
        mock_client.products.get_categories.assert_not_awaited()

    async def test_bulk_deduplicates_ids(self, mock_client):
        mock_client.products.get_categories = AsyncMock(return_value=[{"id": 1}])
        result = await server.get_product_categories([7, 7, 7])
        assert result == {"7": [{"id": 1}]}
        mock_client.products.get_categories.assert_awaited_once_with(7)

    async def test_get_product_cards_empty_skips_api(self, mock_client):
        mock_client.products.get_cards = AsyncMock()
        result = await server.get_product_cards([])
        assert result == []
        mock_client.products.get_cards.assert_not_awaited()

    async def test_bulk_reraises_unexpected_error(self, mock_client):
        mock_client.products.get_categories = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await server.get_product_categories([1])

    async def test_get_product_cards_serializes_models(self, mock_client):
        card = ProductCard(
            id=1,
            name="Milk",
            brand="Rohlik",
            amount="1 l",
            unit="l",
            price=27.9,
            original_price=34.9,
            unit_price=27.9,
            currency="CZK",
            on_sale=True,
        )
        mock_client.products.get_cards = AsyncMock(return_value=[card])
        result = await server.get_product_cards([1, 2])
        assert result[0]["id"] == 1
        assert result[0]["on_sale"] is True
        assert result[0]["price"] == 27.9
        mock_client.products.get_cards.assert_awaited_once_with([1, 2])

    async def test_get_weekly_sales(self, mock_client):
        card = ProductCard(
            id=5,
            name="Cheese",
            brand=None,
            amount="200 g",
            unit="ks",
            price=49.9,
            original_price=59.9,
            unit_price=249.5,
            currency="CZK",
            on_sale=True,
        )
        mock_client.products.get_week_sales = AsyncMock(return_value=[card])
        result = await server.get_weekly_sales(size=10)
        assert result[0]["name"] == "Cheese"
        mock_client.products.get_week_sales.assert_awaited_once_with(size=10)


def _card(pid, name="Milk"):
    return ProductCard(
        id=pid,
        name=name,
        brand=None,
        amount="1 l",
        unit="l",
        price=27.9,
        original_price=27.9,
        unit_price=27.9,
        currency="CZK",
        image=f"https://cdn.rohlik.cz/images/grocery/products/{pid}/{pid}.jpg",
    )


def _page(ids, ads=()):
    """A favourites-page response from the shop's HTTP client."""
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {
        "data": {
            "productIds": list(ids),
            "interactiveProductCardAds": [{"productId": pid} for pid in ads],
        }
    }
    return response


def _favourites(client, *pages):
    """Serve ``pages`` (responses or exceptions) in turn; cards echo their IDs."""
    client.products._http = MagicMock()
    client.products._http.get = AsyncMock(side_effect=list(pages))
    client.products.get_cards = AsyncMock(
        side_effect=lambda chunk, category_type: [_card(pid) for pid in chunk]
    )


class TestFavouriteProducts:
    async def test_returns_cards_and_total(self, mock_client):
        _favourites(mock_client, _page([3, 1, 2]))

        result = await server.get_favourite_products(limit=2)

        assert (result["total"], result["has_more"]) == (3, True)
        assert [p["id"] for p in result["products"]] == [3, 1]
        assert result["products"][0]["image"].endswith("/3/3.jpg")
        # Only the cards that are returned are fetched.
        mock_client.products.get_cards.assert_awaited_once_with([3, 1], category_type="favorite")

    async def test_stops_paging_once_limit_is_reached(self, mock_client):
        _favourites(mock_client, _page(range(1, 51)), _page(range(51, 101)))

        result = await server.get_favourite_products(limit=5)

        assert mock_client.products._http.get.await_count == 1
        assert "page=0" in mock_client.products._http.get.await_args.args[0]
        assert (result["total"], result["has_more"]) == (None, True)
        assert len(result["products"]) == 5

    async def test_large_lists_are_fetched_in_chunks(self, mock_client):
        _favourites(mock_client, _page(range(1, 51)), _page(range(51, 101)), _page(range(101, 121)))

        result = await server.get_favourite_products(limit=500)

        assert [len(c.args[0]) for c in mock_client.products.get_cards.await_args_list] == [
            50,
            50,
            20,
        ]
        assert (result["total"], result["has_more"]) == (120, False)
        assert len(result["products"]) == 120

    async def test_sponsored_and_duplicate_entries_are_left_out(self, mock_client):
        _favourites(mock_client, _page([1, 9, 2, 1], ads=[9]))

        result = await server.get_favourite_products()

        assert [p["id"] for p in result["products"]] == [1, 2]
        assert result["total"] == 2

    async def test_no_favourites(self, mock_client):
        _favourites(mock_client, _page([]))

        result = await server.get_favourite_products()

        assert result == {"total": 0, "has_more": False, "products": []}
        mock_client.products.get_cards.assert_not_awaited()

    async def test_a_later_page_failure_keeps_what_was_read(self, mock_client):
        _favourites(mock_client, _page(range(1, 51)), aiohttp.ClientError("reset"))

        result = await server.get_favourite_products(limit=100)

        assert (result["total"], result["has_more"]) == (None, True)
        assert len(result["products"]) == 50

    @pytest.mark.parametrize(
        "first_page",
        [aiohttp.ClientError("down"), json.JSONDecodeError("Expecting value", "<html>", 0)],
    )
    async def test_a_first_page_failure_is_an_error(self, mock_client, first_page):
        _favourites(mock_client, first_page)
        assert "error" in await server.get_favourite_products()

    async def test_falls_back_to_the_library_without_its_http_client(self, mock_client):
        del mock_client.products._http
        mock_client.products.get_favourite_ids = AsyncMock(return_value=[3, 1])
        mock_client.products.get_cards = AsyncMock(return_value=[_card(3)])

        result = await server.get_favourite_products(limit=1)

        assert (result["total"], result["has_more"]) == (2, True)

    async def test_card_failures_are_errors(self, mock_client):
        _favourites(mock_client, _page([1]))
        mock_client.products.get_cards = AsyncMock(return_value=None)
        assert "error" in await server.get_favourite_products()

        _favourites(mock_client, _page([1]))
        mock_client.products.get_cards = AsyncMock(
            side_effect=json.JSONDecodeError("Expecting value", "<html>", 0)
        )
        assert "unreadable" in (await server.get_favourite_products())["error"]

        _favourites(mock_client, APIRequestFailedError("relogin failed"))
        assert await server.get_favourite_products() == {"error": "relogin failed"}

    async def test_invalid_limit_makes_no_request(self, mock_client):
        _favourites(mock_client)
        assert "error" in await server.get_favourite_products(limit=0)
        mock_client.products._http.get.assert_not_awaited()


class TestCartTools:
    async def test_get_cart(self, mock_client):
        mock_client.cart.get_content = AsyncMock(
            return_value=Cart(total_price=99.9, total_items=1, can_make_order=True, products=[])
        )
        result = await server.get_cart()
        assert result["total_price"] == 99.9
        assert result["total_items"] == 1
        # No minimum reported, no items to take a currency from: the shop's.
        assert result["remaining_to_minimum"] is None
        assert result["currency"] == "CZK"

    @pytest.mark.parametrize(
        ("total", "minimum", "remaining"),
        [
            (512.3, 1000.0, 487.7),
            (1000.0, 1000.0, 0.0),
            (1500.0, 1000.0, 0.0),
            # An anonymous cart reports a minimum of 0: unknown, not "big enough".
            (5.0, 0.0, None),
            # Malformed amounts give "unknown" instead of crashing.
            (None, 1000.0, None),
            (500.0, "1000", None),
            (500.0, True, None),
            (float("nan"), 1000.0, None),
            (500.0, float("inf"), None),
        ],
    )
    async def test_get_cart_remaining_to_minimum(self, mock_client, total, minimum, remaining):
        mock_client.cart.get_content = AsyncMock(
            return_value=Cart(
                total_price=total,
                total_items=1,
                can_make_order=False,
                products=[],
                minimum_order_price=minimum,
                currency="EUR",
            )
        )
        result = await server.get_cart()
        assert result["remaining_to_minimum"] == remaining
        assert result["minimum_order_price"] == minimum
        assert result["currency"] == "EUR"

    async def test_malformed_cart_does_not_break_the_overview(self, mock_client):
        _stub_overview(
            mock_client,
            get_content=AsyncMock(
                return_value=Cart.from_api({"data": {"totalPrice": None, "minimalOrderPrice": 749}})
            ),
            get_info=AsyncMock(return_value={"d": 1}),
        )

        result = await server.get_account_overview()

        assert result["cart"]["remaining_to_minimum"] is None
        assert result["delivery"] == {"d": 1}

    async def test_add_to_cart_unexpected_read_back_failure_keeps_the_result(self, mock_client):
        """A non-JSON 200 raises ValueError, not RohlikAPIError; the add still happened."""
        mock_client.cart.add_items = AsyncMock(return_value=[123])
        mock_client.cart.get_content = AsyncMock(side_effect=ValueError("Expecting value"))

        result = await server.add_to_cart([{"product_id": 123}])

        assert result["added"] == [123]
        assert result["failed"] == []
        assert "still accurate" in result["cart"]["error"]

    async def test_add_to_cart_outage_does_not_claim_items_were_added(self, mock_client):
        """An outage can fail every add and the read-back; nothing may look added."""
        mock_client.cart.add_items = AsyncMock(return_value=[])
        mock_client.cart.get_content = AsyncMock(side_effect=APIRequestFailedError("timeout"))

        result = await server.add_to_cart([{"product_id": 123}])

        assert result["added"] == []
        assert result["failed"] == [123]
        assert "were added" not in result["cart"]["error"]
        assert "(timeout)" in result["cart"]["error"]

    async def test_get_cart_error(self, mock_client):
        mock_client.cart.get_content = AsyncMock(side_effect=APIRequestFailedError("nope"))
        assert await server.get_cart() == {"error": "nope"}

    async def test_add_to_cart_single(self, mock_client):
        mock_client.cart.add_items = AsyncMock(return_value=[123])
        mock_client.cart.get_content = AsyncMock(
            return_value=Cart(
                total_price=300.0,
                total_items=1,
                can_make_order=False,
                minimum_order_price=500.0,
                currency="CZK",
            )
        )
        result = await server.add_to_cart([{"product_id": 123, "quantity": 2}])
        assert result == {
            "added": [123],
            "failed": [],
            "cart": {
                "total_price": 300.0,
                "currency": "CZK",
                "minimum_order_price": 500.0,
                "remaining_to_minimum": 200.0,
            },
        }
        mock_client.cart.add_items.assert_awaited_once_with([{"product_id": 123, "quantity": 2}])

    async def test_add_to_cart_partial(self, mock_client):
        mock_client.cart.add_items = AsyncMock(return_value=[123])
        mock_client.cart.get_content = AsyncMock(side_effect=APIRequestFailedError("read back"))
        result = await server.add_to_cart([{"product_id": 123, "quantity": 2}, {"product_id": 456}])
        # A failed read-back does not hide what was added.
        assert result["added"] == [123]
        assert result["failed"] == [456]
        assert "(read back)" in result["cart"]["error"]
        mock_client.cart.add_items.assert_awaited_once_with(
            [{"product_id": 123, "quantity": 2}, {"product_id": 456, "quantity": 1}]
        )

    async def test_add_to_cart_surfaces_api_error(self, mock_client):
        mock_client.cart.add_items = AsyncMock(side_effect=APIRequestFailedError("auth failed"))
        result = await server.add_to_cart([{"product_id": 123}])
        assert result == {"error": "auth failed"}

    async def test_add_to_cart_malformed_input(self, mock_client):
        mock_client.cart.add_items = AsyncMock()
        result = await server.add_to_cart([{"quantity": 2}])
        assert isinstance(result, dict)
        assert "error" in result
        mock_client.cart.add_items.assert_not_awaited()

    async def test_add_to_cart_empty_skips_api(self, mock_client):
        mock_client.cart.add_items = AsyncMock()
        result = await server.add_to_cart([])
        assert result == {"added": [], "failed": []}
        mock_client.cart.add_items.assert_not_awaited()

    async def test_remove_from_cart_partial(self, mock_client):
        mock_client.cart.delete_item = AsyncMock(side_effect=[None, APIRequestFailedError("boom")])
        result = await server.remove_from_cart(["f1", "f2"])
        assert result == {"removed": ["f1"], "failed": ["f2"]}
        assert mock_client.cart.delete_item.await_count == 2

    async def test_remove_from_cart_stops_when_the_session_has_ended(self, mock_client):
        mock_client.cart.delete_item = AsyncMock(side_effect=[None, SessionExpiredError("ended")])
        result = await server.remove_from_cart(["f1", "f2", "f3"])
        assert result["removed"] == ["f1"]
        assert result["failed"] == ["f2", "f3"]
        assert "x-rohlik-session" in result["error"]
        assert mock_client.cart.delete_item.await_count == 2


class TestOrderTools:
    async def test_get_order_detail_bulk(self, mock_client):
        mock_client.orders.get_detail = AsyncMock(return_value={"id": 555, "state": "DELIVERED"})
        result = await server.get_order_detail([555])
        assert result == {"555": {"id": 555, "state": "DELIVERED"}}
        mock_client.orders.get_detail.assert_awaited_once_with(555)

    async def test_get_order_items_bulk(self, mock_client):
        line = OrderItem(
            id=1384964,
            name="Milk",
            quantity=2,
            price=55.8,
            unit_price=27.9,
            textual_amount="1 l",
            currency="CZK",
            image="https://cdn.rohlik.cz/m.jpg",
        )
        mock_client.orders.get_items = AsyncMock(side_effect=[[line], None])

        result = await server.get_order_items([555, 556])

        assert result["555"] == [
            {
                "id": 1384964,
                "name": "Milk",
                "quantity": 2,
                "price": 55.8,
                "unit_price": 27.9,
                "textual_amount": "1 l",
                "currency": "CZK",
                "image": "https://cdn.rohlik.cz/m.jpg",
            }
        ]
        assert result["556"] is None


class TestAccountAndDeliveryTools:
    async def test_none_result_returns_message(self, mock_client):
        mock_client.account.get_premium_profile = AsyncMock(return_value=None)
        result = await server.get_premium_profile()
        assert isinstance(result, str)
        assert "No data" in result

    async def test_get_premium_profile(self, mock_client):
        mock_client.account.get_premium_profile = AsyncMock(return_value={"active": True})
        assert await server.get_premium_profile() == {"active": True}

    async def test_get_bags_info(self, mock_client):
        mock_client.account.get_bags_info = AsyncMock(return_value={"count": 3})
        assert await server.get_bags_info() == {"count": 3}

    async def test_get_announcements(self, mock_client):
        mock_client.account.get_announcements = AsyncMock(return_value=[])
        assert await server.get_announcements() == []

    async def test_get_timeslot_reservation(self, mock_client):
        mock_client.delivery.get_timeslot_reservation = AsyncMock(return_value={"slot": "today"})
        assert await server.get_timeslot_reservation() == {"slot": "today"}

    async def test_get_delivery_announcements(self, mock_client):
        mock_client.delivery.get_announcements = AsyncMock(
            return_value={"data": {"announcements": [{"id": 1, "content": "at 17:23"}]}}
        )
        result = await server.get_delivery_announcements()
        assert result["data"]["announcements"][0]["id"] == 1

    async def test_get_shopping_list_bulk_surfaces_per_item_error(self, mock_client):
        mock_client.account.get_shopping_list = AsyncMock(side_effect=APIRequestFailedError("boom"))
        result = await server.get_shopping_list(["abc"])
        assert result == {"abc": {"error": "boom"}}

    async def test_get_delivery_addresses(self, mock_client):
        mock_client.delivery.get_addresses = AsyncMock(
            return_value={"data": [{"address": {"id": 11723996}}]}
        )
        result = await server.get_delivery_addresses()
        assert result["data"][0]["address"]["id"] == 11723996


class TestErrorHandling:
    async def test_api_error_returns_error_dict(self, mock_client):
        mock_client.cart.get_content = AsyncMock(side_effect=APIRequestFailedError("nope"))
        result = await server.get_cart()
        assert result == {"error": "nope"}


class TestAuth:
    def test_no_token_means_no_auth(self, monkeypatch):
        monkeypatch.delenv("ROHLIK_MCP_AUTH_TOKEN", raising=False)
        assert server._build_auth() is None

    def test_empty_token_means_no_auth(self, monkeypatch):
        monkeypatch.setenv("ROHLIK_MCP_AUTH_TOKEN", "")
        assert server._build_auth() is None

    def test_token_builds_verifier(self, monkeypatch):
        from fastmcp.server.auth import StaticTokenVerifier

        monkeypatch.setenv("ROHLIK_MCP_AUTH_TOKEN", "secret-xyz")
        verifier = server._build_auth()
        assert isinstance(verifier, StaticTokenVerifier)
        assert "secret-xyz" in verifier.tokens


class TestServerMetadata:
    async def test_tools_are_registered(self):
        async with Client(server.mcp) as client:
            tools = await client.list_tools()
        names = {tool.name for tool in tools}
        assert "search_products" in names
        assert "get_cart" in names
        assert "add_to_cart" in names
        assert "search_recipes" in names
        assert "get_account_overview" in names
        # newly added tools
        assert "get_product_detail" in names
        assert "get_product_categories" in names
        assert "get_order_detail" in names
        # consolidated/removed tools
        assert "add_items_to_cart" not in names
        assert "get_product_price" not in names
        assert "get_timeslot_reservation" in names
        assert "get_premium_profile" in names
        assert "get_bags_info" in names
        assert "get_announcements" in names
        assert "get_product_cards" in names
        assert "get_weekly_sales" in names
        assert "get_delivery_addresses" in names
        assert "get_delivery_announcements" in names
        assert "get_favourite_products" in names
        assert "get_order_items" in names
        assert "get_next_delivery_slots" in names

    async def test_call_tool_in_memory(self, mock_client):
        """End-to-end: invoke a tool through the FastMCP client."""
        mock_client.cart.get_content = AsyncMock(
            return_value=Cart(total_price=12.5, total_items=0, can_make_order=False, products=[])
        )
        async with Client(server.mcp) as client:
            result = await client.call_tool("get_cart", {})
        assert result.data["total_price"] == 12.5


_TRACKING_PAYLOAD = {
    "orderId": 777,
    "deliverySlot": {
        "since": "2026-11-24T13:00:00.000+0100",
        "till": "2026-11-24T14:00:00.000+0100",
        "type": "ON_TIME",
    },
    "earlyDelivery": {"available": True, "requested": False},
    "courier": {"displayName": "Petr"},
    "destination": {"latitude": 50.0755, "longitude": 14.4378},
    "progress": {
        "deliveryStatus": "ON_THE_WAY",
        "generatedAt": "2026-11-24T12:20:00Z",
        "estimatedArrival": "2026-11-24T12:40:00Z",
        "stopsBefore": 2,
        "courierLocationStale": False,
        "courierPosition": {"latitude": 50.0855, "longitude": 14.4378},
    },
}


class TestTrackDelivery:
    async def test_by_order_id_hides_coordinates(self, mock_client):
        tracking = DeliveryTracking.from_api(_TRACKING_PAYLOAD)
        mock_client.orders.get_delivery_tracking = AsyncMock(return_value=tracking)
        result = await server.track_delivery(order_id=777)
        mock_client.orders.get_delivery_tracking.assert_awaited_once_with(777, raise_on_error=True)
        assert result["status"] == "ON_THE_WAY"
        assert result["is_active"] is True
        assert result["stops_before"] == 2
        # Served in UTC, returned in Prague time like the slot, so the two compare.
        assert result["timezone"] == "Europe/Prague"
        assert result["estimated_arrival"] == "2026-11-24T13:40:00+01:00"
        assert result["generated_at"] == "2026-11-24T13:20:00+01:00"
        assert result["slot_since"] == "2026-11-24T13:00:00+01:00"
        # ~0.01 degrees of latitude is ~1.1 km.
        assert 1000 < result["courier_distance_m"] < 1200
        assert "50.0755" not in json.dumps(result)
        assert "latitude" not in json.dumps(result)

    async def test_times_follow_the_shops_timezone(self, mock_client, monkeypatch):
        tracking = DeliveryTracking.from_api(_TRACKING_PAYLOAD)
        mock_client.orders.get_delivery_tracking = AsyncMock(return_value=tracking)
        monkeypatch.setattr(server, "get_http_headers", lambda: {"x-rohlik-site": "ro"})

        result = await server.track_delivery(order_id=777)

        assert result["timezone"] == "Europe/Bucharest"
        assert result["estimated_arrival"] == "2026-11-24T14:40:00+02:00"
        assert result["slot_since"] == "2026-11-24T14:00:00+02:00"

    async def test_before_the_order_is_queued(self, mock_client):
        payload = {key: value for key, value in _TRACKING_PAYLOAD.items() if key != "progress"}
        tracking = DeliveryTracking.from_api(payload)
        mock_client.orders.get_delivery_tracking = AsyncMock(return_value=tracking)

        result = await server.track_delivery(order_id=777)

        assert result["status"] is None
        assert result["is_active"] is False
        assert result["estimated_arrival"] is None
        assert result["courier_distance_m"] is None
        assert result["generated_at"] is None
        assert result["slot_since"] == "2026-11-24T13:00:00+01:00"

    async def test_negative_order_id_is_rejected_without_a_request(self, mock_client):
        mock_client.orders.get_delivery_tracking = AsyncMock()

        result = await server.track_delivery(order_id=-1)

        assert result == {"error": "Invalid order_id: it must not be negative."}
        mock_client.orders.get_delivery_tracking.assert_not_awaited()

    async def test_by_order_id_failure_is_reported(self, mock_client):
        mock_client.orders.get_delivery_tracking = AsyncMock(
            side_effect=APIRequestFailedError("tracking down")
        )

        assert await server.track_delivery(order_id=777) == {"error": "tracking down"}

    async def test_unrelated_value_errors_are_not_called_invalid_input(self, mock_client):
        """Only a bad order_id is the caller's fault; anything else must surface."""
        mock_client.orders.get_next_delivery = AsyncMock(side_effect=ValueError("bad JSON"))

        with pytest.raises(ValueError, match="bad JSON"):
            await server.track_delivery()

    async def test_by_order_id_without_tracking(self, mock_client):
        mock_client.orders.get_delivery_tracking = AsyncMock(return_value=None)
        result = await server.track_delivery(order_id=5)
        assert "no delivery tracking" in result

    async def test_next_delivery(self, mock_client):
        order = UpcomingOrder.from_api(
            {
                "id": 777,
                "deliverySlot": {"since": "2026-11-24T13:00:00.000+0100", "type": "ON_TIME"},
                "priceComposition": {"total": {"amount": 999.0, "currency": "CZK"}},
            }
        )
        assert order is not None
        nxt = NextDelivery.resolve(order, DeliveryTracking.from_api(_TRACKING_PAYLOAD))
        mock_client.orders.get_next_delivery = AsyncMock(return_value=nxt)
        result = await server.track_delivery()
        assert result["order_id"] == 777
        assert result["timezone"] == "Europe/Prague"
        assert result["eta"] == "2026-11-24T13:40:00+01:00"
        assert result["eta_source"] == "tracking"
        assert result["order"]["currency"] == "CZK"
        assert result["tracking"]["status"] == "ON_THE_WAY"
        json.dumps(result)  # fully JSON-serialisable

    async def test_no_upcoming_order(self, mock_client):
        mock_client.orders.get_next_delivery = AsyncMock(return_value=None)
        assert "no upcoming order" in await server.track_delivery()

    async def test_api_error_is_reported(self, mock_client):
        mock_client.orders.get_next_delivery = AsyncMock(side_effect=APIRequestFailedError("boom"))
        assert await server.track_delivery() == {"error": "boom"}

    async def test_registered_and_callable_over_mcp(self, mock_client):
        mock_client.orders.get_next_delivery = AsyncMock(return_value=None)
        async with Client(server.mcp) as client:
            result = await client.call_tool("track_delivery", {})
        assert "no upcoming order" in result.content[0].text


def _upcoming_order(order_id=777, since="2026-11-24T13:00:00.000+0100"):
    order = UpcomingOrder.from_api(
        {
            "id": order_id,
            "deliverySlot": {"since": since, "till": "2026-11-24T14:00:00.000+0100"},
            "orderTime": "2026-11-23T08:00:00Z",
            "itemsCount": 3,
            "priceComposition": {"total": {"amount": 999.0, "currency": "CZK"}},
        }
    )
    assert order is not None
    return order


class TestGetNextOrder:
    async def test_returns_typed_orders_in_shop_time(self, mock_client):
        mock_client.orders.get_upcoming = AsyncMock(return_value=[_upcoming_order()])

        result = await server.get_next_order()

        assert result == [
            {
                "id": 777,
                "slot_id": None,
                "slot_type": None,
                "slot_since": "2026-11-24T13:00:00+01:00",
                "slot_till": "2026-11-24T14:00:00+01:00",
                # Served in UTC, returned in Prague time.
                "order_time": "2026-11-23T09:00:00+01:00",
                "items_count": 3,
                "items_total_quantity": None,
                "total_price": 999.0,
                "currency": "CZK",
                "available_actions": [],
            }
        ]

    async def test_no_upcoming_order_is_a_sentence(self, mock_client):
        """Not [], which reaches an MCP client as empty content."""
        mock_client.orders.get_upcoming = AsyncMock(return_value=[])
        async with Client(server.mcp) as client:
            result = await client.call_tool("get_next_order", {})
        assert result.content[0].text == "There is no upcoming order."

    async def test_failed_relogin_is_an_error_result(self, mock_client):
        mock_client.orders.get_upcoming = AsyncMock(
            side_effect=APIRequestFailedError("re-login failed")
        )
        assert await server.get_next_order() == {"error": "re-login failed"}

    async def test_failure_is_an_error_not_an_empty_list(self, mock_client):
        mock_client.orders.get_upcoming = AsyncMock(return_value=None)
        assert await server.get_next_order() == {"error": "Cannot fetch upcoming orders."}


def _stub_overview(client, **overrides):
    """Give every overview section an empty answer, then apply ``overrides``."""
    defaults = {
        ("delivery", "get_info"): None,
        ("orders", "get_upcoming"): [],
        ("orders", "get_last"): None,
        ("cart", "get_content"): Cart(total_price=0.0, total_items=0, can_make_order=False),
        ("account", "get_premium_profile"): None,
        ("account", "get_bags_info"): None,
        ("account", "get_announcements"): None,
        ("delivery", "get_timeslot_reservation"): None,
        ("delivery", "get_slots"): [],
    }
    for (service, method), value in defaults.items():
        mock = overrides.get(method)
        if mock is None:
            mock = AsyncMock(return_value=value)
        setattr(getattr(client, service), method, mock)
    client.orders.get_delivery_tracking = overrides.get("get_delivery_tracking", AsyncMock())


class TestAccountOverview:
    async def test_composes_and_omits_login(self, mock_client):
        _stub_overview(
            mock_client,
            get_info=AsyncMock(return_value={"d": 1}),
            get_content=AsyncMock(
                return_value=Cart(
                    total_price=5.0,
                    total_items=1,
                    can_make_order=True,
                    minimum_order_price=100.0,
                )
            ),
            get_premium_profile=AsyncMock(return_value={"active": True}),
            get_slots=AsyncMock(
                return_value=[
                    _slot(10, free=0),  # booked out
                    _slot(10, minutes=15),  # a 15-minute window
                    _slot(11),
                ]
            ),
        )

        result = await server.get_account_overview()

        assert "login" not in result
        assert "delivered_orders" not in result
        # Replaced by next_delivery, which carries a real ETA.
        assert "delivery_announcements" not in result
        assert result["delivery"] == {"d": 1}
        assert result["cart"]["total_price"] == 5.0
        assert result["cart"]["remaining_to_minimum"] == 95.0
        assert result["premium_profile"] == {"active": True}
        assert result["last_order"] is None
        assert result["upcoming_orders"] == []
        assert result["next_delivery"] is None
        mock_client.orders.get_delivery_tracking.assert_not_awaited()
        # The soonest bookable one-hour window, in the shop's local time.
        assert result["next_delivery_slot"]["since"] == "2026-12-14T12:00:00+01:00"
        assert result["next_delivery_slot"]["available"] is True

    async def test_next_delivery_slot_prefers_a_window_open_to_everyone(self, mock_client):
        _stub_overview(
            mock_client, get_slots=AsyncMock(return_value=[_slot(9, premium=True), _slot(10)])
        )
        slot = (await server.get_account_overview())["next_delivery_slot"]
        assert (slot["since"], slot["premium"]) == ("2026-12-14T11:00:00+01:00", False)

        # A members-only window is still better than none, and says what it is.
        _stub_overview(mock_client, get_slots=AsyncMock(return_value=[_slot(9, premium=True)]))
        slot = (await server.get_account_overview())["next_delivery_slot"]
        assert (slot["since"], slot["premium"]) == ("2026-12-14T10:00:00+01:00", True)

    async def test_next_delivery_slot_states(self, mock_client):
        _stub_overview(mock_client)
        assert (await server.get_account_overview())["next_delivery_slot"] is None

        _stub_overview(mock_client, get_slots=AsyncMock(return_value=None))
        assert "error" in (await server.get_account_overview())["next_delivery_slot"]

    async def test_names_the_shop(self, mock_client, monkeypatch):
        _stub_overview(mock_client)
        monkeypatch.setattr(server, "get_http_headers", lambda: {"x-rohlik-site": "ro"})

        result = await server.get_account_overview()

        assert result["shop"] == {
            "code": "ro",
            "name": "Sezamo.ro",
            "currency": "RON",
            "timezone": "Europe/Bucharest",
        }
        # An empty cart takes the shop's currency.
        assert result["cart"]["currency"] == "RON"

    async def test_tracks_the_first_upcoming_order_without_refetching(self, mock_client):
        # The library sorts upcoming orders soonest first; this checks that the
        # first one is tracked and the list is not fetched a second time.
        later = _upcoming_order(888, since="2026-11-25T13:00:00.000+0100")
        soonest = _upcoming_order(777)
        tracking = DeliveryTracking.from_api(_TRACKING_PAYLOAD)
        _stub_overview(
            mock_client,
            get_upcoming=AsyncMock(return_value=[soonest, later]),
            get_delivery_tracking=AsyncMock(return_value=tracking),
        )
        mock_client.orders.get_next_delivery = AsyncMock()

        result = await server.get_account_overview()

        mock_client.orders.get_delivery_tracking.assert_awaited_once_with(777, raise_on_error=True)
        mock_client.orders.get_next_delivery.assert_not_awaited()
        mock_client.orders.get_upcoming.assert_awaited_once()
        assert [o["id"] for o in result["upcoming_orders"]] == [777, 888]
        nxt = result["next_delivery"]
        assert nxt["order_id"] == 777
        assert nxt["status"] == "ON_THE_WAY"
        assert nxt["eta"] == "2026-11-24T13:40:00+01:00"
        assert nxt["eta_source"] == "tracking"
        assert "latitude" not in json.dumps(result)

    async def test_without_tracking_the_eta_is_the_slot_start(self, mock_client):
        _stub_overview(
            mock_client,
            get_upcoming=AsyncMock(return_value=[_upcoming_order()]),
            get_delivery_tracking=AsyncMock(return_value=None),
        )

        nxt = (await server.get_account_overview())["next_delivery"]

        assert nxt["eta"] == "2026-11-24T13:00:00+01:00"
        assert nxt["eta_source"] == "slot"
        assert nxt["tracking"] is None

    async def test_tracking_failure_only_fails_that_section(self, mock_client):
        _stub_overview(
            mock_client,
            get_upcoming=AsyncMock(return_value=[_upcoming_order()]),
            get_delivery_tracking=AsyncMock(side_effect=APIRequestFailedError("no tracking")),
        )

        result = await server.get_account_overview()

        assert result["next_delivery"] == {"error": "no tracking"}
        assert result["upcoming_orders"][0]["id"] == 777

    async def test_tracking_for_another_order_is_reported(self, mock_client):
        _stub_overview(
            mock_client,
            get_upcoming=AsyncMock(return_value=[_upcoming_order(555)]),
            get_delivery_tracking=AsyncMock(
                return_value=DeliveryTracking.from_api(_TRACKING_PAYLOAD)
            ),
        )

        nxt = (await server.get_account_overview())["next_delivery"]

        assert nxt["error"].startswith("Inconsistent delivery tracking")

    async def test_upcoming_orders_failure(self, mock_client):
        _stub_overview(mock_client, get_upcoming=AsyncMock(return_value=None))

        result = await server.get_account_overview()

        assert result["upcoming_orders"] == {"error": "Cannot fetch upcoming orders."}
        assert "error" in result["next_delivery"]
        mock_client.orders.get_delivery_tracking.assert_not_awaited()

    async def test_surfaces_section_error(self, mock_client):
        _stub_overview(
            mock_client, get_content=AsyncMock(side_effect=APIRequestFailedError("nope"))
        )

        result = await server.get_account_overview()

        assert result["cart"] == {"error": "nope"}

    async def test_reraises_unexpected_error(self, mock_client):
        _stub_overview(mock_client, get_content=AsyncMock(side_effect=RuntimeError("boom")))

        with pytest.raises(RuntimeError, match="boom"):
            await server.get_account_overview()


def _slot(hour, minutes=60, free=50, date="2026-12-14", premium=False):
    """A delivery window on ``date`` starting at ``hour`` UTC."""
    since = datetime(2026, 12, 14, hour, 0, tzinfo=UTC)
    return DeliverySlot(
        id=hour * 100 + minutes,
        type="ON_TIME" if minutes == 15 else "VIRTUAL",
        date=date,
        day_label="Monday",
        since=since,
        till=since + timedelta(minutes=minutes),
        window=f"{hour}:00",
        minutes=minutes,
        free_percent=free,
        capacity_message="Free" if free else "Full",
        price=49.0,
        premium=premium,
        reservable=True,
    )


class TestDeliverySlots:
    async def test_defaults_list_free_one_hour_windows_in_shop_time(self, mock_client):
        mock_client.delivery.get_slots = AsyncMock(
            return_value=[_slot(9, free=0), _slot(9, minutes=15), _slot(10), _slot(11)]
        )

        result = await server.get_next_delivery_slots()

        assert result["timezone"] == "Europe/Prague"
        assert result["currency"] == "CZK"
        assert result["total_matching"] == 2
        first = result["slots"][0]
        assert first["since"] == "2026-12-14T11:00:00+01:00"
        assert first["till"] == "2026-12-14T12:00:00+01:00"
        assert first["available"] is True
        assert first["price"] == 49.0
        json.dumps(result)

    async def test_filters(self, mock_client):
        mock_client.delivery.get_slots = AsyncMock(
            return_value=[
                _slot(9, free=0),
                _slot(9, minutes=15),
                _slot(10, date="2026-12-15"),
            ]
        )

        everything = await server.get_next_delivery_slots(
            only_available=False, include_15_minute=True
        )
        assert everything["total_matching"] == 3

        one_day = await server.get_next_delivery_slots(date="2026-12-15")
        assert [s["date"] for s in one_day["slots"]] == ["2026-12-15"]

        limited = await server.get_next_delivery_slots(
            only_available=False, include_15_minute=True, limit=1
        )
        assert (limited["total_matching"], len(limited["slots"])) == (3, 1)

    async def test_unpadded_date_matches_the_shops_padded_one(self, mock_client):
        mock_client.delivery.get_slots = AsyncMock(
            return_value=[_slot(9, date="2026-12-05"), _slot(10, date="2026-12-06")]
        )

        result = await server.get_next_delivery_slots(date=" 2026-12-5 ")

        assert [s["date"] for s in result["slots"]] == ["2026-12-05"]

    @pytest.mark.parametrize("kwargs", [{"date": "14.12.2026"}, {"limit": 0}])
    async def test_invalid_input_makes_no_request(self, mock_client, kwargs):
        mock_client.delivery.get_slots = AsyncMock()

        assert "error" in await server.get_next_delivery_slots(**kwargs)
        mock_client.delivery.get_slots.assert_not_awaited()

    async def test_failures_are_errors(self, mock_client):
        mock_client.delivery.get_slots = AsyncMock(return_value=None)
        assert "error" in await server.get_next_delivery_slots()

        mock_client.delivery.get_slots = AsyncMock(side_effect=APIRequestFailedError("down"))
        assert await server.get_next_delivery_slots() == {"error": "down"}


def _unreadable():
    return json.JSONDecodeError("Expecting value", "<html>", 0)


class TestUnreadableShopAnswers:
    """A non-JSON answer (e.g. a maintenance page) is an error result, not a crash."""

    async def test_simple_tools(self, mock_client):
        mock_client.delivery.get_info = AsyncMock(side_effect=_unreadable())
        result = await server.get_delivery_info()
        assert result["error"].startswith("The shop sent an unreadable answer")

    async def test_bulk_lookups_fail_per_id(self, mock_client):
        mock_client.orders.get_items = AsyncMock(side_effect=[_unreadable(), []])

        result = await server.get_order_items([1, 2])

        assert "unreadable" in result["1"]["error"]
        assert result["2"] == []

    async def test_other_value_errors_still_raise(self, mock_client):
        mock_client.orders.get_items = AsyncMock(side_effect=ValueError("a bug"))
        with pytest.raises(ValueError, match="a bug"):
            await server.get_order_items([1])

    async def test_delivery_slots(self, mock_client):
        mock_client.delivery.get_slots = AsyncMock(side_effect=_unreadable())
        assert "unreadable" in (await server.get_next_delivery_slots())["error"]

    async def test_overview_fails_only_that_section(self, mock_client):
        _stub_overview(mock_client, get_slots=AsyncMock(side_effect=_unreadable()))

        result = await server.get_account_overview()

        assert "unreadable" in result["next_delivery_slot"]["error"]
        assert result["cart"]["total_price"] == 0.0

    async def test_cart_and_tracking(self, mock_client):
        mock_client.cart.get_content = AsyncMock(side_effect=_unreadable())
        assert "unreadable" in (await server.get_cart())["error"]

        mock_client.orders.get_next_delivery = AsyncMock(side_effect=_unreadable())
        assert "unreadable" in (await server.track_delivery())["error"]


class TestPremiumMembership:
    @pytest.mark.parametrize(
        ("response", "expected"),
        [
            ({"data": {"user": {"premium": {"active": True}}}}, True),
            ({"data": {"user": {"premium": {"active": False}}}}, False),
            ({"data": {"user": {"premium": None}}}, False),
            ({"data": {"user": {"id": 1}}}, None),
            ({"data": {}}, None),
            ({}, None),
            (None, None),
        ],
    )
    def test_read_from_the_login_response(self, response, expected):
        assert server._premium_from_login(response) is expected

    @pytest.mark.parametrize(
        ("member", "expected_hour", "expected_premium"),
        [
            (True, 10, True),  # members get the earlier premium window
            (False, 11, False),  # non-members cannot book it
            (None, 11, False),  # unknown: a window open to everyone first
        ],
    )
    async def test_next_delivery_slot_follows_membership(
        self, mock_client, monkeypatch, member, expected_hour, expected_premium
    ):
        monkeypatch.setattr(server, "_premium_member", lambda client: member)
        _stub_overview(
            mock_client, get_slots=AsyncMock(return_value=[_slot(9, premium=True), _slot(10)])
        )

        result = await server.get_account_overview()

        assert result["premium_member"] is member
        slot = result["next_delivery_slot"]
        assert slot["since"] == f"2026-12-14T{expected_hour}:00:00+01:00"
        assert slot["premium"] is expected_premium

    async def test_no_bookable_window_for_a_non_member(self, mock_client, monkeypatch):
        monkeypatch.setattr(server, "_premium_member", lambda client: False)
        _stub_overview(mock_client, get_slots=AsyncMock(return_value=[_slot(9, premium=True)]))

        assert (await server.get_account_overview())["next_delivery_slot"] is None

    async def test_delivery_slots_report_membership(self, mock_client, monkeypatch):
        monkeypatch.setattr(server, "_premium_member", lambda client: True)
        mock_client.delivery.get_slots = AsyncMock(return_value=[])

        assert (await server.get_next_delivery_slots())["premium_member"] is True
