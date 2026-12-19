"""Tests that kill the mutants of setup_profile.py that the first tests let live (scripts/mutants_new_modules.py)."""
import pytest
from signalweave_edge import setup_profile as sp
from signalweave_edge.setup_profile import Profile, ProfileError, dumps, load, merge, parse, validate, write


def refused(text):
    with pytest.raises(ProfileError) as err:
        parse(text)
    return err.value.code


def test_the_limits_are_the_documented_ones():
    assert (sp.VERSION, sp.MAX_BYTES, sp.MAX_LIST, sp.MIN_AUDIT_DAYS) == (1, 16384, 32, 30)


@pytest.mark.parametrize("value, ok", [(1, True), (65535, True), (8443, True), (0, False), (65536, False),
                                       (-1, False), ("8443", False), (8443.0, False), (True, False)])
@pytest.mark.parametrize("key", ["api_port", "mqtt_port"])
def test_a_port_is_a_whole_number_from_1_to_65535(key, value, ok):
    text = f"version = 1\n[server]\n{key} = {str(value).lower() if isinstance(value, bool) else repr(value)}\n"
    if isinstance(value, str):
        text = f'version = 1\n[server]\n{key} = "{value}"\n'
    if ok:
        assert getattr(parse(text), key) == value
    else:
        assert refused(text) == "bad_value"
    p = Profile(**{key: value})
    if ok:
        validate(p)
    else:
        with pytest.raises(ProfileError):
            validate(p)


def test_both_ports_are_read_and_both_are_checked():
    p = parse("version = 1\n[server]\napi_port = 1\nmqtt_port = 2\n")
    assert (p.api_port, p.mqtt_port) == (1, 2)
    assert refused("version = 1\n[server]\napi_port = 8443\nmqtt_port = 0\n") == "bad_value"
    assert refused("version = 1\n[server]\napi_port = 0\nmqtt_port = 8883\n") == "bad_value"


@pytest.mark.parametrize("key, value, ok", [("standard", 1, True), ("standard", 3650, True), ("standard", 0, False),
                                            ("standard", 3651, False), ("short", True, False), ("audit", 30, True),
                                            ("audit", 29, False), ("audit", 3650, True), ("ephemeral", 1, True),
                                            ("long", 2.5, False)])
def test_retention_days_are_1_to_3650_and_the_audit_log_keeps_at_least_30(key, value, ok):
    text = f"version = 1\n[retention]\n{key} = {str(value).lower() if isinstance(value, bool) else value}\n"
    if ok:
        assert parse(text).retention == {key: value}
        validate(Profile(retention={key: value}))
    else:
        assert refused(text) == "bad_value"
        with pytest.raises(ProfileError):
            validate(Profile(retention={key: value}))
    with pytest.raises(ProfileError):
        validate(Profile(retention={"nonsense": 5}))


def test_a_list_of_32_names_is_fine_a_33rd_or_a_repeat_is_not():
    nodes = [f"n{i}" for i in range(32)]
    text = "version = 1\n[server]\nnodes = [" + ", ".join(f'"{n}"' for n in nodes) + "]\n"
    assert parse(text).nodes == nodes
    assert refused(text[:-2] + ', "n32"]\n') == "bad_value"
    assert refused('version = 1\n[server]\nnodes = ["a", "a"]\n') == "bad_value"
    assert refused('version = 1\n[server]\nnodes = "a"\n') == "bad_value"
    assert refused("version = 1\n[server]\nnodes = [1]\n") == "bad_value"
    assert refused('version = 1\n[server]\nhosts = ["bad host"]\n') == "bad_value"
    with pytest.raises(ProfileError):
        validate(Profile(nodes=nodes + ["n32"]))
    validate(Profile(nodes=nodes))


def test_a_node_id_and_a_stack_and_sensor_modes_are_closed_lists():
    assert parse('version = 1\n[edge]\nnode_id = "porch"\n').node_id == "porch"
    assert refused('version = 1\n[edge]\nnode_id = "Porch"\n') == "bad_value"
    assert refused("version = 1\n[edge]\nnode_id = 5\n") == "bad_value"
    assert refused('version = 1\n[server]\nstack = "huge"\n') == "bad_value"
    assert parse('version = 1\n[server]\nstack = "full"\n').stack == "full"
    assert refused('version = 1\n[sensors]\ngps = "maybe"\n') == "bad_value"
    assert parse('version = 1\n[sensors]\ngps = "none"\nsdr = "real"\n').sensors == {"gps": "none", "sdr": "real"}
    with pytest.raises(ProfileError):
        validate(Profile(node_id=5))
    with pytest.raises(ProfileError):
        validate(Profile(node_id="Bad"))
    with pytest.raises(ProfileError):
        validate(Profile(sensors={"gps": "bogus"}))
    with pytest.raises(ProfileError):
        validate(Profile(sensors={"xyz": "real"}))
    with pytest.raises(ProfileError):
        validate(Profile(stack="huge"))
    validate(Profile(node_id="porch", sensors={"cam": "simulated"}, stack="server"))


def test_the_size_limit_is_16_kib_of_bytes_not_characters():
    head = "version = 1\n# "
    exact = head + "x" * (sp.MAX_BYTES - len(head) - 1) + "\n"
    assert len(exact.encode()) == sp.MAX_BYTES and parse(exact) == Profile()
    assert refused(exact + "#") == "too_big"
    wide = head + "é" * ((sp.MAX_BYTES - len(head)) // 2) + "\n"  # two bytes each: over the limit as bytes
    assert len(wide) < sp.MAX_BYTES < len(wide.encode()) + 2 and refused(wide + "é") == "too_big"


def test_a_file_one_byte_over_is_refused_and_one_at_the_limit_is_read(tmp_path):
    head = b"version = 1\n# "
    f = tmp_path / "p.toml"
    f.write_bytes(head + b"x" * (sp.MAX_BYTES - len(head) - 1) + b"\n")
    assert load(f) == Profile()
    f.write_bytes(head + b"x" * (sp.MAX_BYTES - len(head)) + b"\n")
    with pytest.raises(ProfileError) as err:
        load(f)
    assert err.value.code == "too_big"
    f.write_bytes(head + b"x" * (5 * sp.MAX_BYTES))
    with pytest.raises(ProfileError) as err:
        load(f)
    assert err.value.code == "too_big"
    f.write_bytes(b"\xff\xfe")
    with pytest.raises(ProfileError) as err:
        load(f)
    assert err.value.code == "unreadable"
    with pytest.raises(ProfileError) as err:
        load(tmp_path / "missing.toml")
    assert err.value.code == "unreadable"


def test_the_text_written_is_what_the_reader_gives_back_in_a_fixed_order():
    p = Profile(api_port=8443, mqtt_port=8883, stack="full", hosts=["sw.lan"], nodes=["porch", "gate"],
                retention={"audit": 400, "short": 5}, node_id="porch", sensors={"wx": "none", "gps": "real"})
    text = dumps(p)
    assert parse(text) == p
    assert text.index("[server]") < text.index("[retention]") < text.index("[edge]") < text.index("[sensors]")
    assert text.index("short = 5") < text.index("audit = 400") and text.index("gps =") < text.index("wx =")
    assert dumps(Profile()) == dumps(Profile())
    assert "[server]" not in dumps(Profile(retention={"short": 5}))
    with pytest.raises(ProfileError):
        dumps(Profile(api_port=0))


def test_merge_lets_the_second_decide_and_keeps_both_lists_and_maps(tmp_path):
    base = Profile(api_port=1, stack="server", hosts=["a", "b"], nodes=["n1"], retention={"short": 3, "long": 9},
                   node_id="x", sensors={"gps": "real", "sdr": "none"})
    over = Profile(api_port=2, hosts=["b", "c"], retention={"short": 4}, sensors={"gps": "none", "cam": "real"})
    out = merge(base, over)
    assert out == Profile(api_port=2, mqtt_port=None, stack="server", hosts=["a", "b", "c"], nodes=["n1"],
                          retention={"short": 4, "long": 9}, node_id="x",
                          sensors={"gps": "none", "sdr": "none", "cam": "real"})
    assert base.sensors == {"gps": "real", "sdr": "none"} and base.retention == {"short": 3, "long": 9}  # untouched
    assert merge(Profile(), Profile(mqtt_port=7, node_id="y", stack="full")).node_id == "y"
    assert merge(Profile(), Profile(mqtt_port=7)).mqtt_port == 7


def test_writing_says_what_it_did_and_never_replaces_a_file_that_is_not_a_profile(tmp_path):
    f = tmp_path / "p.toml"
    p = Profile(api_port=8443)
    assert write(f, p) == "created" and write(f, p) == "kept"
    assert write(f, Profile(api_port=9000)) == "replaced" and parse(f.read_text()).api_port == 9000
    assert not list(tmp_path.glob("*.tmp"))
    f.write_text("this is not toml = = =")
    with pytest.raises(ProfileError) as err:
        write(f, p)
    assert err.value.code == "exists_not_profile" and f.read_text() == "this is not toml = = ="
