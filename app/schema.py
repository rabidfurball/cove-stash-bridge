"""Builds the executable schema from Stash's own schema files.

Two safety nets sit on top of the resolvers in resolvers.py:

* Zero-fill. Stash declares many fields non-null. One null in such a field makes GraphQL drop the whole
  answer, and the TV app then shows an error page. Every non-null field without a value therefore gets
  the type's zero value (0, "", false, [], {}).
* Unsupported operations. A root field without a resolver answers with a clear error instead of null.
"""
import glob
import logging
import os

from ariadne import make_executable_schema
from graphql import (
    GraphQLEnumType,
    GraphQLError,
    GraphQLInterfaceType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLUnionType,
    default_field_resolver,
)

from .mapping import EPOCH

log = logging.getLogger("bridge.schema")
HERE = os.path.dirname(__file__)

_SCALAR_ZERO = {
    "Int": 0, "Float": 0.0, "String": "", "Boolean": False, "ID": "0",
    "Int64": 0, "Time": EPOCH, "Timestamp": EPOCH, "Map": {}, "BoolMap": {}, "PluginConfigMap": {}, "Any": {},
}  # fmt: skip


def load_sdl() -> str:
    files = sorted(glob.glob(os.path.join(HERE, "stash_schema", "**", "*.graphql"), recursive=True))
    files.append(os.path.join(HERE, "extra.graphql"))
    return "\n".join(open(f, encoding="utf-8").read() for f in files)


def _zero(gql_type):
    """The zero value of a non-null type, or None when there is none (interfaces, unions)."""
    if isinstance(gql_type, GraphQLNonNull):
        gql_type = gql_type.of_type
    if isinstance(gql_type, GraphQLList):
        return []
    if isinstance(gql_type, GraphQLScalarType):
        return _SCALAR_ZERO.get(gql_type.name, "")
    if isinstance(gql_type, GraphQLEnumType):
        return next(iter(gql_type.values))
    if isinstance(gql_type, GraphQLObjectType):
        return {}
    return None


def _filling(resolve, zero, where: str, loud: bool):
    def resolver(source, info, **args):
        value = resolve(source, info, **args)
        if value is None:
            if loud:  # objects and enums: worth knowing about, a real value was probably intended
                log.debug("zero-filled %s", where)
            return zero
        return value

    return resolver


def _unsupported(name: str):
    def resolver(source, info, **args):
        raise GraphQLError(f"'{name}' is not supported by the Cove TV bridge")

    return resolver


def _resolve_type(obj, info, abstract_type):
    name = obj.get("__typename") if isinstance(obj, dict) else None
    if name is None:
        raise GraphQLError(f"bridge bug: {abstract_type.name} value without __typename")
    return name


def build(*bindables) -> GraphQLSchema:
    schema = make_executable_schema(load_sdl(), *bindables)
    roots = {t.name for t in (schema.query_type, schema.mutation_type, schema.subscription_type) if t}
    for gql_type in schema.type_map.values():
        if gql_type.name.startswith("__"):
            continue
        if isinstance(gql_type, (GraphQLInterfaceType, GraphQLUnionType)):
            gql_type.resolve_type = _resolve_type
        if not isinstance(gql_type, GraphQLObjectType):
            continue
        for name, field in gql_type.fields.items():
            if gql_type.name in roots:
                if field.resolve is None and gql_type.name != "Subscription":
                    field.resolve = _unsupported(name)
                continue
            if isinstance(field.type, GraphQLNonNull):
                zero = _zero(field.type)
                if zero is not None:
                    inner = field.type.of_type
                    loud = isinstance(inner, (GraphQLObjectType, GraphQLEnumType))
                    field.resolve = _filling(
                        field.resolve or default_field_resolver, zero, f"{gql_type.name}.{name}", loud
                    )
    return schema
