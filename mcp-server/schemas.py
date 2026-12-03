"""Strict Pydantic v2 argument schemas for the analytics MCP tools.

Every tool argument model inherits from :class:`StrictToolArgs`, which gives us
four independent layers of protection against a hallucinating LLM:

1. ``extra="forbid"``  -> unknown parameters are rejected (never silently dropped)
   and the advertised JSON Schema carries ``"additionalProperties": false``.
2. ``strict=True``     -> no type coercion: ``"10"`` is *not* accepted for ``int``,
   ``true`` is *not* accepted for ``int``.
3. ``Field(ge=..., le=...)`` -> numeric bounds are enforced before SQL executes.
4. ``frozen=True``     -> validated arguments cannot be mutated by downstream code.

The models are also the single source of truth for ``tools/list``: the server
publishes ``Model.model_json_schema()`` as each tool's ``inputSchema``.
"""

from __future__ import annotations

from typing import Final, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "OrderStatus",
    "StrictToolArgs",
    "GetUserOrdersArgs",
    "GetRevenueByRegionArgs",
    "GetInventoryStatusArgs",
    "GetOrderDetailsArgs",
    "ToolName",
    "TOOL_NAMES",
]

#: Lifecycle states an order can be in. Used both as a validated input filter and
#: as the authoritative domain vocabulary.
OrderStatus: TypeAlias = Literal["pending", "shipped", "delivered", "cancelled"]


class StrictToolArgs(BaseModel):
    """Base class for all MCP tool arguments.

    Do not weaken this configuration. It is the contract that keeps unvalidated
    LLM output away from the SQL layer.
    """

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        validate_default=True,
        str_strip_whitespace=True,
    )


class GetUserOrdersArgs(StrictToolArgs):
    """Arguments for ``get_user_orders``."""

    user_id: int = Field(
        ...,
        ge=1,
        description="Numeric identifier of the user whose orders should be returned.",
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Maximum number of orders to return (1-100, default 10).",
    )
    status: OrderStatus | None = Field(
        default=None,
        description=(
            "Optional order-status filter. One of pending, shipped, delivered, "
            "cancelled. Omit to return orders in every state."
        ),
    )


class GetRevenueByRegionArgs(StrictToolArgs):
    """Arguments for ``get_revenue_by_region``."""

    region: str | None = Field(
        default=None,
        min_length=2,
        max_length=32,
        description=(
            "Optional region to restrict the report to (e.g. 'EU', 'US', 'APAC', "
            "'LATAM'). Omit to return one row per region."
        ),
    )
    include_cancelled: bool = Field(
        default=False,
        description=(
            "Set to true to count cancelled orders towards revenue. Defaults to "
            "false so totals reflect realised sales only."
        ),
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=50,
        description="Maximum number of region rows to return (1-50, default 10).",
    )


class GetInventoryStatusArgs(StrictToolArgs):
    """Arguments for ``get_inventory_status``."""

    item_id: int | None = Field(
        default=None,
        ge=1,
        description="Optional single item identifier to inspect.",
    )
    max_stock_level: int | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description=(
            "Optional upper bound on stock level. Useful for finding items that "
            "are running low (e.g. 25 returns everything at or below 25 units)."
        ),
    )
    limit: int = Field(
        default=50,
        ge=1,
        le=200,
        description="Maximum number of inventory rows to return (1-200, default 50).",
    )


class GetOrderDetailsArgs(StrictToolArgs):
    """Arguments for ``get_order_details``."""

    order_id: int = Field(
        ...,
        ge=1,
        description="Numeric identifier of the order (not the user) to look up.",
    )


#: Every argument model, keyed by tool name. The server derives its tool
#: catalogue and dispatch validation from this single mapping.
ARGS_MODELS: Final[dict[str, type[StrictToolArgs]]] = {
    "get_user_orders": GetUserOrdersArgs,
    "get_revenue_by_region": GetRevenueByRegionArgs,
    "get_inventory_status": GetInventoryStatusArgs,
    "get_order_details": GetOrderDetailsArgs,
}

ToolName: TypeAlias = Literal[
    "get_user_orders",
    "get_revenue_by_region",
    "get_inventory_status",
    "get_order_details",
]

TOOL_NAMES: Final[tuple[ToolName, ...]] = (
    "get_user_orders",
    "get_revenue_by_region",
    "get_inventory_status",
    "get_order_details",
)
