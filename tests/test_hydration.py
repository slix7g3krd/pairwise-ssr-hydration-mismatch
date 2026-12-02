import pytest
import fullstack.hydration as mod

CASES = [
    ("hyd_time_baseline", (1,)),
    ("hyd_stable_order", (1,)),
    ("hyd_theme_firstframe", (1,)),
    ("hyd_event_replay", (1,)),
    ("hyd_payload_same", (1,)),
    ("hyd_chunk_commit", (1,)),
    ("load_hydration", (1,)),
    ("build_hydration", (1,)),
    ("render_hydration", (1,)),
    ("validate_hydration", (1,)),
    ("metrics_hydration", (1,)),
    ("audit_hydration", (1,)),
    ("fallback_hydration", (1,)),
    ("determinism_hydration", (1,)),
    ("replay_hydration", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
