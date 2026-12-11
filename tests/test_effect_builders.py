"""
Effect Keyword Builder Tests (Phase 2 — suite effets).

Ported from chienchuanw/gma2-mcp@a906bce ``tests/test_effect.py``, adapted to
the fork's export mechanism (``src.commands`` re-exports ``src.commands.functions``).

Covers: Effect, At Effect, EffectAttack, EffectBPM, EffectDecay, EffectDelay,
EffectFade, EffectForm, EffectHigh, EffectHZ, EffectID, EffectLow, EffectPhase,
EffectSec, EffectSpeedGroup, EffectWidth, and SyncEffects command generation.
"""

import src.commands as commands
import src.commands.functions as functions

EFFECT_BUILDERS = [
    "effect",
    "at_effect",
    "effect_attack",
    "effect_bpm",
    "effect_decay",
    "effect_delay",
    "effect_fade",
    "effect_form",
    "effect_high",
    "effect_hz",
    "effect_id",
    "effect_low",
    "effect_phase",
    "effect_sec",
    "effect_speed_group",
    "effect_width",
    "sync_effects",
]


class TestEffectExports:
    """All 17 builders are exported through both __init__ layers."""

    def test_all_builders_in_functions_all(self):
        for name in EFFECT_BUILDERS:
            assert name in functions.__all__, name
            assert hasattr(functions, name), name

    def test_all_builders_in_commands_all(self):
        for name in EFFECT_BUILDERS:
            assert name in commands.__all__, name
            assert hasattr(commands, name), name

    def test_commands_and_functions_share_the_same_objects(self):
        for name in EFFECT_BUILDERS:
            assert getattr(commands, name) is getattr(functions, name), name


class TestEffect:
    """Tests for Effect keyword."""

    def test_effect_with_id(self):
        assert commands.effect(5) == "effect 5"


class TestAtEffect:
    """Tests for at_effect(): applying an effect to the selection (#92).

    A bare ``effect N`` fails silently over telnet on 3.9.60, so applying
    must use the explicit ``at effect N`` form.
    """

    def test_at_effect_with_id(self):
        assert commands.at_effect(5) == "at effect 5"

    def test_at_effect_form_differs_from_bare_effect(self):
        assert commands.at_effect(5) != commands.effect(5)
        assert commands.at_effect(5).startswith("at ")


class TestEffectAttack:
    def test_effect_attack_value(self):
        assert commands.effect_attack(50) == "effectattack 50"


class TestEffectBPM:
    def test_effect_bpm_value(self):
        assert commands.effect_bpm(120) == "effectbpm 120"


class TestEffectDecay:
    def test_effect_decay_value(self):
        assert commands.effect_decay(50) == "effectdecay 50"


class TestEffectDelay:
    def test_effect_delay_value(self):
        assert commands.effect_delay(30) == "effectdelay 30"


class TestEffectFade:
    def test_effect_fade_value(self):
        assert commands.effect_fade(50) == "effectfade 50"


class TestEffectForm:
    def test_effect_form_numeric(self):
        assert commands.effect_form(2) == "effectform 2"

    def test_effect_form_string(self):
        assert commands.effect_form("sin") == "effectform sin"


class TestEffectHigh:
    def test_effect_high_value(self):
        assert commands.effect_high(100) == "effecthigh 100"


class TestEffectHZ:
    def test_effect_hz_value(self):
        assert commands.effect_hz(1.5) == "effecthz 1.5"


class TestEffectID:
    def test_effect_id_value(self):
        assert commands.effect_id(3) == "effectid 3"


class TestEffectLow:
    def test_effect_low_value(self):
        assert commands.effect_low(0) == "effectlow 0"


class TestEffectPhase:
    def test_effect_phase_value(self):
        assert commands.effect_phase(90) == "effectphase 90"


class TestEffectSec:
    def test_effect_sec_value(self):
        assert commands.effect_sec(2) == "effectsec 2"


class TestEffectSpeedGroup:
    """Tests for EffectSpeedGroup keyword."""

    def test_effect_speed_group_is_layer_switch(self):
        """EffectSpeedGroup takes no argument -- it switches the encoder layer
        (manual 10.2.89). ``effectspeedgroup 1`` is Error #27 (#92)."""
        assert commands.effect_speed_group() == "effectspeedgroup"

    def test_effect_speed_group_takes_no_argument(self):
        import inspect

        sig = inspect.signature(commands.effect_speed_group)
        assert len(sig.parameters) == 0


class TestEffectWidth:
    def test_effect_width_value(self):
        assert commands.effect_width(100) == "effectwidth 100"


class TestSyncEffects:
    def test_sync_effects(self):
        assert commands.sync_effects() == "synceffects"

    def test_sync_effects_takes_no_argument(self):
        import inspect

        sig = inspect.signature(commands.sync_effects)
        assert len(sig.parameters) == 0
