import pytest
import web.poster as mod

CASES = [
    ("pst_text_wrap", (1,)),
    ("pst_qr_safearea", (1,)),
    ("pst_permission_first", (1,)),
    ("pst_draw_reset", (1,)),
    ("pst_theme_color", (1,)),
    ("pst_export_ratio", (1,)),
    ("load_poster", (1,)),
    ("build_poster", (1,)),
    ("render_poster", (1,)),
    ("validate_poster", (1,)),
    ("metrics_poster", (1,)),
    ("audit_poster", (1,)),
    ("fallback_poster", (1,)),
    ("determinism_poster", (1,)),
    ("replay_poster", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
