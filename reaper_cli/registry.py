"""Zero-dependency tool registry, schema introspection, and argument validation."""

from __future__ import annotations

import inspect
import types
import typing
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class ToolError(Exception):
    """Base error for user-facing tool validation and execution failures."""


@dataclass(frozen=True)
class ToolAnnotations:
    """Safety metadata attached to each registered tool."""

    read_only_hint: bool = False
    destructive_hint: bool = False
    idempotent_hint: bool = False
    open_world_hint: bool = False

    @property
    def tag(self) -> str:
        if self.read_only_hint:
            return "read-only"
        if self.destructive_hint:
            return "destructive"
        return "write"

    def to_dict(self) -> dict[str, bool]:
        return {
            "readOnlyHint": self.read_only_hint,
            "destructiveHint": self.destructive_hint,
            "idempotentHint": self.idempotent_hint,
            "openWorldHint": self.open_world_hint,
        }


@dataclass(frozen=True)
class _ParamSpec:
    name: str
    annotation: Any
    has_default: bool
    default: Any


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    fn: Callable[..., Any]
    annotations: ToolAnnotations
    input_schema: dict[str, Any]
    params: dict[str, _ParamSpec]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "tag": self.annotations.tag,
            "description": self.description,
            "annotations": self.annotations.to_dict(),
            "inputSchema": self.input_schema,
        }


def _unwrap_optional(tp: Any) -> tuple[bool, Any]:
    origin = typing.get_origin(tp)
    if origin in (types.UnionType, typing.Union):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        if len(args) == 1 and len(args) != len(typing.get_args(tp)):
            return True, args[0]
    return False, tp


def _type_to_schema(tp: Any) -> dict[str, Any]:
    if tp is Any or tp is inspect.Parameter.empty:
        return {}

    is_opt, inner = _unwrap_optional(tp)
    if is_opt:
        inner_schema = _type_to_schema(inner)
        return {"anyOf": [inner_schema, {"type": "null"}]} if inner_schema else {}

    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is str:
        return {"type": "string"}

    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is list:
        item_tp = args[0] if args else Any
        item_schema = _type_to_schema(item_tp)
        return {"type": "array", "items": item_schema} if item_schema else {"type": "array"}
    if origin is dict:
        return {"type": "object"}

    return {}


def _coerce_value(name: str, val: Any, tp: Any) -> Any:
    if tp is Any or tp is inspect.Parameter.empty:
        return val

    is_opt, inner = _unwrap_optional(tp)
    if is_opt:
        if val is None:
            return None
        return _coerce_value(name, val, inner)

    if tp is bool:
        if isinstance(val, bool):
            return val
        raise ToolError(f"parameter {name!r} must be a boolean, got {type(val).__name__}")

    if tp is int:
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        if isinstance(val, float) and val.is_integer():
            return int(val)
        raise ToolError(f"parameter {name!r} must be an integer, got {type(val).__name__}")

    if tp is float:
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        raise ToolError(f"parameter {name!r} must be a number, got {type(val).__name__}")

    if tp is str:
        if isinstance(val, str):
            return val
        raise ToolError(f"parameter {name!r} must be a string, got {type(val).__name__}")

    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is list:
        if not isinstance(val, list):
            raise ToolError(f"parameter {name!r} must be an array, got {type(val).__name__}")
        item_tp = args[0] if args else Any
        return [_coerce_value(f"{name}[{i}]", x, item_tp) for i, x in enumerate(val)]

    if origin is dict:
        if not isinstance(val, dict):
            raise ToolError(f"parameter {name!r} must be an object, got {type(val).__name__}")
        return val

    return val


class ToolRegistry:
    """Lightweight decorator-based registry for typed REAPER CLI tools."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def tool(
        self,
        *,
        description: str = "",
        annotations: ToolAnnotations | None = None,
        name: str | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        annot = annotations or ToolAnnotations()

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or fn.__name__
            sig = inspect.signature(fn)
            hints = typing.get_type_hints(fn)

            properties: dict[str, Any] = {}
            required: list[str] = []
            params: dict[str, _ParamSpec] = {}

            for param_name, param in sig.parameters.items():
                tp = hints.get(param_name, Any)
                prop = dict(_type_to_schema(tp))
                has_default = param.default is not inspect.Parameter.empty
                if has_default:
                    prop["default"] = param.default
                else:
                    required.append(param_name)
                properties[param_name] = prop
                params[param_name] = _ParamSpec(
                    name=param_name,
                    annotation=tp,
                    has_default=has_default,
                    default=param.default if has_default else None,
                )

            input_schema: dict[str, Any] = {
                "type": "object",
                "properties": properties,
            }
            if required:
                input_schema["required"] = required

            desc = description or (inspect.getdoc(fn) or "")
            self._tools[tool_name] = ToolSpec(
                name=tool_name,
                description=desc,
                fn=fn,
                annotations=annot,
                input_schema=input_schema,
                params=params,
            )
            return fn

        return decorator

    def list_tools(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def get_tool(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        spec = self._tools.get(name)
        if spec is None:
            raise ToolError(f"unknown tool: {name!r}")

        raw_args = {} if arguments is None else arguments
        if not isinstance(raw_args, dict):
            raise ToolError("tool arguments must be a JSON object")

        unknown = set(raw_args) - set(spec.params)
        if unknown:
            raise ToolError(
                f"unknown argument(s) for {name}: {', '.join(sorted(unknown))}"
            )

        bound: dict[str, Any] = {}
        missing: list[str] = []
        for pname, pspec in spec.params.items():
            if pname in raw_args:
                bound[pname] = _coerce_value(pname, raw_args[pname], pspec.annotation)
            elif pspec.has_default:
                bound[pname] = pspec.default
            else:
                missing.append(pname)

        if missing:
            raise ToolError(
                f"missing required argument(s) for {name}: {', '.join(missing)}"
            )

        result = spec.fn(**bound)
        if inspect.isawaitable(result):
            return await result
        return result
