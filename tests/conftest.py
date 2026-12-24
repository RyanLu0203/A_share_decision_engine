"""Keep synthetic provider sessions isolated from the operator's access state."""

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolated_provider_home(tmp_path_factory):
    from ashare_decision_engine.data.providers import baostock_session

    directory = tmp_path_factory.mktemp("provider-access")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(baostock_session, "_home", lambda: directory)
        yield
