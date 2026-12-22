import re
import secrets
import time
import uuid

from django import forms
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models
from django.db.models.signals import post_save
from django.utils.functional import cached_property

from . import baseconv
from .errors import MalformedTypeIDError

# TypeID (https://github.com/jetify-com/typeid) constraints. The suffix is always
# exactly 26 Crockford base32 characters, and the prefix is lowercase snake_case
# ascii of at most 63 characters that starts and ends with a letter (or is empty).
SUFFIX_LEN = 26
MAX_PREFIX_LEN = 63
SEPARATOR = "_"
LEGAL_PREFIX_RE = re.compile(r"^([a-z]([a-z_]{0,61}[a-z])?)?$")

CODEC = baseconv.base32_crockford

# 26 base32 characters can express 130 bits, so a syntactically valid suffix can
# still overflow a 128-bit UUID. Such values are rejected by an explicit range
# check rather than by the regex, so the error message can say why.
MAX_VALUE = 2**128 - 1


def uuid7():
    """Returns a new UUIDv7 (time-ordered), per RFC 9562.

    Delegates to the stdlib `uuid.uuid7` when available (Python 3.14+); otherwise
    builds one from a millisecond timestamp plus random bits. Used as the default
    value generator for `TypeIDField`, since the TypeID spec requires generated
    ids to decode to a valid UUIDv7.
    """
    if hasattr(uuid, "uuid7"):
        return uuid.uuid7()

    unix_ms = time.time_ns() // 1_000_000
    value = (unix_ms & 0xFFFFFFFFFFFF) << 80  # 48-bit timestamp
    value |= 0x7 << 76  # 4-bit version
    value |= secrets.randbits(12) << 64  # 12 bits rand_a
    value |= 0b10 << 62  # 2-bit variant
    value |= secrets.randbits(62)  # 62 bits rand_b
    return uuid.UUID(int=value)


def get_regex(prefix):
    """Returns a regex matching the TypeIDs of a field with the given prefix.

    The separator is omitted entirely when the prefix is empty, per the spec.
    """
    preamble = f"{prefix}{SEPARATOR}" if prefix else ""
    return re.compile(f"^({re.escape(preamble)})([{CODEC.digits}]{{{SUFFIX_LEN}}})$")


class _TypeIDFormField(forms.CharField):
    """Form field for `TypeIDField`.

    Accepts anything the model field's `to_python` accepts (TypeID strings, raw
    UUID strings) and normalizes the value to the TypeID string form.
    """

    def __init__(self, *, model_field, **kwargs):
        self.model_field = model_field
        super().__init__(**kwargs)

    def prepare_value(self, value):
        # An unsaved instance may still hold its raw UUID default value;
        # display it in the field's canonical string form.
        if isinstance(value, uuid.UUID):
            return self.model_field._to_string(value)
        return value

    def to_python(self, value):
        value = super().to_python(value)
        if value in self.empty_values:
            return value
        return self.model_field.to_python(value)


class TypeIDField(models.UUIDField):
    """A field implementing the TypeID spec, backed by a `UUIDField` column.

    TypeIDs (https://github.com/jetify-com/typeid) are UUIDv7 values rendered in
    Crockford base32 with a lowercase snake_case type prefix, e.g.
    `user_01h455vb4pex5vsknk084sn02q`. This field produces and accepts exactly
    that format while storing the value as a native UUID.

    The encoding (base32), the separator (`_`), and the fixed 26-character zero
    padding are all mandated by the spec and are not configurable. New rows
    default to a freshly generated UUIDv7 (see `uuid7`).

    Arguments:
        prefix: The type prefix, following the TypeID rules: lowercase ascii
            `[a-z_]`, at most 63 characters, starting and ending with a letter.
            May be empty (the default), in which case the separator is omitted.
    """

    def __init__(self, prefix="", *args, **kwargs):
        if not isinstance(prefix, str):
            raise ImproperlyConfigured("prefix must be a string")
        if len(prefix) > MAX_PREFIX_LEN:
            raise ImproperlyConfigured(f"prefix: must be at most {MAX_PREFIX_LEN} characters")
        if not LEGAL_PREFIX_RE.match(prefix):
            raise ImproperlyConfigured(
                "prefix: TypeID prefixes must be empty or lowercase ascii [a-z_], "
                "starting and ending with a letter"
            )
        # The spec dictates the separator and encoding. Reject them explicitly
        # (rather than as an opaque TypeError) so that a field ported over from
        # a configurable library fails with an actionable message.
        for fixed in ("sep", "encoding"):
            if fixed in kwargs:
                raise ImproperlyConfigured(f"`{fixed}` is not configurable on a TypeID field")

        self.prefix = prefix
        self.sep = SEPARATOR
        self.codec = CODEC
        self.re = get_regex(prefix)

        # Expose the pattern without the `^`/`$` boundaries, for use in places
        # where they would interfere (like urlpatterns).
        self.re_pattern = self.re.pattern[1:-1]

        kwargs.setdefault("default", uuid7)
        super().__init__(*args, **kwargs)

    def _to_string(self, uid):
        """Renders a UUID (or anything convertible to one) as this field's TypeID."""
        if not isinstance(uid, uuid.UUID):
            uid = uuid.UUID(uid) if isinstance(uid, str) else uuid.UUID(int=uid)
        encoded = CODEC.encode(uid.int).rjust(SUFFIX_LEN, CODEC.digits[0])
        if not self.prefix:
            return encoded
        return f"{self.prefix}{self.sep}{encoded}"

    def _validate_string_internal(self, s):
        if not isinstance(s, str):
            raise MalformedTypeIDError("value must be a string")
        if not s:
            raise MalformedTypeIDError("value must be non-empty")
        m = self.re.match(s)
        if not m:
            raise MalformedTypeIDError(
                f"value does not match expected regex {repr(self.re.pattern)}"
            )
        _, encoded = m.groups()
        # A full-length suffix can decode above the 128-bit UUID range; reject it
        # here rather than letting `uuid.UUID(int=...)` raise deep in the stack.
        value = CODEC.decode(encoded)
        if not 0 <= value <= MAX_VALUE:
            raise MalformedTypeIDError(
                f"decoded value {value} is out of range for a UUID (must be < 2**128)"
            )
        return encoded

    def validate_string(self, strval):
        """Validates a string against this field's configuration.

        Raises `MalformedTypeIDError` on any error.
        """
        # Implemented by wrapping `_validate_string_internal` and stripping away
        # the return value, because we need access to the retval internally (but
        # don't want public clients to depend on it).
        self._validate_string_internal(strval)

    def _validate_typeid(self, value):
        try:
            self._validate_string_internal(value)
        except MalformedTypeIDError as e:
            raise ValidationError(str(e), code="invalid") from e

    @cached_property
    def validators(self):
        # String values are validated as TypeIDs. User-supplied validators
        # (the `validators=[...]` field argument) always run.
        def typeid_validator(value):
            if isinstance(value, str):
                self._validate_typeid(value)

        return [typeid_validator, *self._validators]

    def _to_uuid(self, value):
        """Converts a value to a `uuid.UUID`, accepting TypeIDs, UUIDs, and raw UUID strings.

        Raises `MalformedTypeIDError` for unsupported types, and `ValueError` for
        strings that are neither valid TypeIDs nor valid raw UUIDs.
        """
        if isinstance(value, uuid.UUID):
            return value
        if isinstance(value, str):
            if self.re.match(value):
                encoded = self._validate_string_internal(value)
                return uuid.UUID(int=CODEC.decode(encoded))
            return uuid.UUID(value)
        raise MalformedTypeIDError(f"cannot convert {type(value).__name__} value to a UUID")

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        if isinstance(value, str):
            value = uuid.UUID(value)
        return self._to_string(value)

    def get_prep_value(self, value):
        if not value:
            return None
        if isinstance(value, uuid.UUID):
            return value
        if isinstance(value, str):
            try:
                return self._to_uuid(value)
            except (MalformedTypeIDError, ValueError) as e:
                raise ValidationError(
                    f"the value {repr(value)} is not valid: {e}", code="invalid"
                ) from e
        return value

    def get_db_prep_value(self, value, connection, prepared=False):
        if value is None:
            return None
        if not isinstance(value, uuid.UUID):
            try:
                value = self._to_uuid(value)
            except (MalformedTypeIDError, ValueError) as e:
                raise ValidationError(
                    f"the value {repr(value)} is not valid: {e}", code="invalid"
                ) from e
        if connection.features.has_native_uuid_field:
            return value
        return value.hex

    def to_python(self, value):
        if value is None:
            return None
        if isinstance(value, str) and self.re.match(value):
            self._validate_typeid(value)  # also enforces the 128-bit range
            return value
        if isinstance(value, uuid.UUID):
            return self._to_string(value)
        if isinstance(value, str):
            try:
                return self._to_string(uuid.UUID(value))
            except (AttributeError, ValueError) as e:
                raise ValidationError(
                    f"The value {repr(value)} is not valid for this field",
                    code="invalid",
                ) from e
        raise ValidationError(
            f"The value {repr(value)} is not valid for this field",
            code="invalid",
        )

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        kwargs["prefix"] = self.prefix
        # Our built-in default generator is implied by the field type; keep it out
        # of migrations.
        if "default" in kwargs and kwargs["default"] is uuid7:
            del kwargs["default"]
        return name, path, args, kwargs

    def contribute_to_class(self, cls, name, **kwargs):
        super().contribute_to_class(cls, name, **kwargs)

        def typeid_post_save(sender, instance, created, raw, **kwargs):
            if raw:
                return
            nonlocal name
            val = getattr(instance, name)
            if val is None or (isinstance(val, str) and self.re.match(val)):
                # Already `None`, or already in this field's string form.
                return
            # Anything else the instance still holds (the raw `uuid.UUID` default,
            # or a raw UUID string assigned directly) is normalized here, so that
            # reading the attribute back after a save always gives a TypeID.
            try:
                setattr(instance, name, self._to_string(self._to_uuid(val)))
            except (MalformedTypeIDError, ValueError):
                # The value was not written by this save (e.g. a field left out of
                # `update_fields`), so it was never validated. Leave it as the
                # caller set it rather than raising from a signal handler.
                pass

        post_save.connect(typeid_post_save, sender=cls, weak=False)

    def pre_save(self, model_instance, add):
        value = getattr(model_instance, self.attname)
        if isinstance(value, str) and self.re.match(value):
            # Return the decoded UUID for the query without mutating the
            # instance, so a failed save doesn't leave a raw UUID on it.
            try:
                return self._to_uuid(value)
            except MalformedTypeIDError as e:
                # e.g. a regex-matching string that decodes out of range; raise
                # the same error type as the other write paths.
                raise ValidationError(
                    f"the value {repr(value)} is not valid: {e}", code="invalid"
                ) from e
        return super().pre_save(model_instance, add)

    def formfield(self, **kwargs):
        # `models.UUIDField` would default this to `forms.UUIDField`, which
        # rejects the prefixed strings this field renders. Use a CharField-based
        # form field that accepts and normalizes TypeID strings instead.
        return super().formfield(**{"form_class": _TypeIDFormField, "model_field": self, **kwargs})
