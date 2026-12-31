"""Tool-supplied strings must never change the structure of generated Lua.

Covers the serializer (``lua_str``), the identifier/integer validators, and
every builder that accepts a string, dict or list — each is fed hostile
values and must either reject them or emit Lua whose code skeleton (all
tokens outside string literals) is identical to the benign case.

A small Lua lexer in this file does the structural comparison, so the tests
need neither a Lua interpreter nor a running game.
"""

import asyncio
import inspect
import re

import pytest

from civ_mcp import game_lifecycle
from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.lua._helpers import _bail, lua_ident, lua_int, lua_str

# ---------------------------------------------------------------------------
# Minimal Lua lexer: split source into code skeleton + decoded string literals
# ---------------------------------------------------------------------------

_SHORT = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "\\": "\\",
    '"': '"',
    "'": "'",
    "\n": "\n",
}
_LONG_OPEN = re.compile(r"\[(=*)\[")


def lua_skeleton(src: str) -> tuple[str, list[str]]:
    """Return (code with every string literal replaced by ``S``, literals).

    Follows Lua 5.1 lexical rules for comments, quoted strings (with
    backslash and ``\\ddd`` escapes) and long-bracket strings. Raises
    ``AssertionError`` on anything Lua would reject: an unterminated string,
    a raw newline inside a quoted string, or an unknown escape.
    """
    out: list[str] = []
    strings: list[str] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if src.startswith("--", i):
            m = _LONG_OPEN.match(src, i + 2)
            if m:
                close = "]" + m.group(1) + "]"
                j = src.find(close, m.end())
                assert j >= 0, "unterminated long comment"
                i = j + len(close)
            else:
                j = src.find("\n", i)
                i = n if j < 0 else j
            continue
        m = _LONG_OPEN.match(src, i)
        if m:
            close = "]" + m.group(1) + "]"
            j = src.find(close, m.end())
            assert j >= 0, "unterminated long string"
            strings.append(src[m.end() : j])
            out.append("S")
            i = j + len(close)
            continue
        if c in "\"'":
            buf: list[str] = []
            j = i + 1
            while True:
                assert j < n, "unterminated string literal"
                d = src[j]
                if d == "\\":
                    assert j + 1 < n, "dangling backslash"
                    e = src[j + 1]
                    if e.isdigit():
                        k = j + 1
                        while k < n and k < j + 4 and src[k].isdigit():
                            k += 1
                        code = int(src[j + 1 : k])
                        assert code < 256, "decimal escape too large"
                        buf.append(chr(code))
                        j = k
                    else:
                        assert e in _SHORT, f"invalid escape \\{e}"
                        buf.append(_SHORT[e])
                        j += 2
                elif d == c:
                    break
                else:
                    assert d != "\n", "raw newline inside quoted string"
                    buf.append(d)
                    j += 1
            strings.append("".join(buf))
            out.append("S")
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out), strings


def lua_eval_literal(literal: str) -> str:
    """Decode a single Lua string literal; fail if it is more than that."""
    skeleton, strings = lua_skeleton(literal)
    assert skeleton == "S", f"not a single string literal: {literal!r}"
    return strings[0]


# Values an agent (or a save file's name) could contain. Each would alter the
# generated program if interpolated raw.
HOSTILE = [
    'x"; print("PWNED") --',
    'x\\"; print("PWNED") --',
    "x\\",
    'x\nprint("PWNED")',
    'x\r\nprint("PWNED")',
    'x]] print("PWNED") --[[',
    "x' .. os.exit() .. '",
    'x\x00"; print("PWNED")',
    'Zoë—存档 "quoted" \\ end',
    'x\x1b9"',
]
BENIGN = "ZZZ_PLACEHOLDER"


# ---------------------------------------------------------------------------
# lua_str
# ---------------------------------------------------------------------------


class TestLuaStr:
    def test_plain_ascii_is_unchanged(self):
        assert lua_str("0_MCP_0079") == '"0_MCP_0079"'
        assert lua_str("") == '""'

    def test_quotes_and_backslashes(self):
        assert lua_str('a"b') == '"a\\"b"'
        assert lua_str("a\\b") == '"a\\\\b"'
        # backslash followed by a quote must not turn into an escaped quote
        assert lua_str('a\\"b') == '"a\\\\\\"b"'
        assert lua_str("trailing\\") == '"trailing\\\\"'
        # single quotes need no escaping inside a double-quoted literal
        assert lua_str("it's") == '"it\'s"'

    def test_newlines_and_tabs(self):
        assert lua_str("a\nb") == '"a\\nb"'
        assert lua_str("a\r\nb") == '"a\\r\\nb"'
        assert lua_str("a\tb") == '"a\\tb"'
        assert "\n" not in lua_str("a\nb")
        assert "\r" not in lua_str("a\rb")

    def test_long_bracket_terminator_is_inert(self):
        s = "x]] y ]=] z [[ w"
        assert lua_str(s) == f'"{s}"'
        assert lua_eval_literal(lua_str(s)) == s

    def test_non_ascii_round_trips(self):
        for s in ("Zoë", "存档_01", "München — Spiel", "😀 save", "naïve 'q' \"dq\""):
            lit = lua_str(s)
            assert lua_eval_literal(lit) == s
            # the literal is what goes on the wire: it must encode as UTF-8
            lit.encode("utf-8")

    def test_control_chars_use_three_digit_decimal_escapes(self):
        assert lua_str("\x00") == '"\\000"'
        assert lua_str("\x01") == '"\\001"'
        assert lua_str("\x7f") == '"\\127"'
        # a digit after the escape must not be absorbed into it
        assert lua_str("\x019") == '"\\0019"'
        assert lua_eval_literal(lua_str("\x019")) == "\x019"
        assert lua_eval_literal(lua_str("\x1b[0m")) == "\x1b[0m"

    def test_nul_never_reaches_the_frame(self):
        # tuner_client terminates each frame with NUL
        assert "\x00" not in lua_str("a\x00b")
        assert lua_eval_literal(lua_str("a\x00b")) == "a\x00b"

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_hostile_values_stay_one_literal(self, payload):
        lit = lua_str(payload)
        assert lua_eval_literal(lit) == payload
        # and stay one literal when embedded in a statement
        skeleton, strings = lua_skeleton(f"if s.Name == {lit} then load() end")
        assert skeleton == "if s.Name == S then load() end"
        assert strings == [payload]

    def test_rejects_non_strings_and_lone_surrogates(self):
        with pytest.raises(ValueError):
            lua_str(123)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            lua_str("bad\ud800")


class TestLuaIdent:
    @pytest.mark.parametrize(
        "ok",
        ["UNIT_WARRIOR", "POLICY_AGOGE", "YIELD_GOLD", "TECH_POTTERY", "A", "_x1"],
    )
    def test_accepts_type_names(self, ok):
        assert lua_ident(ok) == ok

    def test_accepts_mixed_case_identifiers(self):
        # modded content does not always use upper case; still injection-safe
        assert lua_ident("unit_warrior") == "unit_warrior"
        assert lua_ident("Building_Custom2") == "Building_Custom2"

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "1ABC",
            "UNIT WARRIOR",
            "UNIT-WARRIOR",
            "UNIT_WARRIOR\n",
            'UNIT"',
            "UNIT]]",
            "ÜNIT",
            "a.b",
            *HOSTILE,
        ],
    )
    def test_rejects_everything_else(self, bad):
        with pytest.raises(ValueError):
            lua_ident(bad, "item_name")

    def test_error_names_the_parameter(self):
        with pytest.raises(ValueError, match="item_name"):
            lua_ident("no good", "item_name")

    def test_rejects_non_strings(self):
        with pytest.raises(ValueError):
            lua_ident(None)  # type: ignore[arg-type]


class TestLuaInt:
    def test_accepts_integers(self):
        assert lua_int(5) == 5
        assert lua_int(-123456) == -123456
        assert lua_int("42") == 42
        assert lua_int(3.0) == 3

    @pytest.mark.parametrize(
        "bad", ["1; os.exit()", "x", 1.5, None, True, [1], {"a": 1}, "1e3", ""]
    )
    def test_rejects_non_integers(self, bad):
        with pytest.raises(ValueError):
            lua_int(bad, "votes")


class TestBail:
    def test_static_message_is_unchanged(self):
        assert _bail("ERR:NO_SESSION") == (
            'print("ERR:NO_SESSION"); print("---END---"); return'
        )

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_message_is_serialised(self, payload):
        skeleton, strings = lua_skeleton(_bail(f"ERR:NOT_FOUND|{payload}"))
        assert skeleton == "print(S); print(S); return"
        assert strings == [f"ERR:NOT_FOUND|{payload}", "---END---"]


# ---------------------------------------------------------------------------
# Every builder that takes a string
# ---------------------------------------------------------------------------


def _string_builders():
    """(name, fn, index of str param) for each str parameter of each builder."""
    cases = []
    for name in sorted(dir(lq)):
        if not name.startswith("build_"):
            continue
        fn = getattr(lq, name)
        params = list(inspect.signature(fn).parameters.values())
        for idx, p in enumerate(params):
            if p.annotation in (str, "str"):
                cases.append(pytest.param(fn, idx, id=f"{name}:{p.name}"))
    return cases


# Benign values that reach the main template of each builder (not an early
# "unknown type" branch), so the hostile run exercises the same code path.
_BENIGN_BY_PARAM = {
    "item_type": "UNIT",
    "yield_type": "YIELD_GOLD",
    "response": "POSITIVE",
    "action": "keep",
    "mission_type": "COUNTERSPY",
    "alliance_type": "MILITARY",
    "op": "WAR",
}


def _call(fn, str_idx: int, value: str) -> str:
    args = []
    for idx, p in enumerate(inspect.signature(fn).parameters.values()):
        if idx == str_idx:
            args.append(value)
        elif p.annotation in (str, "str"):
            args.append(_BENIGN_BY_PARAM.get(p.name, BENIGN))
        elif p.default is not inspect.Parameter.empty:
            args.append(p.default)
        else:
            args.append(7)
    return fn(*args)


class TestBuildersResistInjection:
    def test_there_are_string_builders_to_check(self):
        # guards against the introspection silently matching nothing
        assert len(_string_builders()) >= 25

    @pytest.mark.parametrize("fn,str_idx", _string_builders())
    @pytest.mark.parametrize("payload", HOSTILE)
    def test_hostile_string_cannot_change_structure(self, fn, str_idx, payload):
        param = list(inspect.signature(fn).parameters.values())[str_idx]
        benign = _call(fn, str_idx, _BENIGN_BY_PARAM.get(param.name, BENIGN))
        try:
            benign_unknown = _call(fn, str_idx, BENIGN)
        except ValueError:
            # allowlist builders reject any value they do not know
            benign_unknown = benign
        try:
            hostile = _call(fn, str_idx, payload)
        except ValueError:
            return  # rejected before any Lua was generated
        assert "\x00" not in hostile
        skeleton, strings = lua_skeleton(hostile)
        # Same program as for a harmless value: either the normal template or
        # the builder's own "unknown value" branch.
        assert skeleton in (lua_skeleton(benign)[0], lua_skeleton(benign_unknown)[0])
        assert "PWNED" not in skeleton
        assert "os.exit" not in skeleton

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_unknown_item_type_is_echoed_safely(self, payload):
        lua = lq.build_purchase_item(1, payload, "UNIT_WARRIOR", "YIELD_GOLD")
        skeleton, strings = lua_skeleton(lua)
        assert skeleton == "print(S); print(S); return"
        assert payload in strings[0]

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_unknown_spy_mission_is_echoed_safely(self, payload):
        lua = lq.build_spy_mission(1, payload, 2, 3)
        skeleton, strings = lua_skeleton(lua)
        assert skeleton == "print(S) print(S)"
        assert payload in strings[0]
        assert "Valid missions" in strings[0]


class TestStructuredArguments:
    """Builders whose strings arrive inside dicts/lists parsed from tool input."""

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_set_policies_rejects_hostile_policy(self, payload):
        with pytest.raises(ValueError):
            lq.build_set_policies({0: payload})

    def test_set_policies_rejects_hostile_slot(self):
        with pytest.raises(ValueError):
            lq.build_set_policies({"0); os.exit() --": "POLICY_AGOGE"})  # type: ignore[dict-item]

    def test_set_policies_none_still_clears(self):
        lua = lq.build_set_policies({1: "none"})
        assert "table.insert(clearList, 1)" in lua

    @pytest.mark.parametrize("payload", HOSTILE)
    @pytest.mark.parametrize(
        "item",
        [
            lambda p: {"type": "RESOURCE", "name": p, "amount": 1, "duration": 30},
            lambda p: {"type": "AGREEMENT", "subtype": p},
            lambda p: {"type": p, "amount": 1},
            lambda p: {"type": "GOLD", "amount": p, "duration": 0},
            lambda p: {"type": "GOLD", "amount": 5, "duration": p},
            lambda p: {"type": "CITY", "city_id": p},
        ],
    )
    def test_trade_items_reject_hostile_fields(self, item, payload):
        for build in (lq.build_propose_trade, lq.build_test_trade):
            with pytest.raises(ValueError):
                build(1, [item(payload)], [])
            with pytest.raises(ValueError):
                build(1, [], [item(payload)])

    @pytest.mark.parametrize("payload", HOSTILE)
    @pytest.mark.parametrize("key", ["hash", "option", "target", "votes"])
    def test_wc_votes_reject_hostile_values(self, key, payload):
        vote = {"hash": 123, "option": 1, "target": 0, "votes": 2}
        vote[key] = payload
        with pytest.raises(ValueError):
            lq.build_register_wc_voter([vote])

    def test_wc_votes_reject_wrong_shapes(self):
        with pytest.raises(ValueError):
            lq.build_register_wc_voter(["not a dict"])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            lq.build_register_wc_voter({"hash": 1})  # type: ignore[arg-type]

    def test_wc_votes_accept_numeric_strings(self):
        lua = lq.build_register_wc_voter(
            [{"hash": "-99", "option": 2, "target": 3.0, "votes": "4"}]
        )
        assert '["-99"] = {o=2, t=3, v=4}' in lua


# ---------------------------------------------------------------------------
# Save names (free text → serialised when placed in Lua)
# ---------------------------------------------------------------------------


class _RecordingConn:
    """Captures generated Lua; answers the load poll with FOUND."""

    gamecore_index = 1
    ingame_index = 2

    def __init__(self):
        self.sent: list[str] = []

    async def execute_write(self, lua, timeout=5.0):
        self.sent.append(lua)
        return ["QUERY_SENT"] if len(self.sent) == 1 else ["RESULT|FOUND"]

    execute_read = execute_write


def _load_lua(save_name: str, monkeypatch) -> str:
    """The Lua that the load tier generates for ``save_name``."""

    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    conn = _RecordingConn()
    assert asyncio.run(game_lifecycle._request_lua_load(conn, save_name)) == "FOUND"
    return conn.sent[0]


class TestSaveNames:
    def test_plain_name_is_embedded_verbatim(self, monkeypatch):
        assert (
            'if s.Name == "0_MCP_0079" or s.Name == "0_MCP_0079.Civ6Save" then'
            in _load_lua("0_MCP_0079", monkeypatch)
        )

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_load_game_save_serialises_the_name(self, payload, monkeypatch):
        benign = lua_skeleton(_load_lua("AutoSave_0001", monkeypatch))[0]
        lua = _load_lua(payload, monkeypatch)
        skeleton, strings = lua_skeleton(lua)
        assert skeleton == benign
        assert payload in strings
        assert payload + ".Civ6Save" in strings
        assert "\x00" not in lua

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_run_lua_being_disabled_makes_no_difference(self, payload, monkeypatch):
        """CIV_MCP_DISABLE_LUA only removes the run_lua tool; this path must
        be safe on its own either way."""
        monkeypatch.delenv("CIV_MCP_DISABLE_LUA", raising=False)
        enabled = _load_lua(payload, monkeypatch)
        monkeypatch.setenv("CIV_MCP_DISABLE_LUA", "1")
        disabled = _load_lua(payload, monkeypatch)
        assert enabled == disabled
        assert (
            lua_skeleton(disabled)[0]
            == (lua_skeleton(_load_lua("AutoSave_0001", monkeypatch))[0])
        )

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_tool_entry_point_rejects_or_serialises(self, payload, monkeypatch):
        """load_game_save() refuses names that are paths before any Lua is
        sent; every other name reaches the game as string literals only."""

        async def no_sleep(_):
            return None

        monkeypatch.setattr(asyncio, "sleep", no_sleep)
        monkeypatch.setattr("sys.platform", "win32")
        conn = _RecordingConn()
        result = asyncio.run(game_lifecycle.load_game_save(conn, payload))
        if result.startswith("Error:"):
            assert conn.sent == []
            assert any(c in payload for c in "/\\\x00")
        else:
            assert (
                lua_skeleton(conn.sent[0])[0]
                == (lua_skeleton(_load_lua("AutoSave_0001", monkeypatch))[0])
            )

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_save_game_serialises_the_name(self, payload):
        benign_conn, conn = _RecordingConn(), _RecordingConn()
        asyncio.run(game_lifecycle.save_game(benign_conn, "0_MCP_0001"))
        asyncio.run(game_lifecycle.save_game(conn, payload))
        skeleton, strings = lua_skeleton(conn.sent[0])
        assert skeleton == lua_skeleton(benign_conn.sent[0])[0]
        assert strings[0] == payload
        assert strings[1] == f"OK|{payload}"

    def test_load_save_index_must_be_an_integer(self):
        conn = _RecordingConn()
        with pytest.raises(ValueError):
            asyncio.run(game_lifecycle.load_save(conn, "1; os.exit()"))  # type: ignore[arg-type]
        assert conn.sent == []


# ---------------------------------------------------------------------------
# GameState methods that add their own inline Lua
# ---------------------------------------------------------------------------


class _NoCallConn:
    async def execute_write(self, lua, timeout=5.0):
        raise AssertionError("Lua was sent for an invalid name")

    execute_read = execute_write


class TestGameStateInlineLua:
    @pytest.mark.parametrize("payload", HOSTILE)
    def test_invalid_names_are_rejected_before_any_lua_is_sent(self, payload):
        gs = GameState.__new__(GameState)
        gs.conn = _NoCallConn()
        for call in (
            lambda: gs.set_research(payload),
            lambda: gs.set_civic(payload),
            lambda: gs.promote_governor(payload, "GOVERNOR_PROMOTION_X"),
            lambda: gs.promote_governor("GOVERNOR_THE_EDUCATOR", payload),
            lambda: gs.set_city_production(1, "UNIT", payload),
            lambda: gs.purchase_item(1, "UNIT", payload),
            lambda: gs.improve_tile(1, payload),
            lambda: gs.set_policies({0: payload}),
        ):
            with pytest.raises(ValueError):
                asyncio.run(call())


class TestLexerSelfCheck:
    """The structural checks above are only as good as the lexer."""

    def test_detects_a_real_injection(self):
        raw = 'if s.Name == "x"; print("PWNED") --" then load() end'
        assert lua_skeleton(raw)[0] != "if s.Name == S then load() end"

    def test_rejects_raw_newline_in_string(self):
        with pytest.raises(AssertionError):
            lua_skeleton('print("a\nb")')

    def test_handles_comments_and_long_strings(self):
        skeleton, strings = lua_skeleton(
            'a = "x" -- trailing "comment"\nb = [[long ]=] str]] --[[ block ]] c = 1'
        )
        assert skeleton == "a = S \nb = S  c = 1"
        assert strings == ["x", "long ]=] str"]
