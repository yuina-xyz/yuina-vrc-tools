import pytest

from core import topics


@pytest.mark.parametrize("topic", [
    "axis.out.pedal.accelerator", "axis.out.pedal.accelerator.curved", "button.in.key.e",
    "state.out.vrc.osc", "cmd.in.vrc.osc", "osc.in.vrc", "osc.out.vrc/avatar/parameters/GestureLeft",
])
def test_valid_topics(topic):
    assert topics.topic_error(topic, allow_pattern=False) is None


@pytest.mark.parametrize("topic", [
    "", "Axis.out.pedal.x", "axis.sideways.pedal.x", "axis.out.pedal", "pedal_input.accelerator",
    "unknown.out.pedal.x", "axis.out.a.b.c.d", "a" * 256, "osc.out.VRC/x",
])
def test_invalid_topics(topic):
    assert topics.topic_error(topic, allow_pattern=False) is not None


@pytest.mark.parametrize("pattern", ["axis.out.pedal.*", "axis.*", "osc.out.vrc/*", "osc.out.vrc/avatar/parameters/*"])
def test_valid_patterns(pattern):
    assert topics.topic_error(pattern, allow_pattern=True) is None


@pytest.mark.parametrize("pattern", ["*", "axis.ped*", "a*b.out.x.y", "axis.out.*.x"])
def test_invalid_patterns(pattern):
    assert topics.topic_error(pattern, allow_pattern=True) is not None


def test_publish_matching_is_prefix_on_bytes():
    assert topics.publish_matches(b"axis.out.pedal.brake", "axis.out.pedal.*")
    assert not topics.publish_matches(b"axis.out.pedals.brake", "axis.out.pedal.*")
    assert topics.publish_matches(b"osc.out.vrc/avatar/parameters/Speed", "osc.out.vrc/*")
    assert topics.publish_matches(b"axis.out.pedal.brake", "axis.out.pedal.brake")
    assert not topics.publish_matches(b"axis.out.pedal.brake.curved", "axis.out.pedal.brake")


def test_peer_matching():
    assert topics.ports_connect("axis.out.pedal.brake", "axis.out.pedal.brake")
    assert topics.ports_connect("axis.out.pedal.brake", "axis.out.*")
    assert topics.ports_connect("osc.out.vrc/avatar/parameters/*", "osc.out.vrc/avatar/parameters/Foo")
    assert topics.ports_connect("osc.out.vrc/*", "osc.out.vrc/avatar/*")
    assert not topics.ports_connect("axis.out.pedal.brake", "button.out.*")


def test_runtime_scope():
    assert topics.within("osc.out.vrc/avatar/parameters/Speed", "osc.out.vrc/*")
    assert topics.within("axis.out.pedal.*", "axis.*")
    assert not topics.within("button.out.x.y", "axis.*")
    assert not topics.within("axis.out.pedal.brake", "axis.out.pedal.clutch")


def test_domain():
    assert topics.domain_of("axis.out.pedal.accelerator") == "pedal"
    assert topics.domain_of("osc.out.vrc/avatar/x") == "vrc"
    assert topics.domain_of("axis.out.*") is None
