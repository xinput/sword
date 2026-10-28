import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
spec = importlib.util.spec_from_file_location("gen_setting_notes", ROOT / "scripts" / "gen_setting_notes.py")
assert spec and spec.loader
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)

JAVA = """
public final class Settings {
    public static final class System extends NameValueTable {
        /**
         * Whether the {@link #FOO} thing is on.
         * <p>
         * Second paragraph, dropped.
         * @hide
         */
        public static final String THING = "thing_enabled";

        private static final Validator THING_VALIDATOR = BOOLEAN_VALIDATOR;

        /**
         * @deprecated Use {@link Global#MOVED} instead
         */
        @Deprecated
        public static final String MOVED = Global.MOVED;
    }

    public static final class Secure extends NameValueTable {
        /**
         * Mode, {@code 0} or {@code 2}. {@hide}
         */
        public static final String MODE = "mode";

        private static final Validator MODE_VALIDATOR =
                new SettingsValidators.DiscreteValueValidator(new String[] {"0", "2"});

        /** Range. */
        public static final String LEVEL = "level";

        public static final Validator LEVEL_VALIDATOR = new InclusiveIntegerRangeValidator(1, 5);
    }

    public static final class Global extends NameValueTable {
        /**
         * Old key.
         * @deprecated gone
         */
        @Deprecated
        public static final String OLD = "old_key";
    }

    public static final class Bookmarks implements BaseColumns {
        /** Not a setting. */
        public static final String TITLE = "title";
    }
}
"""


def test_parse_settings_java() -> None:
    notes = gen.parse(JAVA)
    assert notes == {
        "system": {"thing_enabled": {"doc": "Whether the FOO thing is on.", "accepts": "0 or 1"}},
        "secure": {
            "level": {"doc": "Range.", "accepts": "integer 1 to 5"},
            "mode": {"doc": "Mode, 0 or 2.", "accepts": "one of 0, 2"},
        },
        "global": {"old_key": {"doc": "Old key.", "deprecated": "yes"}},
    }


def test_committed_notes_cover_the_shield_profile_keys() -> None:
    notes = yaml.safe_load((ROOT / "src/sword/web/setting_notes.yaml").read_text())
    example = yaml.safe_load((ROOT / "examples/config.shield.yaml").read_text())
    for s in example["profiles"]["shield"]["settings"]:
        assert notes[s["ns"]][s["key"]]["doc"], s
