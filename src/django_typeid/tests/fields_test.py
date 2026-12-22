"""Tests for TypeIDField, including the official TypeID spec conformance vectors.

The `VALID_VECTORS` and `INVALID_*` constants are taken verbatim from the TypeID
spec's `valid.yml` / `invalid.yml` conformance suites:
https://github.com/jetify-com/typeid/tree/main/spec
"""

import uuid

from django import forms
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection
from django.forms import modelform_factory
from django.test import TestCase

from django_typeid import MalformedTypeIDError, TypeIDField, uuid7
from django_typeid.tests import models

# (name, typeid, prefix, uuid) tuples from the spec's valid.yml.
VALID_VECTORS = [
    ("nil", "00000000000000000000000000", "", "00000000-0000-0000-0000-000000000000"),
    ("one", "00000000000000000000000001", "", "00000000-0000-0000-0000-000000000001"),
    ("ten", "0000000000000000000000000a", "", "00000000-0000-0000-0000-00000000000a"),
    ("sixteen", "0000000000000000000000000g", "", "00000000-0000-0000-0000-000000000010"),
    ("thirty-two", "00000000000000000000000010", "", "00000000-0000-0000-0000-000000000020"),
    ("max-valid", "7zzzzzzzzzzzzzzzzzzzzzzzzz", "", "ffffffff-ffff-ffff-ffff-ffffffffffff"),
    (
        "valid-alphabet",
        "prefix_0123456789abcdefghjkmnpqrs",
        "prefix",
        "0110c853-1d09-52d8-d73e-1194e95b5f19",
    ),
    (
        "valid-uuidv7",
        "prefix_01h455vb4pex5vsknk084sn02q",
        "prefix",
        "01890a5d-ac96-774b-bcce-b302099a8057",
    ),
    (
        "prefix-underscore",
        "pre_fix_00000000000000000000000000",
        "pre_fix",
        "00000000-0000-0000-0000-000000000000",
    ),
]

# Prefixes that must be rejected at field-construction time, from invalid.yml.
INVALID_PREFIXES = [
    "PREFIX",  # uppercase
    "12345",  # numeric
    "pre.fix",  # symbol
    "préfix",  # non-ascii
    "  prefix",  # spaces
    "a" * 64,  # too long (max 63)
    "_prefix",  # leading underscore
    "prefix_",  # trailing underscore
]

# Suffixes (paired with prefix "prefix") that must fail to parse, from invalid.yml.
INVALID_SUFFIXES = [
    "1234567890123456789012345",  # 25 chars, too short
    "123456789012345678901234567",  # 27 chars, too long
    "1234567890123456789012345 ",  # trailing space
    "0123456789ABCDEFGHJKMNPQRS",  # uppercase
    "123456789-123456789-123456",  # hyphens
    "ooooooiiiiiiuuuuuuulllllll",  # letters outside the alphabet
    "i23456789ol23456789oi23456",  # ambiguous crockford letters
    "8zzzzzzzzzzzzzzzzzzzzzzzzz",  # overflows 128 bits (first char > 7)
]


class TestFieldConfiguration(TestCase):
    def test_rejects_bad_prefixes(self):
        for prefix in INVALID_PREFIXES:
            with self.assertRaises(ImproperlyConfigured, msg=f"prefix={prefix!r}"):
                TypeIDField(prefix=prefix)

    def test_rejects_non_string_prefix(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "prefix must be a string"):
            TypeIDField(prefix=123)

    def test_accepts_valid_prefixes(self):
        for prefix in ("", "a", "user", "pre_fix", "a_b_c", "my__type", "a" * 63):
            TypeIDField(prefix=prefix)  # must not raise

    def test_sep_and_encoding_not_configurable(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "`sep` is not configurable"):
            TypeIDField(prefix="user", sep="-")
        with self.assertRaisesMessage(ImproperlyConfigured, "`encoding` is not configurable"):
            TypeIDField(prefix="user", encoding="hex")

    def test_default_is_uuidv7(self):
        field = TypeIDField(prefix="user")
        generated = field.get_default()
        self.assertIsInstance(generated, uuid.UUID)
        self.assertEqual(7, generated.version)

    def test_deconstruct(self):
        field = TypeIDField(prefix="user")
        name, path, args, kwargs = field.deconstruct()
        self.assertEqual("user", kwargs["prefix"])
        # The default is implied by the field type and must not leak into migrations.
        self.assertNotIn("default", kwargs)

    def test_deconstruct_keeps_user_supplied_default(self):
        sentinel = uuid.UUID(int=0)
        field = TypeIDField(prefix="user", default=sentinel)
        name, path, args, kwargs = field.deconstruct()
        self.assertEqual(sentinel, kwargs["default"])

    def test_re_pattern_has_no_boundaries(self):
        field = TypeIDField(prefix="user")
        self.assertTrue(field.re.pattern.startswith("^"))
        self.assertFalse(field.re_pattern.startswith("^"))
        self.assertFalse(field.re_pattern.endswith("$"))


class TestConformance(TestCase):
    def test_valid_vectors_roundtrip(self):
        for name, typeid, prefix, uuid_str in VALID_VECTORS:
            field = TypeIDField(prefix=prefix)
            uid = uuid.UUID(uuid_str)
            # Encoding the UUID must produce exactly the spec's string...
            self.assertEqual(typeid, field._to_string(uid), msg=name)
            # ...and parsing the string must recover the original UUID.
            self.assertEqual(uid, field._to_uuid(typeid), msg=name)
            # The string must also validate cleanly.
            field.validate_string(typeid)

    def test_invalid_suffixes_rejected(self):
        field = TypeIDField(prefix="prefix")
        for suffix in INVALID_SUFFIXES:
            with self.assertRaises(MalformedTypeIDError, msg=repr(suffix)):
                field.validate_string(f"prefix_{suffix}")

    def test_out_of_range_string_rejected_everywhere(self):
        """A regex-valid string that decodes above the 128-bit range is rejected."""
        field = TypeIDField(prefix="prefix")
        over_range = "prefix_8zzzzzzzzzzzzzzzzzzzzzzzzz"
        with self.assertRaises(MalformedTypeIDError):
            field.validate_string(over_range)
        with self.assertRaises(ValidationError):
            field.get_prep_value(over_range)
        with self.assertRaises(ValidationError):
            field.to_python(over_range)

    def test_empty_prefix_rejects_stray_separator(self):
        field = TypeIDField(prefix="")
        for bad in ("_00000000000000000000000000", "_", ""):
            with self.assertRaises(MalformedTypeIDError, msg=repr(bad)):
                field.validate_string(bad)

    def test_nonempty_prefix_rejects_empty_suffix(self):
        field = TypeIDField(prefix="prefix")
        with self.assertRaises(MalformedTypeIDError):
            field.validate_string("prefix_")

    def test_validate_string_rejects_non_strings(self):
        field = TypeIDField(prefix="prefix")
        for bad in (None, 123, uuid.uuid4()):
            with self.assertRaises(MalformedTypeIDError, msg=repr(bad)):
                field.validate_string(bad)


class TestFieldModel(TestCase):
    # prefix_01h455vb4pex5vsknk084sn02q from the spec's valid.yml.
    TEST_UUID = uuid.UUID("01890a5d-ac96-774b-bcce-b302099a8057")
    TEST_TYPEID = "prefix_01h455vb4pex5vsknk084sn02q"

    def test_create_by_uuid(self):
        obj = models.TypeIDModel.objects.create(id=self.TEST_UUID)
        self.assertEqual(self.TEST_TYPEID, obj.id)

    def test_create_by_string(self):
        obj = models.TypeIDModel.objects.create(id=self.TEST_TYPEID)
        self.assertEqual(self.TEST_TYPEID, obj.id)

    def test_create_by_raw_uuid_string(self):
        obj = models.TypeIDModel.objects.create(id=str(self.TEST_UUID))
        self.assertEqual(self.TEST_TYPEID, obj.id)

    def test_save_normalizes_assigned_raw_values(self):
        """Whatever form a value is assigned in, it reads back as a TypeID."""
        obj = models.TypeIDModel.objects.create()
        for assigned in (self.TEST_UUID, str(self.TEST_UUID), self.TEST_TYPEID):
            obj.id = assigned
            obj.save()
            self.assertEqual(self.TEST_TYPEID, obj.id, msg=repr(assigned))

    def test_roundtrip_fetch_by_string(self):
        models.TypeIDModel.objects.create(id=self.TEST_UUID)
        retrieved = models.TypeIDModel.objects.filter(pk=self.TEST_TYPEID).first()
        self.assertIsNotNone(retrieved)
        self.assertEqual(self.TEST_TYPEID, retrieved.id)

    def test_default_generates_valid_typeid(self):
        obj = models.TypeIDModel.objects.create()
        self.assertTrue(obj.id.startswith("prefix_"))
        self.assertEqual(len("prefix_") + 26, len(obj.id))
        # The generated suffix must decode back to a v7 UUID.
        field = models.TypeIDModel._meta.get_field("id")
        self.assertEqual(7, field._to_uuid(obj.id).version)

    def test_invalid_string_rejected(self):
        with self.assertRaises(ValidationError):
            models.TypeIDModel.objects.filter(pk="wrong_abc").first()

    def test_save_with_out_of_range_string_raises_validation_error(self):
        """An out-of-range suffix fails save() with the library's error type."""
        obj = models.TypeIDModel(id="prefix_8zzzzzzzzzzzzzzzzzzzzzzzzz")
        with self.assertRaises(ValidationError):
            obj.save()

    def test_failed_save_leaves_instance_untouched(self):
        obj = models.TypeIDModel(id="prefix_8zzzzzzzzzzzzzzzzzzzzzzzzz")
        with self.assertRaises(ValidationError):
            obj.save()
        self.assertEqual("prefix_8zzzzzzzzzzzzzzzzzzzzzzzzz", obj.id)

    def test_full_clean(self):
        obj = models.TypeIDModel.objects.create(id=self.TEST_UUID)
        obj.full_clean()

    def test_full_clean_rejects_invalid(self):
        obj = models.TypeIDModel.objects.create(id=self.TEST_UUID)
        obj.id = "prefix_0123456789ABCDEFGHJKMNPQRS"  # uppercase suffix
        with self.assertRaises(ValidationError):
            obj.full_clean()

    def test_nil_uuid_roundtrips(self):
        nil = uuid.UUID(int=0)
        obj = models.TypeIDModel.objects.create(id=nil)
        self.assertEqual("prefix_00000000000000000000000000", obj.id)
        retrieved = models.TypeIDModel.objects.filter(pk=obj.id).first()
        self.assertEqual(obj, retrieved)

    def test_empty_prefix_model(self):
        uid = uuid.UUID("00000000-0000-0000-0000-000000000010")
        obj = models.TypeIDModel_NoPrefix.objects.create(id=uid)
        self.assertEqual("0000000000000000000000000g", obj.id)
        retrieved = models.TypeIDModel_NoPrefix.objects.filter(pk=obj.id).first()
        self.assertEqual(obj.id, retrieved.id)


class TestValidators(TestCase):
    TEST_TYPEID = "prefix_01h455vb4pex5vsknk084sn02q"

    def test_user_supplied_validators_run(self):
        seen = []
        field = TypeIDField(prefix="prefix", validators=[seen.append])
        field.run_validators(self.TEST_TYPEID)
        self.assertEqual([self.TEST_TYPEID], seen)

    def test_full_clean_runs_user_supplied_validators(self):
        obj = models.TypeIDModel_WithCustomValidator.objects.create(id=uuid.UUID(int=0))
        self.assertEqual(models.NIL_ID, obj.id)
        with self.assertRaisesMessage(ValidationError, "the nil id is not allowed"):
            obj.full_clean()


class TestDatabasePreparation(TestCase):
    TEST_UUID = uuid.UUID("01890a5d-ac96-774b-bcce-b302099a8057")
    TEST_TYPEID = "prefix_01h455vb4pex5vsknk084sn02q"

    def test_accepts_supported_values(self):
        field = models.TypeIDModel._meta.get_field("id")
        expected = (
            self.TEST_UUID if connection.features.has_native_uuid_field else self.TEST_UUID.hex
        )
        for value in (self.TEST_UUID, self.TEST_TYPEID, str(self.TEST_UUID)):
            self.assertEqual(expected, field.get_db_prep_value(value, connection), msg=repr(value))

    def test_rejects_unsupported_types(self):
        """Unsupported types must raise, not be silently written as NULL."""
        field = models.TypeIDModel._meta.get_field("id")
        for bad in (12345, 1.5, object()):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                field.get_db_prep_value(bad, connection)

    def test_rejects_invalid_strings(self):
        field = models.TypeIDModel._meta.get_field("id")
        for bad in ("prefix_8zzzzzzzzzzzzzzzzzzzzzzzzz", "not-a-uuid", ""):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                field.get_db_prep_value(bad, connection)


class TestFormField(TestCase):
    TEST_UUID = uuid.UUID("01890a5d-ac96-774b-bcce-b302099a8057")
    TEST_TYPEID = "prefix_01h455vb4pex5vsknk084sn02q"

    def test_is_not_a_uuid_form_field(self):
        """`forms.UUIDField` would reject the strings the model field renders."""
        field = models.TypeIDModel._meta.get_field("id")
        self.assertNotIsInstance(field.formfield(), forms.UUIDField)

    def test_accepts_typeid_strings(self):
        form_field = models.TypeIDModel._meta.get_field("id").formfield()
        self.assertEqual(self.TEST_TYPEID, form_field.clean(self.TEST_TYPEID))

    def test_normalizes_raw_uuid_strings(self):
        form_field = models.TypeIDModel._meta.get_field("id").formfield()
        self.assertEqual(self.TEST_TYPEID, form_field.clean(str(self.TEST_UUID)))

    def test_rejects_invalid_strings(self):
        form_field = models.TypeIDModel._meta.get_field("id").formfield()
        for bad in ("wrong_prefix_123", "prefix_!!!!", "prefix_8zzzzzzzzzzzzzzzzzzzzzzzzz"):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                form_field.clean(bad)

    def test_displays_uuid_as_typeid(self):
        """Unsaved instances hold a raw UUID default; it must display as a TypeID."""
        form_field = models.TypeIDModel._meta.get_field("id").formfield()
        self.assertEqual(self.TEST_TYPEID, form_field.prepare_value(self.TEST_UUID))

    def test_modelform_roundtrip(self):
        form_class = modelform_factory(models.TypeIDModel, fields=["id"])
        form = form_class(data={"id": self.TEST_TYPEID})
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save()
        self.assertEqual(self.TEST_TYPEID, obj.id)

    def test_modelform_rejects_invalid_typeid(self):
        form_class = modelform_factory(models.TypeIDModel, fields=["id"])
        form = form_class(data={"id": "prefix_0123456789ABCDEFGHJKMNPQRS"})
        self.assertFalse(form.is_valid())
        self.assertIn("id", form.errors)


class TestUUID7(TestCase):
    def test_uuid7_is_version_7(self):
        u = uuid7()
        self.assertIsInstance(u, uuid.UUID)
        self.assertEqual(7, u.version)
        self.assertEqual(uuid.RFC_4122, u.variant)

    def test_uuid7_values_differ(self):
        self.assertNotEqual(uuid7(), uuid7())

    def test_uuid7_timestamp_advances(self):
        """The leading 48 bits are a millisecond timestamp, so they never go backwards."""
        first, last = uuid7(), uuid7()
        self.assertLessEqual(first.int >> 80, last.int >> 80)
