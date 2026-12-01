"""主揪在 Nidin 開的團：列出來、一鍵匯入本站並同步。"""

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
import httpx
from pydantic import BaseModel

from app import auth as account_auth
from app import dependencies
from app import store_search
from app.auth import AuthUser, require_user
from app.deps_shared import initialize_legacy_ownership
from app.models import NidinGroupBuy, NidinGroupBuyImport, OpenedNidinGroupBuy
from app.nidin.client import DELIVERY_TYPE_DELIVERY, NidinApiError
from app.nidin.normalizer import delivery_minimum_for_distance
from app.routers.cart_sessions import create_session_from_group_buy_url
from app.routers.leader_auth import call_with_nidin_relogin, fetch_official_info
from app.store_search import SortBy

router = APIRouter()

GROUP_HEAD_ORDER_TYPE = 2  # 1 一般單、2 團長的團購單、3 團員的跟團單（官網 orderTypeName）


def _title(raw: dict[str, Any]) -> str:
    return " ".join(part for part in (raw.get("brand_name"), raw.get("store_name")) if part) or "未命名店家"


def _to_group_buy(raw: dict[str, Any], *, submitted: bool) -> NidinGroupBuy:
    return NidinGroupBuy(
        order_id=str(raw.get("order_id")),
        store_id=str(raw.get("store_id") or ""),
        title=_title(raw),
        group_buying_name=str(raw.get("head_group_buying_name") or raw.get("group_buying_name") or ""),
        created_at=str(raw.get("order_time") or raw.get("create_time") or ""),
        # 直接顯示 Nidin 自己的狀態文字，不自己翻譯狀態碼
        status_text=str(raw.get("status_msg") or "") if submitted else "揪團中（尚未送單）",
        submitted=submitted,
        total_money=int(raw.get("total_money") or 0),
        follower_count=int(raw.get("sub_order_amount") or 0),
    )


def _nidin_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NidinApiError):
        return HTTPException(status_code=502, detail=f"Nidin 回應異常：{exc}")
    return HTTPException(status_code=502, detail="連不上 Nidin，請稍後再試。")


@router.get("/nidin/group-buys", response_model=list[NidinGroupBuy])
async def list_my_nidin_group_buys(user: AuthUser = Depends(require_user)) -> list[NidinGroupBuy]:
    """還在揪的（購物車）排前面，再來是已送出的訂單；各取最近 20 筆，只留團長單。"""
    initialize_legacy_ownership()
    client = dependencies.get_nidin_client()

    async def fetch(token: str, user_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        carts, orders = await asyncio.gather(
            client.list_carts(token=token, user_id=user_id),
            client.list_order_history(token=token, user_id=user_id),
        )
        return carts, orders

    try:
        (carts, orders), _ = await call_with_nidin_relogin(user, fetch)
    except (NidinApiError, httpx.HTTPError) as exc:
        raise _nidin_error(exc) from exc

    group_buys = [
        _to_group_buy(raw, submitted=False) for raw in carts if raw.get("order_type") == GROUP_HEAD_ORDER_TYPE
    ] + [
        _to_group_buy(raw, submitted=True) for raw in orders if raw.get("order_type") == GROUP_HEAD_ORDER_TYPE
    ]
    imported = dependencies.get_cart_store().sessions_by_nidin_order(user.id)
    for group_buy in group_buys:
        group_buy.session_id = imported.get(group_buy.order_id)
    return group_buys


@router.post("/nidin/group-buys/{order_id}/import", response_model=NidinGroupBuyImport)
async def import_nidin_group_buy(
    order_id: str,
    user: AuthUser = Depends(require_user),
) -> NidinGroupBuyImport:
    """建立（或找回）本站團購、記下 Nidin 單號，接著同步一次跟團訂單。"""
    initialize_legacy_ownership()
    client = dependencies.get_nidin_client()
    try:
        share_code, _ = await call_with_nidin_relogin(
            user,
            lambda token, user_id: client.fetch_share_code(token=token, user_id=user_id, order_id=order_id),
        )
        brief = await client.fetch_group_buy_brief(share_code)
    except (NidinApiError, httpx.HTTPError) as exc:
        raise _nidin_error(exc) from exc

    store_id = str(brief.get("store_id") or "")
    if not store_id:
        raise HTTPException(status_code=502, detail="Nidin 沒有回傳這個團的店家，無法匯入。")
    group_buy_url = f"https://order.nidin.shop/gb/menu/{store_id}/{share_code}"
    try:
        # 名稱留空＝沿用店名，和後台貼連結開團一致
        summary = await create_session_from_group_buy_url(group_buy_url, "", user.id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    store = dependencies.get_cart_store()
    store.link_nidin_order(summary.session_id, order_id)
    try:
        official = await fetch_official_info(user, share_code)
    except HTTPException as exc:
        # 團已經建好了，同步失敗不該讓整個匯入看起來失敗；之後可以再按同步
        return NidinGroupBuyImport(session=store.get_session(summary.session_id), sync_error=str(exc.detail))
    return NidinGroupBuyImport(session=store.merge_official_orders_to_lines(summary.session_id, official))


# ---- 依品牌找店、直接開新團 ----------------------------------------------------


class StoreSearchResult(BaseModel):
    brands: list[str]
    # 算距離用的起點（主揪 Nidin 的常用或曾外送地址）；None＝讀不到，只能依評分排
    origin: str | None = None
    stores: list[dict[str, Any]]


async def search_stores(user: AuthUser, keyword: str, sort: SortBy) -> StoreSearchResult:
    client = dependencies.get_nidin_client()
    try:
        matched = store_search.match_brands(await store_search.brands(client), keyword)
    except httpx.HTTPError as exc:
        raise _nidin_error(exc) from exc
    if not matched:
        raise HTTPException(status_code=404, detail=f"Nidin 上找不到「{keyword}」這個品牌。")
    matched = matched[:3]
    try:
        stores = [store for brand in matched for store in await client.list_brand_stores(brand["id"])]
    except httpx.HTTPError as exc:
        raise _nidin_error(exc) from exc

    origin = None
    try:
        addresses, _ = await call_with_nidin_relogin(
            user, lambda token, user_id: client.list_delivery_addresses(token=token, user_id=user_id)
        )
        origin = store_search.origin_from_addresses(addresses)
    except (HTTPException, NidinApiError, httpx.HTTPError):
        # 讀不到地址只是不能算距離，照樣列出來
        pass
    ranked = store_search.rank_stores(stores, origin, sort)
    return StoreSearchResult(
        brands=[str(brand.get("name") or "") for brand in matched],
        origin=origin.label if origin else None,
        stores=ranked,
    )


async def _apply_leader_delivery(
    user: AuthUser, store_id: str, order_id: str
) -> tuple[str, str, int | None]:
    """把剛開的團改成外送到主揪在 Nidin 的預設地址。做不到就沿用店家預設，並說明原因；不讓開團失敗。

    回傳取餐方式、說明，以及依外送距離算出的門檻（店家沒有距離分級或沒改成外送時是 None）。
    """
    client = dependencies.get_nidin_client()
    fallback = "請到 Nidin 團長頁確認取餐方式與外送地址。"
    try:
        store_info = await client.fetch_store_info(store_id)
        if DELIVERY_TYPE_DELIVERY not in {d.get("delivery_type") for d in store_info.get("delivery_info") or []}:
            return "store_default", "這家店不提供外送，維持店家預設的取餐方式。", None

        async def apply(token: str, user_id: str) -> tuple[str, str, int | None]:
            address = store_search.default_delivery_address(
                await client.list_delivery_addresses(token=token, user_id=user_id)
            )
            if address is None:
                return "store_default", f"你在 Nidin 沒有設定外送地址，維持店家預設。{fallback}", None
            route = await client.lookup_delivery_distance(
                token=token, user_id=user_id, store_info=store_info, address=address
            )
            if route is None:
                # 路線距離要用瀏覽器裡的 Google 算，本站算不了；不亂填，留給主揪在 Nidin 選一次地址
                return "store_default", f"Nidin 還沒有這家店到你常用地址的外送距離，維持店家預設。{fallback}", None
            distance, duration = route
            await client.set_group_delivery(
                token=token, user_id=user_id, order_id=order_id,
                store_info=store_info, address=address, distance=distance, duration=duration,
            )
            name = address.get("loc_name") or address.get("address_short") or address.get("address")
            minimum = delivery_minimum_for_distance(store_info.get("delivery_info") or [], distance)
            return "delivery", f"已設成外送到「{name}」（路線約 {distance / 1000:.1f} 公里）。", minimum

        result, _ = await call_with_nidin_relogin(user, apply)
    except (HTTPException, NidinApiError, httpx.HTTPError) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc) or "連不上 Nidin"
        return "store_default", f"設定外送時出錯（{detail}），維持店家預設。{fallback}", None
    return result


async def open_group_at_store(user: AuthUser, store_id: str) -> OpenedNidinGroupBuy:
    """在 Nidin 開一個空團、改成外送到主揪的預設地址，接著匯入本站。開團不會下單；不要的空團可在 Nidin 刪掉。"""
    if not store_id.isdigit():
        raise HTTPException(status_code=422, detail="店家代號不正確。")
    client = dependencies.get_nidin_client()
    try:
        created, _ = await call_with_nidin_relogin(
            user, lambda token, user_id: client.create_group_buy(token=token, user_id=user_id, store_id=store_id)
        )
    except (NidinApiError, httpx.HTTPError) as exc:
        raise _nidin_error(exc) from exc
    pickup, pickup_note, distance_minimum = await _apply_leader_delivery(user, store_id, str(created["order_id"]))
    group_buy_url = f"https://order.nidin.shop/gb/menu/{store_id}/{created['sharing_code']}"
    try:
        summary = await create_session_from_group_buy_url(group_buy_url, "", user.id)
    except (ValueError, PermissionError, NidinApiError, httpx.HTTPError) as exc:
        # Nidin 上的團已經開好了，只是本站沒匯入成功；把連結告訴主揪，不要讓人以為沒開
        raise HTTPException(
            status_code=502, detail=f"Nidin 上已開團（{group_buy_url}），但匯入本站失敗：{exc}"
        ) from exc
    store = dependencies.get_cart_store()
    store.link_nidin_order(summary.session_id, str(created["order_id"]))
    if distance_minimum is not None:
        store.set_delivery_minimum(summary.session_id, distance_minimum)
    return OpenedNidinGroupBuy(session=store.get_session(summary.session_id), pickup=pickup, pickup_note=pickup_note)


@router.get("/nidin/stores", response_model=StoreSearchResult)
async def find_nidin_stores(
    brand: str = Query(min_length=1, max_length=40),
    sort: SortBy = "distance",
    user: AuthUser = Depends(require_user),
) -> StoreSearchResult:
    initialize_legacy_ownership()
    return await search_stores(user, brand, sort)


@router.post("/nidin/stores/{store_id}/group-buy", response_model=OpenedNidinGroupBuy)
async def open_nidin_group_buy(
    store_id: str, request: Request, user: AuthUser = Depends(require_user)
) -> OpenedNidinGroupBuy:
    account_auth.check_csrf(request)
    initialize_legacy_ownership()
    return await open_group_at_store(user, store_id)
